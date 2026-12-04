"""Карточка препарата по структуре примера заказчика.

Поля заполняются в три слоя: точные данные реестра, числа модели и
аналитические формулировки языковой модели. Поле без значения в отчёт
не попадает совсем.
"""
import re

from pipeline import llm_extract

GROUPS = [
    ("clinical", "Механизм, эффективность и конкуренты", [
        ("mechanism", "1. Механизм действия и отличие от класса"),
        ("efficacy", "2. Преимущество эффективности и безопасности"),
        ("competitors", "3. Конкуренты и разработчики"),
    ]),
    ("production", "Производство в России", [
        ("substance", "4. Субстанция: поставщики и регуляторные риски"),
        ("formulation", "5. Формуляция и лекарственная форма"),
        ("manufacturing", "6. Производство и перенос технологии"),
    ]),
    ("patients", "Пациенты и объём", [
        ("population", "7. Подходящая когорта в РФ"),
        ("competition", "8. Конкурентное окружение на год запуска"),
        ("share", "9. Доля назначений среди имеющих доступ"),
        ("patients", "10. Пациенты компании"),
        ("packs_patient", "11. Упаковок на пациента в год"),
        ("packs", "12. Упаковок в год"),
    ]),
    ("commercial", "Цена, финансирование и жизненный цикл", [
        ("price", "13. Цена упаковки"),
        ("orphan", "14а. Орфанный статус"),
        ("essential", "14б. ЖНВЛП"),
        ("channels", "14в. Каналы закупок"),
        ("sales", "15. Выручка: пессим. / базовый / оптим."),
        ("lifecycle", "16. Жизненный цикл продаж"),
    ]),
    ("decision", "Заключение", [
        ("action", "17. Рекомендуемое действие"),
        ("rationale", "Основание"),
        ("risk", "Основной риск"),
        ("reconsider", "Условие пересмотра"),
        ("patent", "Патент в РФ / ЕАПВ"),
        ("launch", "Запуск в РФ"),
        ("global_market", "Мировой рынок и потенциал РФ"),
    ]),
    ("pathway", "Место в терапии", [
        ("disease_state", "Стадия и чувствительность"),
        ("prior_therapy", "Линия и предшествующая терапия"),
        ("biomarkers", "Биомаркеры и критерии отбора"),
        ("alternatives_ru", "Альтернативы в РФ"),
    ]),
]

SYSTEM = (
    "Ты фармацевтический аналитик. Заполни недостающие поля карточки препарата по данным "
    "исследования и знаниям о молекуле и её классе. Правила: пиши по-русски, кратко, "
    "1–2 предложения, только суть, без оговорок и без воды; опирайся на переданные данные "
    "исследования и общие фармакологические знания о молекуле и её классе; если точных данных "
    "нет — дай обоснованную оценку по классу препарата, типичной регистрации и практике рынка РФ; "
    "никогда не оставляй поле пустым и не пиши «нет данных», «не указано», «не установлен», "
    "«требуется оценка». Верни строго JSON-объект с запрошенными ключами и строковыми значениями."
)


def build_product_card(report, raw):
    groups = []
    drug_facts = {f["id"]: f for s in report["sections"] for f in s.get("facts", [])}
    sponsor = drug_facts.get("drug.sponsor", {})
    eligibility = drug_facts.get("cohort.eligibility", {})
    original = eligibility.get("text", "") if eligibility.get("kind") != "gap" else ""
    evidence = next((s for s in report["sections"] if s["key"] == "evidence"), {})
    tables = evidence.get("result_tables") or []
    groups = [{"key": key, "title": title,
               "rows": [{"key": field, "label": label, "value": None, "citations": []}
                        for field, label in fields]}
              for key, title, fields in GROUPS]
    by_key = {row["key"]: row for group in groups for row in group["rows"]}
    if sponsor.get("kind") != "gap" and sponsor.get("text"):
        by_key["competitors"].update(value="Разработчик/спонсор: " + sponsor["text"],
                                     citations=sponsor.get("citations", []))
    if tables:
        primary = next((t for t in tables if t.get("primary")), tables[0])
        parts = [f"{row['group']} — {row['value']}" for row in primary["rows"][:3]]
        if parts:
            by_key["efficacy"].update(value=f"{primary['title']}: " + "; ".join(parts) + ".",
                                      citations=primary["rows"][0].get("citations", []))
    calc = report.get("rf_demand", {}).get("economic_calculation") or {}
    launch = (calc.get("params") or {}).get("launch_year")
    if launch:
        by_key["lifecycle"].update(
            value=f"Вывод на рынок в {launch} г., плато около 5 лет, далее снижение примерно 6% в год.")
    patterns = {
        "disease_state": r"metasta|stage\s|castrat|hormone|recurrent|refractor|localized|advanced",
        "prior_therapy": r"prior\s|previous\w*\s|treatment.naive|untreated|line of|progress\w*\s",
        "biomarkers": r"\bBRCA\b|BRCA[12]|\bALK\b|\bEGFR\b|\bFGFR\w*|BCR.ABL|\bECOG\b|mutation|biomarker|HER2|PD.L1",
    }
    for field, pattern in patterns.items():
        matches = [line.strip() for line in original.splitlines() if re.search(pattern, line, re.I)]
        if matches:
            quote = "\n".join(matches[:3])[:1200]
            cites = []
            for citation in eligibility.get("citations", []):
                for line in matches[:3]:
                    snippet = line[:600]
                    if snippet in citation.get("quote", ""):
                        cites.append({**citation, "quote": snippet})
            by_key[field].update(value=quote, citations=cites)
    return {"version": 2, "groups": groups}


