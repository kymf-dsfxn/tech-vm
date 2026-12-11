"""Tests that the VM definitions, the per-host autoinstall files and the host
checklist agree (vm-gaps-2 D3, D9, G-30, G-32). Stdlib only:
    python3 -m unittest discover 00.host-config/common/tests
"""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DEFS = REPO / "02.vm-create" / "vm-definitions"
HOST_README = (REPO / "03.host-windows" / "README.md").read_text(encoding="utf-8")
NODES = ("0010", "0020", "0030")


def definition(node):
    return json.loads((DEFS / f"vm-definition.kymf-xd00-lde-{node}.json").read_text(encoding="utf-8"))


def guest_address(node):
    user_data = (REPO / "00.host-config" / f"xd00-lde-{node}" / "autoinstall" / "user-data")
    text = user_data.read_text(encoding="utf-8")
    address = re.search(r"addresses:\s*\n\s*-\s*([\d.]+)/24", text).group(1)
    gateway = re.search(r"via:\s*([\d.]+)", text).group(1)
    return address, gateway


class Definitions(unittest.TestCase):
    def test_core_disk_is_64_gb_everywhere(self):
        for path in sorted(DEFS.glob("vm-definition.*.json")):
            with self.subTest(path=path.name):
                d = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(d["CoreDiskSizeGB"], 64)
                self.assertGreater(d["DataDiskSizeGB"], d["CoreDiskSizeGB"])

    def test_sizing(self):
        # D9: 20 GB, 8 vCPUs at most; each definition names its host.
        for node in NODES:
            with self.subTest(node=node):
                d = definition(node)
                self.assertEqual(d["VmName"], f"kymf-xd00-lde-{node}")
                self.assertEqual(d["MemoryMB"], 20480)
                self.assertLessEqual(d["ProcessorCount"] * d["CoresPerSocket"], 8)
                self.assertTrue(d["HostLabel"])
                self.assertIs(d["VirtualSsd"], False)

    def test_each_host_runs_one_vm(self):
        labels = [definition(n)["HostLabel"] for n in NODES]
        self.assertEqual(len(set(labels)), 3)


class HostChecklist(unittest.TestCase):
    def test_vmnet8_table_matches_the_autoinstall_files(self):
        for node in NODES:
            with self.subTest(node=node):
                address, gateway = guest_address(node)
                subnet = address.rsplit(".", 1)[0] + ".0/24"
                row = next(line for line in HOST_README.splitlines()
                           if f"`xd00-lde-{node}`" in line and "vmnet8" not in line)
                self.assertIn(f"`{subnet}`", row)
                self.assertIn(f"`{gateway}`", row)
                self.assertIn(f"`{address}`", row)
                self.assertIn(definition(node)["HostLabel"].split(",")[0], row)

    def test_vmx_path_for_throttling(self):
        self.assertIn(r'powercfg /powerthrottling disable /path "C:\Program Files\VMware'
                      r'\VMware Workstation\x64\vmware-vmx.exe"', HOST_README)


if __name__ == "__main__":
    unittest.main()
