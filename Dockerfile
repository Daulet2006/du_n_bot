# ---------- build stage ----------
FROM python:3.12-slim AS build
WORKDIR /app
COPY auto_bot.py .
# байт-компиляция + проверка синтаксиса на этапе сборки
RUN python -m compileall -q auto_bot.py

# ---------- runtime stage (distroless: без shell/пакетов, non-root) ----------
FROM gcr.io/distroless/python3-debian12:nonroot
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Almaty
WORKDIR /app
COPY --from=build /app/auto_bot.py .
CMD ["auto_bot.py"]
