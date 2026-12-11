"""Unit tests for collect-guest.py. Stdlib only; no VM, no root:
    python3 -m unittest discover utils/assessment/tests
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "guest" / "collect-guest.py"
_SPEC = importlib.util.spec_from_file_location("collect_guest", _PATH)
cg = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cg)

KEY = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
       "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
       "-----END OPENSSH PRIVATE KEY-----\n")


class Mask(unittest.TestCase):
    def test_private_key_block_removed(self):
        out = cg.mask("before\n" + KEY + "after\n")
        self.assertNotIn("b3BlbnNzaC1rZXkt", out)
        self.assertIn("[private key block removed]", out)
        self.assertIn("before", out)
        self.assertIn("after", out)

    def test_setting_values_masked(self):
        for text in ("password=hunter2hunter2", "token: abcdefgh12345", "<apikey>Zx9QwErTy</apikey>",
                     "ApiKey = 0123456789abcdef"):
            out = cg.mask(text)
            self.assertIn("***", out, text)
            self.assertFalse(any(s in out for s in ("hunter2", "abcdefgh", "Zx9QwErTy", "0123456789")), out)

    def test_env_references_kept(self):
        line = "<password>${env.ARTIFACTORY_TOKEN}</password>"
        self.assertEqual(cg.mask(line), line)

    def test_plain_text_untouched(self):
        line = "the jump host password and the key passphrase are asked once"
        self.assertEqual(cg.mask(line), line)


class SecretScan(unittest.TestCase):
    def test_redacts_and_reports(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "raw").mkdir()
            clean = Path(d) / "raw" / "clean.txt"
            dirty = Path(d) / "raw" / "dirty.txt"
            clean.write_text("password = ***\nnothing here\n")
            dirty.write_text("ok line\n" + KEY + "apikey=AAAAAAAAAAAA\n")
            hits = cg.secret_scan(d)
            self.assertEqual({f for f, _ in hits}, {"raw/dirty.txt"})
            text = dirty.read_text()
            self.assertNotIn("PRIVATE KEY", text)
            self.assertNotIn("AAAAAAAAAAAA", text)
            self.assertIn("ok line", text)
            self.assertEqual(clean.read_text(), "password = ***\nnothing here\n")


class GitconfigCompare(unittest.TestCase):
    def test_lfs_stanza_ignored(self):
        master = "[safe]\n\tdirectory = /srv/dsfxn/share/*\n"
        installed = master + '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\trequired = true\n'
        self.assertEqual(cg._strip_lfs(master), cg._strip_lfs(installed))

    def test_other_difference_kept(self):
        master = "[safe]\n\tdirectory = /srv/dsfxn/share/*\n"
        self.assertNotEqual(cg._strip_lfs(master), cg._strip_lfs(master + "[user]\n\temail = x\n"))


class BundleOutput(unittest.TestCase):
    def test_raw_is_masked_and_status_checked(self):
        with tempfile.TemporaryDirectory() as d:
            b = cg.Bundle(d)
            ref = b.raw("x.txt", "token=abcdefghijk")
            self.assertEqual(ref, "raw/x.txt")
            self.assertNotIn("abcdefghijk", (Path(d) / ref).read_text())
            b.add("s", "c", "ok", 1)
            with self.assertRaises(AssertionError):
                b.add("s", "c", "fine", 1)

    def test_summary_lists_attention_first(self):
        with tempfile.TemporaryDirectory() as d:
            b = cg.Bundle(d)
            b.add("a", "good", "ok", "v")
            b.add("a", "bad", "warn", "v", "G-1")
            cg.write_summary(b, {"host": "h", "collected_at": "t", "master": "m", "options": {}})
            text = (Path(d) / "collect.txt").read_text()
            attention = text.split("== All checks")[0]
            self.assertIn("a/bad", attention)
            self.assertNotIn("a/good", attention)



class LoginEnvironment(unittest.TestCase):
    def test_fresh_login_drops_the_callers_path(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write('PATH="/usr/local/bin:/usr/bin:/bin"\n')
        try:
            env = cg.login_env({"HOME": "/home/k", "USER": "k", "PATH": "/opt/maven/bin:/usr/bin",
                                "DOCKER_HOST": "unix:///x", "XDG_RUNTIME_DIR": "/run/user/1000"}, f.name)
        finally:
            Path(f.name).unlink()
        self.assertEqual(env["PATH"], "/usr/local/bin:/usr/bin:/bin")
        self.assertNotIn("DOCKER_HOST", env)
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1000")

    def test_default_path_without_etc_environment(self):
        self.assertEqual(cg.login_env({}, "/nonexistent")["PATH"], cg.DEFAULT_LOGIN_PATH)


class KeptPackages(unittest.TestCase):
    def test_deliberate_keeps(self):
        pat = cg.KEPT_PACKAGES["kernel-accessories"]
        for name in ("kdump-tools", "makedumpfile", "libllvm22"):
            self.assertRegex(name, pat)
        for name in ("bpftrace", "linux-tools-common", "libclang1-22"):
            self.assertNotRegex(name, pat)


class Toolchain(unittest.TestCase):
    def test_optional_tool_absent_is_info(self):
        class FakeRunner:
            def login(self, script, timeout=120):
                return 0, ("__TOOL__git\t/usr/bin/git\tgit version 2.53.0\n"
                           "__TOOL__node\t\t\n__TOOL__claude\t\t\n"), ""

        with tempfile.TemporaryDirectory() as d:
            b = cg.Bundle(d)
            cg.s_toolchain(b, FakeRunner(), {})
        status = {i["check"]: (i["status"], i["value"]) for i in b.items}
        self.assertEqual(status["git"][0], "info")
        self.assertEqual(status["node"], ("info", cg.OPTIONAL_TOOLS["node"]))
        self.assertEqual(status["claude"][0], "missing")


class DiskUsage(unittest.TestCase):
    def test_root_reserve_is_not_counted_as_used(self):
        from types import SimpleNamespace
        # The canary's root: 62 GiB, 3.2 GiB used, 5% reserved.
        gib = 1 << 30
        blocks, bfree = 62 * gib // 4096, (62 - 3.2) * gib // 4096
        bavail = bfree - int(0.05 * blocks)
        st = SimpleNamespace(f_frsize=4096, f_blocks=blocks, f_bfree=int(bfree), f_bavail=int(bavail))
        _, used, avail, pct = cg.disk_usage(st)
        self.assertAlmostEqual(used / gib, 3.2, places=2)
        self.assertEqual(pct, round(100 * used / (used + avail)))


if __name__ == "__main__":
    unittest.main()
