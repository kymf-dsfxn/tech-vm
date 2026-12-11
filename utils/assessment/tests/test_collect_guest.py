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


if __name__ == "__main__":
    unittest.main()
