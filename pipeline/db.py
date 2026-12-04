"""SQLite-хранилище радара.

Дизайн под требования кейса Изварино:
- ТРИ даты раздельно: event_date (дата события), published_at (дата публикации
  реестром), retrieved_at (дата загрузки нами).
- Сырой JSON каждого исследования сохраняется целиком: всё, что не распарсили
  сегодня, можно достать завтра без повторного запроса.
- Кэш LLM-вызовов и кэш нормализации названий — чтобы пересчёт был
  воспроизводимым и бесплатным при повторных прогонах.
"""
import json
import hashlib
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("RADAR_DB", os.path.join(REPO_ROOT, "data", "radar.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS studies (
  nct_id               TEXT PRIMARY KEY,
  title                TEXT,
  phase                TEXT,          -- 'PHASE1' / 'PHASE2' / 'PHASE1+PHASE2'
  status               TEXT,
  study_type           TEXT,
  sponsor              TEXT,
  conditions           TEXT,          -- показания, '; '-разделённые
  drug_interventions   TEXT,          -- только DRUG-вмешательства, '; '
  enrollment           INTEGER,
  why_stopped          TEXT,
  start_date           TEXT,
  completion_date      TEXT,
  first_posted         TEXT,          -- дата первой публикации записи в реестре
  last_update_posted   TEXT,
  results_first_posted TEXT,
  retrieved_at         TEXT NOT NULL, -- дата загрузки нами (требование кейса)
  raw_json             TEXT NOT NULL, -- сырой ответ реестра целиком
  source_name          TEXT NOT NULL DEFAULT 'clinicaltrials.gov',
  registry_id          TEXT
);

CREATE TABLE IF NOT EXISTS events (
  nct_id       TEXT NOT NULL,
  event_type   TEXT NOT NULL,   -- study_registered / study_started / study_planned / results_posted / study_stopped / registry_updated
  event_date   TEXT,            -- когда случилось событие
  published_at TEXT,            -- когда реестр это опубликовал
  retrieved_at TEXT NOT NULL,   -- когда мы загрузили (наш штамп)
  description  TEXT,
  UNIQUE (nct_id, event_type, event_date)
);

CREATE INDEX IF NOT EXISTS idx_events_date ON events (event_date);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (event_type);
CREATE INDEX IF NOT EXISTS idx_studies_phase ON studies (phase);
CREATE INDEX IF NOT EXISTS idx_studies_recent ON studies (last_update_posted DESC, nct_id);
CREATE INDEX IF NOT EXISTS idx_studies_search_meta ON studies
  (nct_id, phase, start_date, last_update_posted, status, results_first_posted, enrollment, drug_interventions);

CREATE TABLE IF NOT EXISTS llm_cache (
  cache_key  TEXT PRIMARY KEY,  -- sha256(модель + промпт + вход)
  response   TEXT NOT NULL,     -- JSON-ответ LLM
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS norm_cache (
  name        TEXT PRIMARY KEY, -- исходное название препарата
  rxnorm_cui  TEXT,             -- канонический ID RxNorm (уровень-1 дедупликации)
  pubchem_cid TEXT,             -- ID PubChem
  checked_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS molecule_aliases (
  alias      TEXT PRIMARY KEY,  -- любое название/код разработки
  canonical  TEXT,              -- каноническое название молекулы
  rxnorm_cui TEXT,
  pubchem_cid TEXT,
  source     TEXT,
  confidence REAL NOT NULL DEFAULT 0,
  status     TEXT NOT NULL DEFAULT 'unverified'
);

CREATE TABLE IF NOT EXISTS molecules (
  molecule_id TEXT PRIMARY KEY,
  canonical_name TEXT NOT NULL,
  rxnorm_cui TEXT,
  pubchem_cid TEXT,
  status TEXT NOT NULL DEFAULT 'unverified',
  confidence REAL NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS study_molecules (
  study_id TEXT NOT NULL REFERENCES studies(nct_id) ON DELETE CASCADE,
  molecule_id TEXT NOT NULL REFERENCES molecules(molecule_id) ON DELETE CASCADE,
  source_name TEXT,
  raw_name TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'unverified',
  PRIMARY KEY (study_id, molecule_id, raw_name)
);

CREATE TABLE IF NOT EXISTS trial_sites (
  study_id TEXT NOT NULL REFERENCES studies(nct_id) ON DELETE CASCADE,
  country_code TEXT,
  country_name TEXT,
  region TEXT,
  city TEXT,
  facility TEXT,
  source_name TEXT NOT NULL,
  raw_json TEXT,
  PRIMARY KEY (study_id, country_code, country_name, city, facility, source_name)
);
CREATE INDEX IF NOT EXISTS idx_trial_sites_known_study ON trial_sites(study_id) WHERE country_code != '';

CREATE TABLE IF NOT EXISTS source_status (
  source TEXT PRIMARY KEY,
  region TEXT,
  kind TEXT,
  access_status TEXT NOT NULL,
  last_attempt_at TEXT,
  last_success_at TEXT,
  record_count INTEGER NOT NULL DEFAULT 0,
  message TEXT,
  url TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS study_search USING fts5(
  study_id, title, conditions, interventions, sponsor, aliases
);

CREATE TABLE IF NOT EXISTS study_search_keys (
  rowid INTEGER PRIMARY KEY,
  study_id TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS registry_read_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  generation INTEGER NOT NULL DEFAULT 0,
  fts_keys_ready INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO registry_read_state(id) VALUES (1);

CREATE TRIGGER IF NOT EXISTS radar_studies_insert AFTER INSERT ON studies BEGIN
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS radar_studies_update AFTER UPDATE ON studies BEGIN
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS radar_studies_delete AFTER DELETE ON studies BEGIN
  DELETE FROM study_search WHERE rowid = (SELECT rowid FROM study_search_keys WHERE study_id = OLD.nct_id);
  DELETE FROM study_search_keys WHERE study_id = OLD.nct_id;
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS radar_sites_insert AFTER INSERT ON trial_sites BEGIN
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS radar_sites_update AFTER UPDATE ON trial_sites BEGIN
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS radar_sites_delete AFTER DELETE ON trial_sites BEGIN
  UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1;
END;

CREATE TABLE IF NOT EXISTS study_versions (
  nct_id TEXT NOT NULL,
  retrieved_at TEXT NOT NULL,
  snapshot_tag TEXT,
  content_hash TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  PRIMARY KEY (nct_id, content_hash)
);

CREATE TABLE IF NOT EXISTS source_runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  snapshot_tag TEXT NOT NULL,
  started_at TEXT NOT NULL,
  completed_at TEXT NOT NULL,
  records_read INTEGER NOT NULL DEFAULT 0,
  records_saved INTEGER NOT NULL DEFAULT 0,
  events_saved INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  details TEXT
);

CREATE TABLE IF NOT EXISTS manual_evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_type TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  field TEXT NOT NULL,
  value TEXT,
  source_name TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source_date TEXT,
  excerpt TEXT,
  reviewed_by TEXT,
  reviewed_at TEXT,
  status TEXT NOT NULL DEFAULT 'unreviewed',
  UNIQUE (entity_type, entity_id, field, source_url, source_date)
);
CREATE INDEX IF NOT EXISTS idx_manual_evidence_entity ON manual_evidence(entity_type, entity_id);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  access_token TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  login TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  email TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_monitors (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  molecule_query TEXT,
  phases_json TEXT NOT NULL,
  geographies_json TEXT NOT NULL,
  start_year INTEGER,
  end_year INTEGER,
  price_rub REAL NOT NULL,
  cohort_size INTEGER NOT NULL,
  access_share REAL NOT NULL,
  prescription_share REAL NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  last_run_at TEXT,
  query_plan_json TEXT,
  UNIQUE(user_id, name)
);
CREATE INDEX IF NOT EXISTS idx_user_monitors_user ON user_monitors(user_id);

CREATE TABLE IF NOT EXISTS monitor_matches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  monitor_id TEXT NOT NULL REFERENCES user_monitors(id) ON DELETE CASCADE,
  nct_id TEXT NOT NULL REFERENCES studies(nct_id) ON DELETE CASCADE,
  matched_at TEXT NOT NULL,
  score REAL NOT NULL,
  reason TEXT NOT NULL,
  is_new INTEGER NOT NULL DEFAULT 1,
  UNIQUE(monitor_id, nct_id)
);
CREATE INDEX IF NOT EXISTS idx_monitor_matches_monitor ON monitor_matches(monitor_id, matched_at);

CREATE TABLE IF NOT EXISTS user_notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  monitor_id TEXT REFERENCES user_monitors(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  unread INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_user_notifications_user ON user_notifications(user_id, created_at);
"""


@contextmanager
def get_conn():
    """Соединение с SQLite (WAL). Коммит автоматически при выходе без ошибки."""
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


@contextmanager
def read_conn():
    """Open a read-only connection with one consistent snapshot for its queries."""
    uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def registry_revision() -> tuple[str, int, int]:
    path = Path(DB_PATH).resolve()
    inode = path.stat().st_ino
    with read_conn() as conn:
        generation = conn.execute("SELECT generation FROM registry_read_state WHERE id = 1").fetchone()[0]
    return str(path), inode, generation


def _initialize_fts_keys(conn: sqlite3.Connection) -> None:
    ready = conn.execute("SELECT fts_keys_ready FROM registry_read_state WHERE id = 1").fetchone()[0]
    if ready:
        return
    from pipeline import search

    conn.execute("""
        INSERT INTO study_search_keys(rowid, study_id)
        SELECT MAX(f.rowid), f.study_id
        FROM study_search f JOIN studies s ON s.nct_id = f.study_id
        GROUP BY f.study_id
    """)
    if conn.execute("SELECT COUNT(*) FROM study_search").fetchone()[0] != conn.execute(
        "SELECT COUNT(*) FROM study_search_keys"
    ).fetchone()[0]:
        conn.execute("DELETE FROM study_search WHERE rowid NOT IN (SELECT rowid FROM study_search_keys)")
    for row in conn.execute("""
        SELECT s.* FROM studies s
        WHERE NOT EXISTS (SELECT 1 FROM study_search_keys k WHERE k.study_id = s.nct_id)
    """):
        search.index_study(conn, dict(row), json.loads(row["raw_json"]))
    conn.execute("UPDATE registry_read_state SET fts_keys_ready = 1, generation = generation + 1 WHERE id = 1")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        # Add authentication fields to databases created by the earlier profile-only MVP.
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "login" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN login TEXT")
        if "password_hash" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_login ON users(login) WHERE login IS NOT NULL")
        monitor_columns = {row["name"] for row in conn.execute("PRAGMA table_info(user_monitors)").fetchall()}
        if "query_plan_json" not in monitor_columns:
            conn.execute("ALTER TABLE user_monitors ADD COLUMN query_plan_json TEXT")
        study_columns = {row["name"] for row in conn.execute("PRAGMA table_info(studies)").fetchall()}
        if "source_name" not in study_columns:
            conn.execute("ALTER TABLE studies ADD COLUMN source_name TEXT NOT NULL DEFAULT 'clinicaltrials.gov'")
        if "registry_id" not in study_columns:
            conn.execute("ALTER TABLE studies ADD COLUMN registry_id TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_studies_registry_id ON studies(registry_id COLLATE NOCASE)")
        alias_columns = {row["name"] for row in conn.execute("PRAGMA table_info(molecule_aliases)").fetchall()}
        for column, definition in (("source", "TEXT"), ("confidence", "REAL NOT NULL DEFAULT 0"),
                                   ("status", "TEXT NOT NULL DEFAULT 'unverified'")):
            if column not in alias_columns:
                conn.execute(f"ALTER TABLE molecule_aliases ADD COLUMN {column} {definition}")
        _initialize_fts_keys(conn)
        rows = conn.execute("SELECT nct_id, retrieved_at, raw_json FROM studies")
        conn.executemany(
            "INSERT OR IGNORE INTO study_versions (nct_id, retrieved_at, snapshot_tag, content_hash, raw_json) VALUES (?,?,?,?,?)",
            ((r["nct_id"], r["retrieved_at"], (r["retrieved_at"] or "")[:10],
              hashlib.sha256(r["raw_json"].encode("utf-8")).hexdigest(), r["raw_json"])
             for r in rows),
        )


def query(sql: str, params: list | None = None) -> list[dict]:
    """SELECT → список словарей (для API и UI)."""
    with read_conn() as conn:
        rows = conn.execute(sql, params or []).fetchall()
        return [dict(r) for r in rows]


def upsert_study(conn: sqlite3.Connection, rec: dict) -> None:
    conn.execute(
        """
        INSERT INTO studies (
          nct_id, title, phase, status, study_type, sponsor, conditions,
          drug_interventions, enrollment, why_stopped, start_date,
          completion_date, first_posted, last_update_posted,
          results_first_posted, retrieved_at, raw_json, source_name, registry_id
        ) VALUES (
          :nct_id, :title, :phase, :status, :study_type, :sponsor, :conditions,
          :drug_interventions, :enrollment, :why_stopped, :start_date,
          :completion_date, :first_posted, :last_update_posted,
          :results_first_posted, :retrieved_at, :raw_json, :source_name, :registry_id
        )
        ON CONFLICT (nct_id) DO UPDATE SET
          title=excluded.title, phase=excluded.phase, status=excluded.status,
          study_type=excluded.study_type, sponsor=excluded.sponsor,
          conditions=excluded.conditions,
          drug_interventions=excluded.drug_interventions,
          enrollment=excluded.enrollment, why_stopped=excluded.why_stopped,
          start_date=excluded.start_date,
          completion_date=excluded.completion_date,
          first_posted=excluded.first_posted,
          last_update_posted=excluded.last_update_posted,
          results_first_posted=excluded.results_first_posted,
          retrieved_at=excluded.retrieved_at, raw_json=excluded.raw_json,
          source_name=excluded.source_name, registry_id=excluded.registry_id
        """,
        {**rec, "source_name": rec.get("source_name", "clinicaltrials.gov"),
         "registry_id": rec.get("registry_id", rec.get("nct_id"))},
    )
    # Keep the retrieval index in the same transaction as the source record.
    # Import locally to avoid a db <-> search import cycle during startup.
    from pipeline import search
    indexed_rec = {**rec, "source_name": rec.get("source_name", "clinicaltrials.gov"),
                   "registry_id": rec.get("registry_id", rec.get("nct_id"))}
    search.index_study(conn, indexed_rec, json.loads(rec["raw_json"]))


def insert_event(conn: sqlite3.Connection, ev: dict) -> bool:
    """Событие уникально по (nct_id, event_type, event_date) — повторы не растят результаты."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO events
          (nct_id, event_type, event_date, published_at, retrieved_at, description)
        VALUES
          (:nct_id, :event_type, :event_date, :published_at, :retrieved_at, :description)
        """,
        ev,
    )
    return cur.rowcount > 0


# ---------- кэши (LLM и нормализация) ----------

def cache_get(key: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT response FROM llm_cache WHERE cache_key=?", (key,)
        ).fetchone()
        return row["response"] if row else None


def cache_set(key: str, response: str) -> None:
    from collectors.common import utcnow_iso
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO llm_cache (cache_key, response, created_at) VALUES (?,?,?)",
            (key, response, utcnow_iso()),
        )


def counts() -> dict:
    with read_conn() as conn:
        studies = conn.execute("SELECT COUNT(*) c FROM studies").fetchone()["c"]
        events = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        cached = conn.execute("SELECT COUNT(*) c FROM llm_cache").fetchone()["c"]
        return {"studies": studies, "events": events, "llm_cached": cached}


def raw_json_field(conn: sqlite3.Connection, nct_id: str) -> dict:
    row = conn.execute("SELECT raw_json FROM studies WHERE nct_id=?", (nct_id,)).fetchone()
    return json.loads(row["raw_json"]) if row else {}


def init_db_for_path(path: str) -> None:
    """Initialize an explicit database path (useful for isolated tests)."""
    global DB_PATH
    previous = DB_PATH
    try:
        DB_PATH = path
        init_db()
    finally:
        DB_PATH = previous
