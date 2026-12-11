"""Unit tests for the refresh tooling in platform_node.py (sync-node verify,
identity export and import, folder-type). Stdlib only; no VM, no root, no
daemon. The encryption tests need the openssl command and skip without it:
    python3 -m unittest discover 00.host-config/common/tests
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import ClassVar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "guest-bin"))
import platform_node as pn

HUB = "IHWXMZT-6XMZUH6-YCR37GD-PFHI4NP-6ZNFLP4-2ZRYH2C-4IUONRQ-54FLLAC"
FOLDER = "wqa6q-yhpjx"
HAVE_OPENSSL = shutil.which("openssl") is not None


def make_cert():
    """A throwaway self-signed certificate, as Syncthing makes them."""
    work = tempfile.mkdtemp()
    try:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:prime256v1", "-nodes", "-subj", "/CN=syncthing",
             "-days", "1", "-keyout", f"{work}/key.pem", "-out", f"{work}/cert.pem"],
            check=True, capture_output=True)
        with open(f"{work}/cert.pem", "rb") as c, open(f"{work}/key.pem", "rb") as k:
            return c.read(), k.read()
    finally:
        shutil.rmtree(work)


CONFIG = f"""<configuration version="52">
    <folder id="{FOLDER}" label="data-sync" path="/srv/dsfxn/share" type="sendreceive" rescanIntervalS="3600">
        <device id="{HUB}" introducedBy=""></device>
        <markerName>.dsfxn-share-marker</markerName>
    </folder>
    <device id="AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH" name="self" introducer="false"></device>
    <device id="{HUB}" name="ds-nas-01" introducer="true"></device>
    <defaults>
        <folder id="" path="~" type="sendreceive"></folder>
    </defaults>
</configuration>
"""


class DeviceIdTests(unittest.TestCase):
    def test_luhn_vector_from_syncthing(self):
        # Syncthing's own test vector, lib/protocol/luhn_test.go.
        self.assertEqual(pn._luhn_base32("AB725E4GHIQPL3ZFGT"), "G")

    def test_real_ids_are_valid(self):
        self.assertTrue(pn.device_id_valid(HUB))
        self.assertTrue(pn.device_id_valid(
            "PNTK45N-BEIOIWC-UFB6QO5-QSQTDZV-3V26GZD-JLWCNIZ-2DQAFUP-EDN3NQJ"))

    def test_one_changed_character_is_caught(self):
        self.assertFalse(pn.device_id_valid(HUB.replace("IHWXMZT", "IHWXMZU")))
        self.assertFalse(pn.device_id_valid("short"))

    @unittest.skipUnless(HAVE_OPENSSL, "needs openssl")
    def test_cert_gives_a_valid_id(self):
        cert, _ = make_cert()
        self.assertTrue(pn.device_id_valid(pn.device_id_from_cert(cert.decode())))


class ConfigTests(unittest.TestCase):
    def _write(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False) as handle:
            handle.write(text)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_hub_is_the_one_introducer(self):
        self.assertEqual(pn.hub_device(self._write(CONFIG)), (HUB, "ds-nas-01"))

    def test_no_or_two_introducers_give_none(self):
        self.assertIsNone(pn.hub_device(self._write(CONFIG.replace('"true"', '"false"'))))
        self.assertIsNone(pn.hub_device(self._write(CONFIG.replace('"false"', '"true"'))))
        self.assertIsNone(pn.hub_device("/nonexistent.xml"))

    def test_folder_marker(self):
        self.assertEqual(pn.folder_marker(CONFIG, FOLDER), ".dsfxn-share-marker")
        self.assertIsNone(pn.folder_marker(CONFIG, "other"))

    def test_set_folder_type_changes_only_the_tag(self):
        out = pn.set_folder_type(CONFIG, FOLDER, "receiveonly")
        self.assertIn('type="receiveonly" rescanIntervalS', out)
        # The defaults folder keeps its type, and nothing else moved.
        self.assertIn('<folder id="" path="~" type="sendreceive">', out)
        self.assertEqual(len(out), len(CONFIG) + len("receiveonly") - len("sendreceive"))

    def test_set_folder_type_adds_a_missing_attribute(self):
        text = CONFIG.replace(' type="sendreceive" rescanIntervalS', ' rescanIntervalS')
        out = pn.set_folder_type(text, FOLDER, "receiveonly")
        self.assertEqual(pn.set_folder_type(out, FOLDER, "sendreceive").count(
            'type="sendreceive"'), 2)

    def test_set_folder_type_refuses(self):
        with self.assertRaises(ValueError):
            pn.set_folder_type(CONFIG, "other", "receiveonly")
        with self.assertRaises(ValueError):
            pn.set_folder_type(CONFIG, FOLDER, "readonly")


TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "..", "payload", "extra_cfg",
                             "syncthing", "node-config.xml.template")
with open(TEMPLATE_PATH, encoding="utf-8") as _handle:
    SPEC = pn.template_versioning(_handle.read())
WANT = ("simple", {"keep": "5", "cleanoutDays": "7"})

STAGGERED = """        <versioning type="staggered">
            <param key="maxAge" val="2592000"></param>
            <cleanupIntervalS>3600</cleanupIntervalS>
            <fsPath></fsPath>
            <fsType>basic</fsType>
        </versioning>
