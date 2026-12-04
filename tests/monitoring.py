import json
import os
import tempfile
import unittest
from unittest.mock import patch

from pipeline import db, monitoring
from tests.dossiers import sample


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "radar.db")
        db.init_db()
        rec, raw = sample()
        raw["protocolSection"]["contactsLocationsModule"] = {"locations": [{"country": "United States"}]}
        rec["raw_json"] = json.dumps(raw)
        for key in ("study_type", "why_stopped", "completion_date", "first_posted"):
            rec.setdefault(key, None)
        with db.get_conn() as conn:
            db.upsert_study(conn, rec)
        self.user = monitoring.create_user("Test User", "testuser", "StrongPass123", "test@example.org")

    def tearDown(self):
        db.DB_PATH = self.original
        self.tmp.cleanup()

    def payload(self, name="Monitor"):
        return {"name": name, "molecule_query": "Test drug", "phases": ["PHASE2"],
                "geographies": ["US"], "start_year": 2020, "end_year": 2030,
                "price_rub": 50000, "cohort_size": 1000, "access_share": .6,
                "prescription_share": .2, "active": True}

    def test_monitor_matches_local_database_and_creates_notification(self):
        monitor = monitoring.save_monitor(self.user["id"], self.payload())
        result = monitoring.run_monitor(monitor["id"], include_existing=True)
        self.assertEqual(result["new"], 1)
        match = monitoring.matches(self.user["id"], monitor["id"])[0]
        self.assertEqual(match["nct_id"], "NCT00000001")
        self.assertEqual(match["reason"]["annual_revenue_rub"], 36000000)
        self.assertEqual(len(monitoring.notifications(self.user["id"])), 1)
        self.assertEqual(monitoring.run_monitor(monitor["id"], include_existing=True)["new"], 0)

    def test_limit_is_five_per_user(self):
        for index in range(5):
            monitoring.save_monitor(self.user["id"], self.payload(f"Monitor {index}"))
        with self.assertRaises(OverflowError):
            monitoring.save_monitor(self.user["id"], self.payload("Sixth"))

    def test_password_is_hashed_and_login_works(self):
        stored = db.query("SELECT password_hash FROM users WHERE id=?", [self.user["id"]])[0]["password_hash"]
        self.assertNotEqual(stored, "StrongPass123")
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))
        self.assertIsNotNone(monitoring.authenticate("testuser", "StrongPass123"))
        self.assertIsNone(monitoring.authenticate("testuser", "wrong-password"))

    def test_russian_indication_matches_english_source(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE studies SET conditions=? WHERE nct_id=?", ("Advanced solid tumor cancer", "NCT00000001"))
        monitoring.search.rebuild()
        monitor = monitoring.save_monitor(self.user["id"], {**self.payload(), "molecule_query": "онкология"})
        result = monitoring.run_monitor(monitor["id"], include_existing=True)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["new"], 1)


if __name__ == "__main__":
    unittest.main()
