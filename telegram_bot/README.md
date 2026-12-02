# Telegram-бот Ship Tracker

Бот живёт отдельной папкой и запускается отдельным процессом. Окно приложения
ему не нужно: если окно не запущено, бот сам принимает AIS и опрашивает
внешние сервисы, а данные пишет в ту же базу `ship_tracker/data/ship_tracker.db`.
Поэтому его можно держать на сервере постоянно.

## Что нужно на сервере

- Python 3.11 или новее;
- скопированный проект целиком (папки `ship_tracker/` и `telegram_bot/`):
  бот берёт из `ship_tracker/` модули, настройки и базу;
- заполненный `ship_tracker/data/config.json` с `telegram_token`
  (и, по желанию, `telegram_chat_id` для алертов и сводок).

## Установка и запуск

    python3 -m venv venv
    venv/bin/pip install -r ship_tracker/requirements.txt
    venv/bin/python -X utf8 telegram_bot/bot.py

Бот пишет журнал в `ship_tracker/data/bot_run.log`, служебные файлы
(отправленные сообщения, замок единственного экземпляра) — в
`ship_tracker/data/`.

## Сервер Timeweb (Ubuntu, 72.56.88.77)

Всё делается с этого компьютера, из папки проекта.

**1. Зайти на сервер** (пароль или ключ — из панели Timeweb):

    ssh root@72.56.88.77

**2. Поставить код и окружение** — одна команда на сервере:

    apt-get update && apt-get install -y git && \
    git clone https://github.com/Kapusta89/ship-tracker.git /opt/ship_tracker && \
    bash /opt/ship_tracker/telegram_bot/deploy/install.sh

Репозиторий публичный, поэтому клонируется без пароля. Скрипт поставит
`python3-venv`, соберёт окружение, проверит настройки и заведёт службу
`ship-bot`. Первый запуск остановится на шаге «нет config.json» — так и надо.

**3. Передать настройки с компьютера** (в них токен бота и ключи AIS):

    telegram_bot\deploy\upload_config.bat

или вручную из папки проекта:

    scp "ship_tracker/data/config.json" root@72.56.88.77:/opt/ship_tracker/ship_tracker/data/config.json

**4. Запустить бота** (на сервере):

    bash /opt/ship_tracker/telegram_bot/deploy/install.sh

Скрипт можно запускать сколько угодно раз: код обновится, служба
перезапустится. Обновление после моих правок в репозитории:

    ssh root@72.56.88.77 "cd /opt/ship_tracker && git pull && systemctl restart ship-bot"

**5. Проверить**:

    ssh root@72.56.88.77 "systemctl status ship-bot --no-pager; tail -20 /opt/ship_tracker/ship_tracker/data/bot_run.log"

Важно: бот на сервере и бот на домашнем компьютере не должны работать
одновременно на одном токене — Telegram отдаёт сообщения только одному
поллеру, второй получает ошибку 409. На время переезда закройте окно
приложения или снимите галочку «принимать команды» на вкладке «Telegram».

Базу с историей стоянок можно перенести отдельно (26 МБ):

    scp "ship_tracker/data/ship_tracker.db" root@72.56.88.77:/opt/ship_tracker/ship_tracker/data/ship_tracker.db

## Автозапуск (systemd)

    [Unit]
    Description=Ship Tracker Telegram bot
    After=network-online.target

    [Service]
    WorkingDirectory=/opt/ship_tracker
    ExecStart=/opt/ship_tracker/venv/bin/python -X utf8 telegram_bot/bot.py
    Restart=always
    RestartSec=10

    [Install]
    WantedBy=multi-user.target

    systemctl enable --now ship-bot

## Что важно знать

- Второй экземпляр бота не запустится: он видит `data/bot.lock` и выходит —
  иначе две копии отвечали бы в один чат.
- Поток AIS забирает только один процесс на компьютер (`data/feed.lock`).
  Если рядом с ботом на сервере запустить ещё и окно приложения, AIS будет
  принимать окно, а бот — читать общую базу.
- У AISStream лимит 3 соединения на аккаунт и на IP: при переносе на сервер
  не оставляйте работающую копию на домашнем компьютере с тем же ключом.
- Ключи и токен лежат только в `data/config.json` (папка не коммитится)
  или в переменных окружения вашего хостинга. В репозиторий их не класть.
- Обновление: заменить файлы проекта, при изменении зависимостей повторить
  `pip install -r ship_tracker/requirements.txt`, затем перезапустить службу.
