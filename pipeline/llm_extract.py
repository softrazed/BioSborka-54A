"""Извлечение фактов через настроенный OpenAI-совместимый LLM endpoint с кэшем.

Обоснование выбора — см. docs/methodology.md и Модель_и_деплой_Радар.md:
это отраслевой стандарт (TrialGPT/NIH — zero-shot LLM), а на 10 дней
до предзащиты дообучение физически невозможно.

Все вызовы кэшируются в SQLite (llm_cache): при повторных прогонах
пересчёты бесплатны и воспроизводимы (требование кейса).
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import re

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from collectors.common import LOG, utcnow_iso
from pipeline import db

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = os.environ.get("RADAR_LLM_MODEL", "deepseek-chat")
# OpenAI-совместимый провайдер (приоритет, если задан LLM_BASE_URL)
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = REPO_ROOT / "prompts"


class CohortExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    indication: str | None = None
    disease_stage: str | None = None
    biomarkers: list[str] = Field(default_factory=list)
    prior_therapy: list[str] = Field(default_factory=list)
    age: str | None = None
    sex: str | None = None
    other_inclusion: list[str] = Field(default_factory=list)
    exclusions_summary: str | None = None
    evidence: dict[str, str] = Field(default_factory=dict)


def _load_env() -> None:
    """Мини-загрузчик .env (без внешних зависимостей). Не перетирает уже заданное."""
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_env()


def _api_key() -> str | None:
    return os.environ.get("DEEPSEEK_API_KEY") or None


def _cache_key(system: str, user: str, model: str | None = None, url: str = "",
               max_tokens: int = 2500, temperature: float = 0.0) -> str:
    payload = json.dumps({"model": model or _api_url_and_key()[2], "url": url,
                          "max_tokens": max_tokens, "temperature": temperature,
                          "system": system, "user": user},
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _api_url_and_key(model: str | None = None) -> tuple[str, str, str]:
    """Возвращает настроенные URL, ключ и модель; DeepSeek оставлен только как legacy fallback."""
    _load_env()
    base = os.environ.get("LLM_BASE_URL", "").rstrip("/")
    key  = os.environ.get("LLM_API_KEY", "")
    m    = model or os.environ.get("RADAR_LLM_MODEL") or "gpt-6.1-sol"
    if base and key:
        return f"{base}/chat/completions", key, m
    dk = _api_key()
    return DEEPSEEK_URL, dk or "", DEEPSEEK_MODEL


def deepseek_json(system: str, user: str, max_tokens: int = 2500,
                  temperature: float = 0.0, model: str | None = None) -> dict | None:
    """Вызов настроенной модели в JSON-режиме.

    None — если ключа нет или сеть недоступна: пайплайн работает без LLM.
    """
    url, key, m = _api_url_and_key(model)
    if not key:
        LOG.warning("LLM ключ не задан — LLM-извлечение пропущено (.env)")
        return None

    ck = _cache_key(system, user, m, url, max_tokens, temperature)
    cached = db.cache_get(ck)
    if cached is not None:
        return json.loads(cached)

    payload = {
        "model": m,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            json=payload, timeout=120,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
    except Exception as exc:
        LOG.error("Ошибка вызова LLM (%s): %s", url, exc)
        return None

    try:
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("LLM response must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        LOG.error("Некорректный JSON от языковой модели: %s", exc)
        return None

    db.cache_set(ck, json.dumps(parsed, ensure_ascii=False))
    LOG.info("LLM-ответ получен и закэширован (ключ %s…)", ck[:10])
    return parsed


def translate_text(text: str) -> str | None:
    """Translate source excerpts for display without replacing the original quote."""
    result = deepseek_json(
        "Переведи медицинский текст на русский язык. Верни только JSON: {\"translation\":\"...\"}. Сохрани числа, единицы и названия.",
        text[:12000], max_tokens=1800, temperature=0.0,
    )
    value = result.get("translation") if isinstance(result, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def load_prompt(name: str) -> str:
    """Промпты лежат в git и версионируются — это наша методология."""
    path = PROMPTS_DIR / name
    return path.read_text(encoding="utf-8")


# ---------- прикладные задачи радара ----------

def extract_cohort(nct_id: str, criteria_text: str) -> dict | None:
    """Когорта пациентов из критериев включения/исключения исследования."""
    system = load_prompt("v1_extract_cohort.txt")
    user = f"NCT ID: {nct_id}\n\nКритерии исследования:\n{criteria_text[:15000]}"
    result = deepseek_json(system, user)
    if result is None:
        return None
    try:
        validated = CohortExtraction.model_validate(result)
    except ValidationError as exc:
        LOG.error("Ответ LLM не соответствует схеме когорты: %s", exc)
        return None
    output = validated.model_dump()
    source = re.sub(r"\s+", " ", criteria_text).casefold()
    evidence = {key: re.sub(r"\s+", " ", value).strip().casefold()
                for key, value in output["evidence"].items() if value.strip()}
    for field in ("indication", "disease_stage", "age", "sex", "exclusions_summary",
                  "biomarkers", "prior_therapy", "other_inclusion"):
        has_value = bool(output.get(field))
        quote = evidence.get(field)
        if has_value and not quote:
            LOG.error("Не приложена цитата к полю %s", field)
            return None
        if quote and quote not in source:
            LOG.error("Цитата поля %s не найдена в исходных критериях", field)
            return None
    return output


def dedupe_check(record_a: str, record_b: str) -> dict | None:
    """Одна ли молекула в двух записях реестров (LLM-fallback дедупликации)."""
    system = load_prompt("v1_dedupe_check.txt")
    user = f"Запись A:\n{record_a[:8000]}\n\nЗапись B:\n{record_b[:8000]}"
    return deepseek_json(system, user)


def summarize_evidence(study_text: str) -> dict | None:
    """Резюме клинических доказательств для досье."""
    system = load_prompt("v1_summarize_evidence.txt")
    user = f"Описание исследования:\n{study_text[:15000]}"
    return deepseek_json(system, user)
