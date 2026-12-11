"""The Claude CLI ships as a pinned native per-user install (2.6.1)."""

import re
import unittest
from pathlib import Path

COMMON = Path(__file__).resolve().parents[1]
REPO = COMMON.parents[1]
FETCH = (REPO / "01.iso-build" / "scripts" / "fetch-build-tools.sh").read_text(encoding="utf-8")
BUILD = (REPO / "01.iso-build" / "scripts" / "build-custom-iso.sh").read_text(encoding="utf-8")
INSTALL = (COMMON / "provision" / "guest-install.sh").read_text(encoding="utf-8")


def pin(name):
    m = re.search(rf'^{name}="([^"]*)"$', FETCH, re.MULTILINE)
    return m.group(1) if m else None


class Pin(unittest.TestCase):
    def test_version_and_sha256_are_well_formed(self):
        self.assertRegex(pin("CLAUDE_VERSION") or "", r"^\d+\.\d+\.\d+$")
        self.assertRegex(pin("CLAUDE_SHA256") or "", r"^[0-9a-f]{64}$")

    def test_download_is_verified_and_staged_apart_from_bin(self):
        self.assertIn('verify_sha "${CLAUDE_ABS}/claude.part" "${CLAUDE_SHA256}"', FETCH)
        self.assertIn('CLAUDE_ABS="${OUT_ABS}/claude"', FETCH)
        self.assertIn("/linux-x64/claude", pin("CLAUDE_URL") or "")

    def test_iso_build_requires_it(self):
        self.assertIn('-f "${BUILD_TOOLS_DIR}/claude/claude"', BUILD)


class Install(unittest.TestCase):
    def test_native_layout_owned_by_the_named_user(self):
        block = INSTALL.split("# --- Claude CLI", 1)[1].split("\n# --- ", 1)[0]
        self.assertIn('"${claude_share}/versions/${claude_version}"', block)
        self.assertIn('claude_share="/home/${NAMED_USER}/.local/share/claude"', block)
        self.assertIn('"/home/${NAMED_USER}/.local/bin/claude"', block)
        self.assertIn('chown -h "${NAMED_USER}:${NAMED_USER}"', block)
        self.assertNotIn("/usr/local/bin", block)

    def test_runs_before_the_build_tools_are_removed(self):
        self.assertLess(INSTALL.index("# --- Claude CLI"),
                        INSTALL.index('rm -rf "${APT_REPO_DIR}" "${PAYLOAD_TGZ}"'))


if __name__ == "__main__":
    unittest.main()
