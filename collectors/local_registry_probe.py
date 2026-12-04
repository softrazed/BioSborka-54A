"""Probe local registry endpoints without touching SQLite.

ClinicalTrials.gov may be doing a large write transaction at the same time.
This job therefore only records official endpoint responses to a staging JSON;
the normal importer can load approved CSV/JSON/XML exports after the DB is free.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests

from collectors.source_catalog import SOURCES

STAGING = Path(__file__).resolve().parents[1] / "data" / "local_registry_probe.json"
TARGETS = {"jrct", "umin", "chictr", "cde.nmpa", "pmda", "grls", "minzdrav.trials", "eaeu", "who.ictrp", "ctis", "isrctn"}


def probe(source):
    started = datetime.now(timezone.utc).isoformat()
    try:
        response = requests.get(source.url, timeout=20, headers={"User-Agent": "MedRadar/0.2 local-registry-probe"})
        return {"source": source.key, "region": source.region, "kind": source.kind,
                "url": source.url, "status": "reachable" if response.status_code < 500 else "upstream_error",
                "http_status": response.status_code, "content_type": response.headers.get("content-type", ""),
                "bytes": len(response.content), "checked_at": started}
    except requests.RequestException as exc:
        return {"source": source.key, "region": source.region, "kind": source.kind,
                "url": source.url, "status": "unavailable", "message": str(exc)[:500],
                "checked_at": started}


def run() -> dict:
    sources = [source for source in SOURCES if source.key in TARGETS]
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        results = list(pool.map(probe, sources))
    payload = {"checked_at": datetime.now(timezone.utc).isoformat(), "db_write": False, "sources": results}
    STAGING.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"checked": len(results), "reachable": sum(x["status"] == "reachable" for x in results), "staging": str(STAGING)}


if __name__ == "__main__":
    print(run())
