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
        $SUDO dnf update -y
        $SUDO dnf install -y docker
    elif command -v yum >/dev/null 2>&1; then
        $SUDO yum update -y
        $SUDO yum install -y docker
    else
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL https://get.docker.com | $SUDO sh
        else
            wget -qO- https://get.docker.com | $SUDO sh
        fi
    fi
    $SUDO systemctl enable --now docker 2>/dev/null || $SUDO service docker start || true
fi

CLI_PLUGINS_DIR="/usr/libexec/docker/cli-plugins"
$SUDO mkdir -p "$CLI_PLUGINS_DIR"

# Определяем архитектуру (x86_64 или aarch64)
ARCH=$(uname -m)
if [ "$ARCH" = "x86_64" ]; then ARCH="amd64"; fi
if [ "$ARCH" = "aarch64" ]; then ARCH="arm64"; fi

# --- Docker Buildx Plugin: гарантированная установка ---
if ! $SUDO docker buildx version >/dev/null 2>&1; then
    echo "Плагин docker buildx не найден — скачиваю с GitHub..."
    $SUDO curl -SL "https://github.com/docker/buildx/releases/download/v0.17.1/buildx-v0.17.1.linux-${ARCH}" -o "${CLI_PLUGINS_DIR}/docker-buildx"
    $SUDO chmod +x "${CLI_PLUGINS_DIR}/docker-buildx"
fi

# --- Docker Compose Plugin: гарантированная установка ---
if ! $SUDO docker compose version >/dev/null 2>&1; then
    echo "Плагин docker compose не найден — скачиваю с GitHub..."
    COMPOSE_ARCH=$(uname -m)
    $SUDO curl -SL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-${COMPOSE_ARCH}" -o "${CLI_PLUGINS_DIR}/docker-compose"
    $SUDO chmod +x "${CLI_PLUGINS_DIR}/docker-compose"
fi

# --- Деплой ---
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
echo "Деплой из $(pwd)"
$SUDO docker compose up -d --build
$SUDO docker compose ps