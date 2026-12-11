"""Tests for the shell paths snippet and the work-area paths (vm-gaps-2 G-20,
G-21, G-23, D4). Stdlib only, no VM, no root. The snippet runs under dash and
bash, with a temporary HOME and data root:
    python3 -m unittest discover 00.host-config/common/tests
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

COMMON = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COMMON / "guest-bin"))
import platform_node as pn

SNIPPET = (COMMON / "payload" / "extra_cfg" / "platform-paths.sh").read_text(encoding="utf-8")
INSTALL = (COMMON / "provision" / "guest-install.sh").read_text(encoding="utf-8")
CFG = COMMON / "payload" / "extra_cfg"
SHELLS = [s for s in ("dash", "bash") if shutil.which(s)]
BASE_PATH = "/usr/bin:/bin"
ENV_NAMES = ("DSFXN_WORK", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH", "DOCKER_HOST",
             "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE", "TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED")


def work_area(data_root="/srv/dsfxn"):
    env = {"PLATFORM_NAMESPACE": "dsfxn", "PLATFORM_DATA_ROOT": data_root,
           "PLATFORM_CORE_USER": "dsfxn"}
    return pn.derived(env)["work"]


class Snippet(unittest.TestCase):
    """Source the rendered snippet twice, as a login bash does, and print the
    variables it sets."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "data"
        rendered = SNIPPET.replace("@DATA_ROOT@", str(self.root))
        self.snippet = self.tmp / "platform-paths.sh"
        self.snippet.write_text(rendered, encoding="utf-8")

    def run_snippet(self, shell, path=BASE_PATH, **extra):
        names = " ".join(ENV_NAMES)
        script = (f'. "{self.snippet}"; . "{self.snippet}"; '
                  'printf "PATH=%s\\n" "$PATH"; '
                  f'for v in {names}; do '
                  'eval "printf \'%s=%s\\n\' $v \\"\\${$v-__unset__}\\""; done')
        env = {"HOME": str(self.home), "PATH": path, **extra}
        exe = shutil.which(shell)
        out = subprocess.run([exe, "-c", script], env=env, capture_output=True, text=True,
                             check=True).stdout
        return dict(line.split("=", 1) for line in out.splitlines())

    def test_placeholder_is_the_only_data_root(self):
        self.assertIn('DSFXN_WORK="@DATA_ROOT@/work-data"', SNIPPET)
        self.assertNotIn("/srv/dsfxn", SNIPPET)

    def test_rendered_work_area_matches_platform_node(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell)
                self.assertEqual(out["DSFXN_WORK"], work_area(str(self.root)))

    def test_user_bins_prepended_once(self):
        (self.home / "bin").mkdir()
        (self.home / ".local" / "bin").mkdir(parents=True)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell)
                self.assertEqual(out["PATH"],
                                 f"{self.home}/bin:{self.home}/.local/bin:{BASE_PATH}")

    def test_missing_bins_leave_path_alone(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.run_snippet(shell)["PATH"], BASE_PATH)

    def test_entry_already_on_path_is_not_added(self):
        (self.home / ".local" / "bin").mkdir(parents=True)
        path = f"/usr/bin:{self.home}/.local/bin:/bin"
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.run_snippet(shell, path)["PATH"], path)

    def test_caches_move_when_work_area_writable(self):
        work = Path(work_area(str(self.root)))
        work.mkdir(parents=True)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell)
                self.assertEqual(out["UV_CACHE_DIR"], f"{work}/cache/uv")
                self.assertEqual(out["PLAYWRIGHT_BROWSERS_PATH"], f"{work}/cache/ms-playwright")

    def test_caches_stay_when_disk_locked(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell)
                self.assertEqual(out["UV_CACHE_DIR"], "__unset__")
                self.assertEqual(out["PLAYWRIGHT_BROWSERS_PATH"], "__unset__")

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_caches_stay_when_work_area_not_writable(self):
        work = Path(work_area(str(self.root)))
        work.mkdir(parents=True)
        work.chmod(0o555)
        self.addCleanup(work.chmod, 0o755)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.run_snippet(shell)["UV_CACHE_DIR"], "__unset__")


    def fake_bin(self, *names):
        d = self.tmp / "fakebin"
        d.mkdir(exist_ok=True)
        for name in names:
            (d / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (d / name).chmod(0o755)
        return str(d)

    def test_container_environment_with_podman(self):
        path = f"{self.fake_bin('podman')}:{BASE_PATH}"
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell, path, XDG_RUNTIME_DIR="/run/user/4242")
                sock = "/run/user/4242/podman/podman.sock"
                self.assertEqual(out["DOCKER_HOST"], f"unix://{sock}")
                self.assertEqual(out["TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE"], sock)
                self.assertEqual(out["TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED"], "true")

    def test_container_socket_without_runtime_dir(self):
        path = f"{self.fake_bin('podman')}:{BASE_PATH}"
        uid = os.getuid()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell, path)
                self.assertEqual(out["DOCKER_HOST"], f"unix:///run/user/{uid}/podman/podman.sock")

    def test_no_container_environment_without_podman(self):
        path = self.fake_bin()  # an empty directory: no podman
        for shell in SHELLS:
            with self.subTest(shell=shell):
                out = self.run_snippet(shell, path, XDG_RUNTIME_DIR="/run/user/4242")
                self.assertEqual(out["DOCKER_HOST"], "__unset__")
                self.assertEqual(out["TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED"], "__unset__")


