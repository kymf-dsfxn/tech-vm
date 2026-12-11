"""Tests for the Syncthing node template (vm-gaps-2 G-44, D16). Stdlib only:
    python3 -m unittest discover 00.host-config/common/tests
"""

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "payload" / "extra_cfg" / "syncthing" / "node-config.xml.template")
ROOT = ET.parse(TEMPLATE).getroot()
FOLDERS = {"share folder": ROOT.find("folder"), "defaults folder": ROOT.find("defaults/folder")}


class Versioning(unittest.TestCase):
    def test_both_folder_entries_present(self):
        for name, folder in FOLDERS.items():
            with self.subTest(entry=name):
                self.assertIsNotNone(folder)

    def test_simple_five_versions_seven_days(self):
        # D16: a short local net; the hub's snapshots are the backup.
        for name, folder in FOLDERS.items():
            with self.subTest(entry=name):
                v = folder.find("versioning")
                self.assertEqual(v.get("type"), "simple")
                params = {p.get("key"): p.get("val") for p in v.findall("param")}
                self.assertEqual(params, {"keep": "5", "cleanoutDays": "7"})

    def test_no_staggered_leftovers(self):
        # maxAge belongs to staggered versioning; under simple it does nothing.
        self.assertNotIn("staggered", TEMPLATE.read_text(encoding="utf-8"))
        self.assertNotIn('key="maxAge"', TEMPLATE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
