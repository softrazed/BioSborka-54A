"""Stage GRLS clinical trial permissions through the public ASP.NET search form."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from uuid import UUID

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from collectors.staging import snapshot_lock

BASE = "https://grls.rosminzdrav.ru/"
URL = urljoin(BASE, "CIPermitionReg.aspx")
OUT = Path(__file__).resolve().parents[1] / "data" / "snapshots" / "2026-12-02" / "grls_trials.jsonl"
PROTOCOL = "клиническое исследование"
PAGE_SIZE = 99
COLUMNS = [
    "ordinal", "permission_number", "permission_date", "drug_name", "applicant",
    "applicant_country", "permission_org", "start_date", "end_date", "protocol",
    "study_title", "phase", "design", "center_count", "patient_count", "specialty", "status",
]
POSTBACK = re.compile(r"__doPostBack\(['\"]PagerButton['\"],\s*['\"]?(\d+)")
DETAIL_LINK = re.compile(r"go\(['\"](CIPermissionMini\.aspx\?[^'\"<>\s]+)", re.I)


def get_session() -> requests.Session:
    session = requests.Session()
    # Retry only bounded transient failures. Authorization and throttling
    # responses are left to the caller so the run stops at its checkpoint.
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=2, connect=2, read=2, status=2, backoff_factor=1,
        status_forcelist=(500, 502, 503, 504), respect_retry_after_header=False,
        allowed_methods=frozenset({"GET", "POST"}),
    )))
    session.headers["User-Agent"] = "MedRadar/0.2 public registry index"
    return session


def row_identity(row: dict) -> tuple[str, str, str]:
    detail = row.get("detail_url")
    if not detail:
        match = DETAIL_LINK.search(row.get("raw_html", ""))
        if not match:
            raise ValueError(f"GRLS row {row.get('values', ['?'])[0]} has no public permission identifier")
        detail = urljoin(BASE, match[1].replace("&amp;", "&"))
    target = urlsplit(detail)
    if target.scheme != "https" or target.hostname != urlsplit(BASE).hostname or target.path.casefold() != "/cipermissionmini.aspx":
        raise ValueError("Unexpected GRLS permission link")
    params = parse_qs(target.query)
    try:
        permission = str(UUID(params["CIPermGUID"][0]))
        statement = str(UUID(params["CIStatementGUID"][0]))
    except (KeyError, ValueError, IndexError) as exc:
        raise ValueError("Malformed GRLS public permission identifier") from exc
    url = urljoin(BASE, "CIPermissionMini.aspx") + "?" + urlencode({
        "CIStatementGUID": statement, "CIPermGUID": permission,
    })
    return permission, statement, url


def form_values(form) -> dict:
    values = {}
    for element in form.select("input[name],select[name],textarea[name]"):
        kind = element.get("type", "").casefold()
        if element.has_attr("disabled") or kind in {"submit", "button", "image", "file"}:
            continue
        if kind in {"radio", "checkbox"} and not element.has_attr("checked"):
            continue
        if element.name == "select":
            option = element.find("option", selected=True) or element.find("option")
            value = option.get("value", "") if option else ""
        elif element.name == "textarea":
            value = element.get_text()
        else:
            value = element.get("value", "on" if kind in {"checkbox", "radio"} else "")
        name = element["name"]
        if name in values:
            previous = values[name]
            values[name] = [*previous, value] if isinstance(previous, list) else [previous, value]
        else:
            values[name] = value
    return values


def parse_html(text: str):
    soup = BeautifulSoup(text, "html.parser")
    rows = []
    for row in soup.select("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) != len(COLUMNS) or not cells[0].isdigit():
            continue
        item = {"columns": COLUMNS, "values": cells, "raw_html": str(row)}
        permission, statement, url = row_identity(item)
        rows.append({**item, "permission_guid": permission, "statement_guid": statement, "detail_url": url})
    return rows, soup.find("form")


def rows_from(page: str) -> tuple[list[dict], dict | None]:
    rows, form = parse_html(page)
    return rows, form_values(form) if form else None


def page_number(form, name: str) -> int:
    field = form.select_one(f"input[id$='_{name}']")
    if field is None or not field.get("value", "").isdigit():
        raise ValueError(f"GRLS response is missing verified pager field {name}")
    return int(field["value"])


def page_rows(response: requests.Response) -> tuple[list[dict], object, int, int]:
    response.raise_for_status()
    rows, form = parse_html(response.text)
    if form is None or not rows:
        raise ValueError("GRLS page has no permission rows and pager")
    current = page_number(form, "hfCurrentPage")
    total = page_number(form, "hfTotalPages")
    expected = list(range((current - 1) * PAGE_SIZE + 1, (current - 1) * PAGE_SIZE + len(rows) + 1))
    seen = [int(row["values"][0]) for row in rows]
    if seen != expected or (current < total and len(rows) != PAGE_SIZE):
        raise ValueError(f"GRLS page {current} has incomplete or out-of-order rows")
    if len({row["permission_guid"] for row in rows}) != len(rows):
        raise ValueError(f"GRLS page {current} repeats a permission GUID")
    return rows, form, current, total


def next_response(session, response, form, destination: int, delay: float):
    action = urljoin(response.url, form.get("action") or response.url)
    target = urlsplit(action)
    if target.hostname != urlsplit(BASE).hostname or target.scheme != "https":
        raise ValueError("GRLS pager form action is outside the official registry")
    payload = form_values(form)
    payload.update({"__EVENTTARGET": "PagerButton", "__EVENTARGUMENT": str(destination)})
    time.sleep(delay)
    return session.post(action, data=payload, timeout=(10, 30), headers={"Referer": response.url})


def saved_pages(path: Path) -> dict[int, tuple[int, ...]]:
    pages = {}
    permissions = set()
    if not path.exists():
        return pages
    with path.open(encoding="utf-8") as file:
        for index, line in enumerate(file, start=1):
            row = json.loads(line)
            ordinal = int(row["values"][0])
            permission = UUID(row_identity(row)[0]).int
            if ordinal != index or permission in permissions:
                raise ValueError(f"Existing GRLS staging has a gap or duplicate at row {index}")
            permissions.add(permission)
            pages.setdefault((ordinal - 1) // PAGE_SIZE + 1, []).append(permission)
    return {page: tuple(identifiers) for page, identifiers in pages.items()}


def commit_page(output: Path, rows: list[dict], response, current: int, total: int) -> None:
    checkpoint = output.with_suffix(".checkpoint.json")
    target = urlsplit(response.url)
    query = [(key, value) for key, values in parse_qs(target.query).items() if key != "token" for value in values]
    source_url = urlunsplit((target.scheme, target.netloc, target.path, urlencode(query), ""))
    retrieved = datetime.now(timezone.utc).isoformat()
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            if output.exists():
                os.chmod(temp, output.stat().st_mode & 0o777)
                with output.open("rb") as previous:
                    shutil.copyfileobj(previous, handle)
            for row in rows:
                record = {**row, "source": "minzdrav.trials", "source_url": source_url,
                          "page": current, "retrieved_at": retrieved}
                handle.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, output)
        finally:
            temp.unlink(missing_ok=True)
    # The committed JSONL is authoritative if interrupted before the tracker.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump({"last_page": current, "live_total_pages": total,
                       "next_page": current + 1 if current < total else None,
                       "rows": int(rows[-1]["values"][0]), "updated_at": retrieved}, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, checkpoint)
        finally:
            temp.unlink(missing_ok=True)


def run(max_pages: int = 500, delay: float = 0.6, *, output: Path = OUT) -> dict:
    output.parent.mkdir(parents=True, exist_ok=True)
    with snapshot_lock(output):
        return _collect(max_pages, delay, output)


def _collect(max_pages: int, delay: float, output: Path) -> dict:
    previous = saved_pages(output)
    last_saved = max(previous, default=0)
    existing_guids = set(guid for identifiers in previous.values() for guid in identifiers)
    with get_session() as session:
        first = session.get(URL, timeout=(10, 30))
        first.raise_for_status()
        soup = BeautifulSoup(first.text, "html.parser")
        form = soup.find("form")
        if form is None:
            raise ValueError("GRLS registry returned no search form")
        payload = form_values(form)
        payload.update({
            "ctl00$plate$txtProtocol": PROTOCOL,
            "ctl00$plate$txtRecordOnPageCount": str(PAGE_SIZE),
            "ctl00$plate$bSeek": "Найти",
        })
        time.sleep(delay)
        response = session.post(first.url, data=payload, timeout=(10, 30))
        expected = 1
        new_pages = new_rows = 0
        while True:
            rows, form, current, total = page_rows(response)
            if current != expected or last_saved > total:
                raise ValueError(f"GRLS returned page {current}/{total}; expected {expected}, saved through {last_saved}")
            identifiers = tuple(UUID(row["permission_guid"]).int for row in rows)
            if current in previous:
                if previous[current] != identifiers:
                    raise ValueError(f"GRLS page {current} no longer matches the saved checkpoint; keep the existing staging and collect into a separate file")
            else:
                if existing_guids.intersection(identifiers):
                    raise ValueError(f"GRLS page {current} overlaps existing GUIDs; check whether the live order changed")
                commit_page(output, rows, response, current, total)
                new_pages += 1
                new_rows += len(rows)
                existing_guids.update(identifiers)
                print(f"GRLS saved page {current}/{total}, rows through {rows[-1]['values'][0]}", flush=True)
            if current == total or new_pages == max_pages:
                return {"pages_now": new_pages, "rows_now": new_rows, "last_page": current,
                        "total_pages": total, "staged_rows": len(existing_guids), "staging": str(output)}
            if current < last_saved:
                links = {int(match[1]) for item in form.select("[onclick]")
                         if (match := POSTBACK.search(item["onclick"]))}
                expected = max([current + 1, *(number for number in links if current < number <= last_saved)])
            else:
                expected = current + 1
            response = next_response(session, response, form, expected, delay)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-pages", type=int, default=500, help="Maximum new pages to commit on this run")
    parser.add_argument("--delay", type=float, default=0.6)
    parser.add_argument("--output", type=Path, default=OUT)
    options = parser.parse_args()
    if options.max_pages < 1:
        parser.error("--max-pages must be positive")
    if options.delay < 0:
        parser.error("--delay cannot be negative")
    print(json.dumps(run(options.max_pages, options.delay, output=options.output), ensure_ascii=False))
