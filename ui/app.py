"""UI радара (Streamlit). Три экрана: выпуск событий, досье, расчёт РФ.

Запуск (из корня репо):
  streamlit run ui/app.py
Автооткроется http://localhost:8501
"""
import json
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import streamlit as st

from pipeline import db, economics, llm_extract, score

st.set_page_config(page_title="МедРадар", page_icon="М",
                   layout="wide")

# ---------------- боковое меню ----------------
page = st.sidebar.radio(
    "МедРадар",
    ["📡 Выпуск (события)", "📄 Досье кандидата", "💰 Расчёт РФ"],
)

st.sidebar.caption(
    f"БД: {db.counts()['studies']} исследований, "
    f"{db.counts()['events']} событий · БИОСБОРКА 2026"
)


# ================= ЭКРАН 1: ВЫПУСК =================
if page == "📡 Выпуск (события)":
    st.title("📡 Выпуск: события радара")
    st.caption(
        "I/II фазы · США (ClinicalTrials.gov). Даты события/публикации/загрузки "
        "хранятся раздельно — требование кейса. Полный охват трёх стран — 27–28.11."
    )

    col1, col2, col3, col4 = st.columns([1, 1, 1, 2])
    with col1:
        d_from = st.date_input("С", date.today() - timedelta(days=90))
    with col2:
        d_to = st.date_input("По", date.today())
    with col3:
        phase_filter = st.selectbox("Фаза", ["", "PHASE1", "PHASE2"])
    with col4:
        query = st.text_input("Поиск: препарат / показание / спонсор")

    rows = db.query(
        """
        SELECT e.event_date, e.event_type, e.description,
               s.nct_id, s.title, s.phase, s.status, s.sponsor,
               s.drug_interventions, e.published_at, e.retrieved_at
        FROM events e LEFT JOIN studies s ON s.nct_id = e.nct_id
        WHERE e.event_date >= ? AND e.event_date <= ?
        """ + (" AND s.phase LIKE ?" if phase_filter else "")
        + (" AND (s.title LIKE ? OR s.conditions LIKE ? OR s.sponsor LIKE ?)" if query else "")
        + " ORDER BY e.event_date DESC LIMIT 500",
        [d_from.isoformat(), d_to.isoformat()]
        + ([f"%{phase_filter}%"] if phase_filter else [])
        + ([f"%{query}%"] * 3 if query else []),
    )
    if rows:
        df = pd.DataFrame(rows).rename(columns={
            "event_date": "Дата события", "event_type": "Тип",
            "description": "Описание", "nct_id": "NCT",
            "title": "Исследование", "phase": "Фаза", "status": "Статус",
            "sponsor": "Спонсор", "drug_interventions": "Препарат",
            "published_at": "Опубликовано", "retrieved_at": "Загружено",
        })
        st.dataframe(df, use_container_width=True, hide_index=True, height=420)
        st.caption(f"Показано {len(df)} событий (лимит 500). Даты — раздельно, как требует кейс.")
    else:
        st.info("Событий нет. Запусти коллектор: python -m collectors.collect_clinicaltrials --mode full")

    st.subheader("Топ исследований (сигнал активности, не оценка эффективности)")
    studies = db.query("SELECT * FROM studies")
    ranked = score.rank(studies)[:15]
    if ranked:
        cdf = pd.DataFrame([{
            "Балл": r["score"], "NCT": r["nct_id"], "Фаза": r["phase"],
            "Статус": r["status"], "Препарат": r["drug_interventions"],
            "Показание": (r["conditions"] or "")[:60],
            "Причины (скоринг)": r["score_reasons"],
        } for r in ranked])
        st.dataframe(cdf, use_container_width=True, hide_index=True)
        st.caption("Скоринг ранжирует записи исследований по фазе/статусу/наличию результатов. Клиническая перспективность этим баллом не измеряется.")

    st.subheader("Кандидаты по точному названию препарата")
    st.caption("Группировка по строке названия — предварительная: совпадение названия не подтверждает идентичность молекулы.")
    grouped: dict[str, list[dict]] = {}
    for rec in db.query("SELECT nct_id, title, phase, status, conditions, drug_interventions, enrollment, results_first_posted FROM studies"):
        for name in (rec.get("drug_interventions") or "").split(";"):
            name = " ".join(name.split())
            if name:
                grouped.setdefault(name.casefold(), []).append({**rec, "name": name})
    if grouped:
        rows = []
        for records in grouped.values():
            rows.append({"Препарат (строка источника)": records[0]["name"],
                         "Исследований": len({r["nct_id"] for r in records}),
                         "Фазы": ", ".join(sorted({r["phase"] or "—" for r in records})),
                         "Показания": "; ".join(sorted({r["conditions"] or "—" for r in records}))[:160],
                         "Пробелы": "идентичность молекулы; результат/безопасность; РФ рынок; права"})
        st.dataframe(pd.DataFrame(sorted(rows, key=lambda r: r["Исследований"], reverse=True)[:20]),
                     use_container_width=True, hide_index=True)
    else:
        st.info("В сохраненных исследованиях не указаны лекарственные вмешательства.")


