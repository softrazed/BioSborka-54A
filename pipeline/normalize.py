"""Нормализация названий препаратов — УРОВЕНЬ 1 дедупликации («один кандидат, два реестра»).

Готовые публичные сервисы, БЕЗ обучения моделей (обоснование — в docs/methodology.md):
  RxNorm API  (NLM):  название/код → канонический RxCUI
  PubChem PUG REST:  название → CID (+ поиск похожих структур — уровень «аналогов»)

План интеграции по дням: сегодня API работают как библиотека; 27–28.11
подключаем в пайплайн дедупликации (molecule_aliases), LLM — только fallback.
"""
import logging
import time
import hashlib
import re

import requests
import sqlite3

from collectors.common import LOG, utcnow_iso
from pipeline import db

RXNORM_URL = "https://rxnav.nlm.nih.gov/REST/rxcui.json"
PUBCHEM_URL = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{name}/cids/JSON"


def rxnorm_cui(name: str) -> str | None:
    """Название → RxCUI (канонический ключ молекулы). None = RxNorm не знает."""
    try:
        resp = requests.get(RXNORM_URL, params={"name": name}, timeout=5)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        ids = (resp.json().get("idGroup") or {}).get("rxnormId") or []
        return ids[0] if ids else None
    except requests.RequestException as exc:
        LOG.warning("RxNorm недоступен для '%s': %s", name, exc)
        return None


def pubchem_cid(name: str) -> str | None:
    """Название → PubChem CID. None = не найдено."""
    try:
        resp = requests.get(PUBCHEM_URL.format(name=name), timeout=5)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        cids = (resp.json().get("IdentifierList") or {}).get("CID") or []
        return str(cids[0]) if cids else None
    except requests.RequestException as exc:
        LOG.warning("PubChem недоступен для '%s': %s", name, exc)
        return None


def normalize_drug(name: str, use_cache: bool = True) -> dict:
    """Название → {'name', 'rxnorm_cui', 'pubchem_cid'} с кэшем в norm_cache.

    Одинаковый RxCUI/CID у двух разных названий = одна и та же молекула.
    Это и есть решение задачи кейса «код разработки в США vs название в Японии».
    """
    name = (name or "").strip()
    if not name:
        return {"name": name, "rxnorm_cui": None, "pubchem_cid": None}

    if use_cache:
        rows = db.query("SELECT * FROM norm_cache WHERE name=?", [name])
        if rows:
            r = rows[0]
            return {"name": name, "rxnorm_cui": r["rxnorm_cui"],
                    "pubchem_cid": r["pubchem_cid"]}

    cui = rxnorm_cui(name)
    time.sleep(0.12)  # вежливый троттлинг
    cid = pubchem_cid(name)

    with db.get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO norm_cache (name, rxnorm_cui, pubchem_cid, checked_at) "
            "VALUES (?,?,?,?)",
            (name, cui, cid, utcnow_iso()),
        )
    return {"name": name, "rxnorm_cui": cui, "pubchem_cid": cid}


def is_normalizable_name(name: str) -> bool:
    """Reject placebo, dose/regimen text and arm descriptions.

    Registry intervention fields often contain protocol prose. Sending those
    strings to public drug services wastes time and creates false aliases.
    """
    value = re.sub(r"\s+", " ", str(name or "")).strip()
    lowered = value.casefold()
    if not value or len(value) > 120:
        return False
    if any(token in lowered for token in ("placebo", "normal saline", "standard of care", "arm ", "study treatment")):
        return False
    if re.search(r"\d\s*(mg|mcg|g|kg|ml|%|mg/m2|mg/kg)\b", lowered):
        return False
    if len(re.findall(r"\s", value)) > 8:
        return False
    return bool(re.search(r"[a-zа-я]", lowered))


def dedupe_key(name: str) -> str | None:
    """Канонический ключ дедупликации: приоритет RxCUI, затем CID, затем None
    (None → кандидату нужен LLM-fallback + флаг «требует проверки»)."""
    norm = normalize_drug(name)
    if norm["rxnorm_cui"]:
        return f"rxnorm:{norm['rxnorm_cui']}"
    if norm["pubchem_cid"]:
        return f"pubchem:{norm['pubchem_cid']}"
    return None


