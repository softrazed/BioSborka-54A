"""Atomically import validated UMIN and GRLS staging into shared study search."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from collectors.collect_grls_trials import COLUMNS, URL, row_identity
from collectors.collect_umin import INDEX, parse_detail
from collectors.enrich_umin_staging import STAGING, is_full_card, rows_from_jsonl
from collectors.import_registry import _phase
from pipeline import db


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    for template in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value.strip(), template).date().isoformat()
        except ValueError:
            continue
    return None


def _study(source: str, internal_id: str, registry_id: str, retrieved: str, **fields) -> dict:
    return {
        "nct_id": internal_id, "registry_id": registry_id, "source_name": source,
        "title": "", "phase": "NA", "status": "UNKNOWN", "study_type": None,
        "sponsor": None, "conditions": "", "drug_interventions": "", "enrollment": None,
        "why_stopped": None, "start_date": None, "completion_date": None, "first_posted": None,
        "last_update_posted": None, "results_first_posted": None, "retrieved_at": retrieved,
        **fields,
    }


def _umin(row: dict, retrieved: str) -> tuple[dict, dict, list[tuple[str, str]]]:
    if "study_design" not in row:
        # The archived cards retained HTML but their prior parser missed h3
        # sections. Re-extract locally without a second network request.
        row = parse_detail(row, row["raw_detail_html"])
    registry_id = row["registry_id"]
    medicines = row.get("intervention") if re.search(r"\b(medicine|drug)\b", row.get("intervention_type", ""), re.I) else ""
    rec = _study(
        "umin", f"UMIN:{registry_id}", registry_id, row.get("retrieved_at") or retrieved,
        title=row.get("full_title") or row["title"], phase=_phase(row.get("phase") or ""),
        status=row.get("status") or "UNKNOWN", study_type=row.get("study_type") or None,
        sponsor=row.get("sponsor") or None, conditions=row.get("conditions") or "",
        drug_interventions=medicines or "", first_posted=_iso_date(row.get("published_at")),
    )
    region = row.get("country") or ""
    # A regional listing does not identify a facility. Never turn
    # "Asia(except Japan)" into a Japanese trial site.
    japan = re.sub(r"\([^)]*\)", "", region, flags=re.I)
    sites = [("JP", "Japan")] if re.search(r"\bJapan\b", japan, re.I) else []
    return rec, row, sites


def _grls(row: dict, retrieved: str) -> tuple[dict, dict, list[tuple[str, str]]]:
    grant, statement, url = row_identity(row)
    data = dict(zip(COLUMNS, row["values"], strict=True))
    phase = _phase(re.sub(r"\s*фаз[аы]?\s*", " ", data["phase"], flags=re.I))
    status = {
        "завершено": "COMPLETED", "проводится": "ACTIVE_NOT_RECRUITING",
        "приостановлено": "SUSPENDED", "прекращено": "TERMINATED",
    }.get(data["status"].casefold(), data["status"].upper() or "UNKNOWN")
    rec = _study(
        "minzdrav.trials", f"MINZDRAV:{grant}", data["permission_number"],
        row.get("retrieved_at") or retrieved,
        title=data["study_title"] or f"{data['drug_name']} {data['protocol']}".strip(),
        phase=phase, status=status, study_type="INTERVENTIONAL",
        sponsor=data["applicant"] or None, conditions=data["specialty"].rstrip(";"),
        drug_interventions=data["drug_name"],
        enrollment=int(data["patient_count"]) if data["patient_count"].isdigit() else None,
        start_date=_iso_date(data["start_date"]), completion_date=_iso_date(data["end_date"]),
        first_posted=_iso_date(data["permission_date"]),
    )
    # The current row's detail URL is stable. Older staging source URLs may
    # contain an expired search-session token and are retained only in staging.
    record = {**row, **data, "columns": COLUMNS, "permission_guid": grant,
              "statement_guid": statement, "detail_url": url, "source_url": url}
    return rec, record, [("RU", "Russia")]


def _unknown(value) -> bool:
    return value is None or value in ("", "-", "NA", "UNKNOWN", [], {})


def _merge_records(old: dict, new: dict) -> dict:
    result = dict(old)
    for key, value in new.items():
        previous = result.get(key)
        if isinstance(value, dict) and isinstance(previous, dict):
            result[key] = _merge_records(previous, value)
        elif not _unknown(value) or _unknown(previous):
            result[key] = value
    return result


def _legacy_grls_ids(conn) -> dict[str, str]:
    result = {}
    for previous in conn.execute(
        "SELECT nct_id,raw_json FROM studies WHERE source_name='minzdrav.trials' AND nct_id='MINZDRAV:' || registry_id"
    ):
        try:
            raw = json.loads(previous["raw_json"])
            permission = row_identity(raw.get("record") or {})[0]
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Unable to identify existing GRLS study {previous['nct_id']}; import left unchanged") from exc
        result[permission] = previous["nct_id"]
    return result


def _save_sites(conn, rec: dict, sites: list[tuple[str, str]], detail: str) -> None:
    for code, country in sites:
        # The archive schema's composite key permits duplicate NULL tuples.
        # Remove the matching registry-only marker left by earlier imports.
        conn.execute(
            "DELETE FROM trial_sites WHERE study_id=? AND source_name=? AND country_code=? "
            "AND country_name=? AND city IS NULL AND facility IS NULL",
            (rec["nct_id"], rec["source_name"], code, country),
        )
        conn.execute(
            """INSERT INTO trial_sites(study_id,country_code,country_name,city,facility,source_name,raw_json)
               VALUES(?,?,?,'','',?,?)
               ON CONFLICT(study_id,country_code,country_name,city,facility,source_name) DO UPDATE SET raw_json=excluded.raw_json
               WHERE trial_sites.raw_json IS NOT excluded.raw_json""",
            (rec["nct_id"], code, country, rec["source_name"],
             json.dumps({"detail_url": detail, "geography_level": "registry_region"}, ensure_ascii=False)),
        )


def import_rows(rows: Iterable[dict], source: str, *, snapshot_tag: str, source_file: str) -> dict:
    retrieved = datetime.now(timezone.utc).isoformat()
    region, kind, url, normalize = {
        "umin": ("JP", "trial_registry", INDEX, _umin),
        "minzdrav.trials": ("RU", "trial_permissions", URL, _grls),
    }[source]
    staged = {}
    ignored = 0
    for row in rows:
        if source == "umin" and not is_full_card(row):
            ignored += 1
            continue
        normalized = normalize(row, retrieved)
        staged[normalized[0]["nct_id"]] = normalized
    if not staged:
        raise ValueError(f"No valid {source} study records in {source_file}")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        legacy = _legacy_grls_ids(conn) if source == "minzdrav.trials" else {}
        changed = 0
        for rec, raw, sites in staged.values():
            if raw.get("permission_guid") in legacy:
                rec["nct_id"] = legacy[raw["permission_guid"]]
            existing = conn.execute("SELECT * FROM studies WHERE nct_id=?", (rec["nct_id"],)).fetchone()
            if existing and existing["source_name"] != source:
                raise ValueError(f"Existing study {rec['nct_id']} belongs to {existing['source_name']}")
            previous_raw = json.loads(existing["raw_json"]) if existing else {}
            raw = _merge_records(previous_raw.get("record") or {}, raw)
            rec["raw_json"] = json.dumps({"source": source, "record": raw}, ensure_ascii=False, sort_keys=True)
            if existing:
                rec = _merge_records(dict(existing), rec)
            if not existing or any(existing[key] != value for key, value in rec.items() if key != "retrieved_at"):
                db.upsert_study(conn, rec)
                content_hash = hashlib.sha256(rec["raw_json"].encode()).hexdigest()
                conn.execute(
                    "INSERT OR IGNORE INTO study_versions(nct_id,retrieved_at,snapshot_tag,content_hash,raw_json) "
                    "VALUES (?,?,?,?,?)",
                    (rec["nct_id"], rec["retrieved_at"], snapshot_tag, content_hash, rec["raw_json"]),
                )
                changed += 1
            _save_sites(conn, rec, sites, raw.get("detail_url") or url)
        count = conn.execute("SELECT count(*) FROM studies WHERE source_name=?", (source,)).fetchone()[0]
        conn.execute(
            """INSERT INTO source_status(source,region,kind,access_status,last_attempt_at,last_success_at,record_count,message,url)
               VALUES(?,?,?,'imported',?,?,?,?,?)
               ON CONFLICT(source) DO UPDATE SET access_status=excluded.access_status,
                 last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,
                 record_count=excluded.record_count,message=excluded.message,url=excluded.url""",
            (source, region, kind, retrieved, retrieved, count, f"Verified staging import: {source_file}", url),
        )
    return {"source": source, "unique_staged": len(staged),
            "inserted_or_updated": changed, "source_count": count, "card_errors_skipped": ignored}


def import_path(path: Path, source: str) -> dict:
    stats = import_rows(rows_from_jsonl(path), source, snapshot_tag=path.parent.name, source_file=path.name)
    return {**stats, "staging": str(path)}


def import_umin(path: Path) -> int:
    return import_path(path, "umin")["unique_staged"]


def import_grls(path: Path) -> int:
    return import_path(path, "minzdrav.trials")["unique_staged"]


def main(staging: Path = STAGING) -> dict:
    paths = (("umin", staging / "umin_enriched.jsonl"), ("minzdrav.trials", staging / "grls_trials.jsonl"))
    return {source: import_path(path, source) for source, path in paths if path.is_file()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staging", type=Path, default=STAGING)
    parser.add_argument("--source", choices=("umin", "minzdrav.trials"), help="Import only this source")
    options = parser.parse_args()
    if options.source:
        filename = "umin_enriched.jsonl" if options.source == "umin" else "grls_trials.jsonl"
        result = import_path(options.staging / filename, options.source)
    else:
        result = main(options.staging)
    print(json.dumps(result, ensure_ascii=False, indent=2))