# ================= ЭКРАН 2: ДОСЬЕ =================
elif page == "📄 Досье кандидата":
    st.title("📄 Досье кандидата")
    studies = db.query(
        "SELECT nct_id, title, phase, status, drug_interventions, last_update_posted "
        "FROM studies ORDER BY last_update_posted DESC LIMIT 300"
    )
    if not studies:
        st.info("БД пуста — сначала запусти коллектор.")
        st.stop()

    options = {f"{(r['drug_interventions'] or 'Молекула не определена').split(';')[0]} · {r['nct_id']}": r["nct_id"] for r in studies}
    label = st.selectbox("Исследование", list(options.keys()))
    nct_id = options[label]

    rec = db.query("SELECT * FROM studies WHERE nct_id=?", [nct_id])[0]
    s, reasons = score.score_study(rec)

    left, right = st.columns([3, 1])
    with left:
        molecule_name = (rec["drug_interventions"] or "Молекула не определена").split(";")[0].strip()
        st.markdown(f"## {molecule_name}")
        st.caption(f"Исследование: {rec['title']}")
        st.markdown(
            f"NCT [{nct_id}](https://clinicaltrials.gov/study/{nct_id}) · "
            f"спонсор: {rec['sponsor'] or '—'}"
        )
    with right:
        st.metric("Скоринг", f"{s}/100")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Фаза", rec["phase"] or "—")
    c2.metric("Статус", rec["status"] or "—")
    c3.metric("Группа", rec["enrollment"] or "—")
    c4.metric("Результаты", rec["results_first_posted"] or "нет")

    st.markdown(f"**Препарат:** {rec['drug_interventions'] or '—'}")
    st.markdown(f"**Показания:** {rec['conditions'] or '—'}")
    st.markdown(f"**Периоды:** старт {rec['start_date'] or '—'} · "
                f"завершение {rec['completion_date'] or '—'} · "
                f"первый пост {rec['first_posted'] or '—'} · "
                f"обновление {rec['last_update_posted'] or '—'} · "
                f"загружено нами {rec['retrieved_at']}")
    if rec["why_stopped"]:
        st.error(f"Прекращено: {rec['why_stopped']}")
    st.caption("Причины скоринга: " + "; ".join(reasons))
    st.warning("Это досье одной записи реестра. Перспективность, клинический эффект и рыночный потенциал не подтверждены данным скорингом.")
    st.markdown(f"Источник: [ClinicalTrials.gov](https://clinicaltrials.gov/study/{nct_id}) · обновление {rec['last_update_posted'] or 'не указано'} · загрузка {rec['retrieved_at']}")
    st.markdown("**Пробелы досье по требованиям кейса:** подтверждение молекулярной идентичности; результаты и безопасность; альтернативы и рекомендации РФ; патенты/права; проверенная оценка российской когорты.")

    # ---- Извлечение когорты через настроенный совместимый API ----
    st.divider()
    st.subheader("Когорта пациентов · текстовый анализ")
    raw = json.loads(rec["raw_json"])
    criteria = ((raw.get("protocolSection") or {}).get("eligibilityModule") or {}).get("eligibilityCriteria") or ""
    if not criteria:
        st.warning("Критерии включения не сохранены в этом срезе — перезапусти коллектор.")
    else:
        with st.expander("Исходные критерии (ClinicalTrials.gov)", expanded=False):
            st.text(criteria[:5000])
        if st.button("Извлечь когорту · GPT‑6.1 Sol", type="primary"):
            if not llm_extract._api_url_and_key()[1]:
                st.warning("Сервис текстового анализа не настроен в .env.")
            else:
                with st.spinner("LLM читает критерии… (кэшируется в БД)"):
                    result = llm_extract.extract_cohort(nct_id, criteria)
                if result:
                    labels = {"indication": "Показание", "disease_stage": "Стадия заболевания",
                              "biomarkers": "Биомаркеры", "prior_therapy": "Предшествующая терапия",
                              "age": "Возраст", "sex": "Пол", "other_inclusion": "Другие критерии включения",
                              "exclusions_summary": "Критерии исключения"}
                    for key, label in labels.items():
                        value = result.get(key)
                        if value:
                            st.markdown(f"**{label}:** " + ("; ".join(value) if isinstance(value, list) else str(value)))
                            if result.get("evidence", {}).get(key):
                                st.caption("Цитата: «" + result["evidence"][key] + "»")
                    st.caption("Ответ кэширован: повторные прогоны бесплатны и воспроизводимы.")
                else:
                    st.error("LLM недоступна — попробуй позже (сеть/ключ).")

    st.link_button("Полный отчёт МедРадар", f"http://127.0.0.1:7000/report/{nct_id}")


