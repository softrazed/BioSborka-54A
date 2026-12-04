"""Prepare a stable nightly molecule release without running it from the UI or worker.

This script is intentionally standalone. It selects one representative study per
molecule, keeps identifiers stable when known, and advances the viewed marker only
for molecules released by an earlier run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from datetime import date
from pathlib import Path


def molecule_key(name: str, rxnorm: str | None = None, pubchem: str | None = None) -> str:
    if rxnorm and rxnorm.strip():
        return f"rxnorm:{rxnorm.strip()}"
    if pubchem and pubchem.strip():
        return f"pubchem:{pubchem.strip()}"
    normalized = re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()
    return "name:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def release(db_path: str, release_date: str | None = None, limit: int = 10) -> list[dict]:
    """Build and persist a release. Safe to point at an explicit local database."""
    day = release_date or date.today().isoformat()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS molecule_release_state (
            molecule_key TEXT PRIMARY KEY,
            molecule_name TEXT NOT NULL,
            first_released_on TEXT NOT NULL,
            last_released_on TEXT NOT NULL,
            viewed_on TEXT
        )""")
        rows = conn.execute("""SELECT nct_id, title, phase, status, sponsor,
            drug_interventions, enrollment, last_update_posted, raw_json
            FROM studies WHERE drug_interventions IS NOT NULL AND trim(drug_interventions) != ''
            ORDER BY last_update_posted DESC, nct_id""").fetchall()

        chosen: dict[str, dict] = {}
        for row in rows:
            name = row["drug_interventions"].split(";")[0].strip()
            if not name:
                continue
            raw = json.loads(row["raw_json"] or "{}")
            protocol = (raw.get("protocolSection") or {})
            ident = protocol.get("identificationModule") or {}
            interventions = (protocol.get("armsInterventionsModule") or {}).get("interventions") or []
            rxnorm = pubchem = None
            for intervention in interventions:
                if intervention.get("name", "").casefold() == name.casefold():
                    for link in intervention.get("otherNames") or []:
                        match = re.search(r"RXCUI[: ]*(\d+)", str(link), re.I)
                        if match:
                            rxnorm = match.group(1)
                    for link in intervention.get("description", "").split():
                        match = re.search(r"PUBCHEM[: ]*(\d+)", link, re.I)
                        if match:
                            pubchem = match.group(1)
            key = molecule_key(name, rxnorm, pubchem)
            if key not in chosen:
                chosen[key] = {
                    "molecule_key": key,
                    "molecule_name": name,
                    "nct_id": row["nct_id"],
                    "title": row["title"],
                    "phase": row["phase"],
                    "status": row["status"],
                    "sponsor": row["sponsor"],
                    "enrollment": row["enrollment"],
                    "last_update_posted": row["last_update_posted"],
                }

        ranked = list(chosen.values())[:max(0, limit)]
        for item in ranked:
            previous = conn.execute(
                "SELECT first_released_on FROM molecule_release_state WHERE molecule_key=?",
                (item["molecule_key"],),
            ).fetchone()
            if previous:
                conn.execute("""UPDATE molecule_release_state
                    SET molecule_name=?, last_released_on=? WHERE molecule_key=?""",
                    (item["molecule_name"], day, item["molecule_key"]))
            else:
                conn.execute("""INSERT INTO molecule_release_state
                    (molecule_key,molecule_name,first_released_on,last_released_on,viewed_on)
                    VALUES(?,?,?,?,NULL)""",
                    (item["molecule_key"], item["molecule_name"], day, day))
            item["viewed"] = bool(previous)
        conn.commit()
        return ranked
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("RADAR_DB", "data/radar.db"))
    parser.add_argument("--date", default=None, help="Release date YYYY-MM-DD; defaults to today")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    print(json.dumps(release(args.db, args.date, args.limit), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
