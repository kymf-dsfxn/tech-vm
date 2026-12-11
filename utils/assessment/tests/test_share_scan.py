"""Unit tests for guest/share_scan.py and the collector's share section.
Stdlib only; no root:
    python3 -m unittest discover utils/assessment/tests
"""

import importlib.util
import os
import struct
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ss = _load("share_scan", _ROOT / "guest" / "share_scan.py")
pn = _load("platform_node", _ROOT.parents[1] / "00.host-config" / "common" / "guest-bin" / "platform_node.py")
cg = _load("collect_guest", _ROOT / "guest" / "collect-guest.py")

# Relative path, mode, kind ("d" directory, "f" file).
TREE = (
    ("good", 0o2770, "d"),
    ("good/file.txt", 0o664, "f"),
    ("good/no-group-write.txt", 0o644, "f"),
    ("good/private.txt", 0o600, "f"),
    ("good/script.sh", 0o764, "f"),
    ("plain", 0o755, "d"),
    ("open", 0o2777, "d"),
    ("repo/.git/objects/ab", 0o2775, "d"),
    ("repo/.git/objects/ab/cdef", 0o444, "f"),
    ("security-keys", 0o2770, "d"),
    ("security-keys/id_ed25519", 0o600, "f"),
    ("security-keys/id_rsa", 0o644, "f"),
    ("security-keys/id_rsa.pub", 0o644, "f"),
    ("security-keys/ok", 0o640, "f"),
    (".stversions", 0o700, "d"),
    (".stversions/old.txt", 0o600, "f"),
)


def make_tree(base):
    root = Path(base) / "share"
    root.mkdir()
    for rel, mode, kind in TREE:
        p = root / rel
        if kind == "d":
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")
    # Modes deepest first, so that a closed directory does not block the rest.
    for rel, mode, _ in sorted(TREE, key=lambda t: -t[0].count("/")):
        os.chmod(root / rel, mode)
    os.chmod(root / "repo", 0o2775)
    os.chmod(root / "repo/.git", 0o2775)
    os.chmod(root / "repo/.git/objects", 0o2775)
    os.symlink("/etc", root / "good" / "link-to-etc")
    return root


def reopen(root):
    """Open every directory again so that the tree can be removed. Never
    through a symlink: chmod follows it."""
    for dirpath, dirs, _ in os.walk(root):
        for d in dirs:
            p = os.path.join(dirpath, d)
            if not os.path.islink(p):
                os.chmod(p, 0o755)


