# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 mail2tg authors

"""Тесты ядра mail2tg — без сети: поддельные IMAP, Telegram и SMTP.

Запуск:  python3 -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from email.header import Header
from email.message import EmailMessage
from email.utils import formatdate

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import mail2tg  # noqa: E402


# --------------------------------------------------------------------------
# Вспомогательные объекты
# --------------------------------------------------------------------------


def build_raw(
    subject: str = "Тест",
    body: str = "Привет, мир!",
    from_: str = "Иван Петров <ivan@example.com>",
    msgid: str = "<abc123@example.com>",
    with_attachment: bool = False,
) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_
    msg["To"] = "me@example.com"
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = msgid
    msg.set_content(body, charset="utf-8")
    if with_attachment:
        msg.add_attachment(
            b"%PDF-1.4 test", maintype="application", subtype="pdf", filename="счёт.pdf"
        )
    return msg.as_bytes()


def make_account(**overrides):
    params = dict(
        key="test",
        label="Test",
        email="me@example.com",
        password="secret",
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
        folders=["INBOX"],
    )
    params.update(overrides)
    return mail2tg.Account(**params)


def make_cfg(account=None, **overrides):
    params = dict(
        token="123:token",
        chat_id=1,
        accounts=[account or make_account()],
        state_db=":memory:",
    )
    params.update(overrides)
    return mail2tg.Config(**params)


class FakeConn:
    """Минимальная замена imaplib.IMAP4_SSL для poll_folder."""

    def __init__(self, uidvalidity=777, uidnext=10, messages=None):
        self.uidvalidity = uidvalidity
        self.uidnext = uidnext
        self.messages = dict(messages or {})

    def select(self, mailbox, readonly=False):
        return "OK", [b"1"]

    def response(self, key):
        if key == "UIDVALIDITY":
            return "OK", [str(self.uidvalidity).encode()]
        return "NO", [None]

    def status(self, mailbox, what):
        if "UIDNEXT" in what:
            return "OK", [f'"{mailbox}" (UIDNEXT {self.uidnext})'.encode()]
        if "UIDVALIDITY" in what:
            return "OK", [f'"{mailbox}" (UIDVALIDITY {self.uidvalidity})'.encode()]
        return "NO", [None]

    def uid(self, command, *args):
        if command == "SEARCH":
            crit = args[0] if args else ""
            if crit == "ALL":
                uids = sorted(self.messages)
            else:  # "UID 5:*"
                start = int(crit.split()[1].split(":")[0])
                uids = sorted(u for u in self.messages if u >= start)
            return "OK", [b" ".join(str(u).encode() for u in uids)]
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages[uid]
            return "OK", [(b"1 (UID %d BODY[] {%d}" % (uid, len(raw)), raw), b")"]
        return "BAD", [None]


class FakeTG:
    def __init__(self):
        self.sent: list[str] = []
        self.documents: list[tuple[str, bytes]] = []

    def send_message(self, text, reply_to=None, chat_id=None):
        self.sent.append(text)
        return len(self.sent)

    def send_document(self, filename, data, caption=None, chat_id=None):
        self.documents.append((filename, data))
        return 1000 + len(self.documents)


# --------------------------------------------------------------------------
# Разбор писем
# --------------------------------------------------------------------------


class TestParsing(unittest.TestCase):
    def test_subject_and_from_cyrillic(self):
        mail = mail2tg.parse_mail("test", "INBOX", 1, build_raw())
        self.assertEqual(mail.subject, "Тест")
        self.assertEqual(mail.from_name, "Иван Петров")
        self.assertEqual(mail.from_addr, "ivan@example.com")
        self.assertEqual(mail.msgid, "<abc123@example.com>")

    def test_body_decoded(self):
        mail = mail2tg.parse_mail("test", "INBOX", 1, build_raw(body="Привет, мир!"))
        self.assertIn("Привет, мир!", mail.text)

    def test_attachment_extracted(self):
        mail = mail2tg.parse_mail(
            "test", "INBOX", 1, build_raw(with_attachment=True)
        )
        self.assertEqual(len(mail.attachments), 1)
        self.assertTrue(mail.attachments[0].filename.endswith(".pdf"))
        self.assertTrue(mail.attachments[0].data.startswith(b"%PDF"))

    def test_html_only_message(self):
        msg = EmailMessage()
        msg["Subject"] = "HTML"
        msg["From"] = "a@b.c"
        msg.set_content("<p>Первая</p><p>Вторая &amp; Co</p>", subtype="html")
        mail = mail2tg.parse_mail("test", "INBOX", 1, msg.as_bytes())
        self.assertIn("Первая", mail.text)
        self.assertIn("Вторая & Co", mail.text)
        self.assertNotIn("<p>", mail.text)

    def test_missing_subject_placeholder(self):
        msg = EmailMessage()
        msg["From"] = "a@b.c"
        msg.set_content("без темы")
        mail = mail2tg.parse_mail("test", "INBOX", 1, msg.as_bytes())
        self.assertEqual(mail.subject, "(без темы)")

    def test_decode_header_value(self):
        encoded = str(Header("Привет мир", "utf-8"))
        self.assertEqual(mail2tg.decode_header_value(encoded), "Привет мир")

    def test_broken_header_does_not_raise(self):
        self.assertEqual(mail2tg.decode_header_value("=?битая?B?x?="), "=?битая?B?x?=")


class TestHtmlToText(unittest.TestCase):
    def test_tags_removed(self):
        text = mail2tg.html_to_text("<b>Жирный</b><br>строка<script>x</script>")
        self.assertIn("Жирный", text)
        self.assertIn("строка", text)
        self.assertNotIn("<b>", text)
        self.assertNotIn("x", text.replace("Жирный", "").replace("строка", ""))

    def test_nbsp_and_whitespace(self):
        self.assertEqual(mail2tg.html_to_text("a&nbsp;&nbsp;b"), "a b")


class TestChunking(unittest.TestCase):
    def test_respects_limit(self):
        text = "\n".join("строка номер %d" % i for i in range(500))
        for chunk in mail2tg.chunk_text(text, limit=200):
            self.assertLessEqual(len(chunk), 200)

    def test_does_not_split_html_entity(self):
        text = "&amp;" * 3000
        for chunk in mail2tg.chunk_text(text, limit=100):
            self.assertIsNone(
                __import__("re").search(r"&[a-zA-Z#0-9]*$", chunk),
                f"чанк кончается обрывком сущности: {chunk[-12:]!r}",
            )

    def test_short_text_single_chunk(self):
        self.assertEqual(mail2tg.chunk_text("привет"), ["привет"])


# --------------------------------------------------------------------------
# Состояние
# --------------------------------------------------------------------------


class TestStore(unittest.TestCase):
    def test_cursor_roundtrip(self):
        store = mail2tg.Store(":memory:")
        self.assertIsNone(store.get_cursor("a", "INBOX"))
        store.set_cursor("a", "INBOX", 111, 42)
        row = store.get_cursor("a", "INBOX")
        self.assertEqual(row["uidvalidity"], 111)
        self.assertEqual(row["last_uid"], 42)
        store.set_cursor("a", "INBOX", 111, 43)
        self.assertEqual(store.get_cursor("a", "INBOX")["last_uid"], 43)
        store.close()

    def test_link_and_lookup(self):
        store = mail2tg.Store(":memory:")
        mail = mail2tg.parse_mail("a", "INBOX", 7, build_raw())
        store.link(1, 555, mail)
        row = store.lookup(1, 555)
        self.assertIsNotNone(row)
        self.assertEqual(row["account"], "a")
        self.assertEqual(row["uid"], 7)
        self.assertEqual(row["from_addr"], "ivan@example.com")
        self.assertIsNone(store.lookup(1, 556))
        store.close()


# --------------------------------------------------------------------------
# Ответ по SMTP
# --------------------------------------------------------------------------


class TestReply(unittest.TestCase):
    def test_subject_prefix(self):
        self.assertEqual(mail2tg.reply_subject("Счёт"), "Re: Счёт")
        self.assertEqual(mail2tg.reply_subject("Re: Счёт"), "Re: Счёт")
        self.assertEqual(mail2tg.reply_subject("RE: Счёт"), "RE: Счёт")
        self.assertEqual(mail2tg.reply_subject(""), "Re: (без темы)")

    def test_build_reply_headers(self):
        account = make_account()
        cfg = make_cfg(account)
        mail = mail2tg.parse_mail("test", "INBOX", 1, build_raw())
        row = {
            "subject": mail.subject,
            "from_addr": mail.from_addr,
            "from_name": mail.from_name,
            "msgid": mail.msgid,
            "refs": "",
            "excerpt": mail.excerpt,
        }
        msg = mail2tg.build_reply(cfg, account, row, "Согласен, беру.")
        self.assertIn("ivan@example.com", str(msg["To"]))
        self.assertEqual(str(msg["In-Reply-To"]), "<abc123@example.com>")
        self.assertIn("<abc123@example.com>", str(msg["References"]))
        self.assertEqual(str(msg["Subject"]), "Re: Тест")
        body = msg.get_content()
        self.assertIn("Согласен, беру.", body)
        self.assertIn("> Привет, мир!", body)

    def test_build_reply_without_quote(self):
        account = make_account()
        cfg = make_cfg(account, quote_original=False)
        row = {
            "subject": "S", "from_addr": "a@b.c", "from_name": "",
            "msgid": "", "refs": "", "excerpt": "цитата",
        }
        msg = mail2tg.build_reply(cfg, account, row, "текст")
        self.assertNotIn("цитата", msg.get_content())
        self.assertIsNone(msg["In-Reply-To"])


# --------------------------------------------------------------------------
# Опрос IMAP
# --------------------------------------------------------------------------


class TestPolling(unittest.TestCase):
    def test_first_run_skips_history(self):
        cfg = make_cfg()
        store = mail2tg.Store(":memory:")
        conn = FakeConn(uidnext=10, messages={9: build_raw()})
        tg = FakeTG()

        delivered = mail2tg.poll_folder(cfg, cfg.accounts[0], "INBOX", conn, store, tg, False)

        self.assertEqual(delivered, 0)
        self.assertEqual(tg.sent, [])
        self.assertEqual(store.get_cursor("test", "INBOX")["last_uid"], 9)
        store.close()

    def test_new_mail_delivered_once(self):
        cfg = make_cfg()
        account = cfg.accounts[0]
        store = mail2tg.Store(":memory:")
        store.set_cursor("test", "INBOX", 777, 9)
        conn = FakeConn(uidnext=11, messages={9: build_raw(), 10: build_raw("Новое письмо")})
        tg = FakeTG()

        delivered = mail2tg.poll_folder(cfg, account, "INBOX", conn, store, tg, False)
        self.assertEqual(delivered, 1)
        self.assertEqual(len(tg.sent), 1)
        self.assertIn("Новое письмо", tg.sent[0])

        again = mail2tg.poll_folder(cfg, account, "INBOX", conn, store, tg, False)
        self.assertEqual(again, 0)
        self.assertEqual(len(tg.sent), 1)
        store.close()

    def test_uidvalidity_change_restarts(self):
        cfg = make_cfg()
        account = cfg.accounts[0]
        store = mail2tg.Store(":memory:")
        store.set_cursor("test", "INBOX", 111, 5)
        conn = FakeConn(uidvalidity=222, uidnext=3, messages={1: build_raw()})
        tg = FakeTG()

        delivered = mail2tg.poll_folder(cfg, account, "INBOX", conn, store, tg, False)
        # Новый UIDVALIDITY + initial_fetch=new → история не выливается.
        self.assertEqual(delivered, 0)
        self.assertEqual(store.get_cursor("test", "INBOX")["uidvalidity"], 222)
        store.close()
        store.close()

    def test_max_per_poll_limits_burst(self):
        cfg = make_cfg(initial_fetch="all", max_per_poll=2)
        account = cfg.accounts[0]
        store = mail2tg.Store(":memory:")
        conn = FakeConn(uidnext=6, messages={i: build_raw(f"письмо {i}") for i in range(1, 6)})
        tg = FakeTG()

        first = mail2tg.poll_folder(cfg, account, "INBOX", conn, store, tg, False)
        self.assertEqual(first, 2)
        self.assertEqual(store.get_cursor("test", "INBOX")["last_uid"], 2)
        store.close()

    def test_dry_run_does_not_send(self):
        cfg = make_cfg(initial_fetch="all")
        account = cfg.accounts[0]
        store = mail2tg.Store(":memory:")
        conn = FakeConn(uidnext=2, messages={1: build_raw()})

        delivered = mail2tg.poll_folder(cfg, account, "INBOX", conn, store, None, True)

        self.assertEqual(delivered, 0)
        self.assertEqual(store.get_cursor("test", "INBOX")["last_uid"], 1)
        store.close()

    def test_attachments_forwarded(self):
        cfg = make_cfg(initial_fetch="all")
        account = cfg.accounts[0]
        store = mail2tg.Store(":memory:")
        conn = FakeConn(uidnext=2, messages={1: build_raw(with_attachment=True)})
        tg = FakeTG()

        mail2tg.poll_folder(cfg, account, "INBOX", conn, store, tg, False)

        self.assertEqual(len(tg.documents), 1)
        self.assertTrue(tg.documents[0][0].endswith(".pdf"))
        store.close()


# --------------------------------------------------------------------------
# Обработка ответа из Telegram
# --------------------------------------------------------------------------


class TestReplyFlow(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.store = mail2tg.Store(":memory:")
        mail = mail2tg.parse_mail("test", "INBOX", 5, build_raw())
        self.store.link(1, 42, mail)

    def tearDown(self):
        self.store.close()

    def test_reply_sends_mail(self):
        captured = []
        original = mail2tg.send_reply
        mail2tg.send_reply = lambda cfg, account, row, body: captured.append(body)
        try:
            tg = FakeTG()
            message = {
                "chat": {"id": 1, "type": "private"},
                "text": "Согласен, беру",
                "reply_to_message": {"message_id": 42},
            }
            mail2tg.handle_reply(self.cfg, tg, self.store, message)
        finally:
            mail2tg.send_reply = original

        self.assertEqual(captured, ["Согласен, беру"])
        self.assertTrue(any("✅" in m for m in tg.sent), tg.sent)

    def test_reply_to_unknown_message_warns(self):
        captured = []
        original = mail2tg.send_reply
        mail2tg.send_reply = lambda *a, **k: captured.append(a)
        try:
            tg = FakeTG()
            message = {
                "chat": {"id": 1, "type": "private"},
                "text": "ответ",
                "reply_to_message": {"message_id": 999},
            }
            mail2tg.handle_reply(self.cfg, tg, self.store, message)
        finally:
            mail2tg.send_reply = original

        self.assertEqual(captured, [])
        self.assertTrue(any("⚠️" in m for m in tg.sent), tg.sent)

    def test_smtp_error_reported(self):
        original = mail2tg.send_reply
        mail2tg.send_reply = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("нет связи"))
        try:
            tg = FakeTG()
            message = {
                "chat": {"id": 1, "type": "private"},
                "text": "ответ",
                "reply_to_message": {"message_id": 42},
            }
            mail2tg.handle_reply(self.cfg, tg, self.store, message)
        finally:
            mail2tg.send_reply = original

        self.assertTrue(any("❌" in m for m in tg.sent), tg.sent)

    def test_foreign_chat_ignored(self):
        tg = FakeTG()
        message = {
            "chat": {"id": 999, "type": "private"},
            "text": "/start",
        }
        mail2tg.handle_update(self.cfg, tg, self.store, {"message": message})
        self.assertEqual(tg.sent, [])


class TestConfig(unittest.TestCase):
    def test_load_minimal_config(self):
        import tempfile

        content = """
