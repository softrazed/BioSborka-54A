"""Collect public epidemiology and medicine-safety source indexes."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from collectors.common import http_get_json, utcnow_iso

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SNAP_DIR = DATA_DIR / "snapshots"


def collect(tag: str | None = None) -> dict:
    tag = tag or date.today().isoformat()
    retrieved = utcnow_iso()
    # Europe PMC provides an open, searchable bibliographic index including trial publications.
    bibliographic_source = "Europe PMC"
    try:
        articles = http_get_json("https://www.ebi.ac.uk/europepmc/webservices/rest/search", {
            "query": 'OPEN_ACCESS:Y AND ("clinical trial" OR randomized OR phase II)',
            "format": "json", "pageSize": 100, "sort": "FIRST_PDATE desc",
        }, timeout=45).get("resultList", {}).get("result", [])
    except Exception:
        # NCBI E-utilities is an independent public fallback for transient EPMC outages.
        bibliographic_source = "PubMed E-utilities fallback"
        search = http_get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", {
            "db": "pubmed", "term": 'clinical trial[Title/Abstract] OR randomized[Title/Abstract] OR phase II[Title/Abstract]',
            "retmax": 100, "retmode": "json", "sort": "pub date",
        }, timeout=45)
        ids = search.get("esearchresult", {}).get("idlist", [])
        articles = []
        if ids:
            fetched = http_get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi", {
                "db": "pubmed", "id": ",".join(ids), "retmode": "json",
            }, timeout=45)
            articles = [{"pmid": pmid, **record} for pmid, record in fetched.get("result", {}).items() if pmid != "uids"]
    # WHO GHO is a source catalogue/API; disease-level values need a defined indicator and country
    # and are therefore not inferred here. Persist indicator catalog to make coverage discoverable.
    gho = http_get_json("https://ghoapi.azureedge.net/api/Indicator", timeout=45)
    indicators = [{"id": row.get("IndicatorCode"), "name": row.get("IndicatorName"),
                   "url": "https://www.who.int/data/gho"}
                  for row in gho.get("value", []) if row.get("IndicatorCode")]
    payload = {
        "schema_version": 1, "retrieved_at": retrieved,
        "sources": {
            "bibliography": {"provider": bibliographic_source, "url": "https://europepmc.org/RestfulWebService", "count": len(articles), "records": articles},
            "who_gho": {"url": "https://ghoapi.azureedge.net/api/Indicator", "indicator_count": len(indicators),
                        "note": "Каталог индикаторов. Временные ряды не сохраняются без выбора конкретного заболевания/индикатора.", "indicators": indicators},
        },
    }
    SNAP_DIR.joinpath(tag).mkdir(parents=True, exist_ok=True)
    path = SNAP_DIR / tag / "public_data.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"path": str(path), "europe_pmc_articles": len(articles), "who_indicators": len(indicators)}
