"""Verify collector restart behavior without contacting any registry."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from collectors import collect_clinicaltrials as ct
from collectors.collect_umin import parse_page
from collectors.import_national_staging import import_rows
from pipeline import db, search
from tests.dossiers import sample


class ClinicalTrialsResumeTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = directory / "ctgov.db"
        self.snapshot = directory / "clinicaltrials.jsonl"
        self.enterContext(patch.object(db, "DB_PATH", str(self.database)))
        self.enterContext(patch.object(ct, "snapshot_path", return_value=str(self.snapshot)))
        self.since = "2026-01-01"
        self.tag = "test-resume"

    @staticmethod
    def raw(nct_id, country="United States", title="Clinical test medicine"):
        _, raw = sample(nct_id)
        protocol = raw["protocolSection"]
        protocol["identificationModule"] = {"nctId": nct_id, "briefTitle": title}
        protocol["statusModule"]["studyFirstPostDateStruct"] = {"date":"2026-01-01"}
        protocol["statusModule"]["lastUpdatePostDateStruct"] = {"date":"2026-02-01"}
        protocol["contactsLocationsModule"] = {"locations":[{"country":country}]}
        return raw

    def test_resume_from_token_and_no_duplicate_rows_after_restart(self):
        first = self.raw("NCT00000001")
        second = self.raw("NCT00000002", "Japan")
        with patch.object(ct, "fetch_page", side_effect=[
            {"studies":[first], "nextPageToken":"continue-page"},
            {"studies":[second]},
        ]) as fetch:
            partial = ct.run("incremental", self.tag, self.since, 1, 25, False, resume=True)
            interrupted_tail = 'incomplete record'
            with self.snapshot.open("a") as output:
                output.write(interrupted_tail)
            complete = ct.run("incremental", self.tag, self.since, 1, 25, False, resume=True)
            no_work = ct.run("incremental", self.tag, self.since, 1, 25, False, resume=True)

        self.assertFalse(partial["complete"])
        self.assertTrue(complete["complete"])
        self.assertEqual(no_work["pages_now"], 0)
        self.assertEqual([call.args[1] for call in fetch.call_args_list], [None, "continue-page"])
        self.assertEqual([json.loads(line) for line in self.snapshot.read_text().splitlines()], [first, second])
        counts = db.counts()
        self.assertEqual(counts["studies"], 2)

        next_snapshot = self.snapshot.with_name("next-run.jsonl")
        with patch.object(ct, "snapshot_path", return_value=str(next_snapshot)), patch.object(
            ct, "fetch_page", return_value={"studies":[first, second]},
        ):
            ct.run("incremental", "replay", self.since, 1, 25, False, resume=True)

        self.assertEqual(db.counts(), counts)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM study_versions")[0]["n"], 2)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM trial_sites")[0]["n"], 2)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM study_search")[0]["n"], 2)

    def test_changed_record_updates_fts_and_site(self):
        original = self.raw("NCT00000001")
        updated = self.raw("NCT00000001", "Japan", "Updated clinical protocol")
        with patch.object(ct, "fetch_page", side_effect=[
            {"studies":[original]},
            {"studies":[updated]},
        ]):
            ct.run("incremental", self.tag, self.since, 1, 25, False)
            ct.run("incremental", "changed", self.since, 1, 25, False)
        result = search.search("updated", geographies=["JP"], include_raw=False)
        self.assertEqual(result["total"], 1)
        self.assertEqual(search.search("updated", geographies=["US"])["total"], 0)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM study_versions")[0]["n"], 2)

    def test_dry_run_does_not_create_database_or_snapshot(self):
        with patch.object(ct, "fetch_page", return_value={"studies":[self.raw("NCT00000001")]}):
            result = ct.run("incremental", self.tag, self.since, 1, 25, True)
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["saved"], 0)
        self.assertFalse(self.database.exists())
        self.assertFalse(self.snapshot.exists())


class NationalImportReplayTests(unittest.TestCase):
    def test_receipt_is_read_only_from_its_own_umin_row(self):
        page = """<table>
            <tr><td></td><td>UMIN000000001<hr>2026/12/02</td><td>First</td>
                <td>First indication</td><td></td><td>Missing detail</td></tr>
            <tr><td></td><td>UMIN000000002<hr>2026/12/02</td><td>Second</td>
                <td>Second indication</td><td>Sponsor<hr>Recruiting</td>
                <td><a href="./ctr_view.cgi?recptno=R2">Detail</a></td></tr>
        </table>"""
        first, second = parse_page(page)
        self.assertEqual(first["registry_id"], "UMIN000000001")
        self.assertIsNone(first["detail_url"])
        self.assertEqual(second["recptno"], "R2")
        self.assertEqual(second["status"], "RECRUITING")
        self.assertEqual(second["conditions"], "Second indication")

    def test_partial_update_preserves_known_fields_and_site(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", str(directory / "umin.db")))
        db.init_db()
        card = {
            "registry_id": "UMIN000000001",
            "title": "Trial example",
            "full_title": "Trial example",
            "conditions": "Test indication",
            "sponsor": "Original sponsor",
            "intervention_type": "Medicine",
            "intervention": "Example molecule",
            "study_design": {"allocation": "Randomized"},
            "status": "RECRUITING",
            "phase": "Phase II",
            "country": "Japan",
            "detail_text": "Validated registry card",
            "raw_detail_html": "<html>Validated registry card</html>",
            "detail_url": "https://center6.umin.ac.jp/cgi-open-bin/ctr_e/ctr_view.cgi?recptno=R1",
        }

        def replay(row):
            return import_rows([row], "umin", snapshot_tag="replay", source_file="umin_enriched.jsonl")

        self.assertEqual(replay(card)["inserted_or_updated"], 1)
        self.assertEqual(replay(card)["inserted_or_updated"], 0)
        partial = {**card, "sponsor": "", "intervention": "", "study_design": {},
                   "country": "", "status": "COMPLETED"}
        self.assertEqual(replay(partial)["inserted_or_updated"], 1)
        row = db.query("SELECT sponsor, drug_interventions, raw_json FROM studies")[0]
        self.assertEqual(row["sponsor"], "Original sponsor")
        self.assertEqual(row["drug_interventions"], "Example molecule")
        self.assertEqual(json.loads(row["raw_json"])["record"]["study_design"], card["study_design"])
        self.assertEqual(db.query("SELECT country_code FROM trial_sites"), [{"country_code": "JP"}])
        self.assertEqual(search.search("Example", geographies=["JP"])["total"], 1)


if __name__ == "__main__":
    unittest.main()
