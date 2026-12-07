#!/usr/bin/env sh
# Запускается НА сервере. Docker уже стоит; сервер общий — системные пакеты не трогаем.
set -e
cd "$(dirname -- "$0")"
mkdir -p logs && chmod 777 logs   # контейнер пишет под uid 65532
docker compose up -d --build
docker compose ps
