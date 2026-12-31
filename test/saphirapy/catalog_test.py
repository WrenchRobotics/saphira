import json
import subprocess
import sys
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path

from saphirapy.catalog import build_catalog, main, missing_productions
from saphirapy.detect_production_map import detect_production_mapping

SUPPORTED = [
    "GraspSelection1",
    "ChemLab1",
    "ShelfPlanning1",
    "ChemLab2",
    "CornellTech1",
    "CircleCalibration1",
    "CornerTracking1",
    "CornellTech2",
    "WarehouseLogistics1",
]

# The JSON the website and backend read. Changing these keys needs a new schema_version.
TOP_LEVEL_KEYS = {
    "schema_version",
    "entry_schema_version",
    "brom_drake_version",
    "productions",
    "coming_to_saphira",
}
ENTRY_KEYS = {
    "schema_version",
    "id",
    "name",
    "import_path",
    "task",
    "summary",
    "user_provides",
    "roles",
    "arms",
    "hardware",
    "status",
    "notes",
    "accepted_arguments",
    "example",
    "example_url",
    "docs_page",
    "docs_url",
    "image",
    "starter",
    "starter_module",
    "starter_url",
    "scenario",
    # Added in brom_drake 1.3.3 (an added field, so brom_drake's schema version stays 1)
    "role_parameters",
}


class TestCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = build_catalog()
        cls.by_name = {entry["name"]: entry for entry in cls.catalog["productions"]}

    def test_the_json_keeps_its_shape(self):
        self.assertEqual(set(self.catalog), TOP_LEVEL_KEYS)
        self.assertEqual(self.catalog["schema_version"], 1)
        self.assertEqual(self.catalog["entry_schema_version"], 1)
        for entry in self.catalog["productions"]:
            with self.subTest(production=entry["name"]):
                self.assertEqual(set(entry), ENTRY_KEYS | {"related", "starter_text"})
        for entry in self.catalog["coming_to_saphira"]:
            with self.subTest(production=entry["name"]):
                self.assertEqual(set(entry), ENTRY_KEYS)

    def test_it_lists_the_supported_productions_in_catalog_order(self):
        self.assertEqual(sorted(self.by_name), sorted(SUPPORTED))
        self.assertEqual(self.by_name["ShelfPlanning1"]["related"], ["ChemLab1"])
        self.assertEqual(self.by_name["CornellTech1"]["related"], ["ChemLab2"])
        self.assertEqual(self.by_name["GraspSelection1"]["related"], [])
        self.assertEqual(self.by_name["WarehouseLogistics1"]["related"], [])
        self.assertEqual(self.by_name["CircleCalibration1"]["related"], ["CornerTracking1"])
        self.assertEqual(self.by_name["CornerTracking1"]["related"], ["CircleCalibration1"])
        self.assertEqual(self.by_name["CornellTech2"]["related"], [])

    def test_the_other_entries_are_coming_to_saphira(self):
        coming = {entry["name"] for entry in self.catalog["coming_to_saphira"]}
        self.assertFalse(coming & set(SUPPORTED))
        # brom_drake catalogs these, but none has a starter yet (ChemLab3 is also broken).
        self.assertIn("ChemLab3", coming)

    def test_it_names_the_installed_brom_drake(self):
        self.assertEqual(self.catalog["brom_drake_version"], version("brom_drake"))

    def test_saphira_detects_the_production_in_every_starter(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, entry in self.by_name.items():
                with self.subTest(production=name):
                    script = Path(directory) / entry["starter"]
                    script.write_text(entry["starter_text"])

                    detection = detect_production_mapping(script)

                    self.assertEqual(detection["status"], "ok")
                    self.assertEqual(detection["detected_production_class"], name)
                    self.assertEqual(
                        sorted(detection["related_productions"]),
                        sorted(entry["related"] + ([name] if entry["related"] else [])),
                    )

    def test_main_writes_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "saphira-productions.json"
            self.assertEqual(main(["--output", str(output)]), 0)
            self.assertEqual(json.loads(output.read_text()), self.catalog)

    def test_missing_productions_lists_what_an_earlier_catalog_had(self):
        previous = {"productions": [{"name": "ChemLab1"}, {"name": "OldLab"}, {"name": "ChemLab2"}]}
        self.assertEqual(missing_productions(previous, self.catalog), ["OldLab"])
        self.assertEqual(missing_productions(self.catalog, self.catalog), [])

    def test_main_fails_when_a_production_was_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = Path(directory) / "previous.json"
            output = Path(directory) / "saphira-productions.json"
            dropped = {"productions": self.catalog["productions"] + [{"name": "OldLab"}]}
            previous.write_text(json.dumps(dropped))
            self.assertEqual(
                main(["--require-superset-of", str(previous), "--output", str(output)]), 1
            )
            self.assertFalse(output.exists())

            previous.write_text(json.dumps(self.catalog))
            self.assertEqual(
                main(["--require-superset-of", str(previous), "--output", str(output)]), 0
            )
            self.assertTrue(output.exists())

    def test_it_runs_as_a_module(self):
        completed = subprocess.run(
            [sys.executable, "-W", "ignore", "-m", "saphirapy.catalog"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(completed.stdout), self.catalog)


if __name__ == "__main__":
    unittest.main()
