"""Deterministic monthly demand and net revenue forecast for one Russian cohort."""

from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext
import re


SCENARIOS = ("low", "base", "high")
SCENARIO_FIELDS = ("launch_month", "prescription_share", "net_price_per_pack_rub")
METADATA_FIELDS = (
    "cohort_label", "forecast_year", "eligible_patients_by_month", "access_share",
    "duration_months", "dose_units", "administrations_per_month", "units_per_pack",
) + tuple(f"scenarios.{scenario}.{field}" for scenario in SCENARIOS for field in SCENARIO_FIELDS)
METRICS = ("eligible_patients", "accessible_patients", "new_patients", "continuing_patients",
           "active_patients", "packs", "net_revenue_rub")
SOURCE_STATUSES = ("sourced", "case_example", "assumption", "missing", "conflicting", "unavailable")
SCHEMA_VERSION = 1
CENT = Decimal("0.01")


class InputError(ValueError):
    def __init__(self, fields):
        super().__init__("Некорректные параметры расчёта")
        self.fields = fields


def read_provenance(payload, errors):
    source_records = payload.get("sources", {})
    if not isinstance(source_records, dict):
        errors["sources"] = "Ожидается объект источников с уникальными ключами."
        source_records = {}
    sources = {}
    for source_id, source in source_records.items():
        path = f"sources.{source_id}"
        if not isinstance(source_id, str) or not source_id.strip() or not isinstance(source, dict):
            errors[path] = "Укажите идентификатор и карточку источника."
            continue
        sources[source_id] = {}
        for field in ("title", "locator"):
            value = source.get(field)
            if not isinstance(value, str) or not value.strip():
                errors[f"{path}.{field}"] = "Укажите непустое значение."
            sources[source_id][field] = value
        for field in ("event_date", "publication_date", "retrieved_date"):
            value = source.get(field)
            if value is not None:
                try:
                    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                        raise ValueError
                    date.fromisoformat(value)
                except ValueError:
                    errors[f"{path}.{field}"] = "Укажите корректную дату ГГГГ-ММ-ДД или null."
            sources[source_id][field] = value

    metadata = payload.get("evidence", {})
    if not isinstance(metadata, dict):
        errors["evidence"] = "Ожидается объект с данными о происхождении параметров."
        metadata = {}
    for key in metadata.keys() - set(METADATA_FIELDS):
        errors[f"evidence.{key}"] = "Неизвестный путь к параметру."
    evidence = {}
    for key in METADATA_FIELDS:
        path = f"evidence.{key}"
        entry = metadata.get(key, {"status": "missing"})
        if not isinstance(entry, dict):
            errors[path] = "Ожидается карточка происхождения параметра."
            continue
        status = entry.get("status")
        source_ids = entry.get("source_ids", [])
        note = entry.get("note", "")
        if status not in SOURCE_STATUSES:
            errors[f"{path}.status"] = "Неизвестный статус источника."
        if not isinstance(source_ids, list) or any(
            not isinstance(source_id, str) or source_id not in sources for source_id in source_ids
        ):
            errors[f"{path}.source_ids"] = "Укажите только идентификаторы из словаря sources."
        elif len(set(source_ids)) != len(source_ids):
            errors[f"{path}.source_ids"] = "Каждый источник должен быть указан один раз."
        elif status in ("sourced", "case_example", "conflicting") and not source_ids:
            errors[f"{path}.source_ids"] = "Для этого статуса нужен хотя бы один источник."
        if not isinstance(note, str):
            errors[f"{path}.note"] = "Укажите текстовое пояснение."
        evidence[key] = {"status": status, "source_ids": source_ids, "note": note}
    return sources, evidence


def validate(payload, errors):
    if not isinstance(payload, dict):
        raise InputError({"form": "Ожидается объект с параметрами расчёта."})

    def number(raw, key, minimum, maximum, places=0):
        if type(raw) not in (int, float, Decimal) or not Decimal(str(raw)).is_finite():
            errors[key] = "Введите число. Для нулевого значения укажите 0."
            return Decimal(0)
        value = Decimal(str(raw))
        if not minimum <= value <= maximum or value != round(value, places):
            precision = f" До {places} знаков после запятой." if places else " Только целые числа."
            errors[key] = f"Допустимый диапазон от {minimum} до {maximum}." + precision
        return value if value else Decimal(0)

    version = payload.get("schema_version")
    if type(version) not in (int, float, Decimal) or version != SCHEMA_VERSION:
        errors["schema_version"] = f"Поддерживаемая версия контракта: {SCHEMA_VERSION}."

    for field in ("candidate_id", "candidate_name", "cohort_id", "cohort_label", "dose_unit_label"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            errors[field] = "Укажите непустое значение."

    eligible = payload.get("eligible_patients_by_month")
    if not isinstance(eligible, list) or len(eligible) != 12:
        errors["eligible_patients_by_month"] = "Укажите 12 значений, с января по декабрь."
        eligible = []
    eligible = [
        number(value, f"eligible_patients_by_month.{index}", 0, 100_000_000)
        for index, value in enumerate(eligible)
    ]
    year = number(payload.get("forecast_year"), "forecast_year", 1900, 9999)
    access = number(payload.get("access_share"), "access_share", 0, 1, 6)
    duration = number(payload.get("duration_months"), "duration_months", 1, 120)
    dose = number(payload.get("dose_units"), "dose_units", Decimal("0.000001"), 1_000_000, 6)
    administrations = number(payload.get("administrations_per_month"), "administrations_per_month",
                             Decimal("0.000001"), 10_000, 6)
    pack_size = number(payload.get("units_per_pack"), "units_per_pack",
                       Decimal("0.000001"), 1_000_000, 6)

    scenarios = payload.get("scenarios")
    if not isinstance(scenarios, dict) or set(scenarios) != set(SCENARIOS):
        raise InputError({**errors, "scenarios": "Укажите сценарии low, base и high."})
    parsed = {}
    for name in SCENARIOS:
        path = f"scenarios.{name}"
        scenario = scenarios[name]
        if not isinstance(scenario, dict):
            errors[path] = "Ожидается объект сценария."
            continue
        share = number(scenario.get("prescription_share"), f"{path}.prescription_share", 0, 1, 6)
        price = number(scenario.get("net_price_per_pack_rub"), f"{path}.net_price_per_pack_rub",
                       0, 100_000_000, 2)
        launch = scenario.get("launch_month")
        try:
            if not isinstance(launch, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", launch):
                raise ValueError
            launch = date.fromisoformat(f"{launch}-01")
            if launch.year < 1900:
                raise ValueError
        except ValueError:
            errors[f"{path}.launch_month"] = "Укажите месяц запуска ГГГГ-ММ с годом от 1900."
        parsed[name] = (share, price, launch)

    return year, eligible, access, duration, dose * administrations, pack_size, parsed


def month_number(year, month):
    return year * 12 + month - 1


def packs_per_patient_by_treatment_month(monthly_dose, pack_size, duration):
    increments = []
    previous_total = Decimal(0)
    for month in range(1, duration + 1):
        total = (monthly_dose * month / pack_size).to_integral_value(rounding=ROUND_CEILING)
        increments.append(total - previous_total)
        previous_total = total
    return increments


def project(first_month, eligible, access, prescription_share, price, launch, pack_increments):
    launch_index = month_number(launch.year, launch.month)
    duration = len(pack_increments)
    starts = {
        month: eligible[month % 12] * access * prescription_share
        for month in range(max(launch_index, first_month - duration + 1), first_month + 12)
    }
    rows = []
    for month in range(first_month, first_month + 12):
        year, month_offset = divmod(month, 12)
        new = starts.get(month, Decimal(0))
        continuing = sum(starts.get(month - age, Decimal(0)) for age in range(1, duration))
        packs = sum(starts.get(month - age, Decimal(0)) * increment
                    for age, increment in enumerate(pack_increments))
        rows.append({
            "month": f"{year:04d}-{month_offset + 1:02d}",
            "eligible_patients": eligible[month_offset],
            "accessible_patients": eligible[month_offset] * access,
            "new_patients": new,
            "continuing_patients": continuing,
            "active_patients": new + continuing,
            "packs": packs,
            "net_revenue_rub": (packs * price).quantize(CENT, rounding=ROUND_HALF_UP),
        })
    annual = {field: sum(row[field] for row in rows) for field in METRICS}
    annual["continuing_patient_months"] = annual.pop("continuing_patients")
    annual["active_patient_months"] = annual.pop("active_patients")
    annual["carry_in_patients"] = rows[0]["continuing_patients"]
    annual["treated_patients"] = annual["new_patients"] + annual["carry_in_patients"]
    return rows, annual


def json_numbers(record):
    output = {
        key: (int(value) if value == value.to_integral_value() else float(value))
        if isinstance(value, Decimal) else value
        for key, value in record.items()
        if key != "net_revenue_rub"
    }
    output["net_revenue_rub"] = format(record["net_revenue_rub"], ".2f")
    return output


def calculate(payload):
    """Validate a scenario input and return a JSON-compatible projection."""
    with localcontext() as context:
        context.prec = 60
        errors = {}
        year, eligible, access, duration, monthly_dose, pack_size, scenarios = validate(payload, errors)
        sources, evidence = read_provenance(payload, errors)
        if errors:
            raise InputError(errors)
        pack_increments = packs_per_patient_by_treatment_month(monthly_dose, pack_size, int(duration))
        first_month = month_number(int(year), 1)
        results = {}
        for name, (share, price, launch) in scenarios.items():
            rows, annual = project(first_month, eligible, access, share, price, launch, pack_increments)
            results[name] = {
                "launch_month": launch.strftime("%Y-%m"),
                "annual": json_numbers(annual),
                "months": [json_numbers(row) for row in rows],
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "candidate_id": payload["candidate_id"],
            "candidate_name": payload["candidate_name"],
            "cohort_id": payload["cohort_id"],
            "cohort_label": payload["cohort_label"],
            "forecast_year": int(year),
            "pack_schedule_per_patient": [int(increment) for increment in pack_increments],
            "scenarios": results,
            "sources": sources,
            "evidence": evidence,
        }
