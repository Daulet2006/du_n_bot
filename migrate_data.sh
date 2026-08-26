#!/usr/bin/env sh
# Миграция данных бота между ЛЮБЫМИ двумя серверами.
# Переносит docker-том с данными (bot.db + fernet.key). Всё остальное едет из CI-переменных.
#
# Запускать ЛОКАЛЬНО (git-bash на Windows / любой sh). Заполни блоки SRC (откуда) и DST (куда) ниже.
#   *_KEY  — путь к приватному SSH-ключу (лежит рядом). Пусто -> вход по паролю (спросит).
#   *_PORT — порт SSH (по умолчанию 22).
# ПОРЯДОК: сначала один раз задеплой бота на новый сервер (CI), потом запусти этот скрипт —
#          он остановит бота, зальёт данные и снова запустит.
set -e

# --- SRC: откуда переносим ---
SRC_USER=ec2-user
SRC_IP=${SRC_IP:?}
SRC_PORT=22
SRC_KEY=tg_pem.pem            # ключ; пусто = пароль

# --- DST: куда переносим ---
DST_USER=daulet
DST_IP=${DST_IP:?}
DST_PORT=1122
DST_KEY=                      # ключ; пусто = пароль
DST_DIR=narxoz-bot           # папка деплоя на новом сервере

VOL=narxoz-bot_bot-data       # имя docker-тома (<project>_<volume>); одинаково на обоих серверах

# ssh/scp с опциональным ключом
SRC_SSH="ssh -p $SRC_PORT ${SRC_KEY:+-i $SRC_KEY}"
DST_SSH="ssh -p $DST_PORT ${DST_KEY:+-i $DST_KEY}"

echo "==> 1/4 Упаковываю том на $SRC_IP..."
$SRC_SSH "$SRC_USER@$SRC_IP" \
  "sudo docker run --rm -v ${VOL}:/data -v /tmp:/backup alpine tar czf /backup/bot-data.tgz -C /data ."

echo "==> 2/4 Скачиваю архив к себе..."
scp -P "$SRC_PORT" ${SRC_KEY:+-i "$SRC_KEY"} "$SRC_USER@$SRC_IP:/tmp/bot-data.tgz" ./bot-data.tgz

echo "==> 3/4 Заливаю на $DST_IP (может спросить пароль)..."
scp -P "$DST_PORT" ${DST_KEY:+-i "$DST_KEY"} ./bot-data.tgz "$DST_USER@$DST_IP:/tmp/bot-data.tgz"

echo "==> 4/4 Останавливаю бота, распаковываю данные, запускаю (может спросить пароль)..."
$DST_SSH "$DST_USER@$DST_IP" "sh -s" <<EOF
set -e
cd "$DST_DIR"
DC="docker compose"; docker ps >/dev/null 2>&1 || DC="sudo docker compose"
D="docker";          docker ps >/dev/null 2>&1 || D="sudo docker"
\$DC stop narxoz-bot || true
\$D volume create ${VOL} >/dev/null
# затираем содержимое тома и распаковываем свежие данные
\$D run --rm -v ${VOL}:/data -v /tmp:/backup alpine sh -c 'rm -rf /data/* && cd /data && tar xzf /backup/bot-data.tgz'
\$DC start narxoz-bot
rm -f /tmp/bot-data.tgz
EOF

rm -f ./bot-data.tgz
echo "Готово. Данные перенесены на $DST_IP."
