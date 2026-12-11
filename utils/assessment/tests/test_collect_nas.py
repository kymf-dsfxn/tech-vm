"""Tests for nas/collect-nas.sh and nas/collect-nas.py. No NAS: the script
runs here, fed on stdin as ssh feeds it, against a fake NAS tree with stub
curl and docker commands. Stdlib only:
    python3 -m unittest discover utils/assessment/tests
"""

import datetime as dt
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_NAS = Path(__file__).resolve().parents[1] / "nas"
_SPEC = importlib.util.spec_from_file_location("collect_nas", _NAS / "collect-nas.py")
cn = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cn)

KEY = "Zq7KeyThatMustNeverLeak0123456789"
HUB = "HUBHUBH-UBHUBHU-BHUBHUB-HUBHUBH-UBHUBHU-BHUBHUB-HUBHUBH-UBHUBHU"
DEV1 = "PNTK45N-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA"
DEV2 = "ODE3I5W-BBBBBBB-BBBBBBB-BBBBBBB-BBBBBBB-BBBBBBB-BBBBBBB-BBBBBBB"

CONFIG = f"""<configuration version="37">
    <folder id="wqa6q-yhpjx" label="data-sync" path="/data-sync" type="sendreceive" rescanIntervalS="3600" fsWatcherEnabled="true" ignorePerms="false" autoNormalize="true">
        <device id="{HUB}" introducedBy=""><encryptionPassword></encryptionPassword></device>
        <device id="{DEV1}" introducedBy=""><encryptionPassword>folder-secret-1</encryptionPassword></device>
        <device id="{DEV2}" introducedBy=""></device>
    </folder>
    <folder id="dev-common" label="device-sync_common" path="/device-sync/common" type="sendreceive" ignorePerms="false">
        <device id="{HUB}" introducedBy=""></device>
    </folder>
    <device id="{HUB}" name="nas-01" compression="metadata"></device>
    <device id="{DEV1}" name="xd00-lde-0020" compression="metadata"></device>
    <device id="{DEV2}" name="xd00-lde-0030" compression="metadata"></device>
    <gui enabled="true" tls="false">
        <address>0.0.0.0:8384</address>
        <user>admin</user>
        <password>$2a$10$abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQ</password>
        <apikey>{KEY}</apikey>
    </gui>
    <defaults>
        <folder id="" label="" path="~" type="sendreceive" ignorePerms="false">
            <device id="{HUB}" introducedBy=""></device>
        </folder>
        <device id="" compression="metadata"></device>
    </defaults>
</configuration>
"""

# Answers with the key header only; records every argv, so the test can prove
# the key is never on a command line.
CURL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$STUB_LOG"
url=
for a in "$@"; do case "$a" in http*) url=$a ;; esac; done
case "$url" in
*/rest/noauth/health) echo '{"status":"OK"}'; exit 0 ;;
esac
grep -q "X-API-Key: $STUB_KEY" || { echo "curl: (22) 403 Forbidden"; exit 22; }
case "$url" in
*/rest/system/version) echo '{"version":"v2.1.3","os":"linux"}' ;;
*/rest/system/status) echo '{"myID":"'"$STUB_HUB"'","uptime":7300}' ;;
*/rest/system/connections) echo '{"connections":{"'"$STUB_DEV1"'":{"connected":true,"clientVersion":"v2.1.3"},"'"$STUB_DEV2"'":{"connected":false}}}' ;;
*/rest/system/error) echo '{"errors":null}' ;;
*/rest/db/status*) echo '{"state":"idle","globalFiles":191839,"needTotalItems":0,"needDeletes":0,"errors":0,"pullErrors":0}' ;;
*/rest/folder/errors*) echo '{"errors":[]}' ;;
*/rest/db/completion*device=$STUB_DEV2*) echo '{"completion":99.5,"needItems":4,"needDeletes":3,"remoteState":"valid"}' ;;
*/rest/db/completion*) echo '{"completion":100,"needItems":0,"needDeletes":0,"remoteState":"valid"}' ;;
*) echo "curl: (22) 404"; exit 22 ;;
esac
"""

DOCKER = r"""#!/bin/sh
cat <<'EOF'

