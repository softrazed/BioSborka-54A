"""Общие утилиты коллекторов: HTTP с ретраями, штампы дат, снимки данных.

Требование кейса Изварино: дата события, дата публикации и дата загрузки
хранятся РАЗДЕЛЬНО. Коллектор обязан всегда штамповать retrieved_at.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOG = logging.getLogger("radar")

CTGOV_BASE = "https://clinicaltrials.gov/api/v2/studies"

# Троттлинг: держим ~6 запросов/с (лимит ClinicalTrials.gov ~10 req/s без ключа)
_last_request_ts = 0.0
MIN_REQUEST_INTERVAL = 0.15


def utcnow_iso() -> str:
    """Текущее время UTC в ISO 8601 — это retrieved_at (дата загрузки)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_get_json(url: str, params: dict | None = None,
                  retries: int = 4, timeout: int = 30) -> dict:
    """GET с ретраями на 429/5xx и троттлингом. Возвращает распарсенный JSON."""
    global _last_request_ts
    last_exc: Exception | None = None
    for attempt in range(retries):
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_ts)
        if wait > 0:
            time.sleep(wait)
        _last_request_ts = time.monotonic()
        try:
            resp = requests.get(
                url, params=params, timeout=timeout,
                headers={"Accept": "application/json"},
            )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429 or resp.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                LOG.warning("Повторная попытка %s/%s: %s", attempt + 1, retries, last_exc)
                time.sleep(2 ** attempt)  # экспоненциальная пауза: 1с, 2с, 4с...
                continue
            # 4xx (кроме 429) — не ретраим, это наша ошибка в параметрах
            resp.raise_for_status()
        except requests.RequestException as exc:
            last_exc = exc
            LOG.warning("Сетевая ошибка (попытка %s/%s): %s", attempt + 1, retries, exc)
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Не удалось получить {url}: {last_exc}")


def snapshot_path(tag: str, name: str) -> str:
    """Путь к файлу снимка: data/snapshots/<tag>/<name>.jsonl"""
    path = os.path.join("data", "snapshots", tag)
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, f"{name}.jsonl")


def append_jsonl(path: str, obj: dict) -> None:
    """Дописать объект в JSONL-снимок (датированный срез — требование кейса)."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