class GuestInstall(unittest.TestCase):
    def test_skeleton_profile_adds_no_path(self):
        m = re.search(r"cat > /etc/skel/\.profile <<'EOF'\n(.*?)\nEOF\n", INSTALL, re.DOTALL)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertNotRegex(body, r"(?m)^\s*PATH=")
        self.assertIn('. "$HOME/.bashrc"', body)

    def test_skeleton_written_before_first_useradd(self):
        self.assertLess(INSTALL.index("cat > /etc/skel/.profile"), INSTALL.index("useradd "))

    def test_snippet_rendered_and_hooked(self):
        self.assertIn('sed "s|@DATA_ROOT@|${PLATFORM_DATA_ROOT}|g" "${PAYLOAD_CFG}/platform-paths.sh"',
                      INSTALL)
        self.assertIn(". /etc/profile.d/platform-paths.sh", INSTALL)
        self.assertNotIn("> /etc/profile.d/home-bin.sh", INSTALL)

    def test_local_bin_created(self):
        self.assertIn('"/home/${NAMED_USER}/.local/bin"', INSTALL)

    def test_docker_host_only_from_the_snippet(self):
        self.assertNotIn("> /etc/profile.d/podman-docker-host.sh", INSTALL)
        self.assertIn("rm -f /etc/profile.d/podman-docker-host.sh", INSTALL)

    def test_linger_flag_for_named_user(self):
        self.assertIn('touch "/var/lib/systemd/linger/${NAMED_USER}"', INSTALL)

    def heredoc(self, target):
        m = re.search(re.escape(f"cat > {target} <<") + r"'?EOF'?\n(.*?)\nEOF\n", INSTALL, re.DOTALL)
        self.assertIsNotNone(m, target)
        return m.group(1)

    def test_short_names_resolve_to_docker_hub(self):
        body = self.heredoc("/etc/containers/registries.conf.d/50-dsfxn-unqualified.conf")
        self.assertRegex(body, r'(?m)^unqualified-search-registries = \["docker.io"\]$')

    def test_testcontainers_properties(self):
        body = self.heredoc('"/home/${NAMED_USER}/.testcontainers.properties"')
        props = dict(line.split("=", 1) for line in body.splitlines()
                     if line and not line.startswith("#"))
        self.assertEqual(props, {
            "docker.host": "unix:///run/user/${NAMED_USER_UID}/podman/podman.sock",
            "ryuk.container.privileged": "true"})


class Packages(unittest.TestCase):
    def test_playwright_libraries_listed_as_the_collector_checks(self):
        listed = {ln.strip() for ln in (COMMON / "packages.list").read_text(encoding="utf-8")
                  .splitlines() if ln.strip() and not ln.lstrip().startswith("#")}
        collector = (COMMON.parents[1] / "utils" / "assessment" / "guest"
                     / "collect-guest.py").read_text(encoding="utf-8")
        block = re.search(r"PLAYWRIGHT_LIBS = \((.*?)\)", collector, re.DOTALL).group(1)
        wanted = set(re.findall(r'"([^"]+)"', block))
        self.assertEqual(len(wanted), 12)
        self.assertLessEqual(wanted, listed)


    def test_container_networking_listed(self):
        # The 2.6.0 canary: Testcontainers' first container failed with
        # "netavark: unable to execute nft". podman run uses pasta and works
        # without them, so only the Docker API path shows the gap.
        listed = {ln.strip() for ln in (COMMON / "packages.list").read_text(encoding="utf-8")
                  .splitlines() if ln.strip() and not ln.lstrip().startswith("#")}
        self.assertLessEqual({"podman", "nftables", "aardvark-dns"}, listed)

class MavenSettings(unittest.TestCase):
    def setting(self, name):
        root = ET.parse(CFG / name).getroot()
        ns = {"m": root.tag[1:].split("}")[0]}
        return root, ns

    def test_company_repositories_in_work_area(self):
        work = work_area()
        for name, repo in (("settings-tieto.xml", "repo-tieto"),
                           ("settings-qfree.xml", "repo-qfree")):
            with self.subTest(name=name):
                root, ns = self.setting(name)
                self.assertEqual(root.findtext("m:localRepository", namespaces=ns),
                                 f"{work}/m2/{repo}")

    def test_tieto_micos_work_root_always_active(self):
        root, ns = self.setting("settings-tieto.xml")
        profile = root.find("m:profiles/m:profile[m:id='host-paths']", ns)
        self.assertIsNotNone(profile)
        self.assertEqual(profile.findtext("m:properties/m:micos.c.work.root", namespaces=ns),
                         f"{work_area()}/micos-c-build")
        active = [a.text for a in root.findall("m:activeProfiles/m:activeProfile", ns)]
        self.assertIn("host-paths", active)


if __name__ == "__main__":
    unittest.main()
