"""Regression tests for local reads, registry invalidation and account sessions."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api import main
from pipeline import db, dossiers
from tests.dossiers import sample


class BackendReadTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", str(Path(directory) / "radar.db")))
        main.clear_read_caches()
        self.addCleanup(main.clear_read_caches)
        self.client = self.enterContext(TestClient(main.app))

    def insert(self, study_id, molecule="Test medicine", country="United States"):
        rec, raw = sample(study_id, molecule)
        for field in ("study_type", "why_stopped", "first_posted", "completion_date"):
            rec[field] = None
        raw["protocolSection"]["contactsLocationsModule"] = {"locations": [{"country": country}]}
        rec["raw_json"] = json.dumps(raw)
        with db.get_conn() as conn:
            db.upsert_study(conn, rec)
        return rec

    def test_exact_lookup_filters_paging_and_fts_update(self):
        for i in range(1, 4):
            self.insert(f"NCT{i:08}")
        query = "/api/search?q=medicine&phase=PHASE2&geography=US&start_year=2024&end_year=2024&limit=2"
        first = self.client.get(query).json()
        second = self.client.get(query + "&offset=2").json()
        self.assertEqual((first["total"], second["total"]), (3, 3))
        self.assertEqual([x["nct_id"] for x in first["results"] + second["results"]],
                         ["NCT00000001", "NCT00000002", "NCT00000003"])
        self.assertNotIn("raw_json", first["results"][0])
        self.assertEqual(self.client.get("/api/search?q=nct00000002").json()["total"], 1)
        self.assertEqual(self.client.get("/api/search?start_year=2025&end_year=2024").status_code, 422)
        self.insert("NCT00000002", "Another candidate", country="Japan")
        self.assertEqual(self.client.get(query).json()["total"], 2)
        self.assertEqual(self.client.get("/api/search?q=another&geography=JP").json()["total"], 1)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM study_search_keys")[0]["n"], 3)
        with db.get_conn() as conn:
            conn.execute("DELETE FROM studies WHERE nct_id='NCT00000002'")
        self.assertEqual(self.client.get("/api/search?q=another").json()["total"], 0)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM study_search")[0]["n"], 2)

    def test_local_dossier_uses_source_without_external_call(self):
        self.insert("NCT00000001")
        with patch("pipeline.llm_extract.requests.post", side_effect=AssertionError("unexpected network call")):
            report = self.client.get("/api/studies/NCT00000001/full-dossier")
            missing = self.client.get("/api/studies/NCT00000002/full-dossier")
            legacy = self.client.get("/api/studies/NCT00000001/dossier")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(report.json()["source_url"], "https://clinicaltrials.gov/study/NCT00000001")
        self.assertTrue(report.json()["sections"])

    def test_explicit_generator_with_no_model_configuration(self):
        self.insert("NCT00000001")
        with patch("pipeline.llm_extract._api_url_and_key", return_value=("", "", "")), patch(
            "pipeline.llm_extract.requests.post", side_effect=AssertionError("unexpected network call"),
        ):
            result = self.client.post("/api/studies/NCT00000001/llm-dossier", json={"context": "Тест"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(result.json()["sections"]), 5)
        self.assertEqual(result.json()["user_context"], "Тест")
        self.assertFalse(result.json()["executive_summary"]["analysis_available"])

    def test_top10_single_flight_and_commit_invalidation(self):
        for i in range(1, 25):
            self.insert(f"NCT{i:08}", f"Drug {i}")
        original = main.load_featured_selection
        barrier = Barrier(10)

        def fetch(_):
            barrier.wait(timeout=5)
            return main.featured_candidates(limit=10)

        def slow_load():
            time.sleep(.04)
            return original()

        expected = [item["rec"]["nct_id"] for item in dossiers.select_featured(
            db.query("SELECT * FROM studies ORDER BY nct_id"), limit=10)]
        with patch.object(main, "load_featured_selection", side_effect=slow_load) as compute:
            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(fetch, range(10)))
            for result in results:
                self.assertEqual([item["nct_id"] for item in result], expected)
            self.assertEqual(compute.call_count, 1)
            self.assertEqual(len(main.featured_candidates(limit=3)), 3)
            self.assertEqual(compute.call_count, 1)
            with db.get_conn() as conn:
                conn.execute("UPDATE studies SET status='WITHDRAWN' WHERE nct_id=?", (expected[0],))
            refreshed = main.featured_candidates(limit=10)
            self.assertNotIn(expected[0], [item["nct_id"] for item in refreshed])
            self.assertEqual(compute.call_count, 2)

    def test_account_registration_login_and_revocation(self):
        payload = {"name": "  Ночной тест  ", "login": "Радар.test-01", "password": "test-password"}
        self.assertEqual(self.client.get("/api/account/monitors").status_code, 401)
        registered = self.client.post("/api/account", json=payload)
        self.assertEqual(registered.status_code, 200, registered.text)
        self.assertEqual(registered.json()["name"], "Ночной тест")
        headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
        self.assertEqual(self.client.post("/api/account", json=payload).status_code, 409)
        self.assertEqual(self.client.get("/api/account/monitors", headers=headers).json(), [])
        self.assertEqual(self.client.post("/api/account/logout", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/account", headers=headers).status_code, 401)
        login = self.client.post("/api/account/login", json={"login": payload["login"], "password": payload["password"]})
        self.assertEqual(login.status_code, 200)
        refreshed = {"Authorization": f"Bearer {login.json()['access_token']}"}
        self.assertEqual(self.client.get("/api/account", headers=refreshed).status_code, 200)


if __name__ == "__main__":
    unittest.main()
