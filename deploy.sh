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
    if command -v dnf >/dev/null 2>&1; then
        # Amazon Linux 2023 / Fedora / RHEL 9
        $SUDO dnf update -y
        $SUDO dnf install -y docker
    elif command -v yum >/dev/null 2>&1; then
        # Amazon Linux 2 / CentOS
        $SUDO yum update -y
        $SUDO yum install -y docker
    else
        # Ubuntu / Debian
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL https://get.docker.com | $SUDO sh
        else
            wget -qO- https://get.docker.com | $SUDO sh
        fi
    fi
    $SUDO systemctl enable --now docker 2>/dev/null || $SUDO service docker start || true
fi

# --- docker compose plugin: есть? ---
if ! $SUDO docker compose version >/dev/null 2>&1; then
    echo "Плагин docker compose не найден — доустанавливаю..."
    if command -v dnf >/dev/null 2>&1; then
        # Для AL2023 пакет называется docker-compose-v2
        $SUDO dnf install -y docker-compose-v2 || $SUDO dnf install -y docker-compose-plugin || true
    elif command -v yum >/dev/null 2>&1; then
        $SUDO yum install -y docker-compose-plugin || true
    elif command -v apt-get >/dev/null 2>&1; then
        $SUDO apt-get update -y && $SUDO apt-get install -y docker-compose-plugin || true
    fi
fi

# --- Деплой ---
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
echo "Деплой из $(pwd)"
$SUDO docker compose up -d --build
$SUDO docker compose ps