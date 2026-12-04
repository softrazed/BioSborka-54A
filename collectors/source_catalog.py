"""Official source catalogue and lightweight daily availability checks.

This module does not pretend that an HTML search page is an API. It records
which primary sources are reachable and keeps global aggregators separate from
country registries, so gaps remain visible in the product and worker logs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from pipeline import db


@dataclass(frozen=True)
class Source:
    key: str
    region: str
    kind: str
    url: str


SOURCES = (
    Source("clinicaltrials.gov", "GLOBAL/US", "trial_registry_api", "https://clinicaltrials.gov/api/v2/studies?pageSize=1"),
    Source("who.ictrp", "GLOBAL", "trial_registry_aggregator", "https://trialsearch.who.int/"),
    Source("ctis", "EU", "trial_registry", "https://euclinicaltrials.eu/search-for-clinical-trials/"),
    Source("isrctn", "GLOBAL/UK", "trial_registry", "https://www.isrctn.com/"),
    Source("jrct", "JP", "trial_registry", "https://jrct.niph.go.jp/"),
    Source("umin", "JP", "trial_registry", "https://center6.umin.ac.jp/cgi-open-bin/ctr_e/index.cgi"),
    Source("chictr", "CN", "trial_registry", "https://www.chictr.org.cn/"),
    Source("cde.nmpa", "CN", "regulatory", "https://www.cde.org.cn/"),
    Source("fda.drugs", "US", "regulatory_api", "https://api.fda.gov/drug/drugsfda.json?limit=1"),
    Source("fda.purplebook", "US", "biologic_regulatory", "https://purplebooksearch.fda.gov/"),
    Source("pmda", "JP", "regulatory", "https://www.pmda.go.jp/english/"),
    Source("grls", "RU", "medicine_registry", "https://grls.rosminzdrav.ru/"),
    Source("minzdrav.trials", "RU", "trial_permissions", "https://grls.rosminzdrav.ru/"),
    Source("eaeu", "EAEU", "medicine_registry", "https://eec.eaeunion.org/"),
    Source("europepmc", "GLOBAL", "bibliography_api", "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=clinical%20trial&format=json&pageSize=1"),
    Source("pubmed", "GLOBAL", "bibliography_api", "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&term=clinical%20trial&retmode=json&retmax=1"),
    Source("who.gho", "GLOBAL", "epidemiology_api", "https://ghoapi.azureedge.net/api/Indicator?$top=1"),
    Source("wipo", "GLOBAL", "patents", "https://patentscope.wipo.int/"),
    Source("epo", "GLOBAL/EU", "patents", "https://data.epo.org/publication-server/"),
    Source("fips", "RU", "patents", "https://new.fips.ru/"),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def check(source: Source, timeout: int = 12) -> dict:
    attempted = _now()
    try:
        response = requests.get(source.url, timeout=timeout, headers={"User-Agent": "MedRadar/0.2 source-status"})
        reachable = response.status_code < 500
        status = "reachable" if reachable else "upstream_error"
        message = f"HTTP {response.status_code}"
    except requests.RequestException as exc:
        reachable, status, message = False, "unavailable", str(exc)[:500]
    previous = db.query("SELECT last_success_at,record_count FROM source_status WHERE source=?", [source.key])
    last_success = attempted if reachable else (previous[0]["last_success_at"] if previous else None)
    record_count = previous[0]["record_count"] if previous else 0
    with db.get_conn() as conn:
        conn.execute("""INSERT OR REPLACE INTO source_status
            (source,region,kind,access_status,last_attempt_at,last_success_at,record_count,message,url)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (source.key, source.region, source.kind, status, attempted, last_success, record_count, message, source.url))
    return {"source": source.key, "status": status, "message": message}


def collect() -> dict:
    db.init_db()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(check, SOURCES))
    return {"checked": len(results), "reachable": sum(x["status"] == "reachable" for x in results),
            "sources": results}


if __name__ == "__main__":
    print(collect())
