"""Personal monitors run against the local radar database after collection."""
from __future__ import annotations

import json
import os
import smtplib
import uuid
import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from email.message import EmailMessage

from pipeline import db, economics, score, search

MAX_MONITORS = 5
ALLOWED_PHASES = {"EARLY_PHASE1", "PHASE1", "PHASE2", "PHASE3", "PHASE4", "NA"}
ALLOWED_GEOS = {"RU", "US", "CN", "JP", "EU", "OTHER"}
EUROPE = {"Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czechia", "Denmark", "Estonia",
          "Finland", "France", "Germany", "Greece", "Hungary", "Ireland", "Italy", "Latvia", "Lithuania",
          "Luxembourg", "Malta", "Netherlands", "Poland", "Portugal", "Romania", "Slovakia", "Slovenia",
           "Spain", "Sweden", "Norway", "Switzerland", "United Kingdom"}

# Small deterministic vocabulary for common Russian indication queries. It is
# intentionally explicit: monitoring must remain useful when the local source
# records are in English and the LLM is unavailable.
QUERY_ALIASES = {
    "онкология": ("cancer", "carcinoma", "tumor", "tumour", "neoplasm", "leukemia", "lymphoma", "melanoma", "sarcoma"),
    "онкологический": ("cancer", "carcinoma", "tumor", "tumour", "neoplasm"),
    "рак": ("cancer", "carcinoma", "malignant", "neoplasm"),
    "опухоль": ("tumor", "tumour", "neoplasm"),
    "диабет": ("diabetes", "diabetic"),
    "паркинсон": ("parkinson",),
    "альцгеймер": ("alzheimer",),
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _password_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 260_000).hex()
    return f"pbkdf2_sha256$260000${salt}${digest}"


