"""Import public UMIN-CTR list records into the shared study model.

UMIN exposes a paginated public HTML list (635 pages at the time of writing).
The list contains stable UMIN IDs, title, condition, recruitment status and a
detail URL, which is sufficient for deterministic discovery and search. Raw
HTML is retained for later field-level enrichment.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag


BASE = "https://center6.umin.ac.jp/cgi-open-bin/"
INDEX = BASE + "ctr_e/index.cgi"
SNAPSHOT = Path(__file__).resolve().parents[1] / "data" / "snapshots" / datetime.now().strftime("%Y-%m-%d") / "umin.jsonl"

UMIN_ID = re.compile(r"\bUMIN\d{9}\b")
DISCLOSURE_DATE = re.compile(r"\b\d{4}/\d{2}/\d{2}\b")


def parse_page(text: str) -> list[dict]:
    records = []
    for row in BeautifulSoup(text, "html.parser").select("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 6:
            continue
        identity = cells[1].get_text(" ", strip=True)
        identifier = UMIN_ID.search(identity)
        if identifier is None:
            continue
        date = DISCLOSURE_DATE.search(identity)
        divider = cells[4].find("hr", recursive=False)
        status = " ".join(
            sibling.get_text(" ", strip=True) if isinstance(sibling, Tag) else sibling.strip()
            for sibling in divider.next_siblings
        ) if divider else ""
        receipt, detail_url = "", None
        for link in cells[5].select("a[href]"):
            url = urljoin(INDEX, link["href"])
            parts = urlsplit(url)
            if (parts.scheme, parts.netloc) != ("https", "center6.umin.ac.jp"):
                continue
            if parts.path not in {"/cgi-open-bin/ctr_e/ctr_view.cgi", "/cgi-open-bin/ctr_e/ctr_view_f.cgi"}:
                continue
            candidate = parse_qs(parts.query).get("recptno", [""])[0]
            if re.fullmatch(r"R\d+", candidate):
                receipt, detail_url = candidate, url
                break
        records.append({"registry_id": identifier[0], "title": cells[2].get_text(" ", strip=True),
                        "conditions": cells[3].get_text(" ", strip=True),
                        "status": "_".join(status.upper().split()),
                        "published_at": date[0].replace("/", "-") if date else "",
                        "recptno": receipt, "detail_url": detail_url})
    return records


def enrich_detail(session: requests.Session, record: dict) -> dict:
    """Fetch and retain the official detail page, extracting stable fields."""
    response = session.get(record["detail_url"], timeout=30)
    response.raise_for_status()
    record = parse_detail(record, response.text)
    record["source_url"] = response.url
    record["retrieved_at"] = datetime.now(timezone.utc).isoformat()
    return record


def parse_detail(record: dict, raw_html: str) -> dict:
    page = BeautifulSoup(raw_html, "html.parser")
    identity = {}
    legacy_rows = []
    for row in page.select("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) == 2:
            label = cells[0].get_text(" ", strip=True).casefold()
            value = cells[1].get_text(" ", strip=True)
            identity.setdefault(label, value)
            legacy_rows.append((False, label, value))
        elif len(cells) == 1 and cells[0].get("colspan") == "2":
            legacy_rows.append((True, cells[0].get_text(" ", strip=True).casefold(), ""))
    if identity.get("unique id issued by umin") != record["registry_id"]:
        raise ValueError(f"UMIN detail page did not confirm {record['registry_id']}")
    if (identity.get("receipt number") or identity.get("receipt no.")) != record.get("recptno"):
        raise ValueError(f"UMIN detail page returned a different receipt number for {record['registry_id']}")

    fields = {}
    section = ""
    for heading in page.find_all(["h2", "h3"]):
        label = heading.get_text(" ", strip=True).casefold()
        if heading.name == "h2":
            section = label
        else:
            value = heading.parent.get_text(" ", strip=True)[len(label):].strip()
            if value:
                fields.setdefault((section, label), []).append(value)
    if not fields:
        # Older detail pages use table headers instead of h2/h3 sections.
        section = ""
        for is_section, label, value in legacy_rows:
            if is_section:
                section = label
            elif value:
                fields.setdefault((section, label), []).append(value)

    def field(section: str, label: str) -> str:
        return " | ".join(dict.fromkeys(fields.get((section, label), [])))

    phase = field("objectives", "developmental phase")
    intervention_type = field("intervention", "type of intervention")
    interventions = [
        value for (section, label), values in fields.items()
        if section == "intervention" and label.startswith("interventions/control_")
        for value in values
    ]
    return {
        **record,
        "raw_detail_html": raw_html,
        "detail_text": page.get_text("\n", strip=True),
        "full_title": field("basic information", "scientific title") or identity.get("scientific title") or record["title"],
        "conditions": field("condition", "condition") or record.get("conditions", ""),
        "status": field("progress", "recruitment status").upper().replace(" ", "_") or record.get("status", ""),
        "published_at": identity.get("date of disclosure of the study information", "").replace("/", "-") or record.get("published_at"),
        "study_type": field("base", "study type").upper(),
        "study_design": {label: " | ".join(dict.fromkeys(values))
                         for (section, label), values in fields.items() if section == "study design"},
        "phase": phase,
        "intervention_type": intervention_type,
        "intervention": " | ".join(interventions),
        "sponsor": (field("sponsor or person", "institute") or field("sponsor or person", "personal name")
                    or field("sponsor", "institute") or field("sponsor", "personal name")),
        "country": field("basic information", "region"),
    }


def import_records(records: list[dict]) -> int:
    from collectors.enrich_umin_staging import is_full_card
    from collectors.import_national_staging import import_rows

    cards = [record for record in records if is_full_card(record)]
    if not cards:
        return 0
    return import_rows(cards, "umin", snapshot_tag=SNAPSHOT.parent.name,
                       source_file=SNAPSHOT.name)["inserted_or_updated"]


def run(max_pages: int = 635, delay: float = 0.2, write_db: bool = False) -> dict:
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(total=8, connect=8, read=8, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=frozenset(["GET", "POST"]))))
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    response = session.get(INDEX, timeout=45)
    response.raise_for_status()
    records_read = 0
    saved = 0
    page = 1
    output_mode = "a" if SNAPSHOT.exists() and SNAPSHOT.stat().st_size else "w"
    with SNAPSHOT.open(output_mode, encoding="utf-8") as output:
        existing_ids = set()
        if output_mode == "a":
            output.flush()
            with SNAPSHOT.open("r", encoding="utf-8") as previous:
                for line in previous:
                    try: existing_ids.add(json.loads(line).get("registry_id"))
                    except json.JSONDecodeError: pass
        while page <= max_pages:
            page_records = parse_page(response.text)
            if not page_records:
                break
            for item in page_records:
                if item["registry_id"] in existing_ids:
                    continue
                try:
                    if not item["detail_url"]:
                        raise ValueError("UMIN list row has no public detail link")
                    item = enrich_detail(session, item)
                except (requests.RequestException, ValueError) as exc:
                    item["detail_error"] = str(exc)[:500]
                output.write(json.dumps(item, ensure_ascii=False) + "\n"); output.flush()
                existing_ids.add(item["registry_id"]); records_read += 1
                if write_db: saved += import_records([item])

            soup = BeautifulSoup(response.text, "html.parser")
            next_form = next((form for form in soup.find_all("form")
                              if (form.find("input", attrs={"name": ".submit", "value": "Next page"}))), None)
            if not next_form or page == max_pages:
                break
            payload = {item.get("name"): item.get("value", "")
                       for item in next_form.select("input[name]") if item.get("type") == "hidden"}
            payload[".submit"] = "Next page"
            response = session.post(INDEX, data=payload, timeout=45)
            response.raise_for_status()
            page += 1
            time.sleep(delay)
    return {"pages": page, "records_read": records_read, "records_saved": saved,
            "staging": str(SNAPSHOT), "write_db": write_db}


if __name__ == "__main__":
    print(run())
