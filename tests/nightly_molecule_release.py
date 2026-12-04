"""Regression coverage for the standalone nightly molecule rotation helper."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.nightly_molecule_release import molecule_key, release


class MoleculeReleaseTests(unittest.TestCase):
    def test_known_identifiers_are_preferred(self):
        self.assertEqual(molecule_key("Drug A", rxnorm="123"), "rxnorm:123")
        self.assertEqual(molecule_key("Drug A", pubchem="456"), "pubchem:456")

    def test_name_key_is_stable_after_normalization(self):
        self.assertEqual(molecule_key("Drug-A 10 MG"), molecule_key(" drug a 10 mg "))

    def test_new_molecule_is_unviewed_and_prior_release_is_viewed(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "release.db"
            conn = sqlite3.connect(db)
            conn.execute("""CREATE TABLE studies (
                nct_id TEXT, title TEXT, phase TEXT, status TEXT, sponsor TEXT,
                drug_interventions TEXT, enrollment INTEGER, last_update_posted TEXT,
                raw_json TEXT
            )""")
            conn.execute("INSERT INTO studies VALUES (?,?,?,?,?,?,?,?,?)", (
                "NCT00000001", "Study", "PHASE2", "RECRUITING", "Sponsor",
                "Drug A", 120, "2026-12-01", "{}",
            ))
            conn.commit()
            conn.close()

            first = release(str(db), "2026-12-03")
            second = release(str(db), "2026-12-04")

            self.assertEqual(len(first), 1)
            self.assertFalse(first[0]["viewed"])
            self.assertTrue(second[0]["viewed"])


if __name__ == "__main__":
    unittest.main()
