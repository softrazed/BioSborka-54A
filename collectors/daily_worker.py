"""Daily incremental collection orchestrator.

Run once with ``python -m collectors.daily_worker``; use Task Scheduler/cron
for daily execution. Source failures are recorded independently so one broken
upstream does not suppress the remaining collections.
"""
from __future__ import annotations

import argparse
import json
import traceback
from datetime import date, timedelta

from collectors.common import LOG, utcnow_iso
from collectors.collect_clinicaltrials import run as collect_trials
from collectors.collect_geography import collect as collect_geography
from collectors.collect_openfda import run as collect_fda
from collectors.collect_public_data import collect as collect_public_data
from collectors.source_catalog import collect as collect_source_catalog
from collectors.import_registry import import_pending
from pipeline import db
from pipeline import monitoring
from pipeline import normalize, search
from pipeline.analog_prices import refresh_featured_prices


def run(days: int = 7, tag: str | None = None, max_pages: int = 1000) -> dict:
    db.init_db()
    tag = tag or date.today().isoformat()
    since = (date.today() - timedelta(days=days)).isoformat()
    jobs = [
        ("clinicaltrials.gov", lambda: collect_trials("incremental", tag, since, max_pages, 500, False)),
        ("openfda.drugsfda", lambda: collect_fda(since, 5, 99, tag, False)),
        ("geography.ctgov", collect_geography),
        ("pubmed.europepmc", lambda: collect_public_data(tag)),
        ("official.source_catalog", collect_source_catalog),
        ("registry.imports", import_pending),
        ("molecule.normalize", normalize.normalize_all),
        ("search.rebuild", search.rebuild),
        ("prices.minzdrav", refresh_featured_prices),
    ]
    outcomes = []
    for source, job in jobs:
        started = utcnow_iso()
        try:
            result = job()
            outcome = {"source": source, "status": "completed", "details": result or {}}
            LOG.info("Worker source %s completed", source)
        except Exception as exc:  # continue collecting other independent sources
            outcome = {"source": source, "status": "failed", "details": {"error": str(exc)}}
            LOG.exception("Worker source %s failed", source)
        outcomes.append(outcome)
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO source_runs (source,snapshot_tag,started_at,completed_at,records_read,records_saved,events_saved,status,details) VALUES (?,?,?,?,?,?,?,?,?)",
                (source, tag, started, utcnow_iso(), 0, 0, 0, outcome["status"],
                 json.dumps(outcome["details"], ensure_ascii=False)),
            )
    try:
        monitor_result = monitoring.run_all()
        outcomes.append({"source": "personal.monitors", "status": "completed", "details": monitor_result})
    except Exception as exc:
        outcomes.append({"source": "personal.monitors", "status": "failed", "details": {"error": str(exc)}})
        LOG.exception("Personal monitors failed")
    summary = {"tag": tag, "since": since, "status": "completed" if all(x["status"] == "completed" for x in outcomes) else "partial", "sources": outcomes}
    LOG.info("Daily worker result: %s", json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Ежедневный сбор открытых клинических и библиографических данных")
    parser.add_argument("--days", type=int, default=7, help="окно перекрытия для повторного сбора")
    parser.add_argument("--tag", default=None)
    parser.add_argument("--max-pages", type=int, default=1000)
    args = parser.parse_args()
    run(args.days, args.tag, args.max_pages)


if __name__ == "__main__":
    main()