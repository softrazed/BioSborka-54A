"""Shared dossier facts and exact excerpts from a ClinicalTrials.gov record."""
import json
import re

from pipeline import score


PHASES = {"PHASE1": "I фаза", "PHASE2": "II фаза", "PHASE3": "III фаза",
          "PHASE4": "IV фаза", "EARLY_PHASE1": "Ранняя I фаза", "NA": "Не применимо"}
STATUSES = {"RECRUITING": "Идёт набор", "COMPLETED": "Завершено",
            "ACTIVE_NOT_RECRUITING": "Активно, набор завершён",
            "NOT_YET_RECRUITING": "Набор ещё не начат", "TERMINATED": "Остановлено досрочно",
            "WITHDRAWN": "Отозвано", "SUSPENDED": "Приостановлено",
            "ENROLLING_BY_INVITATION": "Набор по приглашению", "UNKNOWN": "Статус не указан"}
DESIGN_LABELS = {"RANDOMIZED": "Рандомизированное", "NON_RANDOMIZED": "Нерандомизированное",
                 "PARALLEL": "Параллельные группы", "SINGLE_GROUP": "Одна группа",
                 "CROSSOVER": "Перекрёстное", "FACTORIAL": "Факторный дизайн",
                 "NONE": "Без ослепления", "SINGLE": "Одинарное ослепление",
                 "DOUBLE": "Двойное ослепление", "TRIPLE": "Тройное ослепление",
                 "QUADRUPLE": "Четверное ослепление", "TREATMENT": "Лечение",
                 "PREVENTION": "Профилактика", "DIAGNOSTIC": "Диагностика"}


def human_phase(value):
    phases = re.split(r"[;+]", str(value or ""))
    return " / ".join(PHASES.get(p.strip(), p.strip()) for p in phases) or "Фаза не указана"


def human_status(value):
    return STATUSES.get(value, "Статус не указан")


def molecule_name(rec, raw):
    interventions = (raw.get("protocolSection", {}).get("armsInterventionsModule", {}) or {}).get("interventions", [])
    excluded = {"placebo", "standard of care", "best supportive care", "no intervention"}
    for item in interventions:
        name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()
        if item.get("type") == "DRUG" and name and name.casefold() not in excluded and not name.casefold().startswith("placebo"):
            return name
    return next((s.strip() for s in (rec.get("drug_interventions") or "").split(";")
                 if s.strip() and s.strip().casefold() not in excluded), "Молекула не определена")


def source_value(raw, path):
    value = raw
    try:
        for key in path.split("."):
            value = value[int(key)] if isinstance(value, list) else value[key]
    except (KeyError, IndexError, ValueError, TypeError):
        return None
    return value


def study_source_url(rec, raw, tab=None):
    source = rec.get("source_name") or "clinicaltrials.gov"
    if source == "clinicaltrials.gov":
        url = f"https://clinicaltrials.gov/study/{rec['nct_id']}"
        return f"{url}?tab={tab}" if tab else url
    from urllib.parse import urlsplit

    record = raw.get("record") or {}
    official_hosts = {
        "umin": {"center6.umin.ac.jp", "www.umin.ac.jp"},
        "minzdrav.trials": {"grls.rosminzdrav.ru"},
        "jrct": {"jrct.mhlw.go.jp", "jrct.niph.go.jp"},
        "chictr": {"www.chictr.org.cn", "chictr.org.cn"},
    }
    for candidate in (record.get("detail_url"), record.get("source_url")):
        if not isinstance(candidate, str):
            continue
        try:
            parts = urlsplit(candidate)
        except ValueError:
            continue
        if parts.scheme != "https" or parts.netloc.lower() not in official_hosts.get(source, ()):
            continue
        if source == "minzdrav.trials" and parts.path.lower() != "/cipermissionmini.aspx":
            continue
        return candidate
    return None


def exact_citation(rec, raw, path, quote=None):
    value = source_value(raw, path)
    if value is None or isinstance(value, (dict, list)):
        return None
    original = str(value)
    excerpt = original if quote is None else str(quote).strip()
    if not excerpt or excerpt not in original:
        return None
    anchor = "study-results" if path.startswith("resultsSection.") else "study-overview"
    source = rec.get("source_name") or "clinicaltrials.gov"
    url = study_source_url(rec, raw, tab=anchor)
    return {"title": f"{source} · {rec.get('registry_id') or rec['nct_id']}",
            "url": url,
            "source_field": path, "quote": excerpt,
            "published_at": rec.get("last_update_posted"), "retrieved_at": rec.get("retrieved_at")}


