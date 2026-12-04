"""Assemble a forecast draft from candidate identity, public sources and supplied inputs."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import math
import os
import re

from . import routerai
from .model import METADATA_FIELDS, SCENARIOS, SCENARIO_FIELDS, SCHEMA_VERSION, InputError, calculate
from .research_sources import NCT, NDC, PUBLIC_SOURCES, UUID, SourceUnavailable, clean_term, get_json


IDENTITY_KEYS = ("candidate_id", "candidate_name", "cohort_id", "cohort_label")
PARAMETER_KEYS = {"dose_unit_label", "scenarios", "sources", "evidence"} | {
    field for field in METADATA_FIELDS if "." not in field and field != "cohort_label"
}
RESEARCH_FIELDS = {
    "eligible_patients_by_month": "Число новых подходящих пациентов в РФ за период",
    "access_share": "Доступ к диагностике и финансированию терапии в РФ",
    "duration_months": "Опубликованная фактическая длительность терапии в сходной когорте",
    "dose_units": "Доза и измеримая единица расхода для указанного показания",
    "administrations_per_month": "Частота применения для указанного показания",
    "units_per_pack": "Количество единиц и дозировка в зарегистрированной упаковке в РФ",
    "net_price_per_pack_rub": "Контрактная цена сопоставимых упаковок в РФ",
    "prescription_share": "Фактическая доля назначений или данные о сопоставимых схемах в РФ",
    "launch_month": "Публичный статус регистрации и обращения препарата в РФ",
}
ECONOMIC_CONTEXT_FIELDS = (
    "Заболеваемость и распространённость в РФ с годом и знаменателем",
    "Тренд и темп роста числа пациентов минимум за два сопоставимых периода",
    "Конкурентные препараты, линия терапии, регистрационный статус и доступность в РФ",
    "Размер и динамика финансируемого сегмента рынка",
)
UNIT_WORDS = {"tablet": "tablet|tablets|таблетка|таблетки", "capsule": "capsule|capsules|капсула|капсулы"}


def validate_request(payload):
    if not isinstance(payload, dict):
        raise InputError({"form": "Ожидается JSON-объект."})
    errors = {}
    version = payload.get("schema_version")
    if type(version) not in (int, float, Decimal) or version != SCHEMA_VERSION:
        errors["schema_version"] = "Поддерживается версия 1."
    raw = payload.get("dossier")
    if not isinstance(raw, dict):
        raise InputError({**errors, "dossier": "Укажите кандидата и выбранную когорту из досье."})
    dossier = {}
    for key in (*IDENTITY_KEYS, "ingredient", "condition_query"):
        value = raw.get(key)
        limit = 700 if key == "cohort_label" else 200
        if not isinstance(value, str) or not clean_term(value) or len(value.strip()) > limit:
            errors[f"dossier.{key}"] = f"Укажите непустой текст до {limit} символов."
        else:
            dossier[key] = value.strip()
    for key, limit, pattern in (("aliases", 8, None), ("trial_ids", 3, NCT)):
        values = raw.get(key, [])
        if (not isinstance(values, list) or len(values) > limit or any(
            not isinstance(value, str) or len(value) > 100 or not clean_term(value)
            or (pattern and not re.fullmatch(pattern, value.upper())) for value in values
        )):
            errors[f"dossier.{key}"] = f"Укажите список из 0–{limit} значений."
        else:
            normalized = [value.upper() if pattern else value.strip() for value in values]
            dossier[key] = list(dict.fromkeys(normalized))
    for key, pattern in (("spl_set_id", UUID), ("reference_pack_ndc", NDC)):
        value = raw.get(key)
        if value is not None:
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                errors[f"dossier.{key}"] = "Некорректный идентификатор источника."
            else:
                dossier[key] = value.lower()

    parameters = payload.get("parameters", {})
    if not isinstance(parameters, dict):
        errors["parameters"] = "Ожидается объект с доступными параметрами расчёта."
        parameters = {}
    for key in parameters.keys() - PARAMETER_KEYS:
        errors[f"parameters.{key}"] = "Неизвестное поле параметров."
    for key in ("sources", "evidence", "scenarios"):
        if not isinstance(parameters.get(key, {}), dict):
            errors[f"parameters.{key}"] = "Ожидается объект."
    scenarios = parameters.get("scenarios", {})
    if isinstance(scenarios, dict):
        for key, scenario in scenarios.items():
            if key not in SCENARIOS or not isinstance(scenario, dict):
                errors[f"parameters.scenarios.{key}"] = "Допустимы объекты low, base и high."
            elif scenario.keys() - set(SCENARIO_FIELDS):
                errors[f"parameters.scenarios.{key}"] = "Неизвестные параметры сценария."
    use_routerai = payload.get("use_routerai", False)
    if type(use_routerai) is not bool:
        errors["use_routerai"] = "Укажите true или false."
    if errors:
        raise InputError(errors)
    return dossier, parameters, use_routerai


def run_source(adapter, dossier, fetch):
    try:
        records = adapter(dossier, fetch)
    except SourceUnavailable as error:
        return [], {"status": "unavailable", "count": 0, "note": str(error)}
    except (AttributeError, KeyError, TypeError):
        return [], {"status": "unavailable", "count": 0, "note": "Формат ответа источника изменился."}
    return records, {"status": "found" if records else "not_found", "count": len(records), "note": ""}


def field_present(draft, path):
    if path.startswith("scenarios."):
        _, scenario, key = path.split(".")
        return draft["scenarios"][scenario].get(key) is not None
    return draft.get(path) is not None


def create_draft(dossier, parameters):
    draft = {
        "schema_version": SCHEMA_VERSION, **{key: dossier[key] for key in IDENTITY_KEYS},
        **deepcopy(parameters),
    }
    draft.setdefault("sources", {})
    draft.setdefault("evidence", {})
    draft.setdefault("scenarios", {})
    for scenario in SCENARIOS:
        draft["scenarios"].setdefault(scenario, {})
    for field in METADATA_FIELDS:
        if field != "cohort_label" and field_present(draft, field):
            draft["evidence"].setdefault(field, {
                "status": "assumption", "note": "Значение передано в параметрах исследования.",
            })
    return draft


def dosage_text(value):
    if not isinstance(value, str):
        return ""
    return clean_term(value.casefold().replace("мг", "mg"))


def set_reference_pack(draft, dossier, records, check):
    target = dossier.get("reference_pack_ndc")
    if not target or draft.get("units_per_pack") is not None:
        return
    matches = [
        (record["source_id"], pack)
        for record in records if record["kind"] == "market_packages"
        for pack in record["data"]["packages"] if pack["ndc"] == target
    ]
    if check["status"] == "unavailable":
        draft["evidence"].setdefault("units_per_pack", {
            "status": "unavailable", "note": "DailyMed недоступен для проверки выбранного NDC.",
        })
        return
    source_ids = list(dict.fromkeys(source_id for source_id, _ in matches))
    presentations = {(pack["units_per_pack"], pack["strength"], pack["dose_unit"]) for _, pack in matches}
    if len(presentations) > 1:
        draft["evidence"].setdefault("units_per_pack", {
            "status": "conflicting", "source_ids": source_ids,
            "note": "Для одного NDC найдены разные характеристики упаковки.",
        })
        return
    for count, strength, unit in presentations:
        unit_label = dosage_text(draft.get("dose_unit_label"))
        strength_label = dosage_text(strength)
        if (count and strength_label and unit in UNIT_WORDS
                and re.search(rf"\b(?:{UNIT_WORDS[unit]})\b", unit_label)
                and re.search(rf"\b{re.escape(strength_label)}\b", unit_label)):
            draft["units_per_pack"] = count
            draft["evidence"]["units_per_pack"] = {
                "status": "assumption", "source_ids": source_ids,
                "note": f"Для сценария РФ явно выбрана упаковка США NDC {target}.",
            }
            return
    draft["evidence"].setdefault("units_per_pack", {
        "status": "missing", "source_ids": source_ids,
        "note": "Нужна подтверждённая упаковка либо совпадающие единица и дозировка выбранного NDC.",
    })


def json_values(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value() and value.adjusted() <= 15:
            return int(value)
        numeric = float(value)
        return numeric if math.isfinite(numeric) and Decimal(str(numeric)) == value else str(value)
    if isinstance(value, list):
        return [json_values(item) for item in value]
    if isinstance(value, dict):
        return {key: json_values(item) for key, item in value.items()}
    return value


def fields_for_web_search(evidence):
    fields = set()
    for path in METADATA_FIELDS:
        label = RESEARCH_FIELDS.get(path.rsplit(".", 1)[-1])
        entry = evidence.get(path)
        if label and (not isinstance(entry, dict) or entry.get("status") != "sourced"):
            fields.add(label)
    return sorted(fields | set(ECONOMIC_CONTEXT_FIELDS))


def research(payload, *, fetch=get_json, web_search=routerai.search):
    """Return source findings and a pending or calculated forecast draft."""
    dossier, parameters, use_routerai = validate_request(payload)
    draft = create_draft(dossier, parameters)
    checks = {}
    findings = []
    with ThreadPoolExecutor(max_workers=len(PUBLIC_SOURCES)) as pool:
        futures = {name: pool.submit(run_source, adapter, dossier, fetch) for name, adapter in PUBLIC_SOURCES}
        for name, future in futures.items():
            records, checks[name] = future.result()
            findings.extend(records)
    for record in findings:
        draft["sources"][record["source_id"]] = record["source"]
    set_reference_pack(draft, dossier, findings, checks["dailymed"])

    result = None
    blocking = {}
    try:
        result = calculate(draft)
    except InputError as error:
        blocking = error.fields

    web_summary = None
    checks["routerai"] = {"status": "skipped", "count": 0, "note": "Веб-поиск выключен в запросе."}
    if use_routerai:
        key = os.getenv("ROUTERAI_API_KEY", "").strip()
        if not key:
            checks["routerai"] = {"status": "not_configured", "count": 0,
                                  "note": "На сервере не задан ROUTERAI_API_KEY."}
        else:
            fields = fields_for_web_search(draft["evidence"])
            if fields:
                try:
                    records, web_summary = web_search(
                        dossier, fields, api_key=key,
                        model=os.getenv("ROUTERAI_MODEL") or routerai.DEFAULT_MODEL,
                    )
                except SourceUnavailable as error:
                    checks["routerai"] = {"status": "unavailable", "count": 0, "note": str(error)}
                else:
                    findings.extend(records)
                    checks["routerai"] = {"status": "found" if records else "not_found",
                                          "count": len(records), "note": ""}
            else:
                checks["routerai"]["note"] = "У всех исследуемых полей уже указаны источники."

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "ready" if result else "needs_input",
        "draft": json_values(draft),
        "findings": findings,
        "source_checks": checks,
        "blocking_fields": blocking,
        "web_summary": web_summary,
        "result": result,
    }