image=syncthing/syncthing:2.1.3
state=running
health=healthy
started=2026-12-11T06:00:00Z
restarts=0
network=host
mount=/share/ZFS23_DATA/data-sync/share:/data-sync
env=PUID=1000
env=UMASK=002
env=HUB_TOKEN=docker-env-secret-value
env=PATH=/usr/bin
EOF
"""


def shells():
    found = []
    for name, cmd in (("dash", ["dash", "-s"]), ("busybox", ["busybox", "sh", "-s"]),
                      ("bash", ["bash", "--posix", "-s"])):
        if shutil.which(cmd[0]):
            found.append((name, cmd))
    return found


class FakeNas:
    """A NAS tree under a temporary directory, with the stub commands."""

    def __init__(self, base, key_readable=True, with_docker=True, config_mode=0o664):
        b = Path(base)
        self.data = b / "ZFS23_DATA" / "data-sync" / "share"
        self.device = b / "ZFS20_DATA" / "device-sync" / "share"
        self.config = b / "ZFS22_DATA" / "Container" / "syncthing" / "config"
        for d in (self.data / "00.kymf" / ".@__thumb", self.data / "10.dev",
                  self.data / ".stversions" / "old" / ".@__thumb", self.device / "common" / "open", self.config):
            d.mkdir(parents=True)
        (self.data / ".stignore").write_text("#include .stglobalignore\n")
        (self.data / ".stglobalignore").write_text("(?d).@__thumb\n")
        os.chmod(self.data / "00.kymf", 0o777)
        os.chmod(self.data / ".stversions" / "old", 0o777)
        os.chmod(self.data / ".stignore", 0o777)
        os.chmod(self.device / "common" / "open", 0o777)
        snaps = self.data.parent / "@Recently-Snapshot"
        snaps.mkdir()
        today = dt.datetime.now(dt.UTC)
        for days in (0, 1, 20):
            t = today - dt.timedelta(days=days, hours=1)
            # QTS names a snapshot by local time and zone.
            (snaps / f"GMT+01_{t + dt.timedelta(hours=1):%Y-%m-%d_%H%M}").mkdir()
        (snaps / "desktop.ini").write_text("")
        (self.config / "config.xml").write_text(CONFIG)
        (self.config / "key.pem").write_text("not a key\n")
        os.chmod(self.config / "config.xml", config_mode)
        os.chmod(self.config / "key.pem", 0o600)
        if not key_readable:
            os.chmod(self.config / "config.xml", 0o000)
        self.bin = b / "bin"
        self.bin.mkdir()
        stubs = {"curl": CURL}
        if with_docker:
            stubs["docker"] = DOCKER
        for name, text in stubs.items():
            (self.bin / name).write_text(text)
            os.chmod(self.bin / name, 0o755)
        self.log = b / "curl-argv.log"

    def env(self):
        path = [str(self.bin)]
        # Only the system directories, so that a real docker is never found.
        path += [p for p in ("/usr/local/bin", "/usr/bin", "/bin") if os.path.isdir(p)]
        return {"PATH": ":".join(path), "DATA_SHARE": str(self.data), "DEVICE_SHARE": str(self.device),
                "CONFIG_DIR": str(self.config), "STUB_LOG": str(self.log), "STUB_KEY": KEY,
                "STUB_HUB": HUB, "STUB_DEV1": DEV1, "STUB_DEV2": DEV2, "LC_ALL": "C"}

    def run(self, cmd):
        p = subprocess.run(cmd, input=cn.SCRIPT.read_bytes(), capture_output=True, env=self.env(),
                           timeout=60, check=False)
        return p.returncode, p.stdout.decode(), p.stderr.decode()


class Parse(unittest.TestCase):
    def test_blocks_and_status(self):
        text = "banner\n@@ a\nline 1\nline 2\n\n@@rc 0\n@@ b\n\n@@rc 3\n@@ c\ncut\n"
        blocks = cn.parse(text)
        self.assertEqual(blocks["a"], {"out": "line 1\nline 2", "rc": 0})
        self.assertEqual(blocks["b"], {"out": "", "rc": 3})
        self.assertEqual(blocks["c"], {"out": "cut", "rc": None})

    def test_root_label(self):
        self.assertEqual(cn.root_label("/share/ZFS23_DATA/data-sync/share"), "data-sync")
        self.assertEqual(cn.root_label("/share/ZFS20_DATA/device-sync/share/common"), "device-sync/common")

    def test_snapshot_times(self):
        times = cn.snapshot_times(["GMT+01_2026-12-11_0000", "GMT-05_2026-11-20_1200",
                                   "GMT+05:30_2026-11-20_1200", "2026-11-20_1200", "manual"])
        self.assertEqual([t.strftime("%m-%d %H:%M") for t in times],
                         ["12-10 23:00", "11-20 17:00", "11-20 06:30", "11-20 12:00"])

    def test_ls_entries(self):
        out = ("total 3\ndrwxrwxrwx 2 1000 100 5 Dec 11 10:52 .\n"
               "-rwxrwxrwx 1 1000 100 21751 Dec 11 10:52 config.xml\n"
               "-rw------- 1 1000 100 288 Aug 21 09:40 key.pem\n"
               "drwxr-xr-x 2 1000 100 3 Aug 21 09:40 index v2\n")
        self.assertEqual(cn.ls_entries(out), [("config.xml", "-rwxrwxrwx"), ("key.pem", "-rw-------"),
                                             ("index v2", "drwxr-xr-x")])


class Script(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        cfg = Path(self.base) / "ZFS22_DATA" / "Container" / "syncthing" / "config" / "config.xml"
        if cfg.exists():
            os.chmod(cfg, 0o644)
        self._tmp.cleanup()

    def bundle(self, text):
        out = Path(self.base) / "bundle"
        b = cn.cg.Bundle(out)
        b.raw("transcript.txt", text)
        cn.assess(b, cn.parse(text), "2.1.3")
        cn.cg.write_summary(b, {"host": "nas-01", "collected_at": "now", "master": "x", "options": {},
                                "schema": cn.SCHEMA, "collector_id": cn.COLLECTOR_ID})
        hits = cn.cg.secret_scan(out)
        return b, out, hits

    def test_each_shell(self):
        found = shells()
        if not found:
            self.skipTest("no POSIX shell")
        for name, cmd in found:
            with self.subTest(shell=name):
                base = Path(self.base) / name
                base.mkdir()
                nas = FakeNas(base)
                rc, out, err = nas.run(cmd)
                self.assertEqual(rc, 0, err)
                blocks = cn.parse(out)
                self.assertEqual(blocks["rest version"]["rc"], 0, blocks["rest version"])
                self.assertIn("completion wqa6q-yhpjx " + DEV2, " ".join(blocks))
                self.assertNotIn(KEY, out + err)
                self.assertNotIn(KEY, nas.log.read_text())
                self.assertNotIn("folder-secret-1", out)
                self.assertNotIn("docker-env-secret-value", out)
                self.assertNotIn("$2a$10$", out)

    def test_checks(self):
        nas = FakeNas(self.base)
        rc, out, err = nas.run(["sh", "-s"])
        self.assertEqual(rc, 0, err)
        b, bundle, hits = self.bundle(out)
        st = {f"{i['section']}/{i['check']}": i for i in b.items}
        self.assertEqual(st["container/image"]["status"], "ok")
        self.assertEqual(st["container/environment"]["value"], ["PUID=1000", "UMASK=002"])
        self.assertEqual(st["container/rest health"]["status"], "ok")
        self.assertEqual(st["hub/version"]["status"], "ok")
        self.assertEqual(st["hub/connection xd00-lde-0020"]["status"], "ok")
        self.assertEqual(st["hub/connection xd00-lde-0030"]["status"], "warn")
        self.assertNotIn("hub/connection nas-01", st)
        self.assertEqual(st["hub/folder data-sync"]["status"], "ok")
        self.assertEqual(st["hub/folder device-sync_common"]["status"], "differs")
        self.assertEqual(st["hub/data-sync status"]["status"], "ok")
        self.assertEqual(st["hub/data-sync completion xd00-lde-0020"]["status"], "ok")
        self.assertEqual(st["hub/data-sync completion xd00-lde-0030"]["status"], "warn")
        self.assertIn("(3 deletes)", st["hub/data-sync completion xd00-lde-0030"]["value"])
        self.assertEqual(st["share-root/data-sync .stignore"]["status"], "ok")
        self.assertEqual(st["share-root/data-sync .stglobalignore"]["status"], "ok")
        self.assertEqual(st["share-root/data-sync thumbs"]["value"], "1")
        # 00.kymf only: the 0777 directory under .stversions is left out.
        self.assertEqual(st["share-root/data-sync world-writable-dirs"]["value"], "1")
        self.assertEqual(st["share-root/device-sync/common .stignore"]["status"], "info")
        # The fixture's device-sync folder keeps permissions, so its 0777 directory counts.
        self.assertEqual(st["share-root/device-sync/common world-writable-dirs"]["status"], "warn")
        self.assertEqual(st["share-root/data-sync world-writable files"]["value"], [".stignore"])
        self.assertEqual(st["hub/config folder modes"]["status"], "warn")
        self.assertIn("config.xml", st["hub/config folder modes"]["value"])
        self.assertNotIn("key.pem", st["hub/config folder modes"]["value"])
        self.assertTrue(st["snapshots/data-sync list"]["value"].startswith("3 snapshots; other entries: desktop.ini"))
        self.assertEqual(st["snapshots/data-sync newest"]["status"], "ok")
        self.assertIn(", 1 h old", st["snapshots/data-sync newest"]["value"])
        self.assertEqual(st["snapshots/data-sync retention"]["status"], "ok")
        self.assertEqual(st["snapshots/device-sync"]["status"], "not-readable")
        # No getcfg here: the version reads not-readable, never the error text.
        self.assertEqual(st["platform/qts"]["status"], "not-readable")
        self.assertEqual(hits, [])
        for f in bundle.rglob("*"):
            if f.is_file():
                self.assertNotIn(KEY, f.read_text(), f)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_unreadable_config(self):
        nas = FakeNas(self.base, key_readable=False, with_docker=False)
        rc, out, err = nas.run(["sh", "-s"])
        self.assertEqual(rc, 0, err)
        b, _, _ = self.bundle(out)
        st = {f"{i['section']}/{i['check']}": i for i in b.items}
        self.assertEqual(st["hub/rest"]["status"], "not-readable")
        self.assertEqual(st["container/inspect"]["status"], "not-readable")
        self.assertEqual(st["container/rest health"]["status"], "ok")

    def test_config_folder_closed(self):
        nas = FakeNas(self.base, config_mode=0o600)
        _, out, _ = nas.run(["sh", "-s"])
        b, _, _ = self.bundle(out)
        st = {f"{i['section']}/{i['check']}": i for i in b.items}
        self.assertEqual(st["hub/config folder modes"]["status"], "ok")

    def test_mode_faults_local_when_the_folder_ignores_permissions(self):
        nas = FakeNas(self.base)
        _, out, _ = nas.run(["sh", "-s"])
        old = "path=/device-sync/common\ttype=sendreceive\tignorePerms=false"
        self.assertIn(old, out)
        b, _, _ = self.bundle(out.replace(old, old.replace("false", "true")))
        st = {f"{i['section']}/{i['check']}": i for i in b.items}
        item = st["share-root/device-sync/common world-writable-dirs"]
        self.assertEqual((item["status"], item["value"]), ("info", "1"))
        self.assertIn("local only", item["note"])

    def test_script_is_the_whole_stdin(self):
        # A command inside main that read stdin would eat the script's tail:
        # the last blocks would then be absent.
        nas = FakeNas(self.base)
        _, out, _ = nas.run(["sh", "-s"])
        self.assertIn("rest completion dev-common " + HUB, cn.parse(out))


class Lint(unittest.TestCase):
    def test_shellcheck(self):
        if not shutil.which("shellcheck"):
            self.skipTest("no shellcheck")
        p = subprocess.run(["shellcheck", str(cn.SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_shfmt(self):
        if not shutil.which("shfmt"):
            self.skipTest("no shfmt")
        p = subprocess.run(["shfmt", "-d", "-i", "4", str(cn.SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_ssh_options(self):
        self.assertIn("ForwardAgent=no", cn.SSH_OPTS)
        self.assertIn("ClearAllForwardings=yes", cn.SSH_OPTS)


if __name__ == "__main__":
    unittest.main()
