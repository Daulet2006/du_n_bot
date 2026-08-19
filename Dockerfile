# ---------- build stage ----------
FROM python:3.11-slim AS build
WORKDIR /app

RUN mkdir -p /install/lib/python3.11/site-packages
# Создаем директорию для логов в build-стадии
RUN mkdir -p /app/logs

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

COPY auto_bot.py .
RUN python -m compileall -q auto_bot.py

# ---------- runtime stage ----------
FROM gcr.io/distroless/python3-debian12:nonroot
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Almaty
ENV PYTHONPATH=/app/site-packages

WORKDIR /app

# Передаем права владельца (65532:65532) на директорию с логами и файлы
COPY --chown=65532:65532 --from=build /app/logs /app/logs
COPY --chown=65532:65532 --from=build /install/lib/python3.11/site-packages /app/site-packages
COPY --chown=65532:65532 --from=build /app/auto_bot.py .

CMD ["auto_bot.py"]