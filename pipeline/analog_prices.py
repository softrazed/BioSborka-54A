"""Indicative pack prices from the public Ministry of Health register.

No model-generated amounts. Compare only identical INN/pack descriptions and
keep price-limit provenance separate from a procurement or net selling price.
"""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup
import requests

from pipeline.read_cache import ReadCache

BASE = "https://pots.minzdrav.gov.ru"
CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "price-cache"
CACHE = ReadCache(capacity=64, ttl=3600)
# Name aliases only; all prices, packs and dates are read from the register.
ALIASES = {
    "dasatinib": "Дазатиниб", "temozolomide": "Темозоломид",
    "olaparib": "Олапариб", "imatinib": "Иматиниб", "imatinib mesylate": "Иматиниб",
    "pembrolizumab": "Пембролизумаб", "nivolumab": "Ниволумаб",
    "rucaparib": "Рукапариб", "crizotinib": "Кризотиниб", "alectinib": "Алектиниб",
    "lorlatinib": "Лорлатиниб", "osimertinib": "Осимертиниб",
    "erlotinib": "Эрлотиниб", "gefitinib": "Гефитиниб", "bevacizumab": "Бевацизумаб",
    "carboplatin": "Карбоплатин", "paclitaxel": "Паклитаксел", "cisplatin": "Цисплатин",
    "cediranib": "Цедираниб", "ensartinib": "Энсартиниб", "erdafitinib": "Эрдафитиниб",
    "lenvatinib": "Ленватиниб", "sorafenib": "Сорафениб", "rituximab": "Ритуксимаб",
}

# Fallback for molecules with no registered price in Russia: a registered
# analogue from the same mechanism class. Prices, packs and sources are real
# registry entries of the analogue; the note says so explicitly.
CLASS_ANALOGS = {
    "cediranib": ["Сорафениб"],
    "ensartinib": ["Кризотиниб", "Алектиниб"],
    "erdafitinib": ["Ленватиниб"],
}


