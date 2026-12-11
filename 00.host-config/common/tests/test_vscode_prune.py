"""Tests for guest-bin/vscode-server-prune (vm-gaps-2 G-37). Stdlib only, on a
fake home; never touches a real ~/.vscode-server:
    python3 -m unittest discover 00.host-config/common/tests
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "guest-bin" / "vscode-server-prune"
_LOADER = SourceFileLoader("vscode_server_prune", str(PATH))
vp = module_from_spec(spec_from_loader("vscode_server_prune", _LOADER))
_LOADER.exec_module(vp)

A, B, C, D = (f"Stable-{c * 40}" for c in "abcd")


class Plan(unittest.TestCase):
    def test_keeps_the_two_newest_by_lru(self):
        kept, removed = vp.plan([A, B, C, D], [D, C, B, A], set(), {})
        self.assertEqual((kept, removed), ([D, C], [B, A]))

    def test_a_running_build_is_never_removed(self):
        kept, removed = vp.plan([A, B, C, D], [D, C, B, A], {A}, {})
        self.assertEqual((kept, removed), ([D, C, A], [B]))

    def test_unlisted_builds_go_by_mtime(self):
        kept, removed = vp.plan([A, B, C], [], set(), {A: 1, B: 3, C: 2})
        self.assertEqual((kept, removed), ([B, C], [A]))

    def test_lru_names_that_are_gone_are_ignored(self):
        kept, removed = vp.plan([A, B], [D, C, B, A], set(), {})
        self.assertEqual((kept, removed), ([B, A], []))

    def test_other_names_are_never_touched(self):
        _kept, removed = vp.plan([A, ".locks", "Stable-x", B, C], [C, B, A], set(), {})
        self.assertEqual(removed, [A])

    def test_keep_is_at_least_one(self):
        self.assertEqual(vp.plan([A, B], [B, A], set(), {}, keep=0), ([B], [A]))

    def test_launchers(self):
        names = [f"code-{'a' * 40}", f"code-{'b' * 40}", f"code-{'c' * 40}", "code-x", "lru.json"]
        self.assertEqual(vp.launchers_to_remove(names, [B], {"c" * 40}), [f"code-{'a' * 40}"])


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.root = self.home / ".vscode-server"
        self.servers = self.root / "cli" / "servers"
        for i, build in enumerate((A, B, C)):
            (self.servers / build / "server").mkdir(parents=True)
            (self.servers / build / "server" / "node").write_bytes(b"x" * 1000)
            (self.root / f"code-{vp.commit_of(build)}").write_bytes(b"y" * 10)
            os.utime(self.servers / build, (i, i))
        (self.servers / "lru.json").write_text(json.dumps([C, B, A]), encoding="utf-8")
        vsix = self.root / "data" / "CachedExtensionVSIXs"
        vsix.mkdir(parents=True)
        (vsix / "old").write_bytes(b"z")
        (vsix / "new").write_bytes(b"z")
        os.utime(vsix / "old", (time.time() - 3 * 86400,) * 2)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = vp.main(["--home", str(self.home), *args])
        return code, out.getvalue()

    def test_dry_run_changes_nothing(self):
        code, out = self.run_cli("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"would remove {A}", out)
        self.assertTrue((self.servers / A).is_dir())
        self.assertTrue((self.root / "data" / "CachedExtensionVSIXs" / "old").exists())

    def test_apply(self):
        code, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in self.servers.iterdir()),
                         sorted([B, C, "lru.json"]))
        self.assertFalse((self.root / f"code-{vp.commit_of(A)}").exists())
        self.assertTrue((self.root / f"code-{vp.commit_of(B)}").exists())
        self.assertEqual(json.loads((self.servers / "lru.json").read_text()), [C, B])
        vsix = self.root / "data" / "CachedExtensionVSIXs"
        self.assertEqual([p.name for p in vsix.iterdir()], ["new"])

    def test_second_run_removes_nothing(self):
        self.run_cli()
        _, out = self.run_cli()
        self.assertNotIn("removed Stable-", out)
        self.assertIn("removed 0 MiB", out)

    def test_symlinked_build_is_left_alone(self):
        target = self.home / "elsewhere"
        target.mkdir()
        (self.servers / A).rename(target / A)
        (self.servers / A).symlink_to(target / A)
        self.run_cli()
        self.assertTrue((target / A / "server" / "node").exists())

    def test_no_server_directory(self):
        shutil.rmtree(self.root)
        code, out = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("nothing to do", out)


if __name__ == "__main__":
    unittest.main()
