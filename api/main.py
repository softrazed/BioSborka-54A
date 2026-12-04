"""FastAPI радара — API для UI и демонстрации на защите.

Запуск (из корня репо):  uvicorn api.main:app --reload --port 7000
Эндпоинты:
  GET  /api/health            — статус + счётчики БД (для мониторинга)
  GET  /api/events            — лента событий («выпуск») с фильтрами
  GET  /api/candidates        — топ кандидатов с rule-based скорингом
  GET  /api/studies/{nct_id}  — карточка исследования (+сырой JSON)
  POST /api/calc              — расчёт потребности/выручки РФ (low/base/high)
"""
import json
import os
import re
import sqlite3
from pathlib import Path
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, HTTPException, Query, Header
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.wsgi import WSGIMiddleware
from pydantic import BaseModel, Field, field_validator
from fastapi.responses import JSONResponse

from economics_ru.http_app import application as forecast_app
from economics_ru.io import PACKAGE_DIR as FORECAST_DIR
from pipeline import db, economics, score, dossiers as dossier_data, monitoring, llm_extract, search
from pipeline import product_card, analog_prices
from pipeline.read_cache import ReadCache

MOLECULE_CRITERIA_PATH = Path(__file__).resolve().parents[1] / "prompts" / "molecule_evaluation.json"
REPORT_ID = re.compile(r"(?:NCT\d{8}|[A-Z][A-Z0-9._-]*:[\w.:-]{1,120})")
search_cache = ReadCache(capacity=64, ttl=90)
dossier_cache = ReadCache(capacity=48, ttl=180)
featured_cache = ReadCache(capacity=2, ttl=300)
assessment_cache = ReadCache(capacity=48, ttl=86400)


def clear_read_caches() -> None:
    for cache in (search_cache, dossier_cache, featured_cache, assessment_cache):
        cache.clear()


def molecule_criteria(market: str = "ru") -> dict:
    spec = json.loads(MOLECULE_CRITERIA_PATH.read_text(encoding="utf-8"))
    if market not in spec["markets"]:
        raise HTTPException(422, "market должен быть ru или foreign")
    criteria = [{**item, "weight": item["weights"][market]} for item in spec["criteria"]]
    return {"schema_version": spec["schema_version"], "market": market,
            "market_info": spec["markets"][market], "input_sections": spec["input_sections"],
            "criteria": criteria, "weighted_prompt": spec["prompts"]["molecule_evaluation"]}


def analyse_economic_growth(molecule: str, indication: str, params: dict, market: str = "ru",
                            *, allow_remote: bool = True) -> dict:
    """Calculate a transparent five-year forecast, then ask the configured LLM to interpret it."""
    from pipeline import llm_extract
    base = economics.compute(params)
    scenarios = economics.scenarios(params)
    forecast = {
        "params": base["params"],
        "currency": "RUB",
        "model": "pipeline.economics.compute",
        "formula": base["formula"],
        "parameters": base["params"],
        "annual_forecast": base["annual_forecast"],
        "five_year_npv": base["npv_5y_rub"],
        "annual_patient_growth_rate": base["annual_patient_growth_rate"],
        "scenarios": {name: {"revenue": value["revenue_rub"], "revenue_mln_rub": value["revenue_mln_rub"],
                              "launch_year": value["params"]["launch_year"],
                              "annual_forecast": value["annual_forecast"], "npv_5y": value["npv_5y_rub"]}
                       for name, value in scenarios.items()},
        "source_status": "scenario_assumptions_unverified",
    }
    forecast["npv_5y_rub"] = forecast["five_year_npv"]
    forecast["revenue_rub"] = base["revenue_rub"]
    forecast["revenue_mln_rub"] = base["revenue_mln_rub"]
    forecast["patients_treated"] = base["patients_treated"]
    forecast["packs_per_year"] = base["packs_per_year"]
    forecast["npv_5y"] = forecast["five_year_npv"]
    system = (
        "Ты финансовый аналитик фармацевтического портфеля. Интерпретируй только переданный расчёт, "
        "не меняй и не пересчитывай числа, не добавляй рыночные факты или источники. Явно отделяй "
        "арифметический рост по модельным допущениям от подтверждённого рыночного роста. Верни JSON: "
        "{\"summary\":\"...\",\"growth_drivers\":[\"...\"],\"scenario_comparison\":\"...\","
        "\"sensitivity\":[\"...\"],\"risks\":[\"...\"],\"conclusion\":\"...\","
        "\"data_status\":\"assumptions_only|partly_sourced|verified\"}. Пиши кратко по-русски."
    )
    user = (f"Молекула: {molecule}\nПоказание: {indication}\n"
            "Ниже точный результат детерминированной экономической модели; трактуй его как входные данные:\n"
            + json.dumps(forecast, ensure_ascii=False))
    analysis = llm_extract.deepseek_json(system, user, max_tokens=1800) if allow_remote else None
    if not isinstance(analysis, dict):
        analysis = {
            "summary": "Пятилетняя выручка рассчитана по указанным допущениям.",
            "growth_drivers": [f"Сценарный темп роста когорты: {base['annual_patient_growth_rate']:.1%} в год."],
            "scenario_comparison": "Сравните консервативный, базовый и оптимистичный сценарии.",
            "sensitivity": ["Когорту, доступ, долю назначений, цену и год запуска следует подтвердить."],
            "risks": ["Параметры примера не являются подтверждённым прогнозом рынка."],
            "conclusion": "Результат показывает чувствительность модели к допущениям, а не доказанный рост рынка.",
            "data_status": "assumptions_only",
        }
    # No market source is passed into this function, whatever status the model returns.
    analysis["data_status"] = "assumptions_only"
    return {"calculation": forecast, "ai_analysis": analysis}


def summarize_molecule(rec: dict, raw: dict, *, allow_remote: bool = True) -> dict:
    result = None
    if allow_remote:
        prompt = json.loads(MOLECULE_CRITERIA_PATH.read_text(encoding="utf-8"))["prompts"]["molecule_summary"]
        catalog = dossier_data.source_catalog(raw)
        user = (f"Кандидат: {_molecule_name(rec, raw)}\nИсследование: {rec['nct_id']}\n"
                "Цитируемые поля сохранённой записи (source_field — точный путь; quote — исходный текст):\n"
                + json.dumps(catalog, ensure_ascii=False))
        result = llm_extract.deepseek_json(prompt["system"], user, max_tokens=3800)
    claims = []
    allowed = {"what_it_is", "purpose", "strengths", "weaknesses", "takeaway"}
    if isinstance(result, dict):
        for claim in result.get("claims", []) if isinstance(result.get("claims"), list) else []:
            if not isinstance(claim, dict) or claim.get("section") not in allowed or not isinstance(claim.get("text"), str):
                continue
            citations = dossier_data.validate_citations(rec, raw, claim.get("references", []))
            if not citations:
                continue
            claims.append({"id": f"summary.{len(claims)}", "section": claim["section"],
                           "text": claim["text"][:1000], "citations": citations,
                           "kind": "analysis" if claim["section"] in {"strengths", "weaknesses", "takeaway"} else "ai_sourced"})
    ai_available = bool(claims)
    if not claims:
        national_record = raw.get("record") or {}
        for section, text, path in (
            ("purpose", rec.get("conditions"),
             "record.conditions" if "conditions" in national_record else
             "record.specialty" if "specialty" in national_record else
             "protocolSection.conditionsModule.conditions.0"),
            ("what_it_is", rec.get("title"),
             "record.full_title" if "full_title" in national_record else
             "record.study_title" if "study_title" in national_record else
             "protocolSection.identificationModule.briefTitle"),
        ):
            citation = dossier_data.exact_citation(rec, raw, path)
            if text and citation:
                claims.append({"id": f"summary.{len(claims)}", "section": section, "text": text,
                               "kind": "registry", "citations": [citation]})
    grouped = {key: [c["text"] for c in claims if c["section"] == key] for key in allowed}
    return {"headline": _molecule_name(rec, raw), "claims": claims,
            "analysis_available": ai_available,
            "notice": "" if ai_available else "Сводка опирается на сохранённые сведения реестра. Клинические данные и расчёт доступны в разделах досье.",
            "what_it_is": " ".join(grouped["what_it_is"]), "purpose": " ".join(grouped["purpose"]),
            "strengths": grouped["strengths"], "weaknesses": grouped["weaknesses"],
            "takeaway": " ".join(grouped["takeaway"]),
            "confidence": result.get("confidence", "low") if isinstance(result, dict) and claims else "low"}