[telegram]
token = "123:abc"
chat_id = 42

[[accounts]]
key = "yandex"
email = "me@yandex.ru"
password = "app-password"
imap_host = "imap.yandex.ru"
smtp_host = "smtp.yandex.ru"
"""
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as fh:
            fh.write(content)
            path = fh.name
        try:
            cfg = mail2tg.load_config(path)
        finally:
            os.unlink(path)
        self.assertEqual(cfg.chat_id, 42)
        self.assertEqual(cfg.allowed_chat_ids, {42})
        self.assertEqual(len(cfg.accounts), 1)
        self.assertEqual(cfg.accounts[0].imap_port, 993)
        self.assertEqual(cfg.accounts[0].smtp_port, 465)
        self.assertEqual(cfg.accounts[0].folders, ["INBOX"])

    def test_password_env_missing_raises(self):
        import tempfile

        content = """
[telegram]
token = "123:abc"
chat_id = 42

[[accounts]]
key = "x"
email = "me@example.com"
password_env = "TOTALLY_MISSING_VAR"
imap_host = "imap.example.com"
smtp_host = "smtp.example.com"
"""
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as fh:
            fh.write(content)
            path = fh.name
        try:
            with self.assertRaises(mail2tg.ConfigError):
                mail2tg.load_config(path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