"""
# The old node's config, as a bundle carries it: staggered in the folder, and a
# defaults folder on several lines with its own staggered versioning.
OLD_CONFIG = (CONFIG
              .replace("        <markerName>", STAGGERED + "        <markerName>")
              .replace('        <folder id="" path="~" type="sendreceive"></folder>',
                       '        <folder id="" path="~" type="sendreceive">\n'
                       + STAGGERED.replace("        ", "            ")
                       + "        </folder>"))


class VersioningTests(unittest.TestCase):
    """identity import copies the template's versioning (G-44, D16)."""

    def entries(self, text):
        root = pn.ET.fromstring(text)
        folder = next(n for n in root.findall("./folder") if n.get("id") == FOLDER)
        return pn.versioning_of(folder), pn.versioning_of(root.find("./defaults/folder"))

    def test_template_is_the_design(self):
        self.assertEqual((SPEC["type"], dict(SPEC["params"])), WANT)

    def test_replaces_both_entries(self):
        self.assertEqual(self.entries(OLD_CONFIG)[0][0], "staggered")
        out, changes = pn.set_versioning(OLD_CONFIG, FOLDER, SPEC)
        self.assertEqual(self.entries(out), (WANT, WANT))
        self.assertEqual(len(changes), 2)
        self.assertIn("staggered maxAge=2592000 -> simple cleanoutDays=7 keep=5", changes[0])

    def test_only_versioning_changes(self):
        out, _ = pn.set_versioning(OLD_CONFIG, FOLDER, SPEC)
        self.assertEqual(pn._VERSIONING_RE.sub("", out), pn._VERSIONING_RE.sub("", OLD_CONFIG))

    def test_adds_missing_elements(self):
        # CONFIG has no versioning, and its defaults folder is on one line.
        out, changes = pn.set_versioning(CONFIG, FOLDER, SPEC)
        self.assertEqual(self.entries(out), (WANT, WANT))
        self.assertEqual([c.split(":")[0] for c in changes],
                         [f"folder {FOLDER}", "folder defaults"])

    def test_second_run_changes_nothing(self):
        once, _ = pn.set_versioning(OLD_CONFIG, FOLDER, SPEC)
        twice, changes = pn.set_versioning(once, FOLDER, SPEC)
        self.assertEqual((twice, changes), (once, []))

    def test_combines_with_receiveonly(self):
        text = pn.set_folder_type(OLD_CONFIG, FOLDER, "receiveonly")
        out, _ = pn.set_versioning(text, FOLDER, SPEC)
        self.assertIn('type="receiveonly" rescanIntervalS', out)
        self.assertEqual(self.entries(out), (WANT, WANT))

    def test_refuses(self):
        with self.assertRaises(ValueError):
            pn.set_versioning(OLD_CONFIG, "other", SPEC)
        doubled = OLD_CONFIG.replace(STAGGERED, STAGGERED + STAGGERED, 1)
        with self.assertRaises(ValueError):
            pn.set_versioning(doubled, FOLDER, SPEC)
        with self.assertRaises(ValueError):
            pn.template_versioning("<configuration><folder id='x'></folder></configuration>")