def complete_dossier(rec: dict, raw: dict, *, allow_remote: bool = True) -> dict:
    report = dossier_data.registry_dossier(rec, raw)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        summary_job = pool.submit(summarize_molecule, rec, raw, allow_remote=allow_remote)
        economics_job = pool.submit(analyse_economic_growth, report["molecule_name"],
                                    rec.get("conditions", ""), economics.DEFAULTS,
                                    allow_remote=allow_remote)
        report["executive_summary"] = summary_job.result()
        economic = economics_job.result()
    report["rf_demand"].update({"economic_calculation": economic["calculation"],
                                "growth_analysis": economic["ai_analysis"],
                                "note": "Параметры — редактируемые допущения. Они не подтверждают размер или рост рынка РФ."})
    report["rf_demand"]["price_research"] = analog_prices.cached_price(report["molecule_name"])
    report["product_card"] = product_card.build_product_card(report, raw)
    model = report.get("rf_demand", {}).get("economic_calculation") or {}
    params = model.get("params") or {}
    if model:
        fill = {
            "population": None, "share": None, "patients": None, "packs_patient": None,
            "packs": None, "price": None, "sales": None, "lifecycle": None,
        }
        rows = {row["key"]: row for group in report["product_card"]["groups"] for row in group["rows"]}
        if params.get("cohort_size") is not None:
            fill["population"] = (f"{params['cohort_size']:,.0f} пациентов × "
                                  f"{params.get('access_share', 0) * 100:.0f}% доступ к терапии").replace(",", " ")
            fill["share"] = f"{params.get('prescription_share', 0) * 100:.0f}%"
            fill["price"] = f"{params.get('price_rub', 0):,.0f} ₽/уп.".replace(",", " ")
        if model.get("patients_treated") is not None:
            fill["patients"] = f"{model['patients_treated']:,.0f} пациентов".replace(",", " ")
            fill["packs"] = f"{model.get('packs_per_year', 0):,.0f} уп.".replace(",", " ")
            fill["packs_patient"] = (f"{params.get('months_per_patient', 0) * params.get('packs_per_month', 0):.0f} уп. за "
                                     f"{params.get('months_per_patient', 0):.0f} мес. лечения")
        scenarios = model.get("scenarios") or {}
        if scenarios:
            fill["sales"] = " / ".join(f"{scenarios[k]['revenue_mln_rub']:,.1f} млн ₽".replace(",", " ")
                                       for k in ("low", "base", "high") if k in scenarios)
        for key, value in fill.items():
            if value and key in rows and not rows[key]["value"]:
                rows[key]["value"] = value
    if allow_remote:
        try:
            product_card.ai_fill(report["product_card"], report, raw, use_llm=True)
        except Exception:
            pass
    product_card.prune(report["product_card"])
    if allow_remote:
        try:
            report["assessment"] = evaluate_molecule(rec, raw, "ru")
        except HTTPException as exc:
            report["assessment"] = {"available": False, "market": "ru", "score": None,
                                    "error": exc.detail, "criteria": []}
    else:
        spec = molecule_criteria("ru")
        report["assessment"] = {"available": False, "market": "ru", "score": None,
                                "criteria": [{**item, "score": None,
                                              "rationale": "Для балльной оценки требуется экспертная сверка источников."}
                                             for item in spec["criteria"]],
                                "caveat": "Индекс отбора учитывает фазу, активность и полноту записи, а не вероятность успеха препарата."}
    report["generated_at"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    return report


def evaluate_molecule(rec: dict, raw: dict, market: str = "ru") -> dict:
    """Score a candidate with the configured LLM against the published market criteria."""
    spec = molecule_criteria(market)
    prompt = spec["weighted_prompt"]
    report = dossier_data.registry_dossier(rec, raw)
    candidate = {
        "molecule": report["molecule_name"], "nct_id": rec.get("nct_id"),
        "title": rec.get("title"), "conditions": rec.get("conditions"),
        "phase": rec.get("phase"), "status": rec.get("status"),
        "sponsor": rec.get("sponsor"), "enrollment": rec.get("enrollment"),
        "results_first_posted": rec.get("results_first_posted"),
        "study_design": ((raw.get("protocolSection") or {}).get("designModule") or {}).get("designInfo"),
        "outcomes": report.get("evidence", {}).get("result_measures", [])[:12],
        "safety": report.get("evidence", {}).get("adverse_events", {}),
        "publications": report.get("evidence", {}).get("references", [])[:8],
    }
    economics_data = economics.compute({**economics.DEFAULTS})
    context = {
        "candidate_json": json.dumps(candidate, ensure_ascii=False),
        "economics_json": json.dumps(economics_data, ensure_ascii=False),
        "epidemiology_json": json.dumps({"status": "not_configured", "data": []}),
        "trends_json": json.dumps({"status": "not_configured", "data": []}),
        "disease_growth_json": json.dumps({"status": "not_configured", "data": []}),
        "competitors_json": json.dumps({"status": "not_configured", "data": []}),
        "criteria_json": json.dumps(spec["criteria"], ensure_ascii=False),
        "market": market, "market_label": spec["market_info"]["label"],
        "currency": spec["market_info"]["currency"],
    }
    user = prompt["user"].format(**context)
    result = llm_extract.deepseek_json(prompt["system"], user, max_tokens=3200)
    required_ids = {item["id"] for item in spec["criteria"]}
    scores = result.get("scores") if isinstance(result, dict) else None
    if not isinstance(scores, list) or {item.get("id") for item in scores if isinstance(item, dict)} != required_ids:
        raise HTTPException(503, "Нейросетевая оценка недоступна или ответ не прошёл проверку. Проверьте LLM_BASE_URL/LLM_API_KEY или DEEPSEEK_API_KEY.")
    normalized = []
    for criterion in spec["criteria"]:
        item = next(row for row in scores if row.get("id") == criterion["id"])
        try:
            score_value = float(item["score"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(502, "Нейросеть вернула неверную оценку критерия.") from exc
        if not 0 <= score_value <= 5 or not isinstance(item.get("rationale"), str) or not item["rationale"].strip():
            raise HTTPException(502, "Нейросеть вернула неверную оценку критерия.")
        normalized.append({**criterion, "score": score_value, "rationale": item["rationale"][:2000],
                           "weighted": round(score_value * criterion["weight"] / 5 * 100, 2)})
    total = round(sum(item["weighted"] for item in normalized), 2)
    return {"market": market, "molecule_name": report["molecule_name"], "nct_id": rec["nct_id"],
            "criteria": normalized, "total": total,
            "confidence": result.get("confidence", "low"),
            "risks": result.get("risks", []), "missing_data": result.get("missing_data", []),
            "sources": result.get("sources", []), "model": os.environ.get("RADAR_LLM_MODEL", "configured LLM")}


def _molecule_name(rec: dict, raw: dict | None = None) -> str:
    """Best available molecule label, never the study article/title."""
    raw = raw or {}
    interventions = (((raw.get("protocolSection") or {}).get("armsInterventionsModule") or {})
                     .get("interventions") or [])
    excluded = {"placebo", "standard of care", "best supportive care", "no intervention"}
    for item in interventions:
        name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()
        if item.get("type") == "DRUG" and name and name.casefold() not in excluded:
            return name
    for name in (rec.get("drug_interventions") or "").split(";"):
        name = re.sub(r"\s+", " ", name).strip()
        if name and name.casefold() not in excluded:
            return name
    return "Молекула не определена"

app = FastAPI(title="МедРадар — перспективные лекарственные молекулы",
              version="0.1.0", description="Кейс Изварино Фарма, БИОСБОРКА 2026")
app.mount("/assets", StaticFiles(directory=Path(__file__).resolve().parents[1] / "ui"), name="assets")


@app.get("/api/studies/{nct_id}/full-dossier")
def full_dossier(nct_id: str) -> dict:
    def load():
        rec = study(nct_id)
        # Opening a dossier must not wait for remote LLM calls. Optional AI
        # enrichment and translations are requested separately by the UI.
        return complete_dossier(rec, rec["raw"], allow_remote=False)

    return dossier_cache.get((db.registry_revision(), nct_id), load)


@app.get("/api/molecule-criteria")
def get_molecule_criteria(market: str = "ru") -> dict:
    """Market-specific versioned criteria and the exact evaluation prompt."""
    return molecule_criteria(market)


@app.get("/api/llm/status")
def llm_status() -> dict:
    _, key, model = llm_extract._api_url_and_key()
    return {"configured": bool(key), "model": model}


@app.post("/api/molecules/{nct_id}/evaluate")
def evaluate_study_molecule(nct_id: str, market: str = "ru") -> dict:
    if market not in {"ru", "foreign"}:
        raise HTTPException(422, "market должен быть ru или foreign")
    rows = db.query("SELECT * FROM studies WHERE nct_id=?", [nct_id])
    if not rows:
        raise HTTPException(404, "Исследование не найдено")
    rec = rows[0]
    return assessment_cache.get(
        (db.registry_revision(), nct_id, market),
        lambda: evaluate_molecule(rec, json.loads(rec["raw_json"]), market),
    )


class EconomicResearchRequest(BaseModel):
    payload: dict


@app.post("/api/economics/research")
def economics_research(req: EconomicResearchRequest):
    """Run the economics CLI research pipeline over public source adapters."""
    from economics_ru import research_candidate
    try:
        return research_candidate(req.payload)
    except ValueError as exc:
        detail = getattr(exc, "fields", None) or str(exc)
        raise HTTPException(422, detail) from exc


@app.get("/forecast/", include_in_schema=False)
def forecast_page() -> RedirectResponse:
    return RedirectResponse("/?tab=economics")


app.mount("/forecast", WSGIMiddleware(forecast_app), name="forecast")

app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> str:
    dashboard_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ui", "dashboard.html")
    forecast = (FORECAST_DIR / "web" / "index.html").read_text(encoding="utf-8")
    forecast_body = forecast.split('<body>', 1)[1].split('</body>', 1)[0]
    with open(dashboard_path, encoding="utf-8") as file:
        return file.read().replace("<!-- RF_FORECAST -->", forecast_body)


@app.get("/report/{nct_id}", response_class=HTMLResponse, include_in_schema=False)
def report_page(nct_id: str) -> str:
    if not REPORT_ID.fullmatch(nct_id):
        raise HTTPException(404, "Исследование не найдено")
    return (Path(__file__).resolve().parents[1] / "ui" / "report.html").read_text(encoding="utf-8")


@app.on_event("startup")
def startup() -> None:
    db.init_db()


def current_user(authorization: str | None = Header(None)) -> dict:
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    user = monitoring.user_by_token(token)
    if not user:
        raise HTTPException(401, "Войдите в личный кабинет")
    return user


class AccountRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    login: str = Field(min_length=3, max_length=80, pattern=r"^[A-Za-zА-Яа-яЁё0-9_.-]+$")
    password: str = Field(min_length=8, max_length=200)
    email: str | None = Field(None, max_length=200)

    @field_validator("name", "login", "email", mode="before")
    @classmethod
    def strip_fields(cls, value):
        return value.strip() if isinstance(value, str) else value


class LoginRequest(BaseModel):
    login: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=1, max_length=200)


class MonitorRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    molecule_query: str = Field("", max_length=200)
    phases: list[str] = Field(min_length=1)
    geographies: list[str] = Field(min_length=1)
    start_year: int | None = Field(None, ge=1900, le=2100)
    end_year: int | None = Field(None, ge=1900, le=2100)
    price_rub: float = Field(40000, ge=100, le=100000000)
    cohort_size: int = Field(1000, ge=1, le=100000000)
    access_share: float = Field(.6, ge=0, le=1)
    prescription_share: float = Field(.2, ge=0, le=1)
    active: bool = True


class MonitorTextRequest(BaseModel):
    text: str = Field(min_length=10, max_length=2000)


def _parse_monitor_text(text: str) -> dict:
    """Extract monitor filters from a short Russian/English natural-language request."""
    ai = llm_extract.deepseek_json(
        "Преобразуй запрос в JSON-фильтр клинического мониторинга. Верни только JSON с ключами "
        "name,molecule_query,phases,geographies,start_year,end_year,price_rub,cohort_size,"
        "access_share,prescription_share. phases: EARLY_PHASE1/PHASE1/PHASE2/PHASE3/PHASE4/NA; "
        "geographies: RU/US/CN/JP/EU/OTHER. Доли — числа от 0 до 1. Не выдумывай отсутствующие значения.",
        text, max_tokens=700, temperature=0.0,
    )
    if isinstance(ai, dict):
        allowed = {"name", "molecule_query", "phases", "geographies", "start_year", "end_year",
                   "price_rub", "cohort_size", "access_share", "prescription_share"}
        parsed = {key: ai[key] for key in allowed if key in ai}
        defaults = {"name": text.strip()[:80] or "Новый мониторинг", "molecule_query": "",
                    "phases": ["PHASE2", "PHASE3"], "geographies": ["RU", "US"],
                    "price_rub": 40000, "cohort_size": 1000, "access_share": .6,
                    "prescription_share": .2}
        for key, value in defaults.items():
            if parsed.get(key) is None or parsed.get(key) == []: parsed[key] = value
        parsed["active"] = True
        return parsed
    lowered = text.casefold()
    phases = []
    phase_patterns = (("EARLY_PHASE1", r"ранн(?:яя|ей)|early\s*phase\s*1"),
                      ("PHASE1", r"(?:фаз[аеы]?|phase)\s*(?:i\b|1\b|1[- ]?я)"),
                      ("PHASE2", r"(?:фаз[аеы]?|phase)\s*(?:ii\b|2\b|2[- ]?я)"),
                      ("PHASE3", r"(?:фаз[аеы]?|phase)\s*(?:iii\b|3\b|3[- ]?я)"),
                      ("PHASE4", r"(?:фаз[аеы]?|phase)\s*(?:iv\b|4\b|4[- ]?я)"))
    for value, pattern in phase_patterns:
        if re.search(pattern, lowered, re.I): phases.append(value)
    if not phases:
        phases = ["PHASE2", "PHASE3"]
    geos = []
    geo_terms = {"RU": r"росси|russia|ru\b", "US": r"сша|америк|соединённ(?:ые|ых)|usa|us\b",
                 "CN": r"кита|china|cn\b", "JP": r"япон|japan|jp\b", "EU": r"европ|europe|eu\b"}
    for value, pattern in geo_terms.items():
        if re.search(pattern, lowered, re.I): geos.append(value)
    if not geos: geos = ["RU", "US"]
    years = [int(x) for x in re.findall(r"\b(?:19|20)\d{2}\b", lowered)]
    start_year = min(years) if years else None
    end_year = max(years) if len(years) > 1 else None
    price = re.search(r"(?:цен[аы]|стоимость|price)\D{0,12}(\d[\d\s.,]*)", lowered)
    cohort = re.search(r"(?:когорт[аы]|пациент(?:ов|ы)?|cohort)\D{0,12}(\d[\d\s]*)", lowered)
    name = text.strip().split(".")[0][:80] or "Новый мониторинг"
    # Keep the request as the molecule/indication query when no explicit label is available.
    query = ""
    marker = re.search(r"(?:молекул[ауы]?|показани[ея]|по препарату)\s*[:—-]?\s*([^,.;]+)", text, re.I)
    if marker: query = marker.group(1).strip()[:200]
    return {"name": name, "molecule_query": query, "phases": phases, "geographies": geos,
            "start_year": start_year, "end_year": end_year,
            "price_rub": float(re.sub(r"[^0-9.]", "", price.group(1).replace(',', '.'))) if price else 40000,
            "cohort_size": int(re.sub(r"\D", "", cohort.group(1))) if cohort else 1000,
            "access_share": .6, "prescription_share": .2, "active": True}


@app.post("/api/account")
def create_account(payload: AccountRequest) -> dict:
    if payload.email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", payload.email):
        raise HTTPException(422, "Введите корректную почту")
    try:
        return monitoring.create_user(payload.name, payload.login, payload.password, payload.email or "")
    except sqlite3.IntegrityError as exc:
        if "users.login" in str(exc):
            raise HTTPException(409, "Такой логин уже занят") from exc
        raise


@app.post("/api/account/login")
def login_account(payload: LoginRequest) -> dict:
    user = monitoring.authenticate(payload.login, payload.password)
    if not user:
        raise HTTPException(401, "Неверный логин или пароль")
    return user


@app.post("/api/account/logout")
def logout_account(authorization: str | None = Header(None)) -> dict:
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not token or not monitoring.revoke_session(token):
        raise HTTPException(401, "Войдите в личный кабинет")
    return {"ok": True}


@app.get("/api/account")
def account(authorization: str | None = Header(None)) -> dict:
    return current_user(authorization)


@app.get("/api/account/monitors")
def account_monitors(authorization: str | None = Header(None)) -> list[dict]:
    user = current_user(authorization)
    return monitoring.list_monitors(user["id"])


@app.post("/api/account/monitors")
def create_monitor(payload: MonitorRequest, authorization: str | None = Header(None)) -> dict:
    user = current_user(authorization)
    try:
        monitor = monitoring.save_monitor(user["id"], payload.model_dump())
        monitor["initial_check"] = monitoring.run_monitor(monitor["id"], include_existing=True)
        return monitor
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/account/monitors/from-text")
def create_monitor_from_text(payload: MonitorTextRequest, authorization: str | None = Header(None)) -> dict:
    user = current_user(authorization)
    parsed = _parse_monitor_text(payload.text)
    try:
        parsed = MonitorRequest.model_validate(parsed).model_dump()
        monitor = monitoring.save_monitor(user["id"], parsed)
        monitor["parsed_from_text"] = True
        monitor["initial_check"] = monitoring.run_monitor(monitor["id"], include_existing=True)
        return monitor
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.put("/api/account/monitors/{monitor_id}")
def update_monitor(monitor_id: str, payload: MonitorRequest, authorization: str | None = Header(None)) -> dict:
    user = current_user(authorization)
    try:
        return monitoring.save_monitor(user["id"], payload.model_dump(), monitor_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/account/monitors/{monitor_id}")
def remove_monitor(monitor_id: str, authorization: str | None = Header(None)) -> dict:
    user = current_user(authorization)
    if not monitoring.delete_monitor(user["id"], monitor_id):
        raise HTTPException(404, "Мониторинг не найден")
    return {"removed": True}


@app.post("/api/account/monitors/{monitor_id}/run")
def check_monitor(monitor_id: str, authorization: str | None = Header(None)) -> dict:
    user = current_user(authorization)
    if not any(x["id"] == monitor_id for x in monitoring.list_monitors(user["id"])):
        raise HTTPException(404, "Мониторинг не найден")
    return monitoring.run_monitor(monitor_id, include_existing=True)


@app.get("/api/account/monitors/{monitor_id}/matches")
def monitor_matches(monitor_id: str, authorization: str | None = Header(None)) -> list[dict]:
    user = current_user(authorization)
    return monitoring.matches(user["id"], monitor_id)


@app.get("/api/account/notifications")
def account_notifications(authorization: str | None = Header(None)) -> list[dict]:
    return monitoring.notifications(current_user(authorization)["id"])


@app.post("/api/account/notifications/read")
def mark_notifications_read(authorization: str | None = Header(None)) -> dict:
    monitoring.read_notifications(current_user(authorization)["id"])
    return {"ok": True}


@app.get("/api/health")
def health() -> dict:
    """Статус сервиса + счётчики БД (пингуем healthchecks.io/Uptime-Kuma)."""
    try:
        return {"ok": True, "db": db.counts(), "sources": {
            "clinicaltrials_gov": "implemented",
            "openfda": "implemented; approval events only",
            "japan_china": "ClinicalTrials.gov site geography and official registry status in /api/sources",
            "europe_pmc_pubmed": "daily open bibliography snapshots",
            "who_gho": "indicator catalogue snapshot; disease-specific time series not configured",
            "russian_patents_rights_market_prices": "not_integrated; no public, complete machine-readable source configured",
            "clinical_evidence": "registry outcomes and references only; manual review required",
        }}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.get("/api/worker/status")
def worker_status(limit: int = Query(20, ge=1, le=100)):
    """Recent daily collection runs, including per-source failures."""
    return db.query("SELECT source,snapshot_tag,started_at,completed_at,records_read,records_saved,events_saved,status,details FROM source_runs ORDER BY run_id DESC LIMIT ?", [limit])


@app.get("/api/events")
def events(
    from_: str | None = Query(None, alias="from", description="YYYY-MM-DD"),
    to: str | None = Query(None, description="YYYY-MM-DD"),
    event_type: str | None = None,
    phase: str | None = Query(None, description="подстрока: PHASE1 / PHASE2"),
    q: str | None = Query(None, description="поиск по названию/показанию/спонсору"),
    limit: int = Query(200, ge=1, le=1000),
) -> list[dict]:
    """Лента событий за период. Даты события/публикации/загрузки — раздельно (кейс)."""
    if from_ and to and from_ > to:
        raise HTTPException(422, "Параметр from не может быть позже to")
    for value, name in ((from_, "from"), (to, "to")):
        if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise HTTPException(422, f"{name} должен быть в формате YYYY-MM-DD")
    sql = """
        SELECT e.event_type, e.event_date, e.published_at, e.retrieved_at,
               e.description, s.nct_id, s.registry_id, s.title, s.phase, s.status,
               s.sponsor, s.drug_interventions
        FROM events e
        LEFT JOIN studies s ON s.nct_id = e.nct_id
        WHERE 1=1
    """
    params: list = []
    if from_:
        sql += " AND e.event_date >= ?"
        params.append(from_)
    if to:
        sql += " AND e.event_date <= ?"
        params.append(to)
    if event_type:
        sql += " AND e.event_type = ?"
        params.append(event_type)
    if phase:
        sql += " AND s.phase LIKE ?"
        params.append(f"%{phase}%")
    if q:
        sql += " AND (s.title LIKE ? OR s.conditions LIKE ? OR s.sponsor LIKE ? OR s.drug_interventions LIKE ?)"
        params += [f"%{q}%"] * 4
    sql += " ORDER BY e.event_date DESC LIMIT ?"
    params.append(limit)
    return db.query(sql, params)


@app.get("/api/candidates")
def candidates(
    phase: str | None = Query(None),
    q: str | None = None,
    limit: int = Query(15, ge=1, le=100),
) -> list[dict]:
    """Топ кандидатов по rule-based скорингу (веса — в pipeline/score.py)."""
    sql = "SELECT " + ", ".join(search.STUDY_FIELDS) + " FROM studies WHERE 1=1"
    params: list = []
    if phase:
        sql += " AND phase LIKE ?"
        params.append(f"%{phase}%")
    if q:
        sql += " AND (title LIKE ? OR conditions LIKE ? OR drug_interventions LIKE ?)"
        params += [f"%{q}%"] * 3
    rows = db.query(sql, params)
    ranked = score.rank(rows)[:limit]
    for r in ranked:
        r["llm_extraction"] = None
        r["candidate_caveat"] = "Рейтинг отдельного исследования; молекулярная дедупликация не подтверждена"
    return ranked


@app.get("/api/search")
def search_studies(
    q: str = Query("", max_length=500),
    phase: str | None = Query(None),
    geography: list[str] | None = Query(None),
    start_year: int | None = Query(None, ge=1900, le=2100),
    end_year: int | None = Query(None, ge=1900, le=2100),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    diagnostics: bool = Query(True),
) -> dict:
    """Multilingual lexical/entity search shared by dossiers and monitors."""
    if start_year is not None and end_year is not None and start_year > end_year:
        raise HTTPException(422, "Год начала должен быть не позже года окончания")
    countries = tuple(sorted(set(geography or ())))
    key = (db.registry_revision(), q, phase, countries, start_year, end_year, limit, offset, diagnostics)
    return search_cache.get(key, lambda: search.search(
        q, phase=phase, geographies=countries,
        start_year=start_year, end_year=end_year, limit=limit, offset=offset,
        include_diagnostics=diagnostics, include_raw=False,
    ))


@app.get("/api/dossiers")
def dossiers(limit: int = Query(20, ge=1, le=100), q: str | None = None) -> list[dict]:
    """Molecule-centred cards backed by the shared entity index."""
    return molecule_dossiers(limit, q)


def molecule_dossiers(limit: int, q: str | None = None, exact_name: str | None = None) -> list[dict]:
    molecule_filter = ""
    params: list = []
    if q:
        found = search.search(q, limit=1000, include_raw=False)
        study_ids = [row["nct_id"] for row in found["results"]]
        if not study_ids:
            return []
        molecule_filter = " WHERE sm.study_id IN (" + ",".join("?" for _ in study_ids) + ")"
        params.extend(study_ids)
    rows = db.query("""SELECT sm.molecule_id,sm.raw_name,sm.status identity_status,sm.confidence,
        m.canonical_name,s.nct_id,s.title,s.phase,s.status,s.conditions,s.enrollment,s.results_first_posted,
        s.source_name,s.last_update_posted
        FROM study_molecules sm JOIN molecules m ON m.molecule_id=sm.molecule_id
        JOIN studies s ON s.nct_id=sm.study_id""" + molecule_filter + " ORDER BY s.last_update_posted DESC", params)
    grouped: dict[str, list[dict]] = {}
    wanted = exact_name.casefold() if exact_name else None
    for row in rows:
        name = row.get("canonical_name") or row.get("raw_name")
        if name.casefold() in {"placebo", "standard of care", "best supportive care", "no intervention"}:
            continue
        if wanted is not None and name.casefold() != wanted:
            continue
        grouped.setdefault(row["molecule_id"], []).append({**row, "drug_name": name})
    groups = sorted(grouped.items(), key=lambda item: (
        -len({row["nct_id"] for row in item[1]}), item[1][0]["drug_name"].casefold()
    ))[:limit]
    if not groups:
        return []
    names = [items[0]["drug_name"] for _, items in groups]
    placeholders = ",".join("?" for _ in names)
    alias_rows = db.query(f"SELECT alias,canonical FROM molecule_aliases WHERE canonical IN ({placeholders})", names)
    alias_map: dict[str, list[str]] = {}
    for alias in alias_rows:
        alias_map.setdefault(alias.get("canonical") or "", []).append(alias["alias"])
    result = []
    for key, records in groups:
        aliases = alias_map.get(records[0]["drug_name"], [])
        phases = sorted({r.get("phase") for r in records if r.get("phase")})
        statuses = sorted({r.get("status") for r in records if r.get("status")})
        studies = {r["nct_id"]: r for r in records}
        context = studies.values()
        placeholders = ",".join("?" for _ in studies)
        sites = db.query(f"SELECT DISTINCT country_code,country_name FROM trial_sites WHERE study_id IN ({placeholders})", list(studies))
        source_names = sorted({x.get("source_name") or "unknown" for x in context})
        primary_source = source_names[0] if len(source_names) == 1 else "multiple"
        result.append({
            "candidate_name": records[0]["drug_name"],
            "molecule_id": key,
            "aliases": sorted(set(aliases)),
            "identity_status": records[0].get("identity_status") or "unverified",
            "identity_confidence": records[0].get("confidence") or 0,
            "identity_warning": "Идентичность подтверждена внешним ID только для статуса verified_identifier; остальные связи требуют проверки.",
            "study_count": len({r["nct_id"] for r in records}),
            "studies": [{"nct_id": r["nct_id"], "title": r["title"], "phase": r["phase"],
                         "status": r["status"], "condition": r["conditions"],
                         "enrollment": r["enrollment"], "results_posted": bool(r["results_first_posted"]),
                         "source_url": (f"https://clinicaltrials.gov/study/{r['nct_id']}"
                                        if r.get("source_name") == "clinicaltrials.gov"
                                        else None)}
                        for r in context],
            "phases": phases,
            "statuses": statuses,
            "source_names": source_names,
            "geographies": sorted({code for site in sites
                                    if (code := site.get("country_code") or site.get("country_name"))}),
            "phase_context": {phase: sum(1 for x in context if phase in str(x.get("phase") or "").split("+"))
                              for phase in ("EARLY_PHASE1", "PHASE1", "PHASE2", "PHASE3", "PHASE4", "NA")},
            "recommendation": "наблюдать / требуется экспертная проверка",
            "recommendation_basis": ["Нет проверенной оценки эффекта и безопасности",
                                     "Нет интегрированных данных о конкурентах, правах и рынке РФ"],
            "data_gaps": ["Молекулярная идентичность", "Результаты и безопасность",
                          "Альтернативы в РФ и клинические рекомендации", "Патенты и права",
                          "Популяция, цена и доступность терапии в РФ"],
            "source": primary_source,
        })
    for item in result:
        item["studies"] = sorted(item["studies"], key=lambda x: x["nct_id"])[:8]
    return result


@app.get("/api/dossiers/{candidate_name}")
def dossier(candidate_name: str) -> dict:
    matches = molecule_dossiers(1, exact_name=candidate_name)
    if not matches:
        raise HTTPException(404, "Кандидат не найден")
    return matches[0]


@app.get("/api/snapshots")
def snapshots() -> list[dict]:
    runs = db.query("SELECT * FROM source_runs ORDER BY completed_at DESC")
    if runs:
        return runs
    tags = db.query("SELECT snapshot_tag, MIN(retrieved_at) AS started_at, MAX(retrieved_at) AS completed_at, COUNT(DISTINCT nct_id) AS records_saved, COUNT(*) AS versions FROM study_versions GROUP BY snapshot_tag ORDER BY snapshot_tag")
    return [{"source": "clinicaltrials.gov", "status": "loaded_snapshot", "records_read": x["records_saved"],
             "records_saved": x["records_saved"], "events_saved": None, **x} for x in tags]


@app.get("/api/sources")
def sources() -> list[dict]:
    """Current official-source coverage and availability."""
    return db.query("SELECT * FROM source_status ORDER BY region,kind,source")


@app.get("/api/snapshot-comparison")
def snapshot_comparison() -> dict:
    runs = db.query("SELECT * FROM source_runs WHERE source='clinicaltrials.gov' AND status='completed' ORDER BY completed_at")
    if not runs:
        runs = db.query("SELECT snapshot_tag, MIN(retrieved_at) AS completed_at FROM study_versions GROUP BY snapshot_tag ORDER BY snapshot_tag")
    if len(runs) < 2:
        return {"ready": False, "runs": runs,
                "message": "Для сравнения нужны минимум два завершенных прогона. Первый доступный снимок за 2026-11-27 загружен; запустите следующий сбор с новым tag."}
    first, last = runs[0], runs[-1]
    first_ids = {r["nct_id"] for r in db.query("SELECT DISTINCT nct_id FROM study_versions WHERE snapshot_tag=?", [first["snapshot_tag"]])}
    last_ids = {r["nct_id"] for r in db.query("SELECT DISTINCT nct_id FROM study_versions WHERE snapshot_tag=?", [last["snapshot_tag"]])}
    return {"ready": True, "from": first["snapshot_tag"], "to": last["snapshot_tag"],
            "new_studies": len(last_ids - first_ids), "removed_or_not_in_snapshot": len(first_ids - last_ids),
            "studies_in_first": len(first_ids), "studies_in_last": len(last_ids),
            "interpretation": "Разница по записям наблюдения; не является оценкой клинической эффективности."}


@app.get("/api/studies/{nct_id}/dossier.docx")
def export_dossier_docx(nct_id: str):
    from io import BytesIO
    from docx import Document
    from fastapi.responses import StreamingResponse
    data = full_dossier(nct_id)
    document = Document()
    document.add_heading(f"МедРадар · {data['molecule_name']}", 0)
    document.add_paragraph(f"Исследование: {data['study_title'] or 'Без названия'}")
    document.add_paragraph(f"Источник: {data['source_url']}")
    document.add_paragraph(f"{data['phase_label']} · {data['status_label']}")

    def add_citations(citations):
        for citation in citations:
            document.add_paragraph(f"«{citation['quote']}» — {citation['title']} · {citation['url']}", style="Caption")

    document.add_heading("Резюме молекулы", level=1)
    for claim in data["executive_summary"].get("claims", []):
        document.add_paragraph(claim["text"])
        add_citations(claim["citations"])
    for section in data["sections"]:
        document.add_heading(section["title"], level=1)
        for fact in section["facts"]:
            document.add_paragraph(f"{fact['label']}: {fact['text']}")
            add_citations(fact["citations"])
        for outcome in section.get("result_tables", []):
            document.add_heading(outcome["title"], level=2)
            document.add_paragraph(f"Единицы: {outcome['unit']} · Срок: {outcome['time_frame']}")
            table = document.add_table(rows=1, cols=2)
            table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Группа", "Результат"
            for row in outcome["rows"]:
                cells = table.add_row().cells
                cells[0].text, cells[1].text = row["group"], row["value"]
            add_citations(outcome["citations"])
            for analysis in outcome["analyses"]:
                document.add_paragraph(analysis["text"])
                add_citations(analysis["citations"])
        if section.get("safety_rows"):
            document.add_heading("Безопасность: участников с явлением / под наблюдением", level=2)
            table = document.add_table(rows=1, cols=4)
            for cell, label in zip(table.rows[0].cells, ("Группа", "Серьёзные явления", "Прочие явления", "Смерти")):
                cell.text = label
            for row in section["safety_rows"]:
                cells = table.add_row().cells
                for cell, value in zip(cells, (row["group"], row["serious"]["text"], row["other"]["text"], row["deaths"]["text"])):
                    cell.text = value
        if section["key"] == "rf_demand":
            calc = data["rf_demand"]["economic_calculation"]
            document.add_paragraph(data["rf_demand"]["note"])
            document.add_paragraph(calc["formula"])
            for year in calc["annual_forecast"]:
                document.add_paragraph(f"{year['year']}: выручка {year['revenue_rub']:,} ₽; приведённая стоимость {year['present_value_rub']:,} ₽")
            document.add_paragraph(f"Приведённая выручка за 5 лет: {calc['npv_5y_rub']:,} ₽. Затраты и инвестиции не учтены.")
        for gap in section["gaps"]:
            document.add_paragraph(gap, style="List Bullet")
    stream = BytesIO()
    document.save(stream)
    stream.seek(0)
    return StreamingResponse(stream, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                             headers={"Content-Disposition": f"attachment; filename=dossier-{nct_id}.docx"})


@app.get("/api/studies/{nct_id}/dossier")
def study_dossier(nct_id: str) -> dict:
    rows = db.query("SELECT * FROM studies WHERE nct_id=?", [nct_id])
    if not rows:
        raise HTTPException(404, "Исследование не найдено")
    rec = rows[0]
    raw = json.loads(rec["raw_json"])
    proto = raw.get("protocolSection", {})
    results = raw.get("resultsSection", {})
    design = proto.get("designModule", {})
    outcomes = proto.get("outcomesModule", {})
    refs = (proto.get("referencesModule", {}) or {}).get("references", [])
    result_measures = (results.get("outcomeMeasuresModule", {}) or {}).get("outcomeMeasures", [])
    if not result_measures:
        result_measures = outcomes.get("primaryOutcomes", []) + outcomes.get("secondaryOutcomes", [])
    adverse_events = results.get("adverseEventsModule", {}) or {}
    evidence = db.query("SELECT * FROM manual_evidence WHERE entity_type='study' AND entity_id=?", [nct_id])
    return {
        "nct_id": nct_id, "molecule_name": _molecule_name(rec, raw),
        "title": rec["title"], "study_title": rec["title"], "phase": rec["phase"], "status": rec["status"],
        "source": rec["source_name"], "source_url": dossier_data.study_source_url(rec, raw),
        "source_dates": {"event_date": rec["start_date"], "published_at": rec["last_update_posted"], "retrieved_at": rec["retrieved_at"]},
        "drug_interventions": rec["drug_interventions"], "conditions": rec["conditions"],
        "sponsor": rec["sponsor"], "enrollment": rec["enrollment"],
        "study_design": design.get("designInfo"), "arms": (proto.get("armsInterventionsModule", {}) or {}).get("armGroups", []),
        "primary_outcomes": outcomes.get("primaryOutcomes", []), "secondary_outcomes": outcomes.get("secondaryOutcomes", []),
        "registry_results": result_measures, "adverse_events": adverse_events,
        "references": refs, "manual_evidence": evidence,
        "fda_records": [],
        "evidence_status": "registry_results_available" if results else "protocol_only_no_structured_results",
        "score": score.score_study(rec)[0], "score_reasons": score.score_study(rec)[1],
        "limitations": ["Реестровая запись не заменяет публикацию и клиническую оценку результатов.",
                        "Досье не сверяет клинические рекомендации или лечение, доступное в РФ.",
                        "Патентная чистота, права и производственные возможности не установлены.",
                        "Баллы описывают сигналы записи, не вероятность успеха."],
    }


@app.post("/api/studies/{nct_id}/refresh")
def refresh_study(nct_id: str) -> dict:
    """Refresh one full ClinicalTrials.gov record and persist the version."""
    from collectors.common import CTGOV_BASE, http_get_json, utcnow_iso
    from collectors.collect_clinicaltrials import parse_study
    try:
        raw = http_get_json(f"{CTGOV_BASE}/{nct_id}")
    except Exception as exc:
        raise HTTPException(502, f"ClinicalTrials.gov request failed: {exc}") from exc
    retrieved_at = utcnow_iso()
    rec, events = parse_study(raw, retrieved_at)
    if not rec:
        raise HTTPException(404, "Запись не найдена или не соответствует фильтру I/II фаз")
    import hashlib
    content_hash = hashlib.sha256(rec["raw_json"].encode("utf-8")).hexdigest()
    with db.get_conn() as conn:
        db.upsert_study(conn, rec)
        conn.execute("INSERT OR IGNORE INTO study_versions (nct_id,retrieved_at,snapshot_tag,content_hash,raw_json) VALUES (?,?,?,?,?)",
                     (nct_id, retrieved_at, retrieved_at[:10], content_hash, rec["raw_json"]))
        for event in events:
            db.insert_event(conn, event)
    return {"nct_id": nct_id, "refreshed_at": retrieved_at, "content_hash": content_hash,
            "results_section_present": bool(raw.get("resultsSection")),
            "source_url": f"https://clinicaltrials.gov/study/{nct_id}",
            "message": "Свежая полная запись загружена; проверьте результаты и связанные публикации."}


@app.post("/api/studies/{nct_id}/cohort")
def extract_study_cohort(nct_id: str) -> dict:
    rec = study(nct_id)
    raw = rec["raw"]
    criteria = (((raw.get("protocolSection") or {}).get("eligibilityModule") or {}).get("eligibilityCriteria") or "")
    if not criteria:
        raise HTTPException(422, "В записи нет критериев когорты")
    result = llm_extract.extract_cohort(nct_id, criteria)
    if result is None:
        raise HTTPException(503, "LLM не настроена или ответ не прошел проверку схемы/цитат")
    return {"nct_id": nct_id, "extraction": result,
            "source_url": dossier_data.study_source_url(rec, raw), "review_status": "needs_human_review"}


class EvidenceInput(BaseModel):
    field: str = Field(min_length=1, max_length=100)
    value: str | None = Field(None, max_length=5000)
    source_name: str = Field(min_length=1, max_length=200)
    source_url: str = Field(min_length=8, max_length=1000)
    source_date: str | None = None
    excerpt: str | None = Field(None, max_length=5000)
    reviewed_by: str | None = Field(None, max_length=200)
    status: str = Field("unreviewed", pattern="^(unreviewed|verified|conflict|unavailable)$")


@app.post("/api/studies/{nct_id}/evidence")
def add_evidence(nct_id: str, evidence: EvidenceInput) -> dict:
    if not db.query("SELECT nct_id FROM studies WHERE nct_id=?", [nct_id]):
        raise HTTPException(404, "Исследование не найдено")
    if evidence.source_url.startswith("https://clinicaltrials.gov/study/"):
        allowed = evidence.source_url.removeprefix("https://clinicaltrials.gov/study/").split("?", 1)[0].rstrip("/")
        if allowed != nct_id:
            raise HTTPException(422, "Ссылка должна вести на ту же запись ClinicalTrials.gov")
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO manual_evidence (entity_type, entity_id, field, value, source_name, source_url, source_date, excerpt, reviewed_by, reviewed_at, status) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(entity_type, entity_id, field, source_url, source_date) DO UPDATE SET value=excluded.value, source_name=excluded.source_name, excerpt=excluded.excerpt, reviewed_by=excluded.reviewed_by, reviewed_at=excluded.reviewed_at, status=excluded.status",
            ("study", nct_id, evidence.field, evidence.value, evidence.source_name, evidence.source_url,
             evidence.source_date, evidence.excerpt, evidence.reviewed_by,
             __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(), evidence.status),
        )
        return {"id": cur.lastrowid, "status": evidence.status}


class GenRequest(BaseModel):
    context: str | None = Field(None, max_length=4000)
    market: str = Field("ru", pattern="^(ru|foreign)$")


@app.post("/api/studies/{nct_id}/llm-dossier")
def generate_llm_dossier(nct_id: str, req: GenRequest) -> dict:
    """Полное досье в той же схеме, что и три примера; цитаты проверяются по полям."""
    if not re.fullmatch(r"NCT\d{8}", nct_id):
        raise HTTPException(422, "Введите идентификатор в формате NCT01856192")
    rec = study(nct_id)
    report = complete_dossier(rec, rec["raw"], allow_remote=bool(llm_extract._api_url_and_key()[1]))
    if req.context:
        report["user_context"] = req.context
    return report


@app.get("/api/geo-data")
def geo_data() -> dict:
    """Сводка открытых источников по Японии, Китаю и РФ: что проверяемо, что — пробел."""
    from collectors.collect_geography import SNAPSHOT
    snapshots = json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists() else {}
    return {
        "snapshots": snapshots,
        "japan": [
            {"label": "Реестр исследований",
             "rows": [
                 {"link": "https://jrct.mhlw.go.jp/", "text": "jRCT — реестр исследований; серверный запрос вернул HTTP 403"},
                 {"link": "https://rctportal.mhlw.go.jp/en/", "text": "MHLW — портал поиска исследований"},
             ]},
            {"label": "Регулятор",
             "rows": [
                 {"link": "https://www.pmda.go.jp/english/review-services/reviews/approved-information/drugs/0002.html", "text": "PMDA — одобрения и отчёты регулятора"},
             ]},
            {"label": "Рынок",
             "rows": [
                 {"ok": True,  "text": "Yano Research / IQVIA Japan публикуют размеры сегментов (платно, агрегаты открытые)"},
                 {"gap": True, "text": "Цены и объёмы японского рынка не в модели"},
             ]},
        ],
        "china": [
            {"label": "Реестр исследований",
             "rows": [
                 {"link": "https://www.chictr.org.cn/", "text": "ChiCTR — реестр клинических исследований"},
                 {"link": "https://www.chinadrugtrials.org.cn/", "text": "CDE — реестр исследований лекарственных препаратов"},
             ]},
            {"label": "Регулятор",
             "rows": [
                 {"link": "https://english.nmpa.gov.cn/", "text": "NMPA — регуляторные публикации"},
             ]},
            {"label": "Рынок",
             "rows": [
                 {"ok": True,  "text": "NMPA annual reports + Menet/医药经济报 дают открытые ориентиры объёма"},
                 {"gap": True, "text": "Цены NRDL (госзакупки) и объёмы не в модели"},
             ]},
        ],
        "russia": [
            {"label": "Реестр исследований",
             "rows": [
                 {"ok": True,  "text": "Minzdrav реестр разрешений на клинисследования — публикация по приказу, открытый доступ"},
                 {"gap": True, "text": "Российские исследования не собираются — слепая зона по локальным конкурентам"},
             ]},
            {"label": "Регулятор",
             "rows": [
                 {"ok": True,  "text": "ГРЛС (grls.rosminzdrav.ru) — госреестр ЛС, открытые данные по регистрациям"},
                 {"ok": True,  "text": "ЕГИСП (drugs-spravochnik) — справочник зарегистрированных препаратов"},
                 {"gap": True, "text": "ГРЛС не интегрирован — альтернативы РФ в досье не подставляются автоматически"},
             ]},
            {"label": "Рынок и потребность",
             "rows": [
                 {"ok": True,  "text": "Росстат — численность нозологических групп (заболеваемость), открытые таблицы"},
                 {"ok": True,  "text": "Клинические рекомендации Минздрава — опубликованы, задают стандарт терапии"},
                 {"gap": True, "text": "Ни численность когорты, ни чистая цена не подставлены — в расчёте редактируемые допущения"},
             ]},
            {"label": "Права",
             "rows": [
                 {"ok": True,  "text": "Роспатент / ЕАПО — открытые базы патентов, поиск по CAS/названию возможен"},
                 {"gap": True, "text": "Патентная проверка не автоматизирована — freedom-to-operate не установлен"},
             ]},
        ],
        "note": "Сводка по состоянию открытых источников; интеграция в пайплайн — этап 2.",
    }


@app.get("/api/studies/{nct_id}")
def study(nct_id: str) -> dict:
    rows = db.query("SELECT * FROM studies WHERE nct_id=?", [nct_id])
    if not rows:
        raise HTTPException(404, "Исследование не найдено")
    rec = rows[0]
    s, reasons = score.score_study(rec)
    rec["raw"] = json.loads(rec.pop("raw_json"))
    rec["score"] = s
    rec["score_reasons"] = reasons
    return rec


class CalcParams(BaseModel):
    """Параметры модели РФ. Все — явные редактируемые допущения (требование кейса)."""
    cohort_size: int = Field(1000, ge=1)
    access_share: float = Field(0.6, ge=0.0, le=1.0)
    prescription_share: float = Field(0.2, ge=0.0, le=1.0)
    months_per_patient: int = Field(6, ge=1, le=36)
    packs_per_month: int = Field(1, ge=1, le=10)
    price_rub: int = Field(40000, ge=100)
    launch_year: int = Field(2030, ge=2020, le=2060)
    valuation_year: int = Field(2026, ge=2020, le=2060)
    discount_rate: float = Field(0.15, ge=0.0, le=0.95)
    annual_patient_growth_rate: float = Field(0.05, ge=-0.95, le=1.0)
    market: str = Field("ru", pattern="^(ru|foreign)$")


class AnalogPriceRequest(BaseModel):
    molecule: str = Field(min_length=2, max_length=200)
    refresh: bool = False


class TranslationRequest(BaseModel):
    text: str = Field(min_length=1, max_length=12000)


@app.post("/api/llm/translate")
def translate_source_text(payload: TranslationRequest) -> dict:
    translation = llm_extract.translate_text(payload.text)
    return {"translation": translation or "Перевод недоступен"}


@app.post("/api/economics/analog-price")
def economics_analog_price(payload: AnalogPriceRequest) -> dict:
    """Ориентир цены упаковки по российским аналогам."""
    try:
        return analog_prices.search_price(payload.molecule, refresh=payload.refresh)
    except Exception as exc:
        return {"status": "error", "molecule": payload.molecule,
                "suggested_price_rub": 0, "note": "Сервис цен временно недоступен: " + str(exc)}


@app.post("/api/calc")
def calc(p: CalcParams) -> dict:
    """Расчёт потребности и выручки: base + сценарии low/base/high."""
    params = p.model_dump()
    if params["launch_year"] < params["valuation_year"]:
        raise HTTPException(422, "Год запуска не может быть раньше года оценки")
    return {"base": economics.compute(params),
            "scenarios": economics.scenarios(params)}


@app.post("/api/economics/analyse")
def analyse_economics(p: CalcParams) -> dict:
    params = p.model_dump(exclude={"market"})
    if params["launch_year"] < params["valuation_year"]:
        raise HTTPException(422, "Год запуска не может быть раньше года оценки")
    return analyse_economic_growth("Кандидат", "Показание не задано", params, p.market)


@app.get("/api/featured-dossiers")
def featured_dossiers() -> list[dict]:
    """Three distinct candidates, ranked across the database by signal and evidence completeness."""
    selected, population = featured_selection()
    out = []
    for rank, item in enumerate(selected[:3], start=1):
        report = complete_dossier(item["rec"], item["raw"], allow_remote=False)
        report.update({"featured_rank": rank, "featured_quality_score": item["quality"],
                       "selection_basis": "65% — фаза, статус и доступность результатов; 35% — полнота восьми полей реестра.",
                       "selection_population": population})
        out.append(report)
    return out


def load_featured_selection() -> tuple[list[dict], int]:
    # Completeness contributes at most 35 points. Fetch raw records in
    # descending score order and stop only when the remaining upper bound
    # cannot tie the tenth distinct molecule's actual quality.
    with db.read_conn() as conn:
        population = conn.execute("SELECT COUNT(*) FROM studies").fetchone()[0]
        rows = conn.execute("""
            SELECT nct_id, phase, status, drug_interventions, results_first_posted, enrollment
            FROM studies INDEXED BY idx_studies_search_meta
            WHERE drug_interventions <> ''
              AND (status IS NULL OR status NOT IN ('TERMINATED', 'WITHDRAWN', 'SUSPENDED'))
        """).fetchall()
        scores = sorted(((score.score_study(dict(row))[0], row["nct_id"]) for row in rows), reverse=True)
        selected = []
        batch_size = 128
        for start in range(0, len(scores), batch_size):
            ceiling = round(scores[start][0] * .65 + 35, 1)
            if len(selected) == 10 and ceiling < selected[-1]["quality"]:
                break
            ids = [study_id for _, study_id in scores[start:start + batch_size]]
            placeholders = ",".join("?" for _ in ids)
            records = conn.execute(f"SELECT * FROM studies WHERE nct_id IN ({placeholders})", ids)
            batch = dossier_data.select_featured((dict(row) for row in records), limit=10)
            selected = dossier_data.rank_distinct([*selected, *batch], limit=10)
    return selected, population


def featured_selection() -> tuple[list[dict], int]:
    return featured_cache.get(db.registry_revision(), load_featured_selection)


@app.get("/api/featured-candidates")
def featured_candidates(limit: int = Query(10, ge=1, le=10)) -> list[dict]:
    """Lightweight top list; a full dossier is loaded only for the selected candidate."""
    selected, _ = featured_selection()
    return [{"nct_id": item["rec"]["nct_id"], "molecule_name": dossier_data.molecule_name(item["rec"], item["raw"]),
             "study_title": item["rec"].get("title"), "phase": item["rec"].get("phase"),
             "status": item["rec"].get("status"), "quality": item["quality"],
             "completeness": item["completeness"], "rank": rank}
             for rank, item in enumerate(selected[:limit], start=1)]


@app.get("/api/release-candidates")
def release_candidates(limit: int = Query(10, ge=1, le=10)) -> list[dict]:
    """Release cards with study facts, based on the same distinct-molecule ranking."""
    selected, _ = featured_selection()
    out = []
    for rank, item in enumerate(selected[:limit], start=1):
        rec = item["rec"]
        raw = item["raw"]
        out.append({
            "nct_id": rec["nct_id"],
            "molecule_name": dossier_data.molecule_name(rec, raw),
            "study_title": rec.get("title"),
            "conditions": rec.get("conditions"),
            "phase": rec.get("phase"),
            "phase_label": dossier_data.human_phase(rec.get("phase")),
            "status": rec.get("status"),
            "sponsor": rec.get("sponsor"),
            "enrollment": rec.get("enrollment"),
            "updated_at": rec.get("last_update_posted"),
            "source_name": rec.get("source_name"),
            "results_posted": bool(rec.get("results_first_posted")),
            "quality": item["quality"],
            "completeness": item["completeness"],
            "rank": rank,
        })
    return out
