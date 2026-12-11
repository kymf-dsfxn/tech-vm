"""Unit tests for guest-bin/share-clean. Stdlib and git only; no VM, no root:
    python3 -m unittest discover 00.host-config/common/tests
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "guest-bin" / "share-clean"


def load(share_root):
    """Load share-clean with SHARE_ROOT pointed at a temporary tree."""
    os.environ["SHARE_CLEAN_ROOT"] = str(share_root)
    loader = importlib.machinery.SourceFileLoader("share_clean", str(SCRIPT))
    spec = importlib.util.spec_from_loader("share_clean", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def touch(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class ShareCleanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.share = Path(self.tmp.name).resolve() / "share"
        self.repo = self.share / "10.dev" / "repo"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q")
        touch(self.repo / ".gitignore", "target/\n__pycache__/\n.venv/\ndist/\n.build/\n")
        # A Maven module with build output.
        touch(self.repo / "app" / "pom.xml")
        touch(self.repo / "app" / "target" / "app.jar", "j" * 5000)
        # A tracked fixture under a build-directory name (the tech-ci-release case).
        touch(self.repo / "fixtures" / "pom.xml")
        touch(self.repo / "fixtures" / "target" / "pom.xml")
        git(self.repo, "add", "-f", "fixtures/target/pom.xml")
        git(self.repo, "add", ".gitignore", "app/pom.xml", "fixtures/pom.xml")
        git(self.repo, "commit", "-q", "-m", "init")
        # Caches, a venv and a dist.
        touch(self.repo / "pkg" / "__pycache__" / "m.pyc")
        touch(self.repo / "pkg" / "pyproject.toml")
        touch(self.repo / "pkg" / ".venv" / "pyvenv.cfg")
        touch(self.repo / "pkg" / "dist" / "pkg.whl")
        # `target` with no pom.xml beside it is not Maven output.
        touch(self.repo / "notmaven" / "target" / "keep.txt")
        # Outside any repository (the 20.docs case).
        touch(self.share / "20.docs" / "lib" / "__pycache__" / "x.pyc")
        # Versions are never touched.
        touch(self.share / ".stversions" / "repo" / "__pycache__" / "old.pyc")
        self.mod = load(self.share)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SHARE_CLEAN_ROOT", None)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.mod.main(list(args))
        return rc, out.getvalue()

    def test_dry_run_removes_nothing(self):
        rc, out = self.run_cli(str(self.share))
        self.assertEqual(rc, 0)
        self.assertIn("dry run", out)
        self.assertIn("10.dev/repo/app/target", out)
        self.assertTrue((self.repo / "app" / "target").exists())

    def test_apply_removes_default_kinds_only(self):
        rc, _ = self.run_cli(str(self.share), "--apply")
        self.assertEqual(rc, 0)
        self.assertFalse((self.repo / "app" / "target").exists())
        self.assertFalse((self.repo / "pkg" / "__pycache__").exists())
        self.assertTrue((self.repo / "pkg" / ".venv").exists(), "venvs are opt-in")
        self.assertTrue((self.repo / "pkg" / "dist").exists(), "dist is opt-in")

    def test_venv_is_not_entered_without_venvs(self):
        inner = self.repo / "pkg" / ".venv" / "lib" / "site-packages" / "__pycache__"
        touch(inner / "x.pyc")
        _, out = self.run_cli(str(self.share), "--apply")
        self.assertTrue(inner.exists(), "caches inside a venv belong to the venv")
        self.assertNotIn(".venv", out)

    def test_opt_in_kinds(self):
        self.run_cli(str(self.share), "--all", "--apply")
        self.assertFalse((self.repo / "pkg" / ".venv").exists())
        self.assertFalse((self.repo / "pkg" / "dist").exists())

    def test_tracked_files_are_kept(self):
        _, out = self.run_cli(str(self.share), "--apply")
        self.assertTrue((self.repo / "fixtures" / "target" / "pom.xml").exists())
        self.assertIn("holds tracked files", out)

    def test_target_without_pom_is_not_a_candidate(self):
        self.run_cli(str(self.share), "--all", "--apply")
        self.assertTrue((self.repo / "notmaven" / "target" / "keep.txt").exists())

    def test_outside_a_repository_is_kept(self):
        _, out = self.run_cli(str(self.share), "--apply")
        self.assertTrue((self.share / "20.docs" / "lib" / "__pycache__").exists())
        self.assertIn("not in a git repository", out)

    def test_not_ignored_by_git_is_kept(self):
        touch(self.repo / ".gitignore", "__pycache__/\n")  # target no longer ignored
        _, out = self.run_cli(str(self.share), "--apply")
        self.assertTrue((self.repo / "app" / "target").exists())
        self.assertIn("not ignored by git", out)

    def test_stversions_is_never_touched(self):
        self.run_cli(str(self.share), "--all", "--apply")
        self.assertTrue((self.share / ".stversions" / "repo" / "__pycache__" / "old.pyc").exists())
        with self.assertRaises(SystemExit):
            self.run_cli(str(self.share / ".stversions"))

    def test_path_outside_the_share_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli(self.tmp.name)

    def test_symlinked_directory_is_not_followed(self):
        outside = Path(self.tmp.name) / "outside"
        touch(outside / "pom.xml")
        touch(outside / "target" / "precious")
        (self.repo / "link").symlink_to(outside)
        self.run_cli(str(self.share), "--all", "--apply")
        self.assertTrue((outside / "target" / "precious").exists())

    def test_human_sizes(self):
        self.assertEqual(self.mod.human(512), "512 B")
        self.assertEqual(self.mod.human(2048), "2.0 KiB")
        self.assertEqual(self.mod.human(3 * 1024 ** 3), "3.0 GiB")


if __name__ == "__main__":
    unittest.main()
