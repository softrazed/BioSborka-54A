"""Import normalized CSV/JSON/XML exports from international registries.

Official portals expose different export mechanisms. This adapter gives all
of them one deterministic ingestion contract without scraping presentation
HTML. Files can be placed in ``data/imports`` by an approved download job.
"""
from __future__ import annotations

import csv
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from pipeline import db

IMPORT_DIR = Path(__file__).resolve().parents[1] / "data" / "imports"

FIELD_ALIASES = {
    "registry_id": ("trialid", "trial_id", "registrationnumber", "registration_number", "utn", "id", "nctid"),
    "title": ("publictitle", "public_title", "scientifictitle", "brief_title", "title"),
    "phase": ("phase", "study_phase"),
    "status": ("recruitmentstatus", "recruitment_status", "status", "overall_status"),
    "sponsor": ("primarysponsor", "primary_sponsor", "sponsor"),
    "conditions": ("healthcondition", "health_condition", "condition", "conditions"),
    "interventions": ("intervention", "interventions", "drug", "drug_interventions"),
    "start_date": ("dateofenrollment", "date_enrolment", "start_date", "dateofirstenrollment"),
    "completion_date": ("completion_date", "dateofcompletion"),
    "countries": ("countriesofrecruitment", "countries", "country", "recruitment_countries"),
}


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _value(row: dict, field: str) -> str:
    lookup = {_key(k): v for k, v in row.items()}
    for alias in FIELD_ALIASES[field]:
        if _key(alias) in lookup and lookup[_key(alias)] not in (None, ""):
            value = lookup[_key(alias)]
            return "; ".join(map(str, value)) if isinstance(value, list) else str(value)
    return ""


def _records(path: Path):
    suffix = path.suffix.casefold()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            yield from csv.DictReader(handle)
    elif suffix in {".json", ".jsonl"}:
        with path.open("r", encoding="utf-8-sig") as handle:
            if suffix == ".jsonl":
                for line in handle:
                    if line.strip(): yield json.loads(line)
            else:
                data = json.load(handle)
                yield from (data if isinstance(data, list) else data.get("records") or data.get("trials") or [])
    elif suffix == ".xml":
        root = ET.parse(path).getroot()
        for node in list(root):
            yield {child.tag.split("}")[-1]: " ".join(child.itertext()).strip() for child in list(node)}


def _phase(value: str) -> str:
    text = value.casefold().replace("phase", "").strip()
    found = []
    for token, canonical in (("early 1", "EARLY_PHASE1"), ("i", "PHASE1"), ("1", "PHASE1"),
                             ("ii", "PHASE2"), ("2", "PHASE2"), ("iii", "PHASE3"),
                             ("3", "PHASE3"), ("iv", "PHASE4"), ("4", "PHASE4")):
        if re.search(rf"(^|[/, +;-]){re.escape(token)}($|[/, +;-])", text) and canonical not in found:
            found.append(canonical)
    return "+".join(found) or "NA"


def import_file(path: str | Path, source: str) -> dict:
    db.init_db()
    path = Path(path)
    retrieved = datetime.now(timezone.utc).isoformat()
    saved = 0
    with db.get_conn() as conn:
        conn.execute("""INSERT INTO source_status
            (source, region, kind, access_status, last_attempt_at, url)
            VALUES (?, ?, 'trial_registry_import', 'importing', ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                access_status='importing', last_attempt_at=excluded.last_attempt_at""",
                     (source, source.upper(), retrieved, f"file://{path.resolve()}"))
        for raw in _records(path):
            registry_id = _value(raw, "registry_id").strip()
            if not registry_id:
                continue
            internal_id = f"{source.upper()}:{registry_id}"
            rec = {"nct_id": internal_id, "registry_id": registry_id, "source_name": source,
                   "title": _value(raw, "title"), "phase": _phase(_value(raw, "phase")),
                   "status": _value(raw, "status").upper().replace(" ", "_") or "UNKNOWN",
                   "study_type": "INTERVENTIONAL", "sponsor": _value(raw, "sponsor"),
                   "conditions": _value(raw, "conditions"), "drug_interventions": _value(raw, "interventions"),
                   "enrollment": None, "why_stopped": None, "start_date": _value(raw, "start_date")[:10] or None,
                   "completion_date": _value(raw, "completion_date")[:10] or None, "first_posted": None,
                   "last_update_posted": None, "results_first_posted": None, "retrieved_at": retrieved,
                   "raw_json": json.dumps({"source": source, "record": raw}, ensure_ascii=False)}
            db.upsert_study(conn, rec)
            countries = [x.strip() for x in re.split(r"[;,|]", _value(raw, "countries")) if x.strip()]
            from pipeline.search import country_code
            for country in countries:
                conn.execute("INSERT OR IGNORE INTO trial_sites(study_id,country_code,country_name,source_name,raw_json) VALUES(?,?,?,?,?)",
                             (internal_id, country_code(country), country, source, json.dumps({"country": country}, ensure_ascii=False)))
            saved += 1
        conn.execute("UPDATE source_status SET access_status='imported',last_success_at=?,record_count=record_count+?,message=? WHERE source=?",
                     (retrieved, saved, f"Imported {path.name}", source))
    return {"source": source, "file": str(path), "saved": saved}


def import_pending() -> dict:
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    for path in sorted(IMPORT_DIR.glob("*.*")):
        source = path.name.split("__", 1)[0].replace("_", ".")
        if source:
            results.append(import_file(path, source))
    return {"files": len(results), "saved": sum(x["saved"] for x in results), "results": results}


if __name__ == "__main__":
    print(import_pending())