class IgnoreTests(unittest.TestCase):
    # The daemon's expansion of "(?d).@__thumb", as 0020 reports it.
    THUMB = ("(?d).@__thumb", "(?d)**/.@__thumb", "(?d).@__thumb/**", "(?d)**/.@__thumb/**")

    def test_expanded_thumb_patterns(self):
        rules = pn.compile_ignores(self.THUMB)
        self.assertTrue(pn.is_ignored(".@__thumb", rules))
        self.assertTrue(pn.is_ignored("a/b/.@__thumb", rules))
        self.assertTrue(pn.is_ignored("a/.@__thumb/x.jpg", rules))
        self.assertFalse(pn.is_ignored("a/.@__thumbnail", rules))

    def test_glob_rules(self):
        rules = pn.compile_ignores(["/top/*.tmp", "**/[!a]x?"])
        self.assertTrue(pn.is_ignored("top/f.tmp", rules))
        self.assertFalse(pn.is_ignored("top/d/f.tmp", rules))
        self.assertTrue(pn.is_ignored("q/bxy", rules))
        self.assertFalse(pn.is_ignored("q/axy", rules))

    def test_first_match_wins_and_negation(self):
        rules = pn.compile_ignores(["!keep.log", "*.log", "(?i)CACHE"])
        self.assertFalse(pn.is_ignored("keep.log", rules))
        self.assertTrue(pn.is_ignored("other.log", rules))
        self.assertTrue(pn.is_ignored("cache", rules))

    def test_ignored_present_lists_trees_once(self):
        share = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, share)
        os.makedirs(f"{share}/a/.@__thumb/deep")
        os.makedirs(f"{share}/.stversions/.@__thumb")
        with open(f"{share}/a/.@__thumb/deep/x", "wb") as handle:
            handle.write(b"12345")
        with open(f"{share}/a/kept.txt", "wb") as handle:
            handle.write(b"1")
        found = pn.ignored_present(share, pn.compile_ignores(self.THUMB))
        self.assertEqual(found, [("a/.@__thumb/", 5)])

    def test_no_rules_no_walk(self):
        self.assertEqual(pn.ignored_present("/nonexistent", []), [])


IDLE = {"state": "idle", "needTotalItems": 0, "needBytes": 0, "pullErrors": 0,
        "receiveOnlyTotalItems": 0, "error": ""}
CONNECTED = {"connections": {HUB: {"connected": True}}}
COMPLETE = {"completion": 100, "needItems": 0, "needDeletes": 0, "remoteState": "valid"}


def failed(checks):
    return [name for name, ok, _ in checks if not ok]


