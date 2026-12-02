#!/usr/bin/env bash
# Ежедневное обновление бота: забрать код из git, поставить зависимости,
# если они изменились, и перезапустить службу только при реальных правках.
#
# Запускается таймером ship-bot-update.timer, но можно и руками:
#   bash /opt/ship_tracker/telegram_bot/deploy/update.sh
set -euo pipefail

DIR="${DIR:-/opt/ship_tracker}"
SERVICE="${SERVICE:-ship-bot}"
BRANCH="${BRANCH:-master}"

cd "$DIR"

before="$(git rev-parse HEAD)"
git fetch --quiet origin "$BRANCH"
git merge --ff-only --quiet "origin/$BRANCH"
after="$(git rev-parse HEAD)"

if [ "$before" = "$after" ]; then
    echo "$(date '+%F %T') код не менялся ($after) — перезапуск не нужен."
    exit 0
fi

echo "$(date '+%F %T') обновление: $before -> $after"
git --no-pager log --oneline -3

if git diff --name-only "$before" "$after" | grep -q 'requirements.txt'; then
    "$DIR/venv/bin/pip" install -q -r "$DIR/ship_tracker/requirements.txt"
    echo "зависимости обновлены"
fi

systemctl restart "$SERVICE"
sleep 4
systemctl is-active "$SERVICE"
echo "$(date '+%F %T') служба $SERVICE перезапущена на $after"