def local_key(name: str) -> str:
    """Stable fallback key; it is explicitly unverified, never identity proof."""
    normalized = re.sub(r"[^a-zа-я0-9]+", " ", (name or "").casefold()).strip()
    return "name:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def register_alias(name: str, *, source: str = "registry", resolve_external: bool = False, conn=None) -> dict:
    """Register an intervention in the canonical entity layer.

    Network normalization is optional because collectors must remain bounded;
    cached/confirmed identifiers can be enriched separately by the worker.
    """
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name:
        return {"molecule_id": None, "canonical": "", "status": "empty", "confidence": 0}
    if conn is not None:
        row = conn.execute("SELECT * FROM molecule_aliases WHERE alias=? COLLATE NOCASE", (name,)).fetchone()
        existing = [dict(row)] if row else []
    else:
        existing = db.query("SELECT * FROM molecule_aliases WHERE alias=? COLLATE NOCASE", [name])
    if existing:
        row = existing[0]
        molecule_id = (f"rxnorm:{row['rxnorm_cui']}" if row.get("rxnorm_cui") else
                       f"pubchem:{row['pubchem_cid']}" if row.get("pubchem_cid") else local_key(row.get("canonical") or name))
        return {"molecule_id": molecule_id, "canonical": row.get("canonical") or name,
                "status": row.get("status") or "unverified", "confidence": row.get("confidence") or 0}
    norm = normalize_drug(name) if resolve_external else {"name": name, "rxnorm_cui": None, "pubchem_cid": None}
    molecule_id = (f"rxnorm:{norm['rxnorm_cui']}" if norm.get("rxnorm_cui") else
                   f"pubchem:{norm['pubchem_cid']}" if norm.get("pubchem_cid") else local_key(name))
    status = "verified_identifier" if norm.get("rxnorm_cui") or norm.get("pubchem_cid") else "exact_name_only"
    confidence = 1.0 if status == "verified_identifier" else .55
    from collectors.common import utcnow_iso
    def write(target):
        target.execute("INSERT OR IGNORE INTO molecules(molecule_id,canonical_name,rxnorm_cui,pubchem_cid,status,confidence,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (molecule_id, name, norm.get("rxnorm_cui"), norm.get("pubchem_cid"), status, confidence, utcnow_iso()))
        target.execute("INSERT OR REPLACE INTO molecule_aliases(alias,canonical,rxnorm_cui,pubchem_cid,source,confidence,status) VALUES(?,?,?,?,?,?,?)",
                       (name, name, norm.get("rxnorm_cui"), norm.get("pubchem_cid"), source, confidence, status))
    if conn is not None:
        write(conn)
    else:
        with db.get_conn() as own_conn:
            write(own_conn)
    return {"molecule_id": molecule_id, "canonical": name, "status": status, "confidence": confidence}


def normalize_all(limit: int | None = None) -> dict:
    """Resolve every stored alias through cached/public identifiers.

    Network calls happen outside the write transaction. Existing local-name
    links are then moved to the verified entity when RxNorm or PubChem agrees.
    """
    rows = db.query("SELECT alias FROM molecule_aliases ORDER BY alias" +
                    (f" LIMIT {int(limit)}" if limit else ""))
    resolved = verified = 0
    for row in rows:
        alias = row["alias"]
        if not is_normalizable_name(alias):
            with db.get_conn() as conn:
                conn.execute("UPDATE molecule_aliases SET status='non_drug_or_regimen',confidence=0.1 WHERE alias=?", (alias,))
            resolved += 1
            continue
        norm = normalize_drug(alias)
        resolved += 1
        if not norm.get("rxnorm_cui") and not norm.get("pubchem_cid"):
            continue
        verified += 1
        molecule_id = (f"rxnorm:{norm['rxnorm_cui']}" if norm.get("rxnorm_cui") else
                       f"pubchem:{norm['pubchem_cid']}")
        for attempt in range(3):
            try:
                with db.get_conn() as conn:
                    old = conn.execute("SELECT canonical FROM molecule_aliases WHERE alias=?", (alias,)).fetchone()
                    canonical = old["canonical"] if old and old["canonical"] else alias
                    conn.execute("INSERT OR IGNORE INTO molecules(molecule_id,canonical_name,rxnorm_cui,pubchem_cid,status,confidence,updated_at) VALUES(?,?,?,?,?,?,?)",
                                 (molecule_id, canonical, norm.get("rxnorm_cui"), norm.get("pubchem_cid"), "verified_identifier", 1.0, utcnow_iso()))
                    conn.execute("UPDATE molecule_aliases SET rxnorm_cui=?,pubchem_cid=?,status='verified_identifier',confidence=1.0 WHERE alias=?",
                                 (norm.get("rxnorm_cui"), norm.get("pubchem_cid"), alias))
                    links = conn.execute("SELECT study_id,source_name,raw_name FROM study_molecules WHERE raw_name=?",
                                         (alias,)).fetchall()
                    for link in links:
                        conn.execute("INSERT OR IGNORE INTO study_molecules(study_id,molecule_id,source_name,raw_name,confidence,status) VALUES(?,?,?,?,?,?)",
                                     (link["study_id"], molecule_id, link["source_name"], link["raw_name"], 1.0, "verified_identifier"))
                    conn.execute("DELETE FROM study_molecules WHERE raw_name=? AND molecule_id!=?", (alias, molecule_id))
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 2:
                    raise
    return {"aliases_checked": resolved, "aliases_verified": verified}
