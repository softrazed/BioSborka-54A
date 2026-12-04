"""Коллектор ClinicalTrials.gov (API v2) — источник №1 радара (США).

Что делает:
  - забирает межвенные (interventional) исследования, обновлённые с даты --since;
  - фильтр фаз I/II применяется НА КЛИЕНТЕ (включая совмещённые I/II),
    чтобы не зависеть от синтаксиса поиска фаз в API;
  - каждое исследование штампует retrieved_at и складывает сырой JSON
    в датированный срез data/snapshots/<tag>/clinicaltrials.jsonl;
  - раскладывает исследование на СОБЫТИЯ (events) — «выпуск» радара:
      study_registered — новый протокол опубликован в реестре
      study_started    — старт исследования (в т.ч. в целевой группе)
      results_posted   — опубликованы результаты (промежуточные/итоговые)
      study_stopped    — прекращено/отозвано (+ причина)
      registry_updated — обновление записи реестра

Запуск (из корня репозитория):
  python -m collectors.collect_clinicaltrials --mode full --tag 2026-11-26
  python -m collectors.collect_clinicaltrials --mode incremental
  python -m collectors.collect_clinicaltrials --mode full --max-pages 2 --page-size 50  # тест

Даты (требование кейса — хранить раздельно):
  event_date   = дата самого события (взят из полей реестра)
  published_at = дата публикации записи реестром (дата поста/обновления)
  retrieved_at = дата, когда МЫ загрузили данные (штамп прогона)
"""
import argparse
import hashlib
import json
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path

from collectors.common import (CTGOV_BASE, LOG,
                               http_get_json, snapshot_path, utcnow_iso)
from collectors.staging import snapshot_lock
from pipeline import db

# Поля, которые просим у API v2 (dotted-пути). Сырой ответ кладём целиком —
# если поле не попало в парсер, оно всё равно сохранено в raw_json.
FIELDS = ",".join([
    "protocolSection.identificationModule.nctId",
    "protocolSection.identificationModule.briefTitle",
    "protocolSection.statusModule.overallStatus",
    "protocolSection.statusModule.startDateStruct.date",
    "protocolSection.statusModule.completionDateStruct.date",
    "protocolSection.statusModule.studyFirstPostDateStruct.date",
    "protocolSection.statusModule.lastUpdatePostDateStruct.date",
    "protocolSection.statusModule.resultsFirstPostDateStruct.date",
    "protocolSection.statusModule.whyStopped",
    "protocolSection.designModule.phases",
    "protocolSection.designModule.studyType",
    "protocolSection.designModule.enrollmentInfo.count",
    "protocolSection.sponsorCollaboratorsModule.leadSponsor.name",
    "protocolSection.conditionsModule.conditions",
    "protocolSection.armsInterventionsModule.interventions.type",
    "protocolSection.armsInterventionsModule.interventions.name",
    "protocolSection.armsInterventionsModule.interventions.otherNames",
    "protocolSection.armsInterventionsModule.armGroups",
    "protocolSection.designModule.designInfo",
    "protocolSection.outcomesModule.primaryOutcomes",
    "protocolSection.outcomesModule.secondaryOutcomes",
    "protocolSection.referencesModule.references",
    "protocolSection.contactsLocationsModule.centralContacts",
    "protocolSection.contactsLocationsModule.locations.facility",
    "protocolSection.contactsLocationsModule.locations.city",
    "protocolSection.contactsLocationsModule.locations.state",
    "protocolSection.contactsLocationsModule.locations.country",
    "protocolSection.eligibilityModule.eligibilityCriteria",
    "resultsSection.outcomeMeasuresModule.outcomeMeasures",
    "resultsSection.participantFlowModule",
    "resultsSection.adverseEventsModule",
])

# Кейс Изварино: интересуют I и II фазы (совмещённые I/II включаем)
WANTED_PHASES = {"EARLY_PHASE1", "PHASE1", "PHASE2", "PHASE3"}


def build_filter(since: str) -> str:
    """Фильтр: межвенные исследования, обновлённые в реестре с даты since."""
    return f"AREA[StudyType]INTERVENTIONAL AND AREA[LastUpdatePostDate]RANGE[{since},MAX]"


