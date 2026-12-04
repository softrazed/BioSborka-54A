"""Shared multilingual retrieval layer for studies and molecule dossiers.

The index is deliberately SQLite based for the MVP: exact filters remain
deterministic, while FTS supplies tolerant text retrieval over the same data
used by dossiers and personal monitors.
"""
from __future__ import annotations

import json
import re
import unicodedata

from pipeline import db

PHASES = ("EARLY_PHASE1", "PHASE1", "PHASE2", "PHASE3", "PHASE4", "NA")
GEO_ALIASES = {
    "RU": ("росси", "russia", "russian federation"),
    "US": ("сша", "америк", "united states", "usa"),
    "CN": ("кита", "china"),
    "JP": ("япон", "japan"),
    "EU": ("европ", "europe"),
}
INDICATION_ALIASES = {
    "онколог": ("cancer", "carcinoma", "tumor", "tumour", "neoplasm", "leukemia", "lymphoma", "melanoma", "sarcoma"),
    "рак": ("cancer", "carcinoma", "malignant", "neoplasm"),
    "опухол": ("tumor", "tumour", "neoplasm"),
    "диабет": ("diabetes", "diabetic"),
    "паркинсон": ("parkinson",),
    "альцгеймер": ("alzheimer",),
}
IDENTIFIER = re.compile(r"(?:NCT\d{8}|UMIN\d{9}|JRCT[A-Z]?\d+|CHICTR\d+|[A-Z][A-Z0-9._-]*:[\w.:-]+)", re.IGNORECASE)
STUDY_FIELDS = (
    "nct_id", "title", "phase", "status", "study_type", "sponsor", "conditions",
    "drug_interventions", "enrollment", "why_stopped", "start_date", "completion_date",
    "first_posted", "last_update_posted", "results_first_posted", "retrieved_at",
    "source_name", "registry_id",
)


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    value = value.replace("ё", "е")
    return re.sub(r"[^\w\s-]", " ", value, flags=re.UNICODE)


def _raw_interventions(raw: dict, rec: dict | None = None) -> list[dict]:
    items = (((raw.get("protocolSection") or {}).get("armsInterventionsModule") or {}).get("interventions") or [])
    if items or not rec:
        return items
    return [{"type": "DRUG", "name": value.strip(), "otherNames": []}
            for value in str(rec.get("drug_interventions") or "").split(";") if value.strip()]


def _countries(raw: dict) -> list[dict]:
    locations = (((raw.get("protocolSection") or {}).get("contactsLocationsModule") or {}).get("locations") or [])
    return locations if isinstance(locations, list) else []


def _alias_text(raw: dict, rec: dict) -> str:
    names = []
    for item in _raw_interventions(raw, rec):
        if item.get("type") == "DRUG":
            names += [item.get("name", ""), *(item.get("otherNames") or [])]
    return " ".join(x for x in names if x)


def _terms(query: str) -> list[str]:
    words = [x.strip(".,;:()[]{}") for x in fold(query).split()]
    result = []
    for word in words:
        if len(word) < 2:
            continue
        result.append(word)
        for key, aliases in INDICATION_ALIASES.items():
            if word.startswith(key):
                result.extend(aliases)
    return list(dict.fromkeys(result))


def parse_query(query: str = "", phase: str | None = None,
                geographies: list[str] | None = None,
                start_year: int | None = None, end_year: int | None = None) -> dict:
    text = fold(query)
    phases = [phase] if phase else [p for p in PHASES if re.search(rf"\b{re.escape(p.casefold())}\b", text)]
    for value, patterns in (("PHASE1", (r"фаз[аеы]?\s*i\b", r"phase\s*1", r"\b1\s*фаз")),
                            ("PHASE2", (r"фаз[аеы]?\s*ii\b", r"phase\s*2", r"\b2\s*фаз")),
                            ("PHASE3", (r"фаз[аеы]?\s*iii\b", r"phase\s*3", r"\b3\s*фаз")),
                            ("PHASE4", (r"фаз[аеы]?\s*iv\b", r"phase\s*4", r"\b4\s*фаз"))):
        if any(re.search(pattern, text) for pattern in patterns) and value not in phases:
            phases.append(value)
    countries = list(geographies or [])
    if not countries:
        for code, patterns in GEO_ALIASES.items():
            if any(pattern in text for pattern in patterns):
                countries.append(code)
    years = [int(x) for x in re.findall(r"\b(?:19|20)\d{2}\b", text)]
    return {"text": query, "terms": _terms(query), "phases": phases,
            "geographies": list(dict.fromkeys(countries)),
            "start_year": start_year if start_year is not None else (min(years) if years else None),
            "end_year": end_year if end_year is not None else (max(years) if len(years) > 1 else None)}


