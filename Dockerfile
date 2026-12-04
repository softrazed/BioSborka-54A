# Один образ для всех сервисов (api / ui / cron) — команды переопределяются в compose
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    RADAR_DB=/app/data/radar.db

# по умолчанию — API
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
