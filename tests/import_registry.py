import csv
import os
import tempfile
import unittest

from collectors.import_registry import import_file
from pipeline import db, search


class RegistryImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "radar.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.original
        self.tmp.cleanup()

    def test_csv_import_preserves_source_and_builds_entities(self):
        path = os.path.join(self.tmp.name, "japan.csv")
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "Trial ID", "Public title", "Phase", "Status", "Interventions", "Countries",
            ])
            writer.writeheader()
            writer.writerow({
                "Trial ID": "jRCTs000000001",
                "Public title": "Pembrolizumab study",
                "Phase": "Phase II",
                "Status": "Recruiting",
                "Interventions": "Pembrolizumab",
                "Countries": "Japan",
            })

        result = import_file(path, "jrct")

        self.assertEqual(result["saved"], 1)
        study = db.query("SELECT * FROM studies")[0]
        self.assertEqual(study["nct_id"], "JRCT:jRCTs000000001")
        self.assertEqual(study["source_name"], "jrct")
        self.assertEqual(study["registry_id"], "jRCTs000000001")
        self.assertEqual(db.query("SELECT country_code FROM trial_sites")[0]["country_code"], "JP")
        self.assertEqual(db.query("SELECT source_name FROM study_molecules")[0]["source_name"], "jrct")
        self.assertEqual(search.search("pembrolizumab")["total"], 1)
        self.assertEqual(db.query("SELECT access_status FROM source_status WHERE source='jrct'")[0]["access_status"], "imported")


if __name__ == "__main__":
    unittest.main()