def _password_matches(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256": return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def create_user(name: str, login: str, password: str, email: str = "") -> dict:
    user_id, token = str(uuid.uuid4()), uuid.uuid4().hex + uuid.uuid4().hex
    with db.get_conn() as conn:
        conn.execute("INSERT INTO users(id,access_token,name,login,password_hash,email,created_at) VALUES(?,?,?,?,?,?,?)",
                     (user_id, token, name.strip(), login.strip().casefold(), _password_hash(password), email.strip().casefold(), now()))
    return {"id": user_id, "access_token": token, "name": name.strip(), "login": login.strip().casefold(), "email": email.strip().casefold()}


def authenticate(login: str, password: str) -> dict | None:
    rows = db.query("SELECT id,access_token,name,login,email,password_hash FROM users WHERE login=?", [login.strip().casefold()])
    if not rows or not _password_matches(password, rows[0].get("password_hash")): return None
    user = rows[0]
    user.pop("password_hash", None)
    return user


def user_by_token(token: str) -> dict | None:
    rows = db.query("SELECT id,name,login,email,created_at FROM users WHERE access_token=?", [token])
    return rows[0] if rows else None


def revoke_session(token: str) -> bool:
    replacement = secrets.token_hex(32)
    with db.get_conn() as conn:
        cursor = conn.execute("UPDATE users SET access_token=? WHERE access_token=?", (replacement, token))
        return bool(cursor.rowcount)


def _decode_monitor(row: dict) -> dict:
    row = dict(row)
    row["phases"] = json.loads(row.pop("phases_json"))
    row["geographies"] = json.loads(row.pop("geographies_json"))
    row["active"] = bool(row["active"])
    row["query_plan"] = json.loads(row.pop("query_plan_json") or "{}")
    return row


def list_monitors(user_id: str) -> list[dict]:
    rows = db.query("""SELECT m.*,
        (SELECT COUNT(*) FROM monitor_matches x WHERE x.monitor_id=m.id) match_count,
        (SELECT COUNT(*) FROM monitor_matches x WHERE x.monitor_id=m.id AND x.is_new=1) new_count
        FROM user_monitors m WHERE user_id=? ORDER BY created_at DESC""", [user_id])
    return [_decode_monitor(row) for row in rows]


def save_monitor(user_id: str, payload: dict, monitor_id: str | None = None) -> dict:
    phases = [x for x in payload.get("phases", []) if x in ALLOWED_PHASES]
    geos = [x for x in payload.get("geographies", []) if x in ALLOWED_GEOS]
    if not phases:
        raise ValueError("Выберите хотя бы одну фазу")
    if not geos:
        raise ValueError("Выберите хотя бы одну географию")
    if payload.get("start_year") and payload.get("end_year") and payload["start_year"] > payload["end_year"]:
        raise ValueError("Начальный год не может быть позже конечного")
    with db.get_conn() as conn:
        if monitor_id:
            owned = conn.execute("SELECT id FROM user_monitors WHERE id=? AND user_id=?", (monitor_id, user_id)).fetchone()
            if not owned:
                raise KeyError("Мониторинг не найден")
        else:
            count = conn.execute("SELECT COUNT(*) c FROM user_monitors WHERE user_id=?", (user_id,)).fetchone()["c"]
            if count >= MAX_MONITORS:
                raise OverflowError("Можно создать не более пяти мониторингов")
            monitor_id = str(uuid.uuid4())
        query_plan = search.parse_query(payload.get("molecule_query") or "", geographies=geos,
                                        start_year=payload.get("start_year"), end_year=payload.get("end_year"))
        query_plan["phases"] = phases
        values = (payload["name"].strip(), (payload.get("molecule_query") or "").strip(), json.dumps(phases),
                   json.dumps(geos), payload.get("start_year"), payload.get("end_year"), payload["price_rub"],
                   payload["cohort_size"], payload["access_share"], payload["prescription_share"],
                  1 if payload.get("active", True) else 0, json.dumps(query_plan, ensure_ascii=False))
        if conn.execute("SELECT 1 FROM user_monitors WHERE id=?", (monitor_id,)).fetchone():
            conn.execute("""UPDATE user_monitors SET name=?,molecule_query=?,phases_json=?,geographies_json=?,
                start_year=?,end_year=?,price_rub=?,cohort_size=?,access_share=?,prescription_share=?,active=?,query_plan_json=?
                WHERE id=? AND user_id=?""", values + (monitor_id, user_id))
        else:
            conn.execute("""INSERT INTO user_monitors(id,user_id,name,molecule_query,phases_json,geographies_json,
                start_year,end_year,price_rub,cohort_size,access_share,prescription_share,active,query_plan_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (monitor_id, user_id) + values + (now(),))
    return next(x for x in list_monitors(user_id) if x["id"] == monitor_id)


def delete_monitor(user_id: str, monitor_id: str) -> bool:
    with db.get_conn() as conn:
        return conn.execute("DELETE FROM user_monitors WHERE id=? AND user_id=?", (monitor_id, user_id)).rowcount > 0


def _geographies(raw: dict, study_id: str | None = None) -> set[str]:
    locations = ((raw.get("protocolSection", {}).get("contactsLocationsModule", {}) or {}).get("locations", []))
    countries = {str(item.get("country") or "").strip().casefold() for item in locations}
    result = set()
    if countries & {"russian federation", "russia", "россия"}: result.add("RU")
    if countries & {"united states", "united states of america", "usa", "us", "сша"}: result.add("US")
    if countries & {"china", "китай"}: result.add("CN")
    if countries & {"japan", "япония"}: result.add("JP")
    if {x.casefold() for x in EUROPE} & countries: result.add("EU")
    if countries and not result: result.add("OTHER")
    if not result and study_id:
        result.update(row["country_code"] for row in db.query(
            "SELECT DISTINCT country_code FROM trial_sites WHERE study_id=? AND country_code IS NOT NULL", [study_id]))
    return result


def _query_terms(query: str) -> list[str]:
    words = [term.strip(".,;:()[]{}") for term in query.casefold().split()]
    terms: list[str] = []
    for word in words:
        if len(word) <= 1:
            continue
        terms.append(word)
        terms.extend(QUERY_ALIASES.get(word, ()))
    return list(dict.fromkeys(terms))


def _matches(monitor: dict, rec: dict, raw: dict) -> tuple[bool, list[str]]:
    reasons = []
    phases = set(str(rec.get("phase") or "").replace(";", "+").split("+"))
    if not phases.intersection(monitor["phases"]): return False, []
    reasons.append("подходящая фаза")
    if not _geographies(raw, rec.get("nct_id")).intersection(monitor["geographies"]): return False, []
    reasons.append("подходящая география")
    year_text = str(rec.get("start_date") or "")[:4]
    year = int(year_text) if year_text.isdigit() else None
    if monitor.get("start_year") and (year is None or year < monitor["start_year"]): return False, []
    if monitor.get("end_year") and (year is None or year > monitor["end_year"]): return False, []
    if monitor.get("start_year") or monitor.get("end_year"): reasons.append("подходящий год начала")
    query = (monitor.get("molecule_query") or "").casefold().strip()
    haystack = " ".join(str(rec.get(key) or "") for key in ("drug_interventions", "title", "conditions")).casefold()
    if query:
        terms = _query_terms(query)
        if terms and not any(term in haystack for term in terms): return False, []
    if query: reasons.append("совпадение по молекуле или показанию")
    if rec.get("status") in {"TERMINATED", "WITHDRAWN", "SUSPENDED"}: return False, []
    return True, reasons


def run_monitor(monitor_id: str, include_existing: bool = False) -> dict:
    rows = db.query("SELECT * FROM user_monitors WHERE id=? AND active=1", [monitor_id])
    if not rows: return {"monitor_id": monitor_id, "checked": 0, "new": 0}
    monitor = _decode_monitor(rows[0])
    result_set = search.search(monitor.get("molecule_query") or "", phase=None,
                               geographies=monitor["geographies"], start_year=monitor.get("start_year"),
                               end_year=monitor.get("end_year"), limit=50000, include_diagnostics=True)
    allowed_phases = set(monitor["phases"])
    studies = [rec for rec in result_set["results"]
               if set(str(rec.get("phase") or "").replace(";", "+").split("+")).intersection(allowed_phases)]
    if monitor.get("last_run_at") and not include_existing:
        studies = [rec for rec in studies if str(rec.get("retrieved_at") or "") >= monitor["last_run_at"][:10]]
    matches = []
    matched_count = 0
    checked_at = now()
    with db.get_conn() as conn:
        for rec in studies:
            raw = json.loads(rec["raw_json"])
            matched, reasons = _matches(monitor, rec, raw)
            if not matched: continue
            matched_count += 1
            value, score_reasons = score.score_study(rec)
            calculation = economics.compute({"cohort_size": monitor["cohort_size"], "access_share": monitor["access_share"],
                "prescription_share": monitor["prescription_share"], "price_rub": monitor["price_rub"]})
            reason = json.dumps({"filters": reasons, "score_reasons": score_reasons,
                                  "annual_revenue_rub": calculation["revenue_rub"]}, ensure_ascii=False)
            cursor = conn.execute("INSERT OR IGNORE INTO monitor_matches(monitor_id,nct_id,matched_at,score,reason,is_new) VALUES(?,?,?,?,?,1)",
                                  (monitor_id, rec["nct_id"], checked_at, value, reason))
            if cursor.rowcount: matches.append(rec)
        conn.execute("UPDATE user_monitors SET last_run_at=? WHERE id=?", (checked_at, monitor_id))
        if matches:
            title = f"Мониторинг «{monitor['name']}»: найдено {len(matches)}"
            names = [x.get("drug_interventions") or x["nct_id"] for x in matches[:5]]
            body = "; ".join(names) + ("…" if len(matches) > 5 else "")
            conn.execute("INSERT INTO user_notifications(user_id,monitor_id,created_at,title,body) VALUES(?,?,?,?,?)",
                         (monitor["user_id"], monitor_id, checked_at, title, body))
    if matches:
        _send_email(monitor["user_id"], f"МедРадар · {monitor['name']}", f"Найдено новых кандидатов: {len(matches)}")
    return {"monitor_id": monitor_id, "checked": result_set["diagnostics"]["database_studies"],
            "candidates": len(studies), "matched": matched_count, "new": len(matches),
            "query_plan": monitor.get("query_plan") or result_set["plan"]}


def run_all() -> dict:
    rows = db.query("SELECT id FROM user_monitors WHERE active=1")
    results = [run_monitor(row["id"]) for row in rows]
    return {"monitors": len(results), "new": sum(x["new"] for x in results), "results": results}


def matches(user_id: str, monitor_id: str, limit: int = 50) -> list[dict]:
    rows = db.query("""SELECT x.*,s.title,s.phase,s.status,s.conditions,s.drug_interventions,s.start_date
        FROM monitor_matches x JOIN user_monitors m ON m.id=x.monitor_id JOIN studies s ON s.nct_id=x.nct_id
        WHERE x.monitor_id=? AND m.user_id=? ORDER BY x.score DESC,x.matched_at DESC LIMIT ?""", [monitor_id, user_id, limit])
    for row in rows:
        row["reason"] = json.loads(row["reason"])
    return rows


def notifications(user_id: str) -> list[dict]:
    return db.query("SELECT * FROM user_notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 100", [user_id])


def read_notifications(user_id: str) -> None:
    with db.get_conn() as conn:
        conn.execute("UPDATE user_notifications SET unread=0 WHERE user_id=?", (user_id,))


def _send_email(user_id: str, subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST")
    if not host: return
    users = db.query("SELECT email FROM users WHERE id=?", [user_id])
    if not users or not users[0].get("email"): return
    message = EmailMessage(); message["Subject"] = subject
    message["From"] = os.environ.get("SMTP_FROM", "noreply@medradar.local")
    message["To"] = users[0]["email"]; message.set_content(body)
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=20) as client:
        if os.environ.get("SMTP_TLS", "1") == "1": client.starttls()
        if os.environ.get("SMTP_USER"): client.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        client.send_message(message)