def fetch_page(since: str, page_token: str | None, page_size: int,
               use_fields: bool = True) -> dict:
    params = {
        "pageSize": str(page_size),
        "countTotal": "true",
        "filter.advanced": build_filter(since),
    }
    if use_fields:
        params["fields"] = FIELDS
    if page_token:
        params["pageToken"] = page_token
    try:
        return http_get_json(CTGOV_BASE, params=params)
    except Exception:
        if use_fields:
            # Аккуратный фолбэк: если сервис не принял список полей — берём полные записи
            LOG.warning("Запрос с fields не удался, повтор без fields (полные записи)")
            params.pop("fields", None)
            return http_get_json(CTGOV_BASE, params=params)
        raise


def parse_study(raw: dict, retrieved_at: str) -> tuple[dict | None, list[dict]]:
    """Сырой JSON → запись studies + список событий. None = не подходит по фазам."""
    proto = raw.get("protocolSection", {}) or {}
    ident = proto.get("identificationModule", {}) or {}
    status_m = proto.get("statusModule", {}) or {}
    design = proto.get("designModule", {}) or {}
    spon = proto.get("sponsorCollaboratorsModule", {}) or {}
    cond = proto.get("conditionsModule", {}) or {}
    arms = proto.get("armsInterventionsModule", {}) or {}

    nct_id = ident.get("nctId")
    if not nct_id:
        return None, []

    phases = design.get("phases") or []
    status = status_m.get("overallStatus")
    interventions = arms.get("interventions") or []
    drugs = [i.get("name") for i in interventions
             if i.get("type") == "DRUG" and i.get("name")]

    first_posted = status_m.get("studyFirstPostDateStruct", {}).get("date")
    last_update = status_m.get("lastUpdatePostDateStruct", {}).get("date")
    results_posted = status_m.get("resultsFirstPostDateStruct", {}).get("date")
    start_date = status_m.get("startDateStruct", {}).get("date")
    completion = status_m.get("completionDateStruct", {}).get("date")
    why_stopped = status_m.get("whyStopped")
    enrollment = (design.get("enrollmentInfo") or {}).get("count")

    import json as _json
    rec = {
        "nct_id": nct_id,
        "title": ident.get("briefTitle"),
        "phase": "+".join(phases) if phases else None,
        "status": status,
        "study_type": design.get("studyType"),
        "sponsor": (spon.get("leadSponsor") or {}).get("name"),
        "conditions": "; ".join(cond.get("conditions") or []),
        "drug_interventions": "; ".join(drugs),
        "enrollment": enrollment,
        "why_stopped": why_stopped,
        "start_date": start_date,
        "completion_date": completion,
        "first_posted": first_posted,
        "last_update_posted": last_update,
        "results_first_posted": results_posted,
        "retrieved_at": retrieved_at,
        "raw_json": _json.dumps(raw, ensure_ascii=False),
        "source_name": "clinicaltrials.gov",
        "registry_id": nct_id,
    }

    events: list[dict] = []

    # Даты в реестре могут быть оценкой спонсора (в т.ч. далёкое будущее).
    # Старт, который ещё НЕ наступил, — отдельный тип события: «запланирован».
    def add(event_type: str, event_date: str | None, published_at: str | None,
            description: str) -> None:
        if event_date or published_at:
            events.append({
                "nct_id": nct_id,
                "event_type": event_type,
                "event_date": event_date,
                "published_at": published_at,
                "retrieved_at": retrieved_at,
                "description": description,
            })

    add("study_registered", first_posted, first_posted,
        "Новый протокол опубликован в реестре ClinicalTrials.gov")
    if start_date and status in {"RECRUITING", "NOT_YET_RECRUITING", "ACTIVE_NOT_RECRUITING",
                                 "ENROLLING_BY_INVITATION", "SUSPENDED", "TERMINATED",
                                 "WITHDRAWN", "COMPLETED", "APPROVED_FOR_MARKETING"}:
        add("study_started", start_date, first_posted,
            "Дата начала из реестра; фактический статус проверять по записи")
    elif start_date:
        add("study_planned", start_date, first_posted,
            "Запланированный старт исследования (оценочная дата спонсора)")
    add("results_posted", results_posted, results_posted,
        "В реестре опубликованы результаты исследования")
    if status in ("TERMINATED", "WITHDRAWN", "SUSPENDED"):
        add("study_stopped", last_update, last_update,
            f"Статус: {status}. Причина: {why_stopped or 'не указана'}")
    add("registry_updated", last_update, last_update,
        "Обновление записи в реестре (последний пост)")

    return rec, events


