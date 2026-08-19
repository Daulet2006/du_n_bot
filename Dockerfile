# ---------- build stage ----------
FROM python:3.11-slim AS build
WORKDIR /app
RUN mkdir -p /app/logs /app/data
# зависимости (cryptography) ставим в префикс и копируем в distroless
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt
COPY auto_bot.py .
RUN python -m compileall -q auto_bot.py

# ---------- runtime stage (distroless: без shell/пакетов, nonroot) ----------
FROM gcr.io/distroless/python3-debian12:nonroot
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Almaty \
    PYTHONPATH=/app/site-packages
WORKDIR /app

COPY --chown=65532:65532 --from=build /app/logs /app/logs
COPY --chown=65532:65532 --from=build /app/data /app/data
COPY --chown=65532:65532 --from=build /install/lib/python3.11/site-packages /app/site-packages
COPY --chown=65532:65532 auto_bot.py miniapp.html ./

CMD ["auto_bot.py"]
