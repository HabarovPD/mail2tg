# mail2tg

Почта в Telegram: новые письма приходят в личные сообщения, а ответить можно
кнопкой **Reply** прямо в чате — письмо уйдёт по SMTP и встанет в ту же цепочку
у получателя.

**Статус:** рабочий прототип под личный сервер (Ubuntu). Публично не публикуется.
Первые два ящика — Gmail и Яндекс.Почта; Mail.ru и корпоративная почта
добавляются тем же блоком `[[accounts]]`.

## Что умеет

- несколько ящиков одновременно (IMAP over SSL);
- новые письма → личные сообщения Telegram, с темой, отправителем, датой и текстом;
- HTML-письма аккуратно превращаются в текст, вложения пересылаются файлами;
- ответ на уведомление (Reply) → письмо через SMTP с `In-Reply-To` и `References`,
  то есть в той же ветке, а не отдельным «Re:»;
- не помечает письма прочитанными (IMAP-папка открывается только на чтение);
- хранит курсоры по UID в SQLite: перезапуск не приводит к дублям;
- `/status` — состояние ящиков, `--dry-run` — прогон без отправки.

## Как это работает

```
IMAP (раз в poll_interval секунд)
   │  UID SEARCH + BODY.PEEK[]  →  письмо разбирается
   ▼
SQLite  ── курсор (account, folder, UIDVALIDITY, last_uid)
   │        журнал (tg_message_id → письмо)
   ▼
Telegram Bot API (long polling)  ──►  ваши личные сообщения
   ▲
   │  Reply на уведомление
SMTP  ──►  ответ уходит автору письма
```

Один процесс, никаких внешних сервисов. Наружу — только ваши IMAP/SMTP и
`api.telegram.org`.

## Требования

- Ubuntu 22.04 / 24.04 (Python 3.10+; на 3.10 подтянется `tomli`);
- исходящий доступ к `imap.*`, `smtp.*` и `api.telegram.org`;
- пароли приложений для почты (см. ниже).

## Шаг 1. Telegram-бот

1. В Telegram открыть [@BotFather](https://t.me/BotFather), команда `/newbot`,
   придумать имя и username. Получить токен вида `123456789:AA...`.
2. Узнать свой `chat_id`: написать [@userinfobot](https://t.me/userinfobot)
   или открыть `https://api.telegram.org/bot<ТОКЕН>/getUpdates` после `/start`
   своему боту и взять `message.chat.id`.
3. **Нажать /start у своего бота** — пока вы этого не сделали, бот не может
   написать вам первым.

## Шаг 2. Gmail

1. Включить двухэтапную аутентификацию (без неё пароли приложений недоступны).
2. <https://myaccount.google.com/apppasswords> → создать пароль приложения,
   скопировать 16 символов.
3. IMAP в Gmail включён по умолчанию; если нет — Settings → Forwarding and
   POP/IMAP → Enable IMAP.

## Шаг 3. Яндекс.Почта

1. <https://id.yandex.ru> → Безопасность → **Пароли приложений** → создать пароль
   для «Почта».
2. Почта → Все настройки → **Почтовые программы** → разрешить доступ по IMAP.
3. Для аккаунтов Яндекс 360 доступ по IMAP и пароли приложений дополнительно
   разрешает администратор организации.

Хосты уже прописаны в примере конфига: `imap.yandex.ru:993`, `smtp.yandex.ru:465`.

## Шаг 4. Установка на сервер

```bash
# пользователь и каталог
sudo adduser --system --group --home /opt/mail2tg mail2tg
sudo mkdir -p /opt/mail2tg
sudo rsync -a ./ /opt/mail2tg/          # или git clone, когда появится репозиторий
cd /opt/mail2tg

# виртуальное окружение
sudo -u mail2tg python3 -m venv .venv
sudo -u mail2tg .venv/bin/pip install -r requirements.txt

# конфиг и состояние
sudo -u mail2tg cp config.example.toml config.toml
sudo -u mail2tg mkdir -p data
sudo -u mail2tg nano config.toml        # chat_id и адреса ящиков
```

Секреты — в отдельный файл, только для чтения владельцем:

```bash
sudo install -d -m 750 -o root -g mail2tg /etc/mail2tg
sudo tee /etc/mail2tg/env >/dev/null <<'EOF'
TELEGRAM_BOT_TOKEN=123456789:AA...
GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx
YANDEX_APP_PASSWORD=xxxxxxxxxxxxxxxx
EOF
sudo chown root:mail2tg /etc/mail2tg/env
sudo chmod 640 /etc/mail2tg/env
```

## Шаг 5. Проверка и запуск

```bash
cd /opt/mail2tg
sudo -u mail2tg .venv/bin/python mail2tg.py -c config.toml check
sudo -u mail2tg .venv/bin/python mail2tg.py -c config.toml test-telegram
sudo -u mail2tg .venv/bin/python mail2tg.py -c config.toml --dry-run once
```

`check` проверяет вход в IMAP и SMTP по каждому ящику и токен Telegram.
`--dry-run once` делает один проход по почте, ничего не отправляя, — видно,
какие письма были бы доставлены.

Постоянный запуск через systemd:

```bash
sudo cp deploy/mail2tg.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mail2tg
sudo systemctl status mail2tg
journalctl -u mail2tg -f
```

## Как отвечать на письма

Открыть уведомление → **Reply** → написать текст → отправить. Бот ответит
«✅ Отправлено: Re: …». Ответить можно и на сообщение с вложением: связь
хранится для каждого сообщения, отправленного по этому письму.

Журнал соответствий «сообщение Telegram → письмо» хранится 90 дней и чистится
автоматически. Если ответить на слишком старое уведомление, бот честно скажет,
что не нашёл исходное письмо.

## Команды бота

| Команда | Что делает |
|---|---|
| `/start`, `/help` | краткая справка |
| `/status` | состояние ящиков: ✅ опрошен, ❌ ошибка с текстом |
| `/id` | ваш `chat_id` |

Бот реагирует только на ваш `chat_id` (см. `allowed_chat_ids`), сообщения из
чужих чатов игнорирует.

## CLI

| Команда | Назначение |
|---|---|
| `run` | основной цикл (по умолчанию) |
| `once` | один проход по ящикам и выход |
| `check` | проверить IMAP, SMTP, Telegram |
| `test-telegram` | отправить тестовое сообщение |
| `--dry-run` | не отправлять в Telegram и SMTP, только печатать |

## Диагностика

| Симптом | Причина и что делать |
|---|---|
| `Application-specific password required` (Gmail) | Используется основной пароль. Нужен пароль приложения и включённая 2FA |
| `AUTHENTICATIONFAILED` (Gmail) | Пароль приложения отозван или скопирован с пробелами — создать новый |
| `LOGIN authentication failed` (Яндекс) | Не создан пароль приложения или в настройках Почты запрещён IMAP |
| `Telegram: chat not found` | Вы не нажали `/start` у бота или неверный `chat_id` |
| `Telegram: Unauthorized` | Неверный токен в `TELEGRAM_BOT_TOKEN` |
| `Conflict: terminated by other getUpdates` | Запущено два экземпляра бота — остановить лишний |
| Письма не приходят | `--dry-run once` и `journalctl -u mail2tg`; проверить `poll_interval` и папку в `folders` |
| При первом запуске тишина | Так задумано: `initial_fetch = "new"` пропускает старую почту. Для разового импорта поставить `"all"` |

## Безопасность

- Только **пароли приложений**, никогда основной пароль; их можно отозвать
  в любой момент, не меняя пароль от аккаунта.
- IMAP открывается в режиме read-only (`EXAMINE`) + `BODY.PEEK[]` — письма
  не помечаются прочитанными, флаги не меняются.
- В SQLite лежат только тема, адрес, дата и первые 2000 символов письма —
  для цитаты в ответе. Сами письма не сохраняются.
- Файл `/etc/mail2tg/env` — `640 root:mail2tg`; `config.toml` и `data/`
  в `.gitignore`.
- Бот отвечает только вашему `chat_id`.

## Ограничения прототипа

- нет OAuth2 — если в Google Workspace админ запретил пароли приложений,
  Gmail не подключится (нужен OAuth2/XOAUTH2, это следующая итерация);
- опрос раз в `poll_interval`, а не IMAP IDLE: задержка до 30 секунд;
- нет reply-all, пересылки, «в архив», «пометить прочитанным»;
- нет MAX — добавляется отдельным адаптером мессенджера;
- один получатель (вы), многопользовательского режима нет.

## Тесты

```bash
python3 -m unittest discover -s tests -v
```

Покрыты разбор MIME (кириллица, HTML, вложения), нарезка сообщений под лимит
Telegram, курсоры UID/UIDVALIDITY, отсутствие дублей, `--dry-run`, сборка
ответа с `In-Reply-To`/`References` и обработка Reply из Telegram.

## Лицензия

MIT — см. [LICENSE](LICENSE). Использование безвозмездное, включая
коммерческое; код можно менять и распространять с сохранением копирайта.