def validate_citations(rec, raw, references):
    out = []
    for item in references if isinstance(references, list) else []:
        if not isinstance(item, dict):
            continue
        citation = exact_citation(rec, raw, str(item.get("source_field") or ""), item.get("quote", ""))
        if citation and citation not in out:
            out.append(citation)
    return out


def source_catalog(raw, limit=26000):
    """Bounded scalar excerpts for the summary; paths resolve in the original record."""
    roots = [("protocolSection.identificationModule.briefTitle", 1000),
             ("protocolSection.conditionsModule", 2000), ("protocolSection.designModule", 2000),
             ("protocolSection.statusModule.overallStatus", 500),
             ("protocolSection.armsInterventionsModule.interventions", 3500),
             ("protocolSection.outcomesModule.primaryOutcomes", 2500),
             ("resultsSection.outcomeMeasuresModule.outcomeMeasures", 10000),
             ("resultsSection.adverseEventsModule.eventGroups", 3500),
             ("protocolSection.referencesModule.references", 1000)]
    out = []
    used = 0

    ceiling = limit

    def visit(value, path):
        nonlocal used
        if used >= ceiling:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                visit(child, f"{path}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value[:8]):
                visit(child, f"{path}.{index}")
        elif value is not None and str(value).strip():
            excerpt = str(value)[:450]
            item = {"source_field": path, "quote": excerpt}
            size = len(json.dumps(item, ensure_ascii=False))
            if used + size <= ceiling:
                out.append(item)
                used += size

    for root, budget in roots:
        ceiling = min(limit, used + budget)
        visit(source_value(raw, root), root)
    return out


def completeness(rec, raw):
    proto, results = raw.get("protocolSection", {}) or {}, raw.get("resultsSection", {}) or {}
    measures = (results.get("outcomeMeasuresModule", {}) or {}).get("outcomeMeasures", [])
    has_values = any(m.get("classes") and any(
        cell.get("value") not in (None, "", "NA")
        for cls in m.get("classes", []) for cat in cls.get("categories", [])
        for cell in cat.get("measurements", [])) for m in measures)
    checks = [
        ("Критерии отбора", bool((proto.get("eligibilityModule", {}) or {}).get("eligibilityCriteria"))),
        ("Первичные конечные точки", bool((proto.get("outcomesModule", {}) or {}).get("primaryOutcomes"))),
        ("Численные результаты", has_values),
        ("Безопасность по группам", bool((results.get("adverseEventsModule", {}) or {}).get("eventGroups"))),
        ("Связанные публикации", any(r.get("citation") or r.get("pmid") for r in (proto.get("referencesModule", {}) or {}).get("references", []))),
        ("Дата публикации результатов", bool(rec.get("results_first_posted"))),
        ("Лекарственное вмешательство", bool(rec.get("drug_interventions"))),
        ("Численность исследования", isinstance(rec.get("enrollment"), (int, float)) and rec["enrollment"] > 0),
    ]
    return round(sum(ok for _, ok in checks) / len(checks) * 100), [
        {"label": label, "available": ok} for label, ok in checks]


def select_featured(rows, limit=3):
    candidates = []
    for rec in rows:
        if rec.get("status") in {"TERMINATED", "WITHDRAWN", "SUSPENDED"}:
            continue
        raw = json.loads(rec["raw_json"])
        value, reasons = score.score_study(rec)
        if value <= 0 or not rec.get("drug_interventions"):
            continue
        full, checks = completeness(rec, raw)
        quality = round(value * .65 + full * .35, 1)
        candidates.append({"rec": rec, "raw": raw, "quality": quality, "completeness": full,
                           "checks": checks, "score": value, "reasons": reasons})
    return rank_distinct(candidates, limit)


def rank_distinct(candidates, limit):
    # Sort all records, then keep distinct exact molecule names. Dates break ties reproducibly.
    candidates.sort(key=lambda x: x["rec"]["nct_id"])
    candidates.sort(key=lambda x: (x["quality"], x["completeness"], x["score"],
                                  x["rec"].get("last_update_posted") or ""), reverse=True)
    selected, seen = [], set()
    for item in candidates:
        name = molecule_name(item["rec"], item["raw"]).casefold()
        if name in seen:
            continue
        selected.append(item)
        seen.add(name)
        if len(selected) == limit:
            break
    return selected


def registry_dossier(rec, raw):
    """Same complete fact schema for featured examples and generated dossiers."""
    proto, results = raw.get("protocolSection", {}) or {}, raw.get("resultsSection", {}) or {}
    eligibility = proto.get("eligibilityModule", {}) or {}
    design = proto.get("designModule", {}) or {}
    interventions = (proto.get("armsInterventionsModule", {}) or {}).get("interventions", [])
    measures = (results.get("outcomeMeasuresModule", {}) or {}).get("outcomeMeasures", [])
    adverse = results.get("adverseEventsModule", {}) or {}
    refs = (proto.get("referencesModule", {}) or {}).get("references", [])
    nct = rec["nct_id"]
    source_name = rec.get("source_name") or "clinicaltrials.gov"
    source_title = {"clinicaltrials.gov": "ClinicalTrials.gov", "umin": "UMIN-CTR",
                    "minzdrav.trials": "ГРЛС"}.get(source_name, source_name)
    source_url = study_source_url(rec, raw)
    registry_id = rec.get("registry_id") or nct
    national_record = raw.get("record") or {}
    citations = {}

    def fact(identifier, label, value, paths=(), kind="registry", long=False):
        cites = [c for p in paths if (c := exact_citation(rec, raw, p))]
        citations[identifier] = cites
        return {"id": identifier, "label": label, "text": str(value) if value not in (None, "") else "В записи не указано",
                "kind": kind if value not in (None, "") else "gap", "citations": cites, "long": long}

    conditions = (proto.get("conditionsModule", {}) or {}).get("conditions", [])
    condition_paths = [f"protocolSection.conditionsModule.conditions.{i}" for i in range(len(conditions))]
    if national_record and source_name in {"umin", "minzdrav.trials"}:
        condition_paths.extend(("record.conditions", "record.specialty"))
    cohort_facts = [
        fact("cohort.conditions", "Показание в реестре", "; ".join(conditions) or rec.get("conditions"),
             condition_paths),
        fact("cohort.enrollment", "Участников исследования", rec.get("enrollment"), ["protocolSection.designModule.enrollmentInfo.count"]),
        fact("cohort.age", "Возраст", " — ".join(str(eligibility[k]) for k in ("minimumAge", "maximumAge") if eligibility.get(k)),
             [f"protocolSection.eligibilityModule.{k}" for k in ("minimumAge", "maximumAge")]),
        fact("cohort.sex", "Пол участников", {"ALL": "Все", "FEMALE": "Женский", "MALE": "Мужской"}.get(eligibility.get("sex"), eligibility.get("sex")), ["protocolSection.eligibilityModule.sex"]),
        fact("cohort.eligibility", "Критерии включения и исключения · оригинал", eligibility.get("eligibilityCriteria"), ["protocolSection.eligibilityModule.eligibilityCriteria"], long=True),
    ]
    drug_facts = [fact("drug.interventions", "Препараты и комбинации", "; ".join(i.get("name", "") for i in interventions if i.get("type") == "DRUG") or rec.get("drug_interventions"),
                       [f"protocolSection.armsInterventionsModule.interventions.{i}.name" for i, item in enumerate(interventions) if item.get("type") == "DRUG"]),
                  fact("drug.sponsor", "Спонсор", rec.get("sponsor"), ["protocolSection.sponsorCollaboratorsModule.leadSponsor.name"])]
    if source_name == "umin" and national_record:
        if national_record.get("intervention"):
            drug_facts.append(fact("drug.registry_intervention", "Вмешательство в реестре",
                                   national_record["intervention"], ["record.intervention"], long=True))
        national_design = national_record.get("study_design")
        if isinstance(national_design, dict):
            for label, value in national_design.items():
                drug_facts.append(fact(f"drug.design.{label}", "Дизайн · " + label, value,
                                       [f"record.study_design.{label}"]))
    info = design.get("designInfo", {}) or {}
    for key, label in (("allocation", "Распределение"), ("interventionModel", "Дизайн"), ("primaryPurpose", "Цель исследования")):
        if info.get(key):
            drug_facts.append(fact(f"drug.{key}", label, DESIGN_LABELS.get(info[key], info[key]), [f"protocolSection.designModule.designInfo.{key}"]))
    masking = (info.get("maskingInfo", {}) or {}).get("masking")
    if masking:
        drug_facts.append(fact("drug.masking", "Ослепление", DESIGN_LABELS.get(masking, masking), ["protocolSection.designModule.designInfo.maskingInfo.masking"]))
    for i, intervention in enumerate(interventions):
        if intervention.get("type") == "DRUG" and intervention.get("description"):
            drug_facts.append(fact(f"drug.regimen.{i}", intervention.get("name") or "Схема применения", intervention["description"], [f"protocolSection.armsInterventionsModule.interventions.{i}.description"], long=True))
    primary = (proto.get("outcomesModule", {}) or {}).get("primaryOutcomes", [])
    for i, outcome in enumerate(primary):
        drug_facts.append(fact(f"drug.primary_outcomes.{i}", "Первичная конечная точка", " · ".join(str(outcome[k]) for k in ("measure", "timeFrame") if outcome.get(k)),
                               [f"protocolSection.outcomesModule.primaryOutcomes.{i}.{k}" for k in ("measure", "timeFrame")]))

    result_tables = []
    for i, measure in enumerate(measures):
        if measure.get("type") != "PRIMARY" and len(result_tables) >= 3:
            continue
        if len(result_tables) >= 8:
            break
        root = f"resultsSection.outcomeMeasuresModule.outcomeMeasures.{i}"
        groups = {g["id"]: (j, g.get("title", g["id"])) for j, g in enumerate(measure.get("groups", []))}
        table_rows = []
        for ci, cls in enumerate(measure.get("classes", [])):
            for ki, category in enumerate(cls.get("categories", [])):
                for mi, cell in enumerate(category.get("measurements", [])):
                    if len(table_rows) >= 40:
                        break
                    gid = cell.get("groupId")
                    gi, group_title = groups.get(gid, (None, gid or "Группа не указана"))
                    cell_root = f"{root}.classes.{ci}.categories.{ki}.measurements.{mi}"
                    value = str(cell.get("value", "Не указано"))
                    if value.upper() in {"NA", "N/A", "NAN"}:
                        value = "Не рассчитано"
                    if cell.get("lowerLimit") is not None or cell.get("upperLimit") is not None:
                        value += f" ({cell.get('lowerLimit', '—')} — {cell.get('upperLimit', '—')})"
                    paths = [f"{cell_root}.{k}" for k in ("value", "lowerLimit", "upperLimit")]
                    paths += [f"{root}.{k}" for k in ("unitOfMeasure", "timeFrame")]
                    if gi is not None:
                        paths.append(f"{root}.groups.{gi}.title")
                    context = " · ".join(str(x) for x in (cls.get("title"), category.get("title")) if x)
                    table_rows.append({"group": group_title, "context": context, "value": value,
                                       "citations": [c for p in paths if (c := exact_citation(rec, raw, p))]})
        analyses = []
        for ai, analysis in enumerate(measure.get("analyses", [])[:4]):
            pieces = []
            if analysis.get("paramValue") is not None:
                pieces.append(f"{analysis.get('paramType') or 'Оценка'}: {analysis['paramValue']}")
            if analysis.get("ciLowerLimit") is not None:
                pieces.append(f"ДИ {analysis.get('ciPctValue', '')}%: {analysis['ciLowerLimit']} — {analysis.get('ciUpperLimit', '—')}")
            if analysis.get("pValue") is not None:
                pieces.append(f"p = {analysis['pValue']}")
            if pieces:
                analyses.append(fact(f"evidence.analysis.{i}.{ai}", "Статистический анализ · данные реестра", "; ".join(pieces),
                                     [f"{root}.analyses.{ai}.{key}" for key in ("paramType", "paramValue", "ciLowerLimit", "ciUpperLimit", "ciPctValue", "pValue")]))
        if table_rows:
            result_tables.append({"title": measure.get("title", "Конечная точка"), "primary": measure.get("type") == "PRIMARY",
                                  "unit": measure.get("unitOfMeasure", ""), "time_frame": measure.get("timeFrame", ""),
                                  "parameter": measure.get("paramType", ""), "dispersion": measure.get("dispersionType", ""),
                                  "citations": [c for key in ("title", "unitOfMeasure", "timeFrame", "paramType", "dispersionType") if (c := exact_citation(rec, raw, f"{root}.{key}"))],
                                  "rows": table_rows, "analyses": analyses})
    safety_rows = []
    for i, group in enumerate(adverse.get("eventGroups", [])):
        root = f"resultsSection.adverseEventsModule.eventGroups.{i}"
        row = {"group": group.get("title", "Группа не указана")}
        for key, num, denom in (("serious", "seriousNumAffected", "seriousNumAtRisk"), ("other", "otherNumAffected", "otherNumAtRisk"), ("deaths", "deathsNumAffected", "deathsNumAtRisk")):
            row[key] = {"text": f"{group.get(num, '—')} / {group.get(denom, '—')}",
                        "citations": [c for name in (num, denom, "title") if (c := exact_citation(rec, raw, f"{root}.{name}"))]}
        safety_rows.append(row)
    evidence_facts = [fact("evidence.results_first_posted", "Дата публикации результатов", rec.get("results_first_posted"), ["protocolSection.statusModule.resultsFirstPostDateStruct.date"])]
    references = []
    for i, ref in enumerate(refs):
        if not ref.get("citation") and not ref.get("pmid"):
            continue
        references.append({"title": ref.get("citation") or f"PubMed · {ref['pmid']}",
                           "url": f"https://pubmed.ncbi.nlm.nih.gov/{ref['pmid']}/" if ref.get("pmid") else f"https://clinicaltrials.gov/study/{nct}?tab=study-overview",
                           "citations": [c for key in ("citation", "pmid") if (c := exact_citation(rec, raw, f"protocolSection.referencesModule.references.{i}.{key}"))]})
    full, checks = completeness(rec, raw)
    sections = [
        {"key": "cohort", "title": "Когорта пациентов", "facts": cohort_facts, "gaps": ["Сопоставимость с российской популяцией не оценена."]},
        {"key": "drug", "title": "Препарат и схема", "facts": drug_facts, "gaps": []},
        {"key": "evidence", "title": "Клинические данные", "facts": evidence_facts, "result_tables": result_tables,
         "safety_rows": safety_rows, "safety_time_frame": adverse.get("timeFrame", ""), "references": references,
         "gaps": ([] if result_tables else ["Численные результаты не опубликованы в сохранённой записи."]) + ([] if safety_rows else ["Данные безопасности по группам не опубликованы."])},
        {"key": "rf_demand", "title": "Расчёт РФ", "facts": [], "gaps": ["Численность когорты РФ, цена и доступность финансирования не подтверждены."]},
        {"key": "product_hypothesis", "title": "Продуктовая гипотеза", "facts": [
            fact("product_hypothesis.recommendation", "Следующее решение", "Проверить клиническую пользу и применимость к целевой популяции, затем оценить доступность и права в РФ.", kind="analysis"),
            fact("product_hypothesis.options", "Варианты для проверки", "Собственная разработка · лицензирование · производство субстанции", kind="analysis")],
         "gaps": ["Патенты, владелец прав и свобода действий не установлены.", "Технология производства и срок вывода требуют отдельной оценки."]},
    ]
    return {"nct_id": nct, "registry_id": registry_id, "title": molecule_name(rec, raw), "molecule_name": molecule_name(rec, raw),
            "study_title": rec.get("title"), "phase": rec.get("phase"), "status": rec.get("status"),
            "phase_label": human_phase(rec.get("phase")), "status_label": human_status(rec.get("status")),
             "score": score.score_study(rec)[0], "quality": round(score.score_study(rec)[0] * .65 + full * .35, 1), "score_reasons": score.score_study(rec)[1],
             "source_url": source_url, "source": source_title,
            "evidence_status": "registry_results_available" if result_tables else "protocol_only",
            "data_completeness_score": full, "completeness_checks": checks,
            "sections": sections, "citations": citations,
            "cohort": {"conditions": rec.get("conditions"), "enrollment": rec.get("enrollment"), "eligibility": eligibility.get("eligibilityCriteria"), "gaps": sections[0]["gaps"]},
            "drug": {"interventions": rec.get("drug_interventions"), "sponsor": rec.get("sponsor"), "primary_outcomes": primary, "gaps": sections[1]["gaps"]},
            "evidence": {"results_first_posted": rec.get("results_first_posted"), "result_measures": measures,
                         "references": refs, "adverse_events": adverse, "gaps": sections[2]["gaps"]},
            "rf_demand": {"gaps": sections[3]["gaps"]},
            "product_hypothesis": {"recommendation": sections[4]["facts"][0]["text"], "gaps": sections[4]["gaps"]},
             "sources": [{"id": source_name, "title": f"{source_title} · {registry_id}", "url": source_url,
                         "supports": "Поля протокола, результаты и безопасность в сохранённой версии реестра."},
                        *[{"id": f"publication-{i}", **ref, "supports": "Библиографическая запись, связанная с исследованием; текст статьи не загружен."} for i, ref in enumerate(references)]],
            "dates": {"event_date": rec.get("start_date"), "published_at": rec.get("last_update_posted"), "retrieved_at": rec.get("retrieved_at")},
             "scope": [f"Одна запись {source_title}", "Результаты и безопасность из сохранённой записи", "Рынок РФ и права требуют отдельных источников"]}