def _checkpoint(path: Path, state: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            handle.close()
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _start_resume(snapshot: Path, checkpoint: Path, config: dict) -> dict:
    size = snapshot.stat().st_size if snapshot.exists() else 0
    if not checkpoint.exists():
        if size:
            raise ValueError("This snapshot predates resumable checkpoints. Keep it and start with a new --tag.")
        state = {**config, "offset": 0, "page": 0, "next_token": None, "complete": False}
        _checkpoint(checkpoint, state)
        return state
    state = json.loads(checkpoint.read_text(encoding="utf-8"))
    if any(state[key] != value for key, value in config.items()):
        raise ValueError("Checkpoint does not match --mode, --since or --page-size")
    offset = state["offset"]
    if not 0 <= offset <= size:
        raise ValueError("ClinicalTrials.gov snapshot is shorter than its checkpoint")
    if offset < size:
        with snapshot.open("r+b") as output:
            # Only discard the uncommitted tail from this resumable run.
            output.truncate(offset)
            output.flush()
            os.fsync(output.fileno())
    return state


def _append_page(path: Path, records: list[dict]) -> int:
    with path.open("ab") as output:
        for raw in records:
            output.write((json.dumps(raw, ensure_ascii=False) + "\n").encode())
        output.flush()
        os.fsync(output.fileno())
        return output.tell()


def _save_page(studies: list[dict], retrieved: str, tag: str, snapshot: Path) -> tuple[int, int, int]:
    records = []
    events_saved = 0
    with db.get_conn() as conn:
        for raw in studies:
            rec, events = parse_study(raw, retrieved)
            if rec is None:
                continue
            db.upsert_study(conn, rec)
            content_hash = hashlib.sha256(rec["raw_json"].encode()).hexdigest()
            conn.execute(
                "INSERT OR IGNORE INTO study_versions (nct_id, retrieved_at, snapshot_tag, content_hash, raw_json) VALUES (?,?,?,?,?)",
                (rec["nct_id"], retrieved, tag, content_hash, rec["raw_json"]),
            )
            events_saved += sum(db.insert_event(conn, event) for event in events)
            records.append(raw)
        offset = _append_page(snapshot, records)
    return len(records), events_saved, offset


def run(mode: str, tag: str | None, since: str | None,
        max_pages: int, page_size: int, dry_run: bool, *, resume: bool = False) -> dict:
    if not since:
        days = 120 if mode == "full" else 7
        since = (date.today() - timedelta(days=days)).isoformat()
    if not tag:
        tag = date.today().isoformat()

    retrieved_at = utcnow_iso()
    snap = None if dry_run else Path(snapshot_path(tag, "clinicaltrials"))
    if snap is None:
        return _collect(mode, tag, since, max_pages, page_size, retrieved_at, None, False)
    with snapshot_lock(snap):
        if not resume and snap.with_suffix(".checkpoint.json").exists():
            raise ValueError("This snapshot uses checkpoints. Continue with --resume or choose a new --tag.")
        db.init_db()
        return _collect(mode, tag, since, max_pages, page_size, retrieved_at, snap, resume)


def _collect(mode: str, tag: str, since: str, max_pages: int, page_size: int,
             retrieved_at: str, snap: Path | None, resume: bool) -> dict:
    started_at = retrieved_at
    config = {"mode": mode, "since": since, "page_size": page_size, "database": str(Path(db.DB_PATH).resolve())}
    checkpoint = snap.with_suffix(".checkpoint.json") if snap and resume else None
    state = _start_resume(snap, checkpoint, config) if checkpoint else {}
    if state.get("complete"):
        return {"pages_now": 0, "read": 0, "saved": 0, "complete": True}

    LOG.info("Режим: %s | с: %s | тег среза: %s | retrieved_at=%s",
             mode, since, tag, retrieved_at)

    page_token: str | None = state.get("next_token")
    use_fields = True
    total = 0          # прочитано записей из API
    saved = 0          # сохранено исследований подходящих фаз
    events_saved = 0
    page = state.get("page", 0)
    pages_now = 0
    complete = False

    while pages_now < max_pages:
        page += 1
        pages_now += 1
        data = fetch_page(since, page_token, page_size, use_fields=use_fields)
        if page == 1 and "totalCount" in data:
            LOG.info("Реестр: всего по фильтру ~%s записей", data.get("totalCount"))

        studies = data.get("studies") or []
        if not studies:
            LOG.info("Страница %s пуста — данных больше нет", page)
            complete = True
            if checkpoint:
                _checkpoint(checkpoint, {**config, "offset": snap.stat().st_size if snap.exists() else 0,
                                         "page": page, "next_token": None, "complete": True})
            break

        total += len(studies)
        if snap:
            page_saved, page_events, offset = _save_page(studies, retrieved_at, tag, snap)
            saved += page_saved
            events_saved += page_events
        page_token = data.get("nextPageToken")
        complete = not page_token
        if checkpoint:
            _checkpoint(checkpoint, {**config, "offset": offset, "page": page,
                                     "next_token": page_token, "complete": complete})
        LOG.info("Страница %s: получено %s, сохранено %s, событий +%s",
                 page, len(studies), saved, events_saved)
        if not page_token:
            break

    LOG.info("ГОТОВО. Прочитано: %s | сохранено исследований: %s | новых событий: %s",
             total, saved, events_saved)
    if snap:
        LOG.info("Счётчики БД: %s", db.counts())
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO source_runs (source, snapshot_tag, started_at, completed_at, records_read, records_saved, events_saved, status, details) VALUES (?,?,?,?,?,?,?,?,?)",
                ("clinicaltrials.gov", tag, started_at, utcnow_iso(), total, saved, events_saved,
                 "completed" if complete else "partial",
                 json.dumps({"since": since, "pages_now": pages_now, "last_page": page}, ensure_ascii=False)),
            )
        LOG.info("Датированный срез: %s", snap)
    if saved == 0 and total == 0:
        LOG.warning("Пусто. Проверьте фильтр (с какого %s) и соединение.", since)
    return {"pages_now": pages_now, "read": total, "saved": saved, "complete": complete}


