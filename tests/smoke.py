"""Offline smoke tests. Run: python -m tests.smoke"""
import os
import tempfile
from unittest.mock import patch

from pipeline import db
from pipeline.normalize import normalize_drug
from pipeline.economics import compute, scenarios
from pipeline.score import score_study


def test_normalize():
    with patch("pipeline.normalize.rxnorm_cui", return_value="123"), \
         patch("pipeline.normalize.pubchem_cid", return_value="456"):
        first = normalize_drug("TestDrug", use_cache=False)
        second = normalize_drug("TestDrug")
    assert first == second and first["rxnorm_cui"] == "123"
    assert db.query("SELECT name FROM norm_cache WHERE name=?", ["TestDrug"])


def test_economics():
    base = compute({})
    assert base["patients_treated"] == 120
    assert base["packs_per_year"] == 720
    assert abs(base["revenue_mln_rub"] - 28.8) < 0.01
    assert len(base["annual_forecast"]) == 5
    assert base["annual_forecast"][1]["revenue_rub"] > base["annual_forecast"][0]["revenue_rub"]
    sc = scenarios({})
    # пересчёт при изменении параметров (сценарий защиты, шаг 03)
    changed = compute({"price_rub": 50000, "prescription_share": 0.35})
    assert changed["packs_per_year"] == 1260  # 1000×0.6×0.35=210 пациентов × 6 мес × 1 уп


def test_score():
    s, reasons = score_study({
        "phase": "PHASE2", "status": "RECRUITING",
        "results_first_posted": "2026-01-01",
        "drug_interventions": "Drug X", "enrollment": 150,
    })
    assert 0 < s <= 100
    from pipeline.score import assessment_breakdown
    criteria = assessment_breakdown({
        "phase": "PHASE2", "status": "RECRUITING", "drug_interventions": "Drug X"
    })
    assert len(criteria) == 6
    assert criteria[-1]["status"] == "data_required"
    s2, _ = score_study({"phase": "PHASE1", "status": "TERMINATED",
                          "why_stopped": "нет набора"})
    assert s2 == 0, "прекращённое исследование не должно попадать в топ"


def test_llm_no_key():
    from pipeline import llm_extract
    sample = {"indication": None, "disease_stage": None, "biomarkers": [],
              "prior_therapy": [], "age": None, "sex": None,
              "other_inclusion": [], "exclusions_summary": None, "evidence": {}}
    validated = llm_extract.CohortExtraction.model_validate(sample)
    assert validated.biomarkers == []

    source = "Adults aged 18 years or older with BRCA1 mutation."
    valid = {"indication": None, "disease_stage": None, "biomarkers": ["BRCA1 mutation"],
             "prior_therapy": [], "age": "18 years or older", "sex": None,
             "other_inclusion": [], "exclusions_summary": None,
             "evidence": {"biomarkers": "BRCA1 mutation", "age": "aged 18 years or older"}}
    with patch("pipeline.llm_extract.deepseek_json", return_value=valid):
        assert llm_extract.extract_cohort("NCT00000001", source) is not None
    invalid = {**valid, "evidence": {"biomarkers": "unsubstantiated mutation", "age": "aged 18 years or older"}}
    with patch("pipeline.llm_extract.deepseek_json", return_value=invalid):
        assert llm_extract.extract_cohort("NCT00000002", source) is None


def test_dossier_api():
    from fastapi.testclient import TestClient
    from api.main import app
    with TestClient(app) as client:
        response = client.get("/api/dossiers")
        assert response.status_code == 200
        assert isinstance(response.json(), list)
        health = client.get("/api/health").json()
        assert health["ok"] is True
        assert client.get("/").status_code == 200
        assert client.get("/api/snapshot-comparison").status_code == 200
        criteria = client.get("/api/molecule-criteria?market=foreign")
        assert criteria.status_code == 200 and len(criteria.json()["criteria"]) == 8
        featured = client.get("/api/featured-dossiers").json()
        if featured:
            assert featured[0]["title"] == featured[0]["molecule_name"]
            assert len(featured[0]["assessment"]["criteria"]) == 8
            assert len(featured[0]["rf_demand"]["economic_calculation"]["annual_forecast"]) == 5
            assert "scenarios" in featured[0]["rf_demand"]["economic_calculation"]
            assert featured[0]["executive_summary"]["headline"]
        request = __import__("json").load(open(
            os.path.join(os.path.dirname(__file__), "..", "economics_ru", "examples", "rucaparib-research.json"),
            encoding="utf-8"))
        research = client.post("/api/economics/research", json={"payload": request})
        assert research.status_code == 200 and research.json()["status"] in {"ready", "needs_input"}
        assert client.post("/api/calc", json={
            "cohort_size": 1000, "access_share": .6, "prescription_share": .2,
            "months_per_patient": 6, "packs_per_month": 1, "price_rub": 40000,
            "launch_year": 2030, "valuation_year": 2026, "discount_rate": .15,
        }).status_code == 200


if __name__ == "__main__":
    original = db.DB_PATH
    with tempfile.TemporaryDirectory() as tmp:
        db.DB_PATH = os.path.join(tmp, "test.db")
        db.init_db()
        test_normalize()
        test_economics()
        test_score()
        test_llm_no_key()
        test_dossier_api()
        db.DB_PATH = original
    print("ALL OFFLINE SMOKE TESTS PASSED")
