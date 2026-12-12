"""Tests for the OS disk changes (vm-gaps-2 G-28, G-29, G-36, G-37, D13, D14).
Stdlib only, no VM, no root. The grub drop-in runs under sh:
    python3 -m unittest discover 00.host-config/common/tests
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COMMON = Path(__file__).resolve().parents[1]
REPO = COMMON.parents[1]
sys.path.insert(0, str(COMMON / "guest-bin"))
import platform_node as pn

INSTALL = (COMMON / "provision" / "guest-install.sh").read_text(encoding="utf-8")
PACKAGES = {ln.strip() for ln in (COMMON / "packages.list").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")}
GRUB_CFG = COMMON / "payload" / "extra_cfg" / "grub-no-crashkernel.cfg"
KDUMP = "crashkernel=2G-4G:320M,4G-32G:512M,32G-64G:1024M,64G-128G:2048M,128G-:4096M"
WORK = pn.derived({"PLATFORM_NAMESPACE": "dsfxn", "PLATFORM_DATA_ROOT": "/srv/dsfxn",
                   "PLATFORM_CORE_USER": "dsfxn"})["work"]


def kernel_drop_names():
    block = re.search(r"mapfile -t KERNEL_DROP < <\(dpkg-query (.*?)\| *\n", INSTALL, re.DOTALL)
    return set(re.findall(r"'?([a-z0-9][a-z0-9.*+-]+)'?", block.group(1).split("\\n'")[-1]))


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class Grub(unittest.TestCase):
    def cmdline(self, default, linux=""):
        script = (f'GRUB_CMDLINE_LINUX_DEFAULT="{default}"; GRUB_CMDLINE_LINUX="{linux}"; '
                  f'. "{GRUB_CFG}"; printf "%s|%s\\n" "$GRUB_CMDLINE_LINUX_DEFAULT" '
                  '"$GRUB_CMDLINE_LINUX"')
        out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True)
        return out.stdout.rstrip("\n")

    def test_strips_what_kdump_tools_adds(self):
        # kdump-tools.cfg appends to the default line, as on 0020.
        self.assertEqual(self.cmdline(f"quiet splash {KDUMP}"), "quiet splash|")

    def test_strips_from_both_lines_and_keeps_the_rest(self):
        self.assertEqual(self.cmdline(f"{KDUMP} quiet", f"console=tty0 {KDUMP}"),
                         "quiet|console=tty0")

    def test_grub_mkconfig_order_with_kdump_tools(self):
        # As grub-mkconfig does: /etc/default/grub, then grub.d/*.cfg in glob order.
        name = re.search(r"/etc/default/grub\.d/(\S+-no-crashkernel\.cfg)", INSTALL).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "kdump-tools.cfg").write_text(
                f'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT {KDUMP}"\n', encoding="utf-8")
            shutil.copy(GRUB_CFG, d / name)
            script = ('GRUB_CMDLINE_LINUX_DEFAULT=""; GRUB_CMDLINE_LINUX=""; '
                      f'for x in "{d}"/*.cfg; do . "$x"; done; '
                      'printf "%s|%s\\n" "$GRUB_CMDLINE_LINUX_DEFAULT" "$GRUB_CMDLINE_LINUX"')
            out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "|")

    def test_leaves_a_line_without_it_alone(self):
        self.assertEqual(self.cmdline("quiet", "net.ifnames=0"), "quiet|net.ifnames=0")
        self.assertEqual(self.cmdline(""), "|")


class Kernel(unittest.TestCase):
    def test_virtual_kernel_listed_and_generic_not(self):
        self.assertIn("linux-image-virtual", PACKAGES)
        self.assertFalse({"linux-generic", "linux-image-generic", "linux-virtual"} & PACKAGES)

    def test_drop_list(self):
        names = kernel_drop_names()
        for wanted in ("linux-generic", "linux-image-generic", "linux-headers-generic",
                       "ubuntu-kernel-accessories", "linux-firmware*", "linux-headers-*",
                       "intel-microcode", "amd64-microcode", "linux-perf"):
            self.assertIn(wanted, names)
        # ubuntu-server-minimal depends on kdump-tools; linux-modules on the
        # zfs and v4l2loopback modules. Removing any of these breaks the image.
        for kept in ("kdump-tools", "linux-image-virtual", "ubuntu-server-minimal"):
            self.assertNotIn(kept, names)
        self.assertFalse(any(n.startswith(("linux-modules", "linux-main-modules", "linux-image-"))
                             and n != "linux-image-generic" for n in names))

    def test_kernel_step_checks_what_must_stay(self):
        self.assertIn("for pkg in linux-image-virtual ubuntu-server-minimal kdump-tools; do", INSTALL)

    def test_crashkernel_drop_in_sorts_after_kdump_tools(self):
        name = re.search(r"/etc/default/grub\.d/(\S+-no-crashkernel\.cfg)", INSTALL).group(1)
        # grub-mkconfig sources grub.d/*.cfg in glob order, C and en_US alike.
        files = ["kdump-tools.cfg", name, "init-select.cfg", "50-cloudimg-settings.cfg"]
        self.assertEqual(max(files), name)
        self.assertEqual(max(files, key=str.lower), name)
        self.assertIn("kdump-tools/use_kdump boolean false", INSTALL)


class Limits(unittest.TestCase):
    def test_swap_file_removed_after_fstab_edit(self):
        self.assertLess(INSTALL.index("/[[:space:]]swap[[:space:]]/d"), INSTALL.index("rm -f /swap.img"))

    def test_journal_cap_and_apt_clean(self):
        self.assertIn(r"[Journal]\nSystemMaxUse=500M", INSTALL)
        self.assertIn(r'APT::Periodic::CleanInterval "7";', INSTALL)


class VsCode(unittest.TestCase):
    def test_prune_staged_installed_and_timer_enabled(self):
        iso = (REPO / "01.iso-build" / "scripts" / "build-custom-iso.sh").read_text(encoding="utf-8")
        self.assertIn('"guest-bin/vscode-server-prune"', iso)
        self.assertIn('"${VM_INIT_DIR}/vscode-server-prune" /usr/local/bin/vscode-server-prune', INSTALL)
        self.assertIn("systemctl --global enable vscode-server-prune.timer", INSTALL)

    def test_cpptools_caches_in_the_work_area(self):
        path = COMMON / "payload" / "extra_home" / ".vscode-server" / "data" / "Machine" / "settings.json"
        text = re.sub(r"(?m)^\s*//.*$", "", path.read_text(encoding="utf-8"))
        settings = json.loads(text)
        self.assertEqual(settings["C_Cpp.intelliSenseCachePath"], f"{WORK}/cache")
        db = settings["C_Cpp.default.browse.databaseFilename"]
        self.assertEqual(str(Path(db).parent), f"{WORK}/cache")
        self.assertIn("${workspaceFolderBasename}", db)

    def test_data_disk_formats_with_fewer_inodes(self):
        data_disk = (COMMON / "guest-bin" / "data-disk").read_text(encoding="utf-8")
        self.assertIn('MKFS_OPTIONS = ["-i", "65536"]', data_disk)
        self.assertIn('["mkfs.ext4", "-F", *MKFS_OPTIONS,', data_disk)

    def test_data_disk_creates_the_cache_directory(self):
        data_disk = (COMMON / "guest-bin" / "data-disk").read_text(encoding="utf-8")
        self.assertIn('f"{DATA_WORK}/cache"', data_disk)


if __name__ == "__main__":
    unittest.main()
