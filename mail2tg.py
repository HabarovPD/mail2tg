#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 mail2tg authors

"""mail2tg — самостоятельный (self-hosted) мост «почта → Telegram» с ответами.

Что делает:
  * опрашивает N почтовых ящиков по IMAP (Gmail, Яндекс.Почта, Mail.ru,
    корпоративный сервер — любой IMAP-over-SSL);
  * присылает каждое новое письмо в личные сообщения Telegram;
  * позволяет ответить на письмо прямо из Telegram: достаточно нажать
    «Reply» на уведомлении — ответ уйдёт по SMTP с правильными заголовками
    In-Reply-To / References, то есть встанет в ту же цепочку у получателя.

Зависимости: только requests (IMAP/SMTP — стандартная библиотека).
Python: 3.10+ (на 3.10 нужен tomli, см. requirements.txt).

Ничего никуда не отправляет, кроме вашего же Telegram и вашего же SMTP.
Письма не сохраняются: в SQLite лежит только журнал уведомлений, чтобы
понимать, на какое письмо вы ответили.
"""

from __future__ import annotations

import argparse
import contextlib
import html as html_mod
import imaplib
import json
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import time
try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10 (Ubuntu 22.04)
    import tomli as tomllib
from dataclasses import dataclass, field
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import (
    formataddr,
    formatdate,
    make_msgid,
    parseaddr,
    parsedate_to_datetime,
)

import requests

__version__ = "1.0.0"

LOG = logging.getLogger("mail2tg")

# Telegram режет сообщения длиннее 4096 символов — держим запас.
TG_TEXT_LIMIT = 3800
# Сколько символов письма отдаём в уведомление (остальное — «обрезано»).
DEFAULT_BODY_LIMIT = 3500
# Сколько символов исходного письма храним для цитаты в ответе.
QUOTE_LIMIT = 2000


# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------


class ConfigError(RuntimeError):
    """Понятная человеку ошибка в config.toml."""


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value: str) -> str:
    """Подставляет ${VAR} из окружения. Только в фигурных скобках, чтобы
    пароли со знаком $ не ломались."""

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            raise ConfigError(f"переменная окружения {name} не задана")
        return os.environ[name]

    return _ENV_RE.sub(repl, value)


@dataclass
class Account:
    key: str
    label: str
    email: str
    password: str = field(repr=False)
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "auto"  # auto | ssl | starttls | plain
    folders: list[str] = field(default_factory=lambda: ["INBOX"])
    from_name: str = ""
    ssl_verify: bool = True

    @property
    def display_name(self) -> str:
        return self.from_name or self.label or self.email


@dataclass
class Config:
    token: str = field(repr=False)
    chat_id: int
    accounts: list[Account]
    allowed_chat_ids: set[int] = field(default_factory=set)
    api_base: str = "https://api.telegram.org"
    poll_interval: int = 30
    body_limit: int = DEFAULT_BODY_LIMIT
    attachment_max_mb: int = 15
    max_per_poll: int = 20
    initial_fetch: str = "new"  # new | all
    reply_hint: bool = True
    quote_original: bool = True
    state_db: str = "data/state.sqlite3"
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not self.allowed_chat_ids:
            self.allowed_chat_ids = {self.chat_id}

    def account(self, key: str) -> Account | None:
        return next((a for a in self.accounts if a.key == key), None)


def _need(section: dict, key: str, where: str):
    if key not in section:
        raise ConfigError(f"[{where}] отсутствует обязательный параметр «{key}»")
    return section[key]


def _secret(section: dict, key: str, where: str) -> str:
    env_key = section.get(f"{key}_env")
    if env_key:
        value = os.environ.get(str(env_key))
        if not value:
            raise ConfigError(
                f"[{where}] переменная окружения {env_key} не задана или пуста"
            )
        return value
    value = section.get(key)
    if not value:
        raise ConfigError(
            f"[{where}] нужен «{key}» или «{key}_env» (рекомендуется env)"
        )
    return _expand(str(value))


def _parse_account(raw: dict, index: int) -> Account:
    where = f"accounts[{index}]"
    key = str(raw.get("key") or raw.get("email") or f"account{index}")
    where = f"accounts.{key}"
    email_addr = str(_need(raw, "email", where)).strip()
    if "@" not in email_addr:
        raise ConfigError(f"[{where}] «email» не похож на адрес: {email_addr!r}")

    imap_host = str(raw.get("imap_host") or "").strip()
    smtp_host = str(raw.get("smtp_host") or "").strip()
    if not imap_host or not smtp_host:
        raise ConfigError(
            f"[{where}] нужны imap_host и smtp_host "
            "(для Gmail/Яндекс/Mail.ru их можно не указывать — см. README)"
        )

    folders = raw.get("folders") or ["INBOX"]
    if isinstance(folders, str):
        folders = [folders]
    folders = [str(f).strip() for f in folders if str(f).strip()]
    if not folders:
        raise ConfigError(f"[{where}] список folders пуст")

    security = str(raw.get("smtp_security") or "auto").lower()
    if security not in {"auto", "ssl", "starttls", "plain"}:
        raise ConfigError(
            f"[{where}] smtp_security должна быть auto|ssl|starttls|plain"
        )

    def _port(name: str, default: int) -> int:
        try:
            return int(raw.get(name, default))
        except (TypeError, ValueError):
            raise ConfigError(f"[{where}] {name} должен быть числом") from None

    return Account(
        key=key,
        label=str(raw.get("label") or key),
        email=email_addr,
        password=_secret(raw, "password", where),
        imap_host=imap_host,
        imap_port=_port("imap_port", 993),
        smtp_host=smtp_host,
        smtp_port=_port("smtp_port", 465),
        smtp_security=security,
        folders=folders,
        from_name=str(raw.get("from_name") or ""),
        ssl_verify=bool(raw.get("ssl_verify", True)),
    )