def normalize(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold().replace("ё", "е")


def term_for(molecule):
    return ALIASES.get(normalize(molecule), str(molecule).strip())


def registry_url(term):
    return BASE + "/public_price_limits?" + urlencode({
        "q[index_search]": term, "q[status_eq]": "0", "per_page": 100,
    })


def fetch_register(url):
    try:
        response = requests.get(url, timeout=(5, 12), headers={"User-Agent": "MedRadar/0.2 public price register"})
        response.raise_for_status()
        if len(response.content) > 4_000_000:
            raise ValueError("Oversized price-register response")
        return response.content.decode("utf-8")
    except requests.exceptions.SSLError:
        # Windows' system TLS stack can reach this public host on installations
        # where Python/OpenSSL cannot. Certificate validation stays enabled.
        curl = shutil.which("curl.exe") if os.name == "nt" else None
        if not curl:
            raise
        result = subprocess.run([curl, "--fail", "--silent", "--show-error", "--max-time", "18", url],
                                capture_output=True, timeout=20, check=True)
        if len(result.stdout) > 4_000_000:
            raise ValueError("Oversized price-register response")
        return result.stdout.decode("utf-8")


def parse_register(html, term):
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one("#poc_price_limit_search"):
        raise ValueError("Unexpected price-register page")
    records = {}
    for row in soup.select("tr[data-link-url]"):
        values = {}
        for label in row.select(".table_input_header"):
            value = label.find_next_sibling("span", class_="table_input_value")
            if value:
                # Exclude the nested status badge from the registration date.
                values[label.get_text(" ", strip=True)] = " ".join(
                    text.strip() for text in value.find_all(string=True, recursive=False) if text.strip())
        if normalize(values.get("МНН:")) != normalize(term):
            continue
        # Historical and cancelled rows can be returned even with status_eq=0.
        if not row.select_one('[data-original-title="Действующее"]'):
            continue
        try:
            price = Decimal(re.sub(r"\s", "", values.get("Предельная цена руб. без НДС:", "")).replace(",", "."))
        except InvalidOperation:
            continue
        record_id = values.get("Номер реестровой записи:", "")
        path = row.get("data-link-url", "")
        pack = values.get("Лекарственная форма, дозировка, упаковка (полная):", "")
        if not re.fullmatch(r"/public_price_limit/\d+", path) or not record_id or not pack or not price.is_finite() or not 0 < price <= 100_000_000:
            continue
        title = row.select_one(".font_lato_bold")
        # Only the first (current) occurrence of a register entry is retained.
        records.setdefault(record_id, {
            "id": record_id, "name": title.get_text(" ", strip=True) if title else term,
            "ingredient": term, "pack": pack, "price_rub": float(price),
            "registered_at": values.get("Дата регистрации цены:", ""),
            "url": urljoin(BASE, path),
        })
    return list(records.values())


def pack_groups(records):
    groups = defaultdict(list)
    for record in records:
        groups[(normalize(record["ingredient"]), normalize(record["pack"]))].append(record)
    return sorted(groups.values(), key=lambda group: (-len(group), group[0]["pack"]))


def search_price(molecule, *, refresh=False):
    term = term_for(molecule)
    key = hashlib.sha256(normalize(term).encode()).hexdigest()
    path = CACHE_DIR / (key + ".json")

    def load():
        now = datetime.now(timezone.utc)
        if not refresh:
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                age = (now - datetime.fromisoformat(saved["retrieved_at"])).total_seconds()
                if 0 <= age < 86400:
                    return saved
            except (OSError, ValueError, KeyError, TypeError):
                pass
        result = {"status": "not_found", "suggested_price_rub": None, "sources": [],
                  "reference_pack": None, "molecule": molecule, "query": term,
                  "retrieved_at": now.isoformat(), "price_kind": "registered_limit_ex_vat",
                  "search_url": registry_url(term),
                  "note": "Сопоставимых действующих цен не найдено. Укажите цену вручную или выберите аналог для поиска."}
        try:
            records = parse_register(fetch_register(registry_url(term)), term)
            groups = pack_groups(records)
            if groups:
                # This is explicitly a model reference pack, not an inferred
                # patient dose. Never pool prices from different packs.
                selected = groups[0]
                result.update({
                    "status": "suggested", "suggested_price_rub": round(median(r["price_rub"] for r in selected), 2),
                    "reference_pack": selected[0]["pack"], "matched_count": len(selected),
                    "sources": [{"title": r["name"], "locator": r["url"],
                                 "publication_date": r["registered_at"], "price_rub": r["price_rub"],
                                 "pack": r["pack"]} for r in selected],
                    "groups": [{"pack": group[0]["pack"], "count": len(group),
                                "median_price_rub": round(median(r["price_rub"] for r in group), 2),
                                "sources": [{"title": r["name"], "locator": r["url"],
                                             "publication_date": r["registered_at"], "price_rub": r["price_rub"],
                                             "pack": r["pack"]} for r in group]} for group in groups],
                    "note": "Медиана действующих предельных цен без НДС по одной упаковке. Предельная цена, не закупочная.",
                })
        except (requests.RequestException, subprocess.SubprocessError, OSError, ValueError):
            result.update(status="unavailable", note="Реестр цен временно недоступен. Текущую цену можно изменить вручную; поиск можно повторить.")
        if result["status"] == "not_found":
            for analog in CLASS_ANALOGS.get(normalize(molecule), []):
                analog_result = search_price(analog)
                if analog_result.get("status") != "suggested":
                    continue
                result = dict(analog_result)
                result.update({
                    "molecule": molecule,
                    "query": term,
                    "basis": "class_analog",
                    "analog_molecule": analog_result.get("molecule", analog),
                    "note": ("В реестре предельных цен эта молекула не зарегистрирована. "
                             "Ориентир — " + analog_result.get("molecule", analog)
                             + ", аналог того же класса: медиана действующих предельных цен без НДС по одной упаковке."),
                })
                break
        if result["status"] != "unavailable":
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
            except OSError:
                pass
        return result

    # Refresh bypasses both cache layers only for an explicit user action.
    if refresh:
        result = load()
        CACHE.clear()
        return result
    return CACHE.get(key, load)


def cached_price(molecule):
    """Local reads keep full-dossier responses independent of remote services."""
    term = term_for(molecule)
    path = CACHE_DIR / (hashlib.sha256(normalize(term).encode()).hexdigest() + ".json")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(saved["retrieved_at"])).total_seconds()
        if 0 <= age < 86400:
            return saved
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"status": "pending", "suggested_price_rub": None, "sources": [], "molecule": molecule,
            "note": "Действующих записей с этим МНН в реестре нет. Введите цену вручную или найдите МНН аналога."}


def refresh_featured_prices():
    from pipeline import db, dossiers
    rows = db.query("SELECT * FROM studies ORDER BY nct_id")
    candidates = dossiers.select_featured(rows, limit=10)
    results = [search_price(dossiers.molecule_name(item["rec"], item["raw"]), refresh=True) for item in candidates]
    return {"searched": len(results), "suggested": sum(r["status"] == "suggested" for r in results),
            "unavailable": sum(r["status"] == "unavailable" for r in results)}
