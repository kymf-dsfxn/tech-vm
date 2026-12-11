"""Tests for the SSH config template and its two renderings (vm-gaps-2 G-10 to
G-15). Stdlib only. The ssh -G tests need the ssh client and skip without it;
ssh -G only parses the config and never connects:
    python3 -m unittest discover 00.host-config/common/tests
"""

import importlib.util
import re
import shutil
import subprocess
import unittest
from pathlib import Path

COMMON = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "render_ssh_config", COMMON / "ssh" / "render-ssh-config.py")
rsc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rsc)

TEMPLATE = rsc.TEMPLATE.read_text(encoding="utf-8")
LINUX = rsc.render(TEMPLATE, "linux")
WINDOWS = rsc.render(TEMPLATE, "windows")
HAVE_SSH = shutil.which("ssh") is not None
COSNG = ("ssh.cosng.net", "cosng-tunnel", "alp-aca-mic30.unix.cosng.net",
         "dapmicos01x.unix.cosng.net")
VMS = ("10.66.81.101", "10.66.82.102", "10.66.83.103")


def ssh_g(path, host):
    result = subprocess.run(["ssh", "-G", "-F", str(path), host], capture_output=True,
                            text=True, check=True)
    out = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        out.setdefault(key, []).append(value)
    return out


class Renderings(unittest.TestCase):
    def test_committed_files_are_current(self):
        for target, path in rsc.RENDERINGS.items():
            with self.subTest(target=target):
                self.assertEqual(path.read_text(encoding="utf-8"), rsc.render(TEMPLATE, target),
                                 "run 00.host-config/common/ssh/render-ssh-config.py")

    def test_no_markers_survive(self):
        for text in (LINUX, WINDOWS):
            self.assertNotRegex(text, r"(?m)^@")
            self.assertNotIn("{key:", text)

    def test_each_rendering_keeps_its_own_parts(self):
        self.assertIn("ControlMaster auto", LINUX)
        self.assertNotIn("ControlMaster", WINDOWS)
        self.assertNotIn("10.66.8", LINUX)
        self.assertNotIn("~/.ssh/keys", WINDOWS)
        self.assertNotIn("C:\\", LINUX)

    def test_cosng_block_comes_first(self):
        # ssh keeps the first value: the cosng block must precede every other
        # block that names a cosng host.
        for text in (LINUX, WINDOWS):
            hosts = re.findall(r"(?m)^Host (.+)$", text)
            self.assertEqual(hosts[0], "ssh.cosng.net cosng-tunnel *.unix.cosng.net")

    def test_guest_keys_are_the_ones_ssh_keys_sync_copies(self):
        script = (COMMON / "payload" / "extra_home" / "bin" / "ssh-keys-sync").read_text()
        names = set()
        for entry in re.findall(r'^\s*"([^"]+/security-keys/[^"]+)"', script, re.MULTILINE):
            rel, _, name = entry.partition(":")
            names.add(name or rel.rsplit("/", 1)[-1])
        used = set(re.findall(r"~/\.ssh/keys/(\S+)", LINUX))
        self.assertEqual(used, names)
        self.assertIn("e799118.cosng.id_rsa", names)

    def test_unknown_rendering(self):
        with self.assertRaises(ValueError):
            rsc.render(TEMPLATE, "macos")


@unittest.skipUnless(HAVE_SSH, "needs the ssh client")
class Effective(unittest.TestCase):
    linux = rsc.RENDERINGS["linux"]
    windows = rsc.RENDERINGS["windows"]

    def test_cosng_offers_one_key_and_no_agent(self):
        for path in (self.linux, self.windows):
            for host in COSNG:
                with self.subTest(path=path.name, host=host):
                    cfg = ssh_g(path, host)
                    self.assertEqual(cfg["identitiesonly"], ["yes"])
                    self.assertEqual(cfg["forwardagent"], ["no"])
                    self.assertEqual(cfg["user"], ["e799118"])
                    self.assertEqual(len(cfg["identityfile"]), 1)
                    self.assertTrue(cfg["identityfile"][0].endswith("e799118.cosng.id_rsa"))

    def test_micos_hosts_jump_and_share_a_connection_on_linux(self):
        for host in COSNG[2:]:
            linux = ssh_g(self.linux, host)
            self.assertEqual(linux["proxyjump"], ["ssh.cosng.net"])
            self.assertEqual(linux["controlmaster"], ["auto"])
            self.assertEqual(ssh_g(self.windows, host)["controlmaster"], ["false"])

    def test_bigdata_forwards_as_on_0020(self):
        forwards = ssh_g(self.linux, "cosng-tunnel")["localforward"]
        for port in ("49334", "4266", "46502", "44103", "44110", "46500", "46501"):
            # ssh -G prints each address in brackets: [127.0.0.1]:4266 [host]:4266
            self.assertTrue(any(f.startswith(f"[127.0.0.1]:{port} ") for f in forwards), port)
        self.assertEqual(ssh_g(self.windows, "cosng-tunnel")["localforward"], forwards)

    def test_windows_vm_blocks_refuse_agent_forwarding(self):
        for host in VMS:
            cfg = ssh_g(self.windows, host)
            self.assertEqual(cfg["forwardagent"], ["no"])
            self.assertEqual(cfg["identitiesonly"], ["yes"])
            self.assertTrue(cfg["identityfile"][0].endswith("kymf.disfixian-dev.id_ed25519"))

    def test_github_aliases_use_one_key_each(self):
        for path in (self.linux, self.windows):
            for alias in ("github-dsfxn", "github-qf", "github-tb"):
                cfg = ssh_g(path, alias)
                self.assertEqual(cfg["hostname"], ["github.com"])
                self.assertEqual(cfg["identitiesonly"], ["yes"])
                self.assertEqual(len(cfg["identityfile"]), 1)


if __name__ == "__main__":
    unittest.main()
