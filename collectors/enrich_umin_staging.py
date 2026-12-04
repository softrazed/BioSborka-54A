"""Resume official UMIN detail downloads without re-fetching saved cards."""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from collectors.collect_umin import BASE, enrich_detail
from collectors.staging import snapshot_lock

STAGING = Path(__file__).resolve().parents[1] / "data" / "snapshots" / "2026-12-02"
SOURCE = STAGING / "umin.jsonl"
TARGET = STAGING / "umin_enriched.jsonl"


def rows_from_jsonl(path: Path):
    with path.open(encoding="utf-8") as file:
        for line in file:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                # A stopped append may leave an incomplete final record. Keep it
                # for inspection and continue with the last complete card.
                continue
            if isinstance(row, dict):
                yield row


def is_full_card(row: dict) -> bool:
    return bool(row.get("raw_detail_html") and row.get("detail_text") and not row.get("detail_error"))


def append_record(path: Path, record: dict) -> None:
    with path.open("a+b") as output:
        if output.tell() and output.seek(-1, os.SEEK_END) >= 0 and output.read(1) != b"\n":
            output.write(b"\n")
        output.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
        output.flush()
        os.fsync(output.fileno())


def run(limit: int | None = None, delay: float = 0.5, *, source: Path = SOURCE, target: Path = TARGET) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    with snapshot_lock(target):
        return _collect(limit, delay, source, target)


def _collect(limit: int | None, delay: float, source: Path, target: Path) -> dict:
    staged = {row["registry_id"]: row for row in rows_from_jsonl(source)}
    done = {
        row["registry_id"] for row in rows_from_jsonl(target)
        if row.get("registry_id") in staged and is_full_card(row)
    } if target.exists() else set()
    error_path = target.with_suffix(".errors.jsonl")
    successes = errors = consecutive_errors = attempted = 0
    stopped = None
    with requests.Session() as session:
        session.headers["User-Agent"] = "MedRadar/0.2 public registry index"
        session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=2, connect=2, read=2, status=2, backoff_factor=1,
            status_forcelist=(500, 502, 503, 504), respect_retry_after_header=False,
        )))
        for identifier, record in staged.items():
            if identifier in done:
                continue
            if limit is not None and attempted >= limit:
                break
            if attempted:
                time.sleep(delay)
            attempted += 1
            receipt = record.get("recptno", "")
            try:
                if not re.fullmatch(r"R\d+", receipt):
                    raise ValueError(f"Invalid UMIN receipt number for {identifier}")
                card = enrich_detail(session, {
                    **record, "detail_url": f"{BASE}ctr_e/ctr_view.cgi?recptno={receipt}",
                })
            except (requests.RequestException, ValueError) as exc:
                errors += 1
                consecutive_errors += 1
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
                append_record(error_path, {
                    "registry_id": identifier, "http_status": status, "error": str(exc)[:400],
                    "attempted_at": datetime.now(timezone.utc).isoformat(),
                })
                if status in {401, 403, 429} or consecutive_errors >= 5:
                    stopped = f"HTTP {status}" if status in {401, 403, 429} else "5 consecutive failures"
                    break
            else:
                append_record(target, card)
                done.add(identifier)
                successes += 1
                consecutive_errors = 0
                if successes % 100 == 0:
                    print(f"UMIN full cards: {len(done)}/{len(staged)}", flush=True)
    return {
        "attempted": attempted, "enriched_now": successes, "detail_errors": errors,
        "enriched_total": len(done), "remaining": len(staged) - len(done),
        "stopped": stopped, "target": str(target),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--target", type=Path, default=TARGET)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--delay", type=float, default=0.5)
    options = parser.parse_args()
    if options.limit is not None and options.limit < 1:
        parser.error("--limit must be positive")
    if options.delay < 0:
        parser.error("--delay cannot be negative")
    print(json.dumps(run(options.limit, options.delay, source=options.source, target=options.target), ensure_ascii=False))
