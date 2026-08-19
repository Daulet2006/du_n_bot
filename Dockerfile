# ---------- build stage ----------
FROM python:3.11-slim AS build
WORKDIR /app
# Каталоги под том логов и данных (targets.json) с нужным владельцем
RUN mkdir -p /app/logs /app/data
COPY auto_bot.py .
RUN python -m compileall -q auto_bot.py

# ---------- runtime stage (distroless: без shell/пакетов, nonroot) ----------
FROM gcr.io/distroless/python3-debian12:nonroot
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Almaty
WORKDIR /app

COPY --chown=65532:65532 --from=build /app/logs /app/logs
COPY --chown=65532:65532 --from=build /app/data /app/data
COPY --chown=65532:65532 auto_bot.py miniapp.html ./

CMD ["auto_bot.py"]
