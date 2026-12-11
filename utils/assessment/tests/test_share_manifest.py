"""Unit tests for share-manifest.py. Stdlib only; no VM, no root:
    python3 -m unittest discover utils/assessment/tests
"""

import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "manifest" / "share-manifest.py"
_SPEC = importlib.util.spec_from_file_location("share_manifest", _PATH)
sm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sm)


def touch(root, rel, data=b"x", mtime=1_765_000_000):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    os.utime(path, (mtime, mtime))
    return path


class Ignores(unittest.TestCase):
    def test_thumb_line_and_comments(self):
        rules, notes = sm.parse_ignores(
            "// comment\n\n#include other\n(?d).@__thumb\n")
        self.assertEqual(notes, ["not followed: #include other"])
        self.assertTrue(sm.is_ignored(".@__thumb", rules))
        self.assertTrue(sm.is_ignored("a/b/.@__thumb", rules))
        self.assertFalse(sm.is_ignored("a/.@__thumbs", rules))

    def test_anchored_negated_and_case(self):
        rules, _ = sm.parse_ignores("/build\n!keep.log\n*.log\n(?i)CACHE\n")
        self.assertTrue(sm.is_ignored("build", rules))
        self.assertFalse(sm.is_ignored("x/build", rules))
        self.assertFalse(sm.is_ignored("d/keep.log", rules))
        self.assertTrue(sm.is_ignored("d/run.log", rules))
        self.assertTrue(sm.is_ignored("d/cache", rules))


class Make(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.out = os.path.join(self.root, "..", os.path.basename(self.root) + ".manifest")
        self.addCleanup(lambda: os.path.exists(self.out) and os.unlink(self.out))

    def _make(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()):
            code = sm.main(["make", "--root", self.root, "--out", self.out, *extra])
        entries, header = sm.load(self.out)
        return code, entries, header

    def test_skips_what_never_syncs(self):
        touch(self.root, "a/file.txt")
        touch(self.root, "a/.@__thumb/t.jpg")
        touch(self.root, ".stversions/old.txt")
        touch(self.root, ".stignore", b"#include .stglobalignore\n")
        touch(self.root, ".stglobalignore", b"(?d).@__thumb\n")
        touch(self.root, "a/.syncthing.file.txt.tmp")
        os.symlink("file.txt", os.path.join(self.root, "a", "link"))
        code, entries, header = self._make()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(entries), [".stglobalignore", "a/file.txt", "a/link"])
        self.assertEqual(entries["a/file.txt"][:3], ("f", 1, "2025-12-06T05:46:40Z"))
        self.assertEqual(entries["a/link"][0], "l")
        self.assertIn("# hash no", header)

    def test_hash_and_odd_names(self):
        touch(self.root, "tab\there/new\nline.txt", b"abc")
        code, entries, _ = self._make("--hash")
        self.assertEqual(code, 0)
        self.assertEqual(entries["tab\there/new\nline.txt"][3],
                         "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


OLD = {"same": ("f", 1, "2026-12-10T00:00:00Z", "-"),
       "gone": ("f", 1, "2026-12-10T00:00:00Z", "-"),
       "edited": ("f", 1, "2026-12-10T00:00:00Z", "-"),
       "stale": ("f", 1, "2026-12-10T00:00:00Z", "-")}
NEW = {"same": ("f", 1, "2026-12-10T00:00:00Z", "abc"),
       "edited": ("f", 2, "2026-12-11T12:00:00Z", "-"),
       "stale": ("f", 2, "2026-12-09T00:00:00Z", "-"),
       "fresh": ("f", 1, "2026-12-11T12:00:00Z", "-"),
       "found": ("f", 1, "2026-12-01T00:00:00Z", "-")}


class Diff(unittest.TestCase):
    def test_without_since(self):
        sections = sm.diff(OLD, NEW)
        self.assertEqual([r[0] for r in sections["only_old"]], ["gone"])
        self.assertEqual([r[0] for r in sections["only_new"]], ["found", "fresh"])
        self.assertEqual([r[0] for r in sections["differ"]], ["edited", "stale"])

    def test_since_splits_new_entries(self):
        sections = sm.diff(OLD, NEW, "2026-12-11T10:00:00Z")
        names = {k: [r[0] for r in v] for k, v in sections.items()}
        self.assertEqual(names["only_new_after"], ["fresh"])
        self.assertEqual(names["only_new_before"], ["found"])
        self.assertEqual(names["differ_after"], ["edited"])
        self.assertEqual(names["differ_before"], ["stale"])

    def test_one_side_without_hash_is_not_a_difference(self):
        self.assertFalse(sm.differs(OLD["same"], NEW["same"]))
        self.assertTrue(sm.differs(("f", 1, "t", "aa"), ("f", 1, "t", "bb")))

    def test_exit_codes(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work)
        a = touch(work, "tree/a.txt")
        with contextlib.redirect_stdout(io.StringIO()):
            sm.main(["make", "--root", f"{work}/tree", "--out", f"{work}/one"])
            sm.main(["make", "--root", f"{work}/tree", "--out", f"{work}/two"])
            self.assertEqual(sm.main(["diff", f"{work}/one", f"{work}/two"]), 0)
            os.unlink(a)
            sm.main(["make", "--root", f"{work}/tree", "--out", f"{work}/three"])
            self.assertEqual(sm.main(["diff", f"{work}/one", f"{work}/three",
                                      "--since", "2026-12-11T10:00:00Z"]), 1)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sm.main(["diff", f"{work}/one", f"{work}/two",
                                          "--since", "yesterday"]), 2)


if __name__ == "__main__":
    unittest.main()