def main() -> None:
    ap = argparse.ArgumentParser(description="Коллектор ClinicalTrials.gov (API v2)")
    ap.add_argument("--mode", choices=["full", "incremental"], default="incremental",
                    help="full: срез за 120 дней; incremental: обновления за 7 дней")
    ap.add_argument("--tag", default=None,
                    help="метка среза (по умолчанию сегодняшняя дата YYYY-MM-DD)")
    ap.add_argument("--since", default=None,
                    help="С YYYY-MM-DD: брать обновления с этой даты (переопределяет режим)")
    ap.add_argument("--max-pages", type=int, default=1000, help="лист страниц (защита от зависания)")
    ap.add_argument("--page-size", type=int, default=500, help="записей на страницу (макс. 1000)")
    ap.add_argument("--dry-run", action="store_true", help="не писать срез и не трогать БД")
    ap.add_argument("--resume", action="store_true", help="сохранять позицию среза и продолжать с теми же параметрами")
    args = ap.parse_args()
    if args.resume and (args.dry_run or not args.tag or not args.since):
        ap.error("--resume требует фиксированных --tag и --since и не совмещается с --dry-run")
    if args.max_pages < 1 or not 1 <= args.page_size <= 1000:
        ap.error("--max-pages должен быть положительным, --page-size должен быть от 1 до 1000")
    run(args.mode, args.tag, args.since, args.max_pages, args.page_size, args.dry_run, resume=args.resume)


if __name__ == "__main__":
    main()
