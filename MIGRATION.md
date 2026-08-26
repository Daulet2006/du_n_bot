# Миграция бота на другой сервер

Универсальный порядок переезда на любой новый сервер. Переносится только docker-том с
данными (`bot.db` + `fernet.key`) — остальное собирается на месте из CI-переменных.

## 1. Указать новый сервер в CI
`Settings → CI/CD → Variables` (Masked, Protected) — поменяй под новый сервер:

| Переменная | Что |
|---|---|
| `SERVER_USER` | пользователь SSH |
| `SERVER_IP` | IP нового сервера |
| `SERVER_PORT` | порт SSH (если не 22) |
| `SSH_PRIVATE_KEY` | тип **File** — приватный ключ для входа |
| `NARXOZ_USERNAME` / `NARXOZ_PASSWORD` | креды Narxoz |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | бот и чат владельца |
| `WEBAPP_URL` | домен Mini App (по умолчанию `https://tg-sabak.duckdns.org`) |

`FERNET_KEY` задавать **не нужно** — ключ приедет в томе на шаге 3.

Публичный ключ один раз добавь на сервер:
```
ssh -p <PORT> <USER>@<IP> 'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys' < key.pub
```

## 2. Перепривязать домен
В DuckDNS смени IP `tg-sabak.duckdns.org` → новый IP. Проверь: `nslookup tg-sabak.duckdns.org`.

## 3. Первый деплой + перенос данных
1. Пуш в `main` → CI поднимет бота с **пустой** БД.
2. Локально заполни блоки `SRC`/`DST` в `migrate_data.sh` и запусти:
   ```
   sh migrate_data.sh
   ```
   Упакует том на старом сервере → скачает → зальёт на новый → остановит бота → распакует → запустит.
3. Проверь: `curl https://tg-sabak.duckdns.org/health` и открой Mini App — пользователи, цели и
   расшифровка паролей на месте.

## 4. Если порты 80/443 на новом сервере заняты чужим веб-сервером
Не поднимай наш Caddy — пусть бот слушает только localhost, TLS отдаёт существующий прокси.
`docker-compose.override.yml` (рядом с `docker-compose.yml`, коммитить не обязательно):
```yaml
services:
  narxoz-bot:
    ports: ["127.0.0.1:8080:8080"]
  caddy:
    deploy: { replicas: 0 }   # не запускать наш Caddy
```
Затем в существующем веб-сервере для `tg-sabak.duckdns.org`:
- **nginx:** `location / { proxy_pass http://127.0.0.1:8080; }`
- **Caddy:** `tg-sabak.duckdns.org { reverse_proxy 127.0.0.1:8080 }`

## Безопасность
Никогда не коммить `.env`, `*.pem` и ключи. `.gitlab-ci.yml` собирает `.env` из CI-переменных.
