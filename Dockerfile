# ---------- build stage ----------
FROM python:3.11-slim AS build
WORKDIR /app

# Гарантируем наличие директории site-packages, даже если requirements.txt пуст
RUN mkdir -p /install/lib/python3.11/site-packages

# Copy requirements first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

COPY auto_bot.py .
RUN python -m compileall -q auto_bot.py

# ---------- runtime stage ----------
FROM gcr.io/distroless/python3-debian12:nonroot
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Almaty
ENV PYTHONPATH=/app/site-packages

WORKDIR /app

# Copy installed packages from build stage
COPY --from=build /install/lib/python3.11/site-packages /app/site-packages
COPY --from=build /app/auto_bot.py .

CMD ["auto_bot.py"]