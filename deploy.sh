#!/usr/bin/env sh
# Запускается НА сервере. Ставит Docker при отсутствии и поднимает бота.
set -e

# sudo только если мы не root
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

# --- Docker: есть? ---
if command -v docker >/dev/null 2>&1; then
    echo "Docker уже установлен: $(docker --version)"
else
    echo "Docker не найден — устанавливаю..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL https://get.docker.com | $SUDO sh
    else
        wget -qO- https://get.docker.com | $SUDO sh
    fi
    $SUDO systemctl enable --now docker 2>/dev/null || $SUDO service docker start || true
fi

# --- docker compose plugin: есть? (get.docker.com ставит его сам, но проверим) ---
if ! $SUDO docker compose version >/dev/null 2>&1; then
    echo "Плагин docker compose не найден — доустанавливаю..."
    $SUDO apt-get update -y && $SUDO apt-get install -y docker-compose-plugin || true
fi

# --- Деплой ---
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
echo "Деплой из $(pwd)"
$SUDO docker compose up -d --build
$SUDO docker compose ps