def index_study(conn, rec: dict, raw: dict) -> None:
    study_id = rec["nct_id"]
    key = conn.execute("SELECT rowid FROM study_search_keys WHERE study_id = ?", (study_id,)).fetchone()
    cursor = conn.execute("""
        INSERT OR REPLACE INTO study_search(rowid, study_id, title, conditions, interventions, sponsor, aliases)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (key[0] if key else None, study_id, fold(rec.get("title")), fold(rec.get("conditions")),
          fold(rec.get("drug_interventions")), fold(rec.get("sponsor")), fold(_alias_text(raw, rec))))
    if key is None:
        conn.execute("INSERT INTO study_search_keys(rowid, study_id) VALUES (?, ?)", (cursor.lastrowid, study_id))

    from pipeline import normalize
    conn.execute("DELETE FROM study_molecules WHERE study_id=?", (study_id,))
    source_name = rec.get("source_name") or "clinicaltrials.gov"
    for item in _raw_interventions(raw, rec):
        if item.get("type") != "DRUG" or not item.get("name"):
            continue
        entity = normalize.register_alias(item["name"], source=source_name, resolve_external=False, conn=conn)
        if entity["molecule_id"]:
            conn.execute("INSERT OR IGNORE INTO study_molecules(study_id,molecule_id,source_name,raw_name,confidence,status) VALUES(?,?,?,?,?,?)",
                         (rec["nct_id"], entity["molecule_id"], source_name, item["name"],
                          entity["confidence"], entity["status"]))
        for alias in item.get("otherNames") or []:
            conn.execute("INSERT OR IGNORE INTO molecule_aliases(alias,canonical,source,confidence,status) VALUES(?,?,?,?,?)",
                         (str(alias).strip(), entity["canonical"], source_name, .7, "registry_alias"))
    contacts = ((raw.get("protocolSection") or {}).get("contactsLocationsModule") or {})
    if source_name == "clinicaltrials.gov" and isinstance(contacts.get("locations"), list):
        conn.execute("DELETE FROM trial_sites WHERE study_id = ? AND source_name = ?", (study_id, source_name))
    for location in _countries(raw):
        country = str(location.get("country") or "").strip()
        code = country_code(country)
        conn.execute("INSERT OR REPLACE INTO trial_sites(study_id,country_code,country_name,region,city,facility,source_name,raw_json) VALUES(?,?,?,?,?,?,?,?)",
                      (study_id, code or "", country, location.get("state"), location.get("city") or "",
                       location.get("facility") or "", source_name, json.dumps(location, ensure_ascii=False)))


def country_code(country: str) -> str | None:
    value = fold(country)
    for code, patterns in GEO_ALIASES.items():
        if any(pattern in value for pattern in patterns):
            return code
    return "OTHER" if value else None


def rebuild(limit: int | None = None) -> int:
    db.init_db()
    with db.get_conn() as conn:
        return _rebuild_rows(conn, limit)


def _rebuild_rows(conn, limit: int | None = None) -> int:
    count = 0
    for row in conn.execute("SELECT * FROM studies ORDER BY nct_id LIMIT ?", (limit or -1,)):
        index_study(conn, dict(row), json.loads(row["raw_json"]))
        count += 1
    conn.execute("UPDATE registry_read_state SET generation = generation + 1 WHERE id = 1")
    return count


def rebuild_index_schema() -> int:
    """Recreate the small FTS table after the pre-release schema is upgraded."""
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS study_search")
        conn.execute("CREATE VIRTUAL TABLE study_search USING fts5(study_id, title, conditions, interventions, sponsor, aliases)")
        conn.execute("DELETE FROM study_search_keys")
        return _rebuild_rows(conn)


def _fts_query(terms: list[str]) -> str:
    # Prefix matching handles case and common inflection differences. FTS
    # syntax characters are removed before this function is called.
    return " OR ".join(f'"{term.replace(chr(34), "")}"*' for term in terms if term)


def search(query: str = "", *, phase: str | None = None, geographies: list[str] | None = None,
           start_year: int | None = None, end_year: int | None = None,
           limit: int = 50, offset: int = 0, include_diagnostics: bool = False,
           include_raw: bool = True) -> dict:
    plan = parse_query(query, phase, geographies, start_year, end_year)
    terms = plan["terms"]
    params: list = []
    tables = "FROM studies s"
    relevance = "0"
    filters = []
    identifier = query.strip()
    if IDENTIFIER.fullmatch(identifier):
        prefix, separator, suffix = identifier.partition(":")
        if separator or prefix.upper().startswith("NCT"):
            filters.append("s.nct_id = ?")
            if prefix.upper() == "UMIN":
                suffix = suffix.upper()
            elif prefix.upper() == "MINZDRAV":
                suffix = suffix.lower()
            params.append(prefix.upper() + separator + suffix)
        else:
            filters.append("s.registry_id COLLATE NOCASE = ?")
            params.append(identifier)
    elif terms:
        tables = """FROM study_search
            JOIN study_search_keys k ON k.rowid = study_search.rowid
            JOIN studies s INDEXED BY idx_studies_search_meta ON s.nct_id = k.study_id"""
        relevance = "bm25(study_search)"
        filters.append("study_search MATCH ?")
        params.append(_fts_query(terms))
    if plan["phases"]:
        filters.append("(" + " OR ".join("s.phase LIKE ?" for _ in plan["phases"]) + ")")
        params += [f"%{p}%" for p in plan["phases"]]
    if plan["start_year"]:
        filters.append("s.start_date >= ?")
        params.append(str(plan["start_year"]))
    if plan["end_year"]:
        filters.append("s.start_date < ?")
        params.append(str(plan["end_year"] + 1))
    if plan["geographies"]:
        placeholders = ",".join("?" for _ in plan["geographies"])
        filters.append(f"EXISTS (SELECT 1 FROM trial_sites t WHERE t.study_id=s.nct_id AND t.country_code IN ({placeholders}))")
        params += plan["geographies"]
    where = (" WHERE " + " AND ".join(filters)) if filters else ""
    order = "s.last_update_posted DESC, s.nct_id"
    ordered = order if relevance == "0" else "relevance, " + order
    columns = "s.*" if include_raw else ", ".join(f"s.{field}" for field in STUDY_FIELDS)
    page_sql = f"""WITH page AS MATERIALIZED (
        SELECT s.nct_id, {relevance} AS relevance {tables}{where}
        ORDER BY {ordered} LIMIT ? OFFSET ?
    )
    SELECT {columns}, page.relevance FROM page JOIN studies s ON s.nct_id = page.nct_id
    ORDER BY page.relevance, {order}
    """
    with db.read_conn() as conn:
        matched_total = conn.execute(f"SELECT COUNT(*) {tables}{where}", params).fetchone()[0]
        rows = [dict(row) for row in conn.execute(page_sql, [*params, limit, offset]).fetchall()]
        result = {"query": query, "plan": plan, "total": matched_total, "returned": len(rows),
                  "limit": limit, "offset": offset, "results": rows}
        if not include_diagnostics:
            return result
        total, indexed, known_geo = conn.execute("""
            SELECT (SELECT COUNT(*) FROM studies), (SELECT COUNT(*) FROM study_search_keys),
                   (SELECT COUNT(DISTINCT study_id)
                    FROM trial_sites INDEXED BY idx_trial_sites_known_study WHERE country_code != '')
        """).fetchone()
        result["diagnostics"] = {"indexed_studies": indexed, "database_studies": total,
                                  "matched_studies": matched_total, "studies_with_known_geography": known_geo,
                                  "studies_without_known_geography": max(0, total - known_geo),
                                  "terms": terms, "filters": {k: plan[k] for k in ("phases", "geographies", "start_year", "end_year")},
                                  "warnings": (["География отсутствует у части локальных записей; требуется повторная загрузка полных площадок."]
                                               if plan["geographies"] and known_geo < total else [])}
        return result