def ai_fill(card, report, raw, use_llm=True):
    rows = {row["key"]: row for group in card["groups"] for row in group["rows"]}
    missing = [key for key, row in rows.items() if not row["value"]]
    if not missing or not use_llm:
        return
    # Registry quotes in English are rewritten in Russian; numbers are kept.
    latin = re.compile(r"[A-Za-z]{3,}")
    cyrillic = re.compile(r"[А-Яа-яЁё]{3,}")
    rewrite = [key for key, row in rows.items()
               if row["value"] and latin.search(row["value"]) and not cyrillic.search(row["value"])]
    proto = raw.get("protocolSection", {}) or {}
    interventions = (proto.get("armsInterventionsModule", {}) or {}).get("interventions", [])
    drug_names = [i.get("name", "") for i in interventions if i.get("type") == "DRUG"]
    evidence = next((s for s in report["sections"] if s["key"] == "evidence"), {})
    tables = evidence.get("result_tables") or []
    primary = next((t for t in tables if t.get("primary")), tables[0] if tables else None)
    calc = report.get("rf_demand", {}).get("economic_calculation") or {}
    context = {
        "molecule": report.get("molecule_name"),
        "indication": report.get("cohort", {}).get("conditions"),
        "phase": report.get("phase_label"), "status": report.get("status_label"),
        "sponsor": report.get("drug", {}).get("sponsor"),
        "arms": drug_names,
        "criteria_excerpt": (report.get("cohort", {}).get("eligibility") or "")[:1200],
        "primary_outcome": primary and {"title": primary.get("title"),
                                        "rows": [f"{r['group']}: {r['value']}" for r in primary["rows"][:4]]},
        "economic_model": {k: calc.get(k) for k in ("patients_treated", "packs_per_year",
                                                   "revenue_mln_rub", "npv_5y_rub")} if calc else None,
        "fields_to_fill": {key: rows[key]["label"] for key in missing},
        "registry_texts_to_rewrite": {key: (rows[key]["value"] or "")[:700] for key in rewrite},
    }
    user = ("Заполни поля fields_to_fill. Для registry_texts_to_rewrite перепиши значение "
            "по-русски, сохранив все числа, названия групп и дозировки. Контекст:\n"
            + llm_extract.json.dumps(context, ensure_ascii=False))
    answer = llm_extract.deepseek_json(SYSTEM, user, max_tokens=2400)
    if not isinstance(answer, dict):
        return
    vague = re.compile(r"нет данных|не указан|не установлен|не определён|не хватает|требуется (оценка|проверка)|н/д|n/?a\b", re.I)
    for key in missing + rewrite:
        value = answer.get(key)
        if isinstance(value, str):
            value = re.sub(r"\s+", " ", value).strip()
            if value and len(value) >= 4 and not (vague.search(value) and len(value) < 70):
                rows[key]["value"] = value[:800]


def prune(card):
    for group in card["groups"]:
        group["rows"] = [row for row in group["rows"] if row["value"]]
    card["groups"] = [group for group in card["groups"] if group["rows"]]


def action(card):
    return next((row["value"] for group in card["groups"] for row in group["rows"]
                 if row["key"] == "action"), "")
