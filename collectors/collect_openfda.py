"""Коллектор Drugs@FDA через openFDA.

Собирает недавние оригинальные одобрения NDA/BLA и превращает их в события
радара. Это дополнительный источник к ClinicalTrials.gov; массовый LLM здесь
не используется. Для совместимости с текущей схемой событий внешний ключ
хранится в поле nct_id с префиксом FDA:.
"""
import argparse
import json
import time
from datetime import date, timedelta

import requests

from collectors.common import LOG, append_jsonl, snapshot_path, utcnow_iso
from pipeline import db

BASE = "https://api.fda.gov/drug/drugsfda.json"


def _date(value: str | None) -> str | None:
    if not value:
        return None
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value[:10]


def fetch(since: str, limit: int = 99, skip: int = 0) -> dict:
    # API допускает максимум 99 записей за запрос.
    query = f"submissions.submission_status_date:[{since.replace('-', '')} TO 20991231]"
    response = None
    for attempt in range(3):
        try:
            response = requests.get(
                BASE, params={"search": query, "limit": min(limit, 99), "skip": skip},
                timeout=45, headers={"Accept": "application/json"},
            )
            if response.status_code == 429 or response.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            break
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    assert response is not None
    if response.status_code == 404:
        return {"results": [], "meta": {"results": {"total": 0}}}
    response.raise_for_status()
    return response.json()


def search_ingredient(ingredient: str, limit: int = 20) -> list[dict]:
    """Find Drugs@FDA applications for an active-ingredient phrase."""
    query = f'products.active_ingredients.name:"{ingredient}"'
    response = requests.get(BASE, params={"search": query, "limit": min(limit, 99)}, timeout=30,
                            headers={"Accept": "application/json"})
    if response.status_code == 404:
        return []
    response.raise_for_status()
    return response.json().get("results", [])


def parse_record(record: dict, retrieved_at: str) -> list[dict]:
    app = str(record.get("application_number") or "").strip()
    if not app or not (app.upper().startswith("NDA") or app.upper().startswith("BLA")):
        return []

    submissions = record.get("submissions") or []
    original = [s for s in submissions if str(s.get("submission_type", "")).upper() == "ORIG"
                and str(s.get("submission_status", "")).upper() == "AP"]
    if not original:
        return []
    submission = sorted(original, key=lambda x: str(x.get("submission_status_date") or ""))[0]
    event_date = _date(submission.get("submission_status_date"))
    if not event_date:
        return []

    ingredients = []
    brands = []
    for product in record.get("products") or []:
        if product.get("brand_name"):
            brands.append(str(product["brand_name"]))
        for ingredient in product.get("active_ingredients") or []:
            if ingredient.get("name") and ingredient["name"] not in ingredients:
                ingredients.append(str(ingredient["name"]))
    label = "; ".join(ingredients or brands or ["название не указано"])
    sponsor = record.get("sponsor_name") or "спонсор не указан"
    external_id = f"FDA:{app}"
    return [{
        "nct_id": external_id,
        "event_type": "drug_approved",
        "event_date": event_date,
        "published_at": event_date,
        "retrieved_at": retrieved_at,
        "description": f"FDA одобрило {label}; заявитель: {sponsor}; application: {app}",
    }]


def run(since: str, max_pages: int, page_size: int, tag: str | None, dry_run: bool) -> None:
    db.init_db()
    retrieved_at = utcnow_iso()
    snap = None if dry_run else snapshot_path(tag or date.today().isoformat(), "openfda")
    total = saved = 0
    active_since = since
    for page in range(max_pages):
        try:
            data = fetch(active_since, page_size, page * min(page_size, 99))
        except Exception:
            if page == 0 and active_since != (date.today() - timedelta(days=365)).isoformat():
                active_since = (date.today() - timedelta(days=365)).isoformat()
                LOG.warning("openFDA search failed; retrying with 365-day overlap")
                data = fetch(active_since, page_size, 0)
            else:
                raise
        records = data.get("results") or []
        if not records:
            break
        with db.get_conn() as conn:
            for record in records:
                total += 1
                events = parse_record(record, retrieved_at)
                if snap:
                    append_jsonl(snap, record)
                for event in events:
                    if db.insert_event(conn, event):
                        saved += 1
        if len(records) < min(page_size, 99):
            break
    LOG.info("openFDA: прочитано %s записей, добавлено событий %s", total, saved)


def main() -> None:
    parser = argparse.ArgumentParser(description="Коллектор openFDA Drugs@FDA")
    parser.add_argument("--since", default=(date.today() - timedelta(days=365)).isoformat())
    parser.add_argument("--max-pages", type=int, default=2)
    parser.add_argument("--page-size", type=int, default=99)
    parser.add_argument("--tag", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(args.since, args.max_pages, args.page_size, args.tag, args.dry_run)


if __name__ == "__main__":
    main()
