"""Measure Radar endpoints in-process using a consistent database snapshot."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from unittest.mock import patch

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("database", type=Path)
parser.add_argument("--repo", type=Path, default=Path.cwd())
parser.add_argument("--runs", type=int, default=7)
parser.add_argument("--concurrent", action="store_true")
args = parser.parse_args()
if not args.database.is_file() or args.runs < 1:
    parser.error("Provide an existing snapshot and a positive run count")
if args.concurrent and args.database.resolve() == (args.repo / "data/radar.db").resolve():
    parser.error("The concurrent writer requires a separate snapshot")
sys.path.insert(0, str(args.repo.resolve()))
os.environ["RADAR_DB"] = str(args.database.resolve())
os.environ["LLM_BASE_URL"] = "https://offline.invalid/v1"
os.environ["LLM_API_KEY"] = "performance-test"

from api import main
from pipeline import db, llm_extract, search
from fastapi.encoders import jsonable_encoder

# Do not call an external provider or send registry records during a benchmark.
clock = threading.local()

def offline(*_args, **_kwargs):
    time.sleep(0.75)
    raise llm_extract.requests.ConnectionError("simulated offline provider")

# Count SQLite connection/execute/fetch time independent of serialization.
original_connect = sqlite3.connect

class TimedCursor(sqlite3.Cursor):
    def execute(self, *args, **kwargs):
        return measure_sql(super().execute, *args, **kwargs)

    def fetchone(self):
        return measure_sql(super().fetchone)

    def fetchall(self):
        return measure_sql(super().fetchall)

    def __next__(self):
        return measure_sql(super().__next__)

class TimedConnection(sqlite3.Connection):
    def execute(self, *args, **kwargs):
        return self.cursor(factory=TimedCursor).execute(*args, **kwargs)

def measure_sql(operation, *args, **kwargs):
    elapsed = getattr(clock, 'sql', None)
    if elapsed is None:
        return operation(*args, **kwargs)
    started = time.perf_counter()
    try:
        return operation(*args, **kwargs)
    finally:
        elapsed[0] += time.perf_counter() - started

def connect(*args, **kwargs):
    kwargs.setdefault('factory', TimedConnection)
    return measure_sql(original_connect, *args, **kwargs)

study_id = "NCT03899155"
supports_offset = "offset" in inspect.signature(main.search_studies).parameters

def study_search(q, phase=None, country=None, start_year=None, offset=0):
    options = dict(q=q, phase=phase, geography=country, start_year=start_year, end_year=None,
                   limit=20 if supports_offset or not offset else offset + 20)
    if supports_offset:
        options["offset"] = offset
    if "diagnostics" in inspect.signature(main.search_studies).parameters:
        options["diagnostics"] = True
    result = main.search_studies(**options)
    if offset and not supports_offset:
        result["results"] = result["results"][offset:]
    return result

scenarios = {
    "fts": lambda: study_search("rucaparib"),
    "filtered": lambda: study_search("oncology cancer", "PHASE2", ["US"], 2020),
    "browse_page_2": lambda: study_search("", offset=20),
    "study_sites": lambda: (main.study(study_id), db.query("SELECT * FROM trial_sites WHERE study_id=?", [study_id])),
    "dossier": lambda: main.full_dossier(study_id),
    "top10": lambda: main.featured_candidates(limit=10),
}

def quantile(values, q):
    values = sorted(values)
    return round(values[max(0, math.ceil(len(values) * q) - 1)], 3) if values else None

def measure_call(fn):
    clock.sql = [0.0]
    started = time.perf_counter()
    result = fn()
    elapsed = time.perf_counter() - started
    sql = clock.sql[0]
    clock.sql = None
    started = time.perf_counter()
    body = json.dumps(jsonable_encoder(result), ensure_ascii=False).encode()
    return (elapsed * 1_000, sql * 1_000, (time.perf_counter() - started) * 1_000, len(body))

def summarize(samples, errors):
    return {"runs": len(samples) + len(errors), "successful": len(samples), "errors": errors,
            "p50_ms": quantile([r[0] for r in samples], .50), "p95_ms": quantile([r[0] for r in samples], .95),
            "sqlite_p50_ms": quantile([r[1] for r in samples], .50),
            "encode_p50_ms": quantile([r[2] for r in samples], .50),
            "response_bytes": max((r[3] for r in samples), default=None)}

with patch.object(llm_extract.requests, 'post', offline):
    if args.concurrent:
        def simulate_user(_index):
            gate.wait(timeout=10)
            start = time.perf_counter()
            timings = [measure_call(fn) for fn in (scenarios['filtered'], scenarios['dossier'], scenarios['top10'])]
            return ((time.perf_counter() - start) * 1000, sum(row[1] for row in timings),
                    sum(row[2] for row in timings), sum(row[3] for row in timings))
        for mode in ('readers', 'readers_with_writer'):
            gate = threading.Barrier(10)
            stop = threading.Event()
            ready = threading.Event()
            commits = []
            error = []
            def writer():
                try:
                    with db.get_conn() as conn:
                        conn.execute("CREATE TABLE IF NOT EXISTS perf_write_probe(n INTEGER)")
                        conn.commit()
                        for i in range(500):
                            conn.execute("INSERT INTO perf_write_probe VALUES (?)", [i])
                            ready.set()
                            time.sleep(.025)
                            conn.commit()
                            commits.append(i)
                            if stop.is_set():
                                break
                except Exception as exc:
                    error.append(f"writer: {exc}")
                    ready.set()
            cache_clear = getattr(main, 'clear_read_caches', None)
            if cache_clear is not None:
                cache_clear()
            if mode.endswith('writer'):
                worker = threading.Thread(target=writer)
                worker.start()
                ready.wait(30)
            samples = []
            with patch.object(sqlite3, 'connect', connect), ThreadPoolExecutor(max_workers=10) as pool:
                futures = [pool.submit(simulate_user, i) for i in range(10)]
                for future in futures:
                    try:
                        samples.append(future.result(timeout=90))
                    except Exception as exc:
                        error.append(repr(exc))
            stop.set()
            if mode.endswith('writer'):
                worker.join()
            print(json.dumps({"scenario": mode, "writer_commits": len(commits), **summarize(samples, error)}), flush=True)
    else:
        with patch.object(sqlite3, 'connect', connect):
            for name, fn in scenarios.items():
                samples = {"cold": [], "warm": []}
                errors = {"cold": [], "warm": []}
                for _ in range(args.runs):
                    cache_clear = getattr(main, 'clear_read_caches', None)
                    if cache_clear is not None:
                        cache_clear()
                    for mode in samples:
                        try:
                            samples[mode].append(measure_call(fn))
                        except Exception as exc:
                            errors[mode].append(repr(exc))
                for mode in samples:
                    print(json.dumps({"scenario": name, "app_cache": mode, **summarize(samples[mode], errors[mode])}), flush=True)
