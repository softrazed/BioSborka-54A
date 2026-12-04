"""Детерминированная модель потребности и выручки в РФ — БЕЗ машинного обучения.

Кейс Изварино (учебный пример):
  1000 подходящих пациентов × 60% доступ × 20% доля назначений = 120 пациентов
  × 6 месяцев × 1 упаковка/мес = 720 упаковок × 40 000 ₽ = 28,8 млн ₽/год

Требования кейса, закрытые этим модулем:
  - «проверяемые записи, формулы, допущения и сценарии» — формула явная,
    все параметры на входе, допущения = значения по умолчанию;
  - «низкий, базовый и высокий сценарии учитывают цену, долю назначений
    и год выхода»;
  - «повторный запуск и пересчёт при изменении исходных условий» — чистая
    функция, пересчитывается мгновенно (для ползунков в UI).
"""
from typing import Any

# Допущения по умолчанию = учебный пример из материалов кейса.
# Каждое значение — ЯВНОЕ допущение: его видно в UI и можно менять.
DEFAULTS: dict[str, Any] = {
    "cohort_size": 1000,          # подходящих пациентов в РФ
    "access_share": 0.60,         # доля с доступом к терапии
    "prescription_share": 0.20,   # доля получающих препарат из имеющих доступ
    "months_per_patient": 6,      # месяцев лечения на пациента
    "packs_per_month": 1,         # упаковок в месяц
    "price_rub": 40000,           # чистая цена упаковки, ₽
    "launch_year": 2030,          # учебное допущение, редактируется отдельно
    "valuation_year": 2026,
    "discount_rate": 0.15,
    "annual_patient_growth_rate": 0.05,  # сценарный рост доступной когорты в год
}

# Сценарии: множители цены, доли назначений и сдвиг года запуска.
SCENARIOS = {
    "low":  {"price_mult": 0.8, "share_mult": 0.5, "year_shift": +2},
    "base": {"price_mult": 1.0, "share_mult": 1.0, "year_shift": 0},
    "high": {"price_mult": 1.25, "share_mult": 1.5, "year_shift": -1},
}


def compute(params: dict[str, Any]) -> dict[str, Any]:
    """Пайплайн расчёта: когорта → доступ → доля → упаковки → выручка."""
    p = dict(DEFAULTS)
    p.update({k: v for k, v in (params or {}).items() if k in DEFAULTS and v is not None})

    patients = p["cohort_size"] * p["access_share"] * p["prescription_share"]
    packs = patients * p["months_per_patient"] * p["packs_per_month"]
    revenue = packs * p["price_rub"]
    years_to_launch = max(0, int(p["launch_year"]) - int(p["valuation_year"]))
    discount_rate = min(0.95, max(0.0, float(p["discount_rate"])))
    annual_forecast = []
    growth_rate = min(1.0, max(-0.95, float(p["annual_patient_growth_rate"])))
    for year in range(int(p["launch_year"]), int(p["launch_year"]) + 5):
        year_index = year - int(p["launch_year"])
        cash_flow = revenue * ((1 + growth_rate) ** year_index)
        discount_period = year - int(p["valuation_year"])
        annual_forecast.append({"year": year, "revenue_rub": round(cash_flow),
                                "present_value_rub": round(cash_flow / ((1 + discount_rate) ** discount_period))})

    # Прозрачность формулы — на показ в UI/досье (проверяемость!)
    formula = (
        f"{p['cohort_size']} пациентов × {p['access_share']:.0%} доступ × "
        f"{p['prescription_share']:.0%} доля = {patients:.0f} пациентов; "
        f"× {p['months_per_patient']} мес × {p['packs_per_month']} уп/мес = "
        f"{packs:.0f} упаковок; × {p['price_rub']:,} ₽ = {revenue / 1e6:.1f} млн ₽"
    ).replace(",", " ")

    return {
        "params": p,
        "patients_treated": round(patients),
        "packs_per_year": round(packs),
        "revenue_rub": round(revenue),
        "revenue_mln_rub": round(revenue / 1e6, 2),
        "formula": formula,
        "assumptions": DEFAULTS,  # что было «по умолчанию» vs что задал пользователь
        "annual_forecast": annual_forecast,
        "npv_5y_rub": sum(item["present_value_rub"] for item in annual_forecast),
        "years_to_launch": years_to_launch,
        "discount_rate": discount_rate,
        "annual_patient_growth_rate": growth_rate,
    }


def scenarios(params: dict[str, Any] | None = None) -> dict[str, dict]:
    """Низкий / базовый / высокий сценарии (цена, доля, год выхода)."""
    base = dict(DEFAULTS)
    base.update(params or {})
    out = {}
    for name, mult in SCENARIOS.items():
        scenario_params = {
            "cohort_size": base["cohort_size"],
            "access_share": base["access_share"],
            "prescription_share": min(1.0, base["prescription_share"] * mult["share_mult"]),
            "months_per_patient": base["months_per_patient"],
            "packs_per_month": base["packs_per_month"],
            "price_rub": int(base["price_rub"] * mult["price_mult"]),
            "launch_year": max(int(base["valuation_year"]), int(base["launch_year"]) + mult["year_shift"]),
            "valuation_year": base["valuation_year"],
            "discount_rate": base["discount_rate"],
            "annual_patient_growth_rate": base["annual_patient_growth_rate"],
        }
        result = compute(scenario_params)
        result["year_shift"] = mult["year_shift"]
        out[name] = result
    return out