def load_config(path: str) -> Config:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(
            f"файл {path} не найден. Скопируйте config.example.toml в config.toml"
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: некорректный TOML — {exc}") from None

    tg_raw = data.get("telegram") or {}
    if not tg_raw:
        raise ConfigError("нет секции [telegram]")
    bot_raw = data.get("bot") or {}
    accounts_raw = data.get("accounts") or []
    if not accounts_raw:
        raise ConfigError("нет ни одного [[accounts]]")

    try:
        chat_id = int(tg_raw["chat_id"])
    except KeyError:
        raise ConfigError("[telegram] нужен chat_id (ваш личный ID в Telegram)") from None
    except (TypeError, ValueError):
        raise ConfigError("[telegram] chat_id должен быть числом") from None

    allowed_raw = tg_raw.get("allowed_chat_ids") or []
    if isinstance(allowed_raw, (int, str)):
        allowed_raw = [allowed_raw]
    try:
        allowed = {int(x) for x in allowed_raw}
    except (TypeError, ValueError):
        raise ConfigError("[telegram] allowed_chat_ids должен быть списком чисел") from None

    initial_fetch = str(bot_raw.get("initial_fetch", "new")).lower()
    if initial_fetch not in {"new", "all"}:
        raise ConfigError("[bot] initial_fetch: допустимо только new или all")

    accounts: list[Account] = []
    for i, raw in enumerate(accounts_raw):
        if not isinstance(raw, dict):
            raise ConfigError(f"accounts[{i}] должен быть таблицей [[accounts]]")
        accounts.append(_parse_account(raw, i))
    keys = [a.key for a in accounts]
    if len(set(keys)) != len(keys):
        raise ConfigError(f"ключи аккаунтов должны быть уникальны: {keys}")

    cfg = Config(
        token=_secret(tg_raw, "token", "telegram"),
        chat_id=chat_id,
        accounts=accounts,
        allowed_chat_ids=allowed,
        api_base=str(tg_raw.get("api_base") or "https://api.telegram.org"),
        poll_interval=max(5, int(bot_raw.get("poll_interval", 30))),
        body_limit=max(200, int(bot_raw.get("body_limit", DEFAULT_BODY_LIMIT))),
        attachment_max_mb=max(0, int(bot_raw.get("attachment_max_mb", 15))),
        max_per_poll=max(1, int(bot_raw.get("max_per_poll", 20))),
        initial_fetch=initial_fetch,
        reply_hint=bool(bot_raw.get("reply_hint", True)),
        quote_original=bool(bot_raw.get("quote_original", True)),
        state_db=str(bot_raw.get("state_db", "data/state.sqlite3")),
        log_level=str(bot_raw.get("log_level", "INFO")).upper(),
    )
    return cfg


# --------------------------------------------------------------------------
# Разбор писем
# --------------------------------------------------------------------------


@dataclass
class Attachment:
    filename: str
    data: bytes
    content_type: str = "application/octet-stream"


@dataclass
class Mail:
    account: str
    folder: str
    uid: int
    subject: str
    from_name: str
    from_addr: str
    to: str
    date: object | None  # datetime | None
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    msgid: str = ""
    refs: str = ""

    @property
    def excerpt(self) -> str:
        return self.text[:QUOTE_LIMIT]


def decode_header_value(raw) -> str:
    """Раскодирует RFC 2047 (=?UTF-8?B?...?=) и чинит битые заголовки."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    raw = str(raw).strip()
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw))).strip()
    except Exception:  # неизвестная кодировка и прочие странности
        return re.sub(r"\s+", " ", raw).strip()


_HTML_DROP_RE = re.compile(r"(?is)<(script|style|head|title)\b.*?</\1>")


def html_to_text(markup: str) -> str:
    """Грубое, но предсказуемое превращение HTML-письма в читаемый текст."""
    text = _HTML_DROP_RE.sub(" ", markup)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li\b[^>]*>", "• ", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|blockquote|table)>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", " | ", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html_mod.unescape(text)
    text = text.replace("\xa0", " ").replace("\u200b", "")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        payload = b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, "replace")
    except LookupError:
        return payload.decode("utf-8", "replace")


_SAFE_FILENAME_RE = re.compile(r"[\x00-\x1f/\\:*?\"<>|]+")


def safe_filename(name: str, fallback: str = "attachment.bin") -> str:
    name = (name or "").strip().replace("\r", "").replace("\n", "")
    name = _SAFE_FILENAME_RE.sub("_", name).strip(" .")
    return name[:120] or fallback


def extract_text(msg) -> str:
    plain: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_decode_part(part))
        elif ctype == "text/html":
            html_parts.append(_decode_part(part))
    if plain and any(p.strip() for p in plain):
        return "\n\n".join(p for p in plain if p.strip())
    if html_parts:
        return html_to_text("\n".join(html_parts))
    return ""


def extract_attachments(msg) -> list[Attachment]:
    result: list[Attachment] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        raw_name = part.get_filename()
        if not raw_name:
            continue
        filename = safe_filename(decode_header_value(raw_name))
        data = part.get_payload(decode=True) or b""
        result.append(
            Attachment(
                filename=filename,
                data=data,
                content_type=part.get_content_type(),
            )
        )
    return result


def _parse_date(msg):
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        return parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, IndexError):
        return None


def parse_mail(account_key: str, folder: str, uid: int, raw: bytes) -> Mail:
    msg = message_from_bytes(raw)
    subject = decode_header_value(msg.get("Subject")) or "(без темы)"
    from_name, from_addr = parseaddr(decode_header_value(msg.get("From")))
    if not from_addr:
        from_addr = "unknown@localhost"
    refs = " ".join(
        part.strip()
        for part in (
            str(msg.get("References") or "").strip(),
            str(msg.get("In-Reply-To") or "").strip(),
        )
        if part.strip()
    )
    return Mail(
        account=account_key,
        folder=folder,
        uid=uid,
        subject=subject,
        from_name=from_name.strip(),
        from_addr=from_addr.strip(),
        to=decode_header_value(msg.get("To")),
        date=_parse_date(msg),
        text=extract_text(msg),
        attachments=extract_attachments(msg),
        msgid=str(msg.get("Message-ID") or "").strip(),
        refs=refs,
    )


# --------------------------------------------------------------------------
# Состояние (SQLite): курсоры UID + связь «сообщение Telegram → письмо»
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    account      TEXT NOT NULL,
    folder       TEXT NOT NULL,
    uidvalidity  INTEGER NOT NULL,
    last_uid     INTEGER NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (account, folder)
);
CREATE TABLE IF NOT EXISTS sent_mail (
    chat_id        INTEGER NOT NULL,
    tg_message_id  INTEGER NOT NULL,
    account        TEXT NOT NULL,
    folder         TEXT NOT NULL,
    uid            INTEGER NOT NULL,
    msgid          TEXT,
    refs           TEXT,
    subject        TEXT,
    from_addr      TEXT,
    from_name      TEXT,
    excerpt        TEXT,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (chat_id, tg_message_id)
);
CREATE INDEX IF NOT EXISTS idx_sent_mail_created ON sent_mail (created_at);
"""


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            if directory:
                os.makedirs(directory, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with contextlib.suppress(sqlite3.DatabaseError):
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def get_cursor(self, account: str, folder: str):
        cur = self.db.execute(
            "SELECT uidvalidity, last_uid FROM cursors WHERE account=? AND folder=?",
            (account, folder),
        )
        return cur.fetchone()

    def set_cursor(self, account: str, folder: str, uidvalidity: int, last_uid: int) -> None:
        self.db.execute(
            """INSERT INTO cursors (account, folder, uidvalidity, last_uid, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(account, folder) DO UPDATE SET
                   uidvalidity=excluded.uidvalidity,
                   last_uid=excluded.last_uid,
                   updated_at=excluded.updated_at""",
            (account, folder, int(uidvalidity), int(last_uid), _now_iso()),
        )
        self.db.commit()

    def link(self, chat_id: int, tg_message_id: int, mail: Mail) -> None:
        self.db.execute(
            """INSERT OR REPLACE INTO sent_mail
               (chat_id, tg_message_id, account, folder, uid, msgid, refs,
                subject, from_addr, from_name, excerpt, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                int(chat_id),
                int(tg_message_id),
                mail.account,
                mail.folder,
                int(mail.uid),
                mail.msgid,
                mail.refs,
                mail.subject,
                mail.from_addr,
                mail.from_name,
                mail.excerpt,
                _now_iso(),
            ),
        )
        self.db.commit()

    def lookup(self, chat_id: int, tg_message_id: int):
        cur = self.db.execute(
            "SELECT * FROM sent_mail WHERE chat_id=? AND tg_message_id=?",
            (int(chat_id), int(tg_message_id)),
        )
        return cur.fetchone()

    def prune(self, days: int = 90) -> None:
        cutoff = time.time() - days * 86400
        self.db.execute(
            "DELETE FROM sent_mail WHERE created_at < ?",
            (_iso(cutoff),),
        )
        self.db.commit()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.db.close()


def _now_iso() -> str:
    return _iso(time.time())


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts))


# --------------------------------------------------------------------------
# Telegram Bot API (long polling, без внешних SDK)
# --------------------------------------------------------------------------


class TelegramError(RuntimeError):
    def __init__(self, method: str, description: str, code: int | None = None) -> None:
        super().__init__(f"{method}: {description}")
        self.method = method
        self.description = description
        self.code = code
        self.retry_after = None


class Telegram:
    def __init__(self, token: str, api_base: str, chat_id: int) -> None:
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.chat_id = int(chat_id)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = f"mail2tg/{__version__}"

    def _url(self, method: str) -> str:
        return f"{self.api_base}/bot{self.token}/{method}"

    def call(self, method: str, params: dict | None = None, files: dict | None = None,
             timeout: int = 30):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                resp = self.session.post(
                    self._url(method), data=params, files=files, timeout=timeout
                )
            except requests.RequestException as exc:
                last_error = exc
                LOG.warning("Telegram %s: сеть (%s), попытка %d/3", method, exc, attempt)
                time.sleep(1.5 * attempt)
                continue

            try:
                payload = resp.json()
            except ValueError:
                raise TelegramError(method, f"HTTP {resp.status_code}: {resp.text[:200]}") from None

            if payload.get("ok"):
                return payload.get("result")

            desc = str(payload.get("description") or "неизвестная ошибка")
            retry_after = int((payload.get("parameters") or {}).get("retry_after") or 0)
            if resp.status_code == 429 and attempt < 3:
                LOG.warning("Telegram %s: rate limit, жду %s c", method, retry_after or 3)
                time.sleep(retry_after or 3)
                continue
            if resp.status_code >= 500 and attempt < 3:
                last_error = TelegramError(method, desc, resp.status_code)
                time.sleep(1.5 * attempt)
                continue
            raise TelegramError(method, desc, resp.status_code)
        raise TelegramError(method, f"не удалось выполнить запрос: {last_error}")

    # --- высокоуровневые операции -----------------------------------------

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        params = {
            "timeout": max(0, int(timeout)),
            "allowed_updates": json.dumps(["message"]),
            "offset": offset,
        }
        result = self.call("getUpdates", params, timeout=max(10, int(timeout) + 15))
        return list(result or [])

    def get_me(self) -> dict:
        return self.call("getMe") or {}

    def send_message(self, text: str, reply_to: int | None = None,
                     chat_id: int | None = None) -> int:
        text = text.strip() or " "
        try:
            result = self.call(
                "sendMessage",
                {
                    "chat_id": chat_id or self.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "link_preview_options": json.dumps({"is_disabled": True}),
                    "reply_to_message_id": reply_to,
                    "allow_sending_without_reply": True,
                },
            )
        except TelegramError as exc:
            # Если HTML всё-таки побился — отправляем как обычный текст.
            if exc.code == 400 and "entit" in exc.description.lower():
                LOG.warning("Telegram не принял HTML, отправляю как текст")
                result = self.call(
                    "sendMessage",
                    {
                        "chat_id": chat_id or self.chat_id,
                        "text": html_mod.unescape(re.sub(r"(?s)<[^>]+>", "", text)),
                        "link_preview_options": json.dumps({"is_disabled": True}),
                        "reply_to_message_id": reply_to,
                        "allow_sending_without_reply": True,
                    },
                )
            else:
                raise
        return int((result or {}).get("message_id") or 0)

    def send_document(self, filename: str, data: bytes, caption: str | None = None,
                      chat_id: int | None = None) -> int:
        result = self.call(
            "sendDocument",
            {
                "chat_id": chat_id or self.chat_id,
                "caption": (caption or "")[:1000] or None,
                "parse_mode": "HTML",
            },
            files={"document": (filename, data, "application/octet-stream")},
        )
        return int((result or {}).get("message_id") or 0)


# --------------------------------------------------------------------------
# Текст уведомлений
# --------------------------------------------------------------------------


def esc(value) -> str:
    return html_mod.escape(str(value), quote=False)


def chunk_text(text: str, limit: int = TG_TEXT_LIMIT) -> list[str]:
    """Режет текст по строкам под лимит Telegram, не разрывая HTML-сущности."""
    if not text:
        return [""]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        for piece in _split_long_line(line, limit):
            candidate = piece if not current else current + "\n" + piece
            if len(candidate) > limit:
                chunks.append(current)
                current = piece
            else:
                current = candidate
    if current or not chunks:
        chunks.append(current)
    return chunks


def _split_long_line(line: str, limit: int) -> list[str]:
    if len(line) <= limit:
        return [line]
    parts: list[str] = []
    rest = line
    while len(rest) > limit:
        cut = limit
        tail = rest[:cut]
        match = re.search(r"&[a-zA-Z#0-9]{0,8}$", tail)
        if match:
            cut = max(1, match.start())
        parts.append(rest[:cut])
        rest = rest[cut:]
    parts.append(rest)
    return parts


def _format_date(value) -> str:
    if value is None:
        return ""
    try:
        local = value.astimezone()
        return local.strftime("%d.%m.%Y %H:%M")
    except (ValueError, OSError):
        return ""


def notification_text(cfg: Config, account: Account, mail: Mail) -> str:
    header = [f"📬 <b>{esc(mail.subject)}</b>"]
    sender = (
        f"{esc(mail.from_name)} &lt;{esc(mail.from_addr)}&gt;"
        if mail.from_name
        else f"&lt;{esc(mail.from_addr)}&gt;"
    )
    header.append(f"👤 {sender}")
    header.append(f"🗂 {esc(account.label)} · {esc(mail.folder)}")
    date_str = _format_date(mail.date)
    if date_str:
        header.append(f"🕒 {date_str}")
    if mail.attachments:
        header.append(f"📎 Вложений: {len(mail.attachments)}")

    body = mail.text.strip()
    escaped_body = esc(body) if body else "<i>(пустое письмо)</i>"
    if len(escaped_body) > cfg.body_limit:
        escaped_body = (
            escaped_body[: cfg.body_limit].rstrip()
            + "\n\n<i>… письмо обрезано, полный текст — в почтовом клиенте</i>"
        )

    text = "\n".join(header) + "\n\n" + escaped_body
    if cfg.reply_hint:
        text += "\n\n<i>↩️ Ответьте на это сообщение (Reply) — ответ уйдёт на почту.</i>"
    return text


# --------------------------------------------------------------------------
# IMAP
# --------------------------------------------------------------------------


def _mailbox_arg(folder: str) -> str:
    name = folder
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        # IMAP требует modified UTF-7 для не-ASCII имён папок.
        name = name.encode("utf-7").decode("ascii").replace("+", "&").replace("/", ",")
    name = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{name}"'


def _ssl_context(account: Account) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not account.ssl_verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def imap_login(account: Account) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(
        account.imap_host,
        account.imap_port,
        ssl_context=_ssl_context(account),
        timeout=30,
    )
    try:
        typ, data = conn.login(account.email, account.password)
        if typ != "OK":
            raise RuntimeError(f"IMAP-логин отклонён: {data}")
    except Exception:
        with contextlib.suppress(Exception):
            conn.shutdown()
        raise
    return conn


def _uidvalidity(conn, mailbox: str) -> int:
    typ, data = conn.response("UIDVALIDITY")
    if typ == "OK" and data and data[0]:
        with contextlib.suppress(ValueError):
            return int(data[0])
    typ, data = conn.status(mailbox, "(UIDVALIDITY)")
    if typ == "OK" and data and data[0]:
        match = re.search(rb"UIDVALIDITY\s+(\d+)", data[0])
        if match:
            return int(match.group(1))
    return 0


def _uidnext(conn, mailbox: str) -> int:
    typ, data = conn.status(mailbox, "(UIDNEXT)")
    if typ == "OK" and data and data[0]:
        match = re.search(rb"UIDNEXT\s+(\d+)", data[0])
        if match:
            return int(match.group(1))
    # Запасной вариант: максимальный существующий UID + 1.
    typ, data = conn.uid("SEARCH", "ALL")
    if typ == "OK" and data and data[0]:
        uids = [int(x) for x in data[0].split() if x.isdigit()]
        if uids:
            return max(uids) + 1
    return 1


def _fetch_raw(conn, uid: int) -> bytes | None:
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        return None
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None


def poll_folder(cfg: Config, account: Account, folder: str, conn, store: Store,
                tg: Telegram | None, dry_run: bool) -> int:
    mailbox = _mailbox_arg(folder)
    typ, data = conn.select(mailbox, readonly=True)
    if typ != "OK":
        raise RuntimeError(f"не удалось открыть папку {folder}: {data}")

    uidvalidity = _uidvalidity(conn, mailbox)
    cursor = store.get_cursor(account.key, folder)

    if cursor is not None and int(cursor["uidvalidity"]) == uidvalidity:
        last_uid = int(cursor["last_uid"])
    else:
        if cursor is not None:
            LOG.warning(
                "[%s/%s] UIDVALIDITY изменился (%s → %s), начинаю заново",
                account.key, folder, cursor["uidvalidity"], uidvalidity,
            )
        if cfg.initial_fetch == "all":
            last_uid = 0
        else:
            uidnext = _uidnext(conn, mailbox)
            last_uid = max(0, uidnext - 1)
            store.set_cursor(account.key, folder, uidvalidity, last_uid)
            LOG.info(
                "[%s/%s] первый запуск: старые письма пропущены (UID ≤ %d)",
                account.key, folder, last_uid,
            )
            return 0

    typ, data = conn.uid("SEARCH", f"UID {last_uid + 1}:*")
    if typ != "OK":
        raise RuntimeError(f"IMAP SEARCH не сработал: {data}")
    uids = sorted(int(x) for x in (data[0] or b"").split() if x.isdigit())
    uids = [u for u in uids if u > last_uid]
    if not uids:
        return 0
    if len(uids) > cfg.max_per_poll:
        LOG.warning(
            "[%s/%s] новых писем %d, за один проход беру %d",
            account.key, folder, len(uids), cfg.max_per_poll,
        )
        uids = uids[: cfg.max_per_poll]

    delivered = 0
    for uid in uids:
        raw = _fetch_raw(conn, uid)
        if raw is None:
            LOG.warning("[%s/%s] UID %d: пустой ответ FETCH", account.key, folder, uid)
            store.set_cursor(account.key, folder, uidvalidity, uid)
            continue
        try:
            mail = parse_mail(account.key, folder, uid, raw)
        except Exception:
            LOG.exception("[%s/%s] UID %d: не удалось разобрать письмо", account.key, folder, uid)
            store.set_cursor(account.key, folder, uidvalidity, uid)
            continue

        if dry_run:
            print(
                f"[dry-run] {account.key}/{folder} UID {uid}: "
                f"{mail.from_addr} — {mail.subject}"
            )
        else:
            try:
                deliver(cfg, account, mail, tg, store)
            except TelegramError as exc:
                # Письмо не доставлено: курсор не двигаем, попробуем в следующий раз.
                LOG.error("[%s/%s] UID %d не отправлен в Telegram: %s",
                          account.key, folder, uid, exc)
                return delivered
            delivered += 1
        store.set_cursor(account.key, folder, uidvalidity, uid)
    return delivered


def poll_account(cfg: Config, account: Account, store: Store, tg: Telegram | None,
                 dry_run: bool) -> int:
    total = 0
    conn = None
    try:
        conn = imap_login(account)
        for folder in account.folders:
            try:
                total += poll_folder(cfg, account, folder, conn, store, tg, dry_run)
            except Exception as exc:
                LOG.error("[%s/%s] ошибка опроса: %s", account.key, folder, exc)
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.logout()
    return total


def deliver(cfg: Config, account: Account, mail: Mail, tg: Telegram, store: Store) -> None:
    assert tg is not None, "Telegram-клиент не инициализирован"
    text = notification_text(cfg, account, mail)
    for chunk in chunk_text(text):
        message_id = tg.send_message(chunk)
        if message_id:
            store.link(cfg.chat_id, message_id, mail)

    limit = cfg.attachment_max_mb * 1024 * 1024
    for attachment in mail.attachments[:10]:
        if limit and len(attachment.data) > limit:
            LOG.info(
                "[%s] вложение %s (%d КБ) больше лимита — пропускаю",
                account.key, attachment.filename, len(attachment.data) // 1024,
            )
            continue
        try:
            message_id = tg.send_document(
                attachment.filename,
                attachment.data,
                caption=f"📎 {esc(attachment.filename)}",
            )
        except TelegramError as exc:
            LOG.warning("[%s] вложение %s не отправлено: %s",
                        account.key, attachment.filename, exc)
            continue
        if message_id:
            store.link(cfg.chat_id, message_id, mail)


# --------------------------------------------------------------------------
# SMTP: ответ на письмо из Telegram
# --------------------------------------------------------------------------


_RE_PREFIX_RE = re.compile(r"^\s*re\s*(\[\d+\])?\s*:\s*", re.IGNORECASE)


def reply_subject(subject: str) -> str:
    subject = (subject or "").strip() or "(без темы)"
    if _RE_PREFIX_RE.match(subject):
        return subject
    return f"Re: {subject}"


def quoted_text(excerpt: str) -> str:
    excerpt = (excerpt or "").strip()
    if not excerpt:
        return ""
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in excerpt.splitlines())
    return f"\n\n--- Исходное письмо ---\n{quoted}"


def build_reply(cfg: Config, account: Account, row, body: str) -> EmailMessage:
    subject = reply_subject(row["subject"] or "")
    to_name = row["from_name"] or ""
    to_addr = row["from_addr"] or ""
    message = EmailMessage()
    message["From"] = formataddr((account.display_name, account.email))
    message["To"] = formataddr((to_name, to_addr)) if to_name else to_addr
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    domain = account.email.split("@", 1)[-1] or "localhost"
    message["Message-ID"] = make_msgid(domain=domain)
    if row["msgid"]:
        message["In-Reply-To"] = row["msgid"]
    references = " ".join(
        filter(None, [(row["refs"] or "").strip(), (row["msgid"] or "").strip()])
    ).strip()
    if references:
        message["References"] = references

    content = body.strip()
    if cfg.quote_original:
        content += quoted_text(row["excerpt"] or "")
    message.set_content(content)
    return message


@contextlib.contextmanager
def smtp_connection(account: Account):
    ctx = _ssl_context(account)
    security = account.smtp_security
    if security == "auto":
        security = "ssl" if account.smtp_port == 465 else "starttls"

    conn = None
    if security == "ssl":
        conn = smtplib.SMTP_SSL(account.smtp_host, account.smtp_port, timeout=30, context=ctx)
    else:
        conn = smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=30)
    try:
        conn.ehlo()
        if security == "starttls":
            conn.starttls(context=ctx)
            conn.ehlo()
        conn.login(account.email, account.password)
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.quit()


def send_reply(cfg: Config, account: Account, row, body: str) -> None:
    message = build_reply(cfg, account, row, body)
    with smtp_connection(account) as conn:
        conn.send_message(message)


# --------------------------------------------------------------------------
# Обработка обновлений Telegram
# --------------------------------------------------------------------------

HEALTH: dict[str, dict] = {}


def _health(account_key: str) -> dict:
    return HEALTH.setdefault(account_key, {"ok": None, "error": None, "last": None})


HELP_TEXT = (
    "<b>mail2tg</b> — почта в Telegram.\n\n"
    "Новые письма приходят сюда автоматически.\n"
    "Чтобы ответить на письмо — нажмите <b>Reply</b> на уведомлении и напишите текст.\n\n"
    "Команды:\n"
    "/status — состояние ящиков\n"
    "/id — ваш chat id\n"
    "/help — эта справка"
)


def handle_command(cfg: Config, tg: Telegram, chat_id: int, text: str) -> None:
    command = text.split()[0].split("@")[0].lower()
    if command in {"/start", "/help"}:
        tg.send_message(HELP_TEXT, chat_id=chat_id)
    elif command == "/id":
        tg.send_message(f"chat_id: <code>{chat_id}</code>", chat_id=chat_id)
    elif command == "/status":
        lines = []
        for account in cfg.accounts:
            info = _health(account.key)
            if info["error"]:
                icon, tail = "❌", f" — {esc(info['error'][:200])}"
            elif info["ok"]:
                icon, tail = "✅", ""
            else:
                icon, tail = "⏳", " — ещё не опрашивался"
            lines.append(f"{icon} <b>{esc(account.label)}</b>{tail}")
        lines.append(f"\nИнтервал опроса: {cfg.poll_interval} c")
        tg.send_message("\n".join(lines), chat_id=chat_id)
    else:
        tg.send_message("Неизвестная команда. /help — список.", chat_id=chat_id)


def handle_reply(cfg: Config, tg: Telegram, store: Store, message: dict,
                 dry_run: bool = False) -> None:
    chat_id = int(message["chat"]["id"])
    reply_to = message.get("reply_to_message") or {}
    origin_id = reply_to.get("message_id")
    body = (message.get("text") or message.get("caption") or "").strip()

    if not body:
        tg.send_message(
            "⚠️ Пустой ответ не отправляю. Напишите текст ответа.",
            chat_id=chat_id,
        )
        return

    row = store.lookup(chat_id, int(origin_id or 0)) if origin_id else None
    if row is None:
        tg.send_message(
            "⚠️ Не понял, на какое письмо отвечать.\n"
            "Нужно нажать <b>Reply</b> именно на уведомлении о письме "
            "(оно могло быть отправлено слишком давно и удалено из журнала).",
            chat_id=chat_id,
            reply_to=int(origin_id) if origin_id else None,
        )
        return

    account = cfg.account(row["account"])
    if account is None:
        tg.send_message(
            f"⚠️ Ящик «{esc(row['account'])}» больше не настроен в config.toml.",
            chat_id=chat_id,
        )
        return

    if dry_run:
        print(f"[dry-run] ответ на {row['from_addr']}: {body[:200]}")
        return

    try:
        send_reply(cfg, account, row, body)
    except Exception as exc:  # noqa: BLE001 — показываем причину пользователю
        LOG.error("SMTP %s: %s", account.key, exc)
        tg.send_message(
            f"❌ Не удалось отправить ответ через «{esc(account.label)}»:\n"
            f"<code>{esc(str(exc)[:500])}</code>",
            chat_id=chat_id,
            reply_to=int(origin_id) if origin_id else None,
        )
        return

    tg.send_message(
        f"✅ Отправлено: <b>{esc(reply_subject(row['subject'] or ''))}</b>\n"
        f"→ {esc(row['from_addr'])} · {esc(account.label)}",
        chat_id=chat_id,
        reply_to=int(origin_id) if origin_id else None,
    )


def handle_update(cfg: Config, tg: Telegram, store: Store, update: dict,
                  dry_run: bool = False) -> None:
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None or chat.get("type") != "private":
        return
    if int(chat_id) not in cfg.allowed_chat_ids:
        LOG.warning("Игнорирую сообщение из чужого чата %s", chat_id)
        return

    text = (message.get("text") or message.get("caption") or "").strip()
    if text.startswith("/"):
        handle_command(cfg, tg, int(chat_id), text)
        return
    if message.get("reply_to_message"):
        handle_reply(cfg, tg, store, message, dry_run=dry_run)
        return
    if text:
        tg.send_message(
            "Напишите /help. Чтобы ответить на письмо — нажмите Reply на уведомлении.",
            chat_id=int(chat_id),
        )


# --------------------------------------------------------------------------
# Команды CLI
# --------------------------------------------------------------------------


def cmd_run(cfg: Config, args) -> int:
    store = Store(cfg.state_db)
    tg = Telegram(cfg.token, cfg.api_base, cfg.chat_id)
    store.prune()
    LOG.info(
        "mail2tg %s: ящиков %d, интервал %d c, состояние %s",
        __version__, len(cfg.accounts), cfg.poll_interval, cfg.state_db,
    )
    if args.dry_run:
        LOG.info("--dry-run: в Telegram ничего не отправляю")
    else:
        try:
            me = tg.get_me()
            LOG.info("Telegram: @%s (id %s)", me.get("username"), me.get("id"))
        except TelegramError as exc:
            LOG.error("Не удалось связаться с Telegram: %s", exc)
            return 1

        tg.send_message(
            f"🟢 <b>mail2tg запущен</b>\nЯщиков: {len(cfg.accounts)}\n"
            f"Интервал опроса: {cfg.poll_interval} c\n/status — состояние"
        )

    offset: int | None = None
    next_poll = 0.0
    try:
        while True:
            if time.time() >= next_poll:
                total = 0
                for account in cfg.accounts:
                    info = _health(account.key)
                    try:
                        delivered = poll_account(cfg, account, store, tg, args.dry_run)
                        total += delivered
                        info.update(ok=time.time(), error=None, last=time.time())
                        if delivered:
                            LOG.info("[%s] доставлено писем: %d", account.key, delivered)
                    except Exception as exc:  # noqa: BLE001
                        info.update(ok=None, error=str(exc), last=time.time())
                        LOG.error("[%s] %s", account.key, exc)
                if total:
                    LOG.info("Всего доставлено: %d", total)
                next_poll = time.time() + cfg.poll_interval

            wait = int(max(1, min(next_poll - time.time(), 25)))
            try:
                updates = tg.get_updates(offset, wait)
            except TelegramError as exc:
                LOG.warning("getUpdates: %s", exc)
                time.sleep(3)
                continue
            for update in updates:
                offset = int(update["update_id"]) + 1
                try:
                    handle_update(cfg, tg, store, update, dry_run=args.dry_run)
                except TelegramError as exc:
                    LOG.warning("Не удалось ответить в Telegram: %s", exc)
                except Exception:
                    LOG.exception("Ошибка обработки обновления")
    except KeyboardInterrupt:
        LOG.info("Остановка по Ctrl+C")
        if not args.dry_run:
            with contextlib.suppress(Exception):
                tg.send_message("🔴 <b>mail2tg остановлен</b>")
        return 0
    finally:
        store.close()


def cmd_once(cfg: Config, args) -> int:
    store = Store(cfg.state_db)
    tg = None if args.dry_run else Telegram(cfg.token, cfg.api_base, cfg.chat_id)
    store.prune()
    total = 0
    failed = 0
    for account in cfg.accounts:
        try:
            total += poll_account(cfg, account, store, tg, args.dry_run)
            _health(account.key).update(ok=time.time(), error=None)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            _health(account.key).update(ok=None, error=str(exc))
            print(f"❌ {account.key}: {exc}", file=sys.stderr)
    print(f"Доставлено писем: {total}" + (f", ошибок: {failed}" if failed else ""))
    store.close()
    return 0 if not failed else 1


def cmd_check(cfg: Config, args) -> int:
    ok = True
    for account in cfg.accounts:
        if not args.skip_mail:
            try:
                conn = imap_login(account)
                conn.select(_mailbox_arg(account.folders[0]), readonly=True)
                with contextlib.suppress(Exception):
                    conn.logout()
                print(f"✅ {account.key}: IMAP {account.imap_host} — вход выполнен")
            except Exception as exc:  # noqa: BLE001
                ok = False
                print(f"❌ {account.key}: IMAP — {exc}")
            try:
                with smtp_connection(account):
                    pass
                print(f"✅ {account.key}: SMTP {account.smtp_host} — вход выполнен")
            except Exception as exc:  # noqa: BLE001
                ok = False
                print(f"❌ {account.key}: SMTP — {exc}")
    try:
        me = Telegram(cfg.token, cfg.api_base, cfg.chat_id).get_me()
        print(f"✅ Telegram: @{me.get('username')} ({me.get('id')})")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"❌ Telegram: {exc}")
    print("Итог: " + ("всё готово" if ok else "есть проблемы (см. выше)"))
    return 0 if ok else 1


def cmd_test_telegram(cfg: Config, args) -> int:
    tg = Telegram(cfg.token, cfg.api_base, cfg.chat_id)
    tg.send_message(
        f"👋 Тестовое сообщение от mail2tg {__version__}.\n"
        f"Ящики: {', '.join(a.key for a in cfg.accounts)}"
    )
    print("Отправлено. Проверьте личные сообщения в Telegram.")
    return 0


# --------------------------------------------------------------------------
# Точка входа
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mail2tg",
        description="Почта (IMAP) → Telegram с ответами через Reply (SMTP).",
    )
    parser.add_argument("-c", "--config", default="config.toml", help="путь к config.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="ничего не отправлять в Telegram и SMTP, только показать в консоли",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="основной цикл (по умолчанию)")
    sub.add_parser("once", help="один проход по ящикам и выход")
    check = sub.add_parser("check", help="проверить вход в IMAP, SMTP и Telegram")
    check.add_argument("--skip-mail", action="store_true", help="проверить только Telegram")
    sub.add_parser("test-telegram", help="отправить тестовое сообщение в Telegram")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        args.command = "run"
    if not hasattr(args, "skip_mail"):
        args.skip_mail = False

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    handlers = {
        "run": cmd_run,
        "once": cmd_once,
        "check": cmd_check,
        "test-telegram": cmd_test_telegram,
    }
    try:
        return handlers[args.command](cfg, args)
    except KeyboardInterrupt:
        return 0
    except TelegramError as exc:
        LOG.error("Telegram: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