class Scan(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_tree(self._tmp.name)
        self.gid = os.getgid()

    def tearDown(self):
        reopen(self.root)
        self._tmp.cleanup()

    def faults(self, **kw):
        res = ss.scan(self.root, self.gid, subuids=[], **kw)
        return res, {k: sorted(v["examples"]) for k, v in res["faults"].items()}

    def test_each_check(self):
        res, f = self.faults()
        self.assertEqual(f["dirs_not_2770"], ["plain"])
        self.assertEqual(f["files_no_group_read"], ["good/private.txt"])
        self.assertEqual(f["files_no_group_rw"], ["good/no-group-write.txt", "good/private.txt"])
        self.assertEqual(f["keys_no_group_read"], ["security-keys/id_ed25519"])
        self.assertEqual(f["keys_world_access"], ["security-keys/id_rsa"])
        self.assertEqual(f["world_writable"], ["open"])
        self.assertEqual(f["exec_mismatch"], ["good/script.sh"])
        self.assertEqual(f["wrong_group"], [])
        self.assertEqual(f["unreadable"], [])
        self.assertEqual(res["key_modes"], {"0600": 1, "0640": 1, "0644": 2})

    def test_git_objects_and_public_keys_excepted(self):
        _, f = self.faults()
        everything = [p for v in f.values() for p in v]
        self.assertNotIn("repo/.git/objects/ab/cdef", everything)
        self.assertNotIn("security-keys/id_rsa.pub", everything)

    def test_stversions_skipped_and_symlink_not_followed(self):
        res, f = self.faults()
        everything = [p for v in f.values() for p in v]
        self.assertFalse(any(p.startswith(".stversions") for p in everything))
        self.assertEqual(res["totals"]["symlinks"], 1)
        self.assertFalse(any("link-to-etc" in p for p in everything))

    def test_agrees_with_the_normaliser(self):
        mine = ss.scan(str(self.root), self.gid, examples=10**6, subuids=[])
        theirs = pn.scan_share_modes(str(self.root), self.gid)
        for name in ss.NORMALISER_CHECKS:
            self.assertEqual(sorted(str(self.root / p) for p in mine["faults"][name]["examples"]),
                             sorted(theirs[name]), name)
        # And with another group, every entry is a wrong-group fault in both.
        mine = ss.scan(str(self.root), self.gid + 54321, examples=10**6, subuids=[])
        theirs = pn.scan_share_modes(str(self.root), self.gid + 54321)
        self.assertEqual(mine["faults"]["wrong_group"]["count"], len(theirs["wrong_group"]))
        self.assertGreater(len(theirs["wrong_group"]), 10)

    def test_examples_capped_and_counts_kept(self):
        res, _ = self.faults(examples=1)
        self.assertEqual(res["faults"]["files_no_group_rw"]["count"], 2)
        self.assertEqual(len(res["faults"]["files_no_group_rw"]["examples"]), 1)

    def test_subuid_owner(self):
        uid = os.getuid()
        res = ss.scan(self.root, self.gid, subuids=[(uid, uid)])
        self.assertEqual(res["faults"]["subuid_owner"]["count"],
                         res["totals"]["dirs"] + res["totals"]["files"])

    @unittest.skipIf(os.geteuid() == 0, "root reads every directory")
    def test_unreadable_directory(self):
        os.chmod(self.root / "plain", 0o000)
        _, f = self.faults()
        self.assertEqual(f["unreadable"], ["plain"])

    def test_acl(self):
        # A minimal access ACL: user::rw-, user:<uid>:r--, group::r--, mask::r--, other::r--.
        entry = struct.Struct("<HHI")
        blob = struct.pack("<I", 2) + b"".join(entry.pack(*e) for e in (
            (0x01, 6, 0xFFFFFFFF), (0x02, 4, os.getuid()), (0x04, 4, 0xFFFFFFFF),
            (0x10, 4, 0xFFFFFFFF), (0x20, 4, 0xFFFFFFFF)))
        target = self.root / "good" / "file.txt"
        try:
            os.setxattr(target, "system.posix_acl_access", blob)
        except OSError as e:
            self.skipTest(f"no POSIX ACLs here: {e}")
        _, f = self.faults()
        self.assertEqual(f["acl"], ["good/file.txt"])

    def test_report_lines(self):
        lines = ss.report_lines(ss.scan(self.root, self.gid, subuids=[]))
        self.assertTrue(any(l.startswith("dirs_not_2770: 1") for l in lines))
        self.assertIn("    plain", lines)

    def test_subuid_ranges(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("recovery:100000:65536\nkymf:165536:65536\nbroken line\n")
        try:
            self.assertEqual(ss.subuid_ranges(f.name), [(100000, 165535), (165536, 231071)])
        finally:
            os.unlink(f.name)
        self.assertEqual(ss.subuid_ranges("/nonexistent"), [(ss.SUBUID_FLOOR, 2**32 - 1)])


class CollectorSection(unittest.TestCase):
    def test_share_section(self):
        import grp
        try:
            grp.getgrnam("dsfxn")
        except KeyError:
            self.skipTest("no group dsfxn on this machine")
        with tempfile.TemporaryDirectory() as d:
            root = make_tree(d)
            old = cg.SHARE
            cg.SHARE = root
            try:
                b = cg.Bundle(Path(d) / "bundle")
                cg.s_share(b, cg.Runner(use_sudo=False), {"unlocked": True})
            finally:
                cg.SHARE = old
                reopen(root)
            checks = {i["check"]: i for i in b.items}
            self.assertEqual(checks["scan"]["value"].split(",")[0], "8 directories")
            self.assertEqual(checks["dirs_not_2770"]["status"], "warn")
            self.assertEqual(checks["exec_mismatch"]["note"], "G-02, closure 4.5")
            self.assertIn("normalise", checks["dirs_not_2770"]["note"])
            self.assertIn(checks["wrong_group"]["status"], ("ok", "warn"))
            self.assertTrue((Path(d) / "bundle" / "raw" / "share-scan.txt").is_file())

    def test_share_section_needs_the_data_disk(self):
        with tempfile.TemporaryDirectory() as d:
            b = cg.Bundle(d)
            cg.s_share(b, cg.Runner(use_sudo=False), {"unlocked": False})
            self.assertEqual(b.items[0]["status"], "not-readable")


if __name__ == "__main__":
    unittest.main()
