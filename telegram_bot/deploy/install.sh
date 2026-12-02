#!/usr/bin/env bash
# Установка Telegram-бота Ship Tracker на Ubuntu-сервер (Timeweb и любой другой).
#
# Запускать от root:
#   bash /opt/ship_tracker/telegram_bot/deploy/install.sh
#
# Скрипт ставит пакеты, забирает код из репозитория, собирает окружение Python,
# проверяет настройки и заводит службу systemd, которая держит бота постоянно.
# Повторный запуск безопасен: код обновится, служба перезапустится.
set -euo pipefail

DIR="${DIR:-/opt/ship_tracker}"
REPO="${REPO:-https://github.com/Kapusta89/ship-tracker.git}"
SERVICE="${SERVICE:-ship-bot}"
CONFIG="$DIR/ship_tracker/data/config.json"

echo "== 1/5 пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3-venv python3-pip >/dev/null

echo "== 2/5 код в $DIR"
if [ -d "$DIR/.git" ]; then
    git -C "$DIR" pull --ff-only
else
    mkdir -p "$(dirname "$DIR")"
    git clone "$REPO" "$DIR"
fi

echo "== 3/5 окружение Python"
[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q -r "$DIR/ship_tracker/requirements.txt"

echo "== 4/5 настройки"
mkdir -p "$DIR/ship_tracker/data"
if [ ! -s "$CONFIG" ]; then
    echo
    echo "НЕТ ФАЙЛА $CONFIG"
    echo "В нём токен бота и ключи AIS, в git он не попадает."
    echo "Скопируйте его с компьютера (из папки проекта):"
    echo
    echo "    scp \"ship_tracker/data/config.json\" root@72.56.88.77:$CONFIG"
    echo
    echo "и запустите этот скрипт ещё раз."
    exit 1
fi
if ! grep -q '"telegram_token"[[:space:]]*:[[:space:]]*"[^"]' "$CONFIG"; then
    echo "В $CONFIG пустой telegram_token — впишите токен от @BotFather."
    exit 1
fi

echo "== 5/6 служба $SERVICE"
cat > "/etc/systemd/system/$SERVICE.service" <<UNIT
[Unit]
Description=Ship Tracker Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python -X utf8 telegram_bot/bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
systemctl restart "$SERVICE"
sleep 3
systemctl --no-pager --full status "$SERVICE" | head -15 || true

echo "== 6/6 ежедневное обновление"
UNIT_SRC="$DIR/telegram_bot/deploy/systemd"
if [ -f "$UNIT_SRC/ship-bot-update.timer" ]; then
    install -m 644 "$UNIT_SRC/ship-bot-update.service" /etc/systemd/system/ship-bot-update.service
    install -m 644 "$UNIT_SRC/ship-bot-update.timer" /etc/systemd/system/ship-bot-update.timer
    chmod +x "$DIR/telegram_bot/deploy/update.sh"
    systemctl daemon-reload
    systemctl enable --now ship-bot-update.timer >/dev/null
    echo "таймер включён: каждый день в 04:30 (UTC) — git pull и перезапуск при изменениях"
else
    echo "файлы таймера не найдены, пропускаю"
fi

echo
echo "Готово."
echo "  журнал службы: journalctl -u $SERVICE -f"
echo "  журнал бота:   $DIR/ship_tracker/data/bot_run.log"
echo "  обновление:    systemctl start ship-bot-update.service (или руками git pull + restart)"
echo "  таймер:        systemctl list-timers ship-bot-update"
