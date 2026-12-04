"""Сохранить датированный срез исследований с площадками в Японии и Китае."""
import json
from pathlib import Path

from collectors.common import CTGOV_BASE, http_get_json, utcnow_iso

SNAPSHOT = Path(__file__).resolve().parents[1] / "data" / "geography.json"


def collect() -> dict:
    snapshots = {}
    for key, country in (("japan", "Japan"), ("china", "China")):
        response = http_get_json(CTGOV_BASE, {
            "filter.advanced": f'AREA[LocationCountry]"{country}" AND '
                               "(AREA[Phase]PHASE1 OR AREA[Phase]PHASE2) AND "
                               "AREA[StudyType]INTERVENTIONAL AND AREA[InterventionType]DRUG",
            "pageSize": 100, "countTotal": "true", "sort": "LastUpdatePostDate:desc",
        }, retries=2, timeout=15)
        records = []
        for study in response["studies"]:
            protocol = study["protocolSection"]
            identity = protocol["identificationModule"]
            status = protocol["statusModule"]
            locations = protocol.get("contactsLocationsModule", {}).get("locations", [])
            sites = sum(location.get("country") == country for location in locations)
            if not sites:
                continue
            records.append({
                "nct_id": identity["nctId"], "title": identity["briefTitle"],
                "phase": protocol.get("designModule", {}).get("phases", []),
                "sites": sites, "status": status.get("overallStatus"),
                "event_date": status.get("startDateStruct", {}).get("date"),
                "published_at": status.get("lastUpdatePostDateStruct", {}).get("date"),
            })
        snapshots[key] = {"source": "ClinicalTrials.gov", "retrieved_at": utcnow_iso(),
                          "total": response.get("totalCount"), "records": records}

    temporary = SNAPSHOT.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshots, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(SNAPSHOT)
    # Record immutable dated country slices too.
    daily = SNAPSHOT.parent / "snapshots" / __import__("datetime").date.today().isoformat()
    daily.mkdir(parents=True, exist_ok=True)
    (daily / "geography.json").write_text(json.dumps(snapshots, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {key: {"records": len(value["records"]), "reported_total": value["total"]} for key, value in snapshots.items()}


if __name__ == "__main__":
    collect()
