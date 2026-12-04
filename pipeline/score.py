"""Rule-based скоринг кандидатов в «выпуск» радара.

ВАЖНО (требование кейса): это НЕ нейросеть, а детерминированные правила
с явными весами. Веса вынесены в WEIGHTS — их видно, можно менять и
объяснить на защите. «Расчётные допущения обозначены и доступны для
изменения» — прямое требование Изварино.
"""
from typing import Iterable

# Веса редактируемы — это допущение, а не магия. Меняйте и проверяйте.
WEIGHTS = {
    "phase2": 30,            # II фаза: уже в целевой группе, данные ценнее
    "phase1": 15,            # I фаза: первые данные у людей
    "phase2_plus_1": 8,      # совмещённая I/II — небольшой бонус
    "recruiting": 15,        # активный набор — событие для радара
    "active": 8,             # идёт, но не набирает
    "completed": 5,
    "results_posted": 15,    # есть опубликованные результаты
    "drug_intervention": 10, # лекарственный кандидат (не процедура/устройство)
    "enrollment_100plus": 5, # приличный размер группы
    "stopped": -40,          # прекращено/отозвано — сильный негативный сигнал
}

CRITERIA = (
    {"id": "clinical_maturity", "name": "Клиническая зрелость", "max_points": 38,
     "inputs": "фаза исследования"},
    {"id": "development_momentum", "name": "Динамика разработки", "max_points": 15,
     "inputs": "статус набора или остановки"},
    {"id": "evidence_availability", "name": "Доступность доказательств", "max_points": 20,
     "inputs": "опубликованные результаты и размер исследования"},
    {"id": "candidate_relevance", "name": "Релевантность кандидата", "max_points": 10,
     "inputs": "наличие лекарственного вмешательства"},
    {"id": "market_potential", "name": "Экономика и незакрытая потребность", "max_points": 10,
     "inputs": "заболеваемость, тренд и рост популяции — требуется экономический модуль"},
    {"id": "competitive_position", "name": "Конкурентная позиция", "max_points": 7,
     "inputs": "конкурентные препараты и дифференциация — требуется проверка"},
)


def assessment_breakdown(rec: dict) -> list[dict]:
    """Transparent molecule-assessment criteria, including explicit data gaps."""
    total, _ = score_study(rec)
    phase = (rec.get("phase") or "").upper()
    status = (rec.get("status") or "").upper()
    clinical = WEIGHTS["phase2"] + (WEIGHTS["phase2_plus_1"] if "PHASE1" in phase and "PHASE2" in phase else 0) if "PHASE2" in phase else WEIGHTS["phase1"] if "PHASE1" in phase else 0
    momentum = (WEIGHTS["recruiting"] if status == "RECRUITING" else
                WEIGHTS["active"] if status == "ACTIVE_NOT_RECRUITING" else
                WEIGHTS["completed"] if status == "COMPLETED" else
                WEIGHTS["stopped"] if status in ("TERMINATED", "WITHDRAWN", "SUSPENDED") else 0)
    evidence = (WEIGHTS["results_posted"] if rec.get("results_first_posted") else 0)
    if isinstance(rec.get("enrollment"), (int, float)) and rec["enrollment"] >= 100:
        evidence += WEIGHTS["enrollment_100plus"]
    values = (clinical, momentum, evidence,
              WEIGHTS["drug_intervention"] if rec.get("drug_interventions") else 0, None, None)
    return [{**criterion, "points": points,
             "status": "scored" if points is not None else "data_required"}
            for criterion, points in zip(CRITERIA, values)]


def score_study(rec: dict) -> tuple[int, list[str]]:
    """Запись studies → (балл 0..100, список причин).

    Скоринг отсекает «шум» (огромные записи без лекарств) и поднимает
    то, что радар обязан замечать: новые протоколы, старт в целевой
    группе, результаты, остановки.
    """
    score = 0
    reasons: list[str] = []

    phase = (rec.get("phase") or "").upper()
    if "PHASE2" in phase:
        score += WEIGHTS["phase2"]
        reasons.append("II фаза (в т.ч. совмещённая)")
    if "PHASE1" in phase and "PHASE2" not in phase:
        score += WEIGHTS["phase1"]
        reasons.append("I фаза")

    status = (rec.get("status") or "").upper()
    if status == "RECRUITING":
        score += WEIGHTS["recruiting"]
        reasons.append("Идёт набор участников")
    elif status == "ACTIVE_NOT_RECRUITING":
        score += WEIGHTS["active"]
        reasons.append("Активно, набор закрыт")
    elif status == "COMPLETED":
        score += WEIGHTS["completed"]
        reasons.append("Завершено")
    elif status in ("TERMINATED", "WITHDRAWN", "SUSPENDED"):
        score += WEIGHTS["stopped"]
        reasons.append(f"Прекращено: {status} ({rec.get('why_stopped') or 'причина не указана'})")

    if rec.get("results_first_posted"):
        score += WEIGHTS["results_posted"]
        reasons.append("Результаты опубликованы в реестре")

    if rec.get("drug_interventions"):
        score += WEIGHTS["drug_intervention"]
        reasons.append(f"Препарат: {rec['drug_interventions'][:80]}")

    enrollment = rec.get("enrollment") or 0
    if isinstance(enrollment, (int, float)) and enrollment >= 100:
        score += WEIGHTS["enrollment_100plus"]
        reasons.append(f"Группа: {int(enrollment)} участников")

    return max(0, min(100, score)), reasons


def rank(studies: Iterable[dict]) -> list[dict]:
    """Отранжировать исследования: сверху — самые «событийные» кандидаты."""
    out = []
    for rec in studies:
        s, reasons = score_study(rec)
        if s <= 0:
            continue
        r = dict(rec)
        r.pop("raw_json", None)  # не тащим сырье в API/UI
        r["score"] = s
        r["score_reasons"] = "; ".join(reasons)
        out.append(r)
    return sorted(out, key=lambda x: x["score"], reverse=True)