# ================= ЭКРАН 3: РАСЧЁТ РФ =================
else:
    st.title("💰 Годовая потребность и выручка в России")
    st.caption("Детерминированная модель (без ML). Все параметры — явные редактируемые допущения.")

    c1, c2 = st.columns(2)
    with c1:
        cohort = st.slider("Подходящих пациентов в РФ", 100, 100000, 1000, 100)
        access = st.slider("Доступ к терапии", 0, 100, 60, 5, format="%d%%") / 100
        share = st.slider("Доля назначений препарата", 0, 100, 20, 1, format="%d%%") / 100
    with c2:
        months = st.slider("Месяцев лечения на пациента", 1, 24, 6)
        packs = st.slider("Упаковок в месяц", 1, 6, 1)
        price = st.slider("Чистая цена упаковки, ₽", 1000, 500000, 40000, 1000)

    params = {"cohort_size": cohort, "access_share": access,
              "prescription_share": share, "months_per_patient": months,
              "packs_per_month": packs, "price_rub": price}
    res = economics.compute(params)

    m1, m2, m3 = st.columns(3)
    m1.metric("Пациентов получат препарат", f"{res['patients_treated']:,}".replace(",", " "))
    m2.metric("Упаковок за год", f"{res['packs_per_year']:,}".replace(",", " "))
    m3.metric("Выручка за год", f"{res['revenue_mln_rub']} млн ₽")

    st.info(f"**Формула (проверяемость):** {res['formula']}")

    st.subheader("Сценарии: низкий / базовый / высокий")
    scen = economics.scenarios(params)
    srows = [{
        "Сценарий": {"low": "Низкий", "base": "Базовый", "high": "Высокий"}[k],
        "Пациентов": v["patients_treated"],
        "Упаковок": v["packs_per_year"],
        "Выручка, млн ₽": v["revenue_mln_rub"],
        "Сдвиг года запуска": v["year_shift"],
    } for k, v in scen.items()]
    st.dataframe(pd.DataFrame(srows), use_container_width=True, hide_index=True)
    st.caption("Сценарии учитывают цену, долю назначений и год выхода — требование кейса. "
               "На защите: жюри меняет ползунки → вывод пересчитывается на глазах (шаг 03 сценария защиты).")