class VerifyTests(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(failed(pn.verify_checks(IDLE, [], CONNECTED, COMPLETE, HUB)), [])

    def test_each_fault_fails_its_check(self):
        cases = {
            "folder state": dict(IDLE, state="syncing"),
            "local need": dict(IDLE, needTotalItems=1, needBytes=160),
            "errors": dict(IDLE, pullErrors=2),
            "locally changed items": dict(IDLE, receiveOnlyTotalItems=3),
        }
        for check, status in cases.items():
            with self.subTest(check=check):
                self.assertIn(check, failed(pn.verify_checks(status, [], CONNECTED, COMPLETE, HUB)))

    def test_folder_errors_and_folder_error_text(self):
        self.assertIn("errors", failed(pn.verify_checks(
            IDLE, [{"path": "x", "error": "denied"}], CONNECTED, COMPLETE, HUB)))
        self.assertIn("errors", failed(pn.verify_checks(
            dict(IDLE, error="folder marker missing"), [], CONNECTED, COMPLETE, HUB)))

    def test_hub_faults(self):
        self.assertIn("hub connected", failed(pn.verify_checks(
            IDLE, [], {"connections": {HUB: {"connected": False}}}, COMPLETE, HUB)))
        for completion in (dict(COMPLETE, completion=99.5), dict(COMPLETE, needItems=1),
                           dict(COMPLETE, needDeletes=4), dict(COMPLETE, remoteState="unknown"),
                           None):
            with self.subTest(completion=completion):
                self.assertIn("hub completion", failed(pn.verify_checks(
                    IDLE, [], CONNECTED, completion, HUB)))

    def test_no_answer_fails_everything_but_never_raises(self):
        self.assertEqual(len(failed(pn.verify_checks(None, None, None, None, HUB))), 6)

    def test_sendreceive_refusals(self):
        self.assertEqual(pn.sendreceive_refusals(IDLE), [])
        self.assertEqual(len(pn.sendreceive_refusals(
            dict(IDLE, state="syncing", needTotalItems=5, receiveOnlyTotalItems=2))), 3)
        self.assertTrue(pn.sendreceive_refusals(None))


class ImportRefusalTests(unittest.TestCase):
    GOOD: ClassVar[dict] = {"mounted": True, "marker": ".dsfxn-share-marker",
            "share_entries": [".dsfxn-share-marker"], "state_entries": [],
            "service": "inactive"}

    def test_a_new_disk_passes(self):
        self.assertEqual(pn.import_refusals(self.GOOD), [])

    def test_each_guard(self):
        cases = {
            "not mounted": dict(self.GOOD, mounted=False, share_entries=None),
            "no share": dict(self.GOOD, share_entries=None),
            "no marker": dict(self.GOOD, share_entries=[]),
            "share in use": dict(self.GOOD, share_entries=[".dsfxn-share-marker", "10.dev"]),
            "old index": dict(self.GOOD, state_entries=["index-v2"]),
            "old config": dict(self.GOOD, state_entries=["config.xml"]),
            "service running": dict(self.GOOD, service="active"),
        }
        for name, facts in cases.items():
            with self.subTest(name=name):
                self.assertTrue(pn.import_refusals(facts))

    def test_failed_service_is_not_running(self):
        self.assertEqual(pn.import_refusals(dict(self.GOOD, service="failed")), [])


@unittest.skipUnless(HAVE_OPENSSL, "needs openssl")
class BundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cert, key = make_cert()
        cls.files = {"cert.pem": cert, "key.pem": key, "config.xml": CONFIG.encode()}

    def test_round_trip(self):
        tar = pn.identity_bundle_pack(self.files, {"host": "test"})
        sealed = pn.openssl_crypt(tar, "correct horse battery")
        self.assertNotIn(b"PRIVATE KEY", sealed)
        files, manifest = pn.identity_bundle_unpack(
            pn.openssl_crypt(sealed, "correct horse battery", decrypt=True))
        self.assertEqual(files, self.files)
        self.assertEqual(manifest["host"], "test")
        self.assertTrue(pn.device_id_valid(manifest["device_id"]))

    def test_wrong_passphrase(self):
        sealed = pn.openssl_crypt(pn.identity_bundle_pack(self.files, {}), "correct horse battery")
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_unpack(pn.openssl_crypt(sealed, "wrong horse battery", decrypt=True))

    def test_pack_refuses_an_index_or_a_missing_key(self):
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_pack(dict(self.files, **{"index-v2": b"x"}), {})
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_pack({"cert.pem": self.files["cert.pem"]}, {})

    def _tamper(self, edit):
        import io
        import tarfile
        packed = io.BytesIO(pn.identity_bundle_pack(self.files, {}))
        out = io.BytesIO()
        with tarfile.open(fileobj=packed) as source, tarfile.open(fileobj=out, mode="w") as tar:
            for member in source.getmembers():
                data = source.extractfile(member).read()
                for member2, data2 in edit(member, data):
                    tar.addfile(member2, io.BytesIO(data2))
        return out.getvalue()

    def test_unpack_refuses_a_changed_file(self):
        def edit(member, data):
            if member.name == "key.pem":
                data = data.replace(b"-----END", b"X-----END")
                member.size = len(data)
            yield member, data
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_unpack(self._tamper(edit))

    def test_unpack_refuses_extra_entries(self):
        import tarfile

        def edit(member, data):
            yield member, data
            if member.name == "config.xml":
                extra = tarfile.TarInfo("index-v2")
                extra.size = 1
                yield extra, b"x"
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_unpack(self._tamper(edit))

    def test_unpack_refuses_a_path(self):
        def edit(member, data):
            if member.name == "config.xml":
                member.name = "../config.xml"
            yield member, data
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_unpack(self._tamper(edit))

    def test_unpack_refuses_garbage(self):
        with self.assertRaises(pn.IdentityBundleError):
            pn.identity_bundle_unpack(b"not a tar at all" * 64)


if __name__ == "__main__":
    unittest.main()
