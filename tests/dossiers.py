"""Regression checks for shared reports, exact quotes and candidate selection."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import dossiers


def sample(nct="NCT00000001", name="Test drug", status="COMPLETED"):
    raw = {"protocolSection": {
        "identificationModule": {"briefTitle": "Test drug in adults"},
        "conditionsModule": {"conditions": ["Test indication"]},
        "statusModule": {"overallStatus": status, "resultsFirstPostDateStruct": {"date": "2026-11-01"}},
        "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Test sponsor"}},
        "eligibilityModule": {"eligibilityCriteria": "Adults aged 18 years or older.", "minimumAge": "18 Years", "sex": "ALL"},
        "armsInterventionsModule": {"interventions": [{"type": "DRUG", "name": name}]},
        "outcomesModule": {"primaryOutcomes": [{"measure": "Response", "timeFrame": "6 months"}]},
        "referencesModule": {"references": [{"pmid": "12345", "citation": "Test publication"}]},
        "designModule": {"phases": ["PHASE2"], "enrollmentInfo": {"count": 150}},
    }, "resultsSection": {
        "outcomeMeasuresModule": {"outcomeMeasures": [{
            "type": "PRIMARY", "title": "Response", "unitOfMeasure": "percent", "timeFrame": "6 months",
            "groups": [{"id": "OG000", "title": "Treatment"}],
            "classes": [{"categories": [{"measurements": [{"groupId": "OG000", "value": "0"}]}]}],
        }]},
        "adverseEventsModule": {"eventGroups": [{"title": "Treatment", "seriousNumAffected": 0, "seriousNumAtRisk": 150,
                                                "otherNumAffected": 12, "otherNumAtRisk": 150, "deathsNumAffected": 0, "deathsNumAtRisk": 150}]},
    }}
    rec = {"nct_id": nct, "title": "Test drug in adults", "phase": "PHASE2", "status": status,
           "conditions": "Test indication", "drug_interventions": name, "sponsor": "Test sponsor", "enrollment": 150,
           "results_first_posted": "2026-11-01", "last_update_posted": "2026-11-02", "retrieved_at": "2026-11-03",
           "start_date": "2024-01-01", "raw_json": json.dumps(raw)}
    return rec, raw


class DossierTests(unittest.TestCase):
    def test_quotes_are_field_specific(self):
        rec, raw = sample()
        path = "protocolSection.eligibilityModule.eligibilityCriteria"
        valid = dossiers.exact_citation(rec, raw, path, "18 years or older")
        self.assertEqual(valid["source_field"], path)
        self.assertIsNone(dossiers.exact_citation(rec, raw, path, "Test indication"))
        self.assertIsNone(dossiers.exact_citation(rec, raw, "protocolSection.conditionsModule.conditions.9"))
        self.assertIsNone(dossiers.exact_citation(rec, raw, "protocolSection.conditionsModule"))
        self.assertEqual(dossiers.validate_citations(rec, raw, [{"source_field": path, "quote": "invented"}]), [])

    def test_results_and_patient_denominators(self):
        rec, raw = sample()
        report = dossiers.registry_dossier(rec, raw)
        self.assertEqual(report["data_completeness_score"], 100)
        evidence = report["sections"][2]
        self.assertEqual(evidence["result_tables"][0]["rows"][0]["value"], "0")
        self.assertEqual(evidence["safety_rows"][0]["serious"]["text"], "0 / 150")
        self.assertEqual(len(report["sections"]), 5)
        for section in report["sections"]:
            for fact in section["facts"]:
                for citation in fact["citations"]:
                    self.assertIn(citation["quote"], str(dossiers.source_value(raw, citation["source_field"])))

    def test_selection_checks_all_records_and_distinct_names(self):
        rows = [sample(f"NCT{i:08}", f"Drug {i}")[0] for i in range(1,205)]
        best, _ = sample("NCT99999999", "Best", "ACTIVE_NOT_RECRUITING")
        duplicate, _ = sample("NCT99999998", "Best", "ACTIVE_NOT_RECRUITING")
        stopped, _ = sample("NCT99999997", "Stopped", "TERMINATED")
        rows.extend([best, duplicate, stopped])
        selected = dossiers.select_featured(rows)
        self.assertEqual(len(selected), 3)
        names = [dossiers.molecule_name(item["rec"], item["raw"]) for item in selected]
        self.assertEqual(len(set(names)), 3)
        self.assertEqual(names[0], "Best")
        self.assertNotIn("Stopped", names)
        self.assertEqual([x["rec"]["nct_id"] for x in selected], [x["rec"]["nct_id"] for x in dossiers.select_featured(list(reversed(rows)))])

    def test_missing_results_do_not_count_as_complete(self):
        rec, raw = sample()
        raw["resultsSection"]["outcomeMeasuresModule"]["outcomeMeasures"][0]["classes"] = []
        raw["resultsSection"]["adverseEventsModule"] = {"seriousEvents": [{"term": "Headache"}]}
        full, checks = dossiers.completeness(rec, raw)
        self.assertEqual(full, 75)
        self.assertFalse(checks[2]["available"])
        self.assertFalse(checks[3]["available"])

    def test_summary_drops_false_quote_and_economics_stays_assumptions(self):
        from api.main import summarize_molecule, analyse_economic_growth
        rec, raw = sample()
        answer = {"claims": [
            {"section": "purpose", "text": "Valid purpose", "references": [{"source_field": "protocolSection.conditionsModule.conditions.0", "quote": "Test indication"}]},
            {"section": "strengths", "text": "Invented claim", "references": [{"source_field": "protocolSection.conditionsModule.conditions.0", "quote": "Not in source"}]},
        ], "confidence": "medium"}
        with patch("pipeline.llm_extract.deepseek_json", return_value=answer):
            summary = summarize_molecule(rec, raw)
        self.assertEqual([c["text"] for c in summary["claims"]], ["Valid purpose"])
        with patch("pipeline.llm_extract.deepseek_json", return_value=None):
            unavailable = summarize_molecule(rec, raw)
        self.assertFalse(unavailable["analysis_available"])
        self.assertTrue(unavailable["notice"])
        with patch("pipeline.llm_extract.deepseek_json", return_value={"summary": "Scenario", "data_status": "verified"}):
            economics = analyse_economic_growth("Test", "Indication", {"access_share": 0})
        self.assertEqual(economics["ai_analysis"]["data_status"], "assumptions_only")
        self.assertEqual(economics["calculation"]["revenue_rub"], 0)
        self.assertTrue(all(row["revenue_rub"] == 0 for row in economics["calculation"]["annual_forecast"]))

    def test_featured_and_generated_share_complete_schema(self):
        from fastapi.testclient import TestClient
        from api.main import app
        from pipeline import db

        rec, raw = sample()
        for field in ("study_type", "why_stopped", "completion_date", "first_posted"):
            rec.setdefault(field, None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(db, "DB_PATH", str(Path(tmp) / "dossiers.db")):
            with TestClient(app) as client:
                with db.get_conn() as conn:
                    db.upsert_study(conn, rec)
                with patch("pipeline.llm_extract._api_url_and_key", return_value=("https://example.test", "test", "test-model")), patch("pipeline.llm_extract.deepseek_json", return_value=None):
                    featured = client.get("/api/featured-dossiers")
                    generated = client.post(f"/api/studies/{rec['nct_id']}/llm-dossier", json={"context": "Question"})
        self.assertEqual(featured.status_code, 200)
        self.assertEqual(generated.status_code, 200)
        first, second = featured.json()[0], generated.json()
        for key in ("sections", "cohort", "drug", "evidence", "rf_demand", "executive_summary", "sources", "citations"):
            self.assertEqual(first[key], second[key])
        self.assertEqual(second["user_context"], "Question")
        self.assertEqual(len(second["rf_demand"]["economic_calculation"]["annual_forecast"]), 5)


if __name__ == "__main__":
    unittest.main()
