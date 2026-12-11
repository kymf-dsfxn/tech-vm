#!/usr/bin/env python3
# =============================================================================
# collect-guest.py - read-only assessment collector for a tech-vm guest.
#
# Gathers the facts a gap assessment needs and compares the guest with the
# master definition in the tech-vm checkout this script sits in. Writes one
# bundle: collect.json (schema-versioned), collect.txt (summary) and raw/ (one
# file per command output).
#
# Rules (README.md in this directory):
#   - Read-only. `sudo -n` is used for reads only; without it a fact is
#     reported "not-readable", never "missing".
#   - No secrets in the bundle. Keys and API keys are reported as present,
#     mode, owner and fingerprint. A final scan redacts any line that still
#     looks like a secret, and reports where.
#   - Offline unless --network. Never connects to the cosng hosts.
#   - Never asks Syncthing to scan, pause or change anything.
#
# Usage: collect-guest.py [--network] [--out DIR] [--sections a,b,...] [--no-sudo]
# =============================================================================

import argparse
import datetime as dt
import difflib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

# Bump on every change: patch for a fix, minor for a new check, major with SCHEMA.
COLLECTOR_VERSION = "1.2.3"
SCHEMA = "tech-vm.assessment.guest/1"
STATUSES = ("ok", "differs", "missing", "not-readable", "warn", "info", "error")

HERE = Path(__file__).resolve()
# A short hash of this file: two copies with the same version and a different
# hash means one of them is edited or stale.
SELF_SHA = hashlib.sha256(HERE.read_bytes()).hexdigest()[:12]
COLLECTOR_ID = f"collect-guest {COLLECTOR_VERSION} (sha256 {SELF_SHA})"
REPO = HERE.parents[3]
COMMON = REPO / "00.host-config" / "common"
DEFAULT_OUT_BASE = Path("/srv/dsfxn/share/10.dev/01.work-data/wd.virtual-machines/assessments")

DATA_ROOT = Path("/srv/dsfxn")
SHARE = DATA_ROOT / "share"
SYNC_CONFIG = DATA_ROOT / ".platform" / "syncthing" / "config.xml"
REPO_TREES = ("gh-dsfxn", "gh-qf", "gh-tb")
# The mail domain each tree's identity-*.inc sets (capability.multi-company-build).
IDENTITY_DOMAINS = {"gh-dsfxn": "disfixian.com", "gh-qf": "q-free.com", "gh-tb": "tieto.com"}
REPOS_DIR = SHARE / "10.dev" / "10.repos"

# Packages a bucket matches that the recipe keeps on purpose: kdump-tools,
# which ubuntu-server-minimal depends on, and its makedumpfile (D13), and
# libllvm, which Mesa's libgbm1 needs for Playwright (G-25).
KEPT_PACKAGES = {"kernel-accessories": r"^(kdump-tools|makedumpfile|libllvm\d+)$"}

# The 12 libraries Playwright's Chromium lacked on 0020 (gap G-25).
PLAYWRIGHT_LIBS = (
    "libasound2t64", "libatk-bridge2.0-0t64", "libatk1.0-0t64", "libatspi2.0-0t64",
    "libgbm1", "libxcomposite1", "libxdamage1", "libxfixes3", "libxi6",
    "libxkbcommon0", "libxrandr2", "libxres1",
)

# Hosts whose effective ssh settings matter (gaps G-10 to G-15). ssh -G only:
# nothing here connects.
SSH_ALIASES = (
    "github-dsfxn", "github-qf", "github-tb", "ssh.cosng.net", "cosng-tunnel",
    "alp-aca-mic30.unix.cosng.net", "dapmicos01x.unix.cosng.net",
)
SSH_FIELDS = ("user", "hostname", "identityfile", "identitiesonly", "forwardagent",
              "proxyjump", "controlmaster", "controlpath", "controlpersist")
# Share keys that ssh-keys-sync does not copy but the share holds. Empty since
# the cosng key joined ssh-keys-sync (G-11).
EXTRA_SHARE_KEYS = ()

# Installed copies of repository files: (repository path under COMMON, installed path).
INSTALLED_FILES = (
    ("guest-bin/data-disk", "/usr/local/bin/data-disk"),
    ("guest-bin/platform_node.py", "/usr/local/bin/platform_node.py"),
    ("guest-bin/sync-node", "/usr/local/bin/sync-node"),
    ("guest-bin/host-drives", "/usr/local/bin/host-drives"),
    ("guest-bin/image-build-info", "/usr/local/bin/image-build-info"),
    ("payload/extra_cfg/gitconfig", "/etc/gitconfig"),
    ("payload/extra_cfg/apt-minimal.conf", "/etc/apt/apt.conf.d/99minimal"),
    ("payload/extra_cfg/syncthing/data-disk.conf",
     "/etc/systemd/system/syncthing@stsync.service.d/data-disk.conf"),
    ("payload/extra_cfg/syncthing/node-config.xml.template",
     "/etc/syncthing/node-config.xml.template"),
    ("provision/vm-init-firstboot.service", "/etc/systemd/system/vm-init-firstboot.service"),
)
# Home files installed from extra_cfg rather than the home overlay.
HOME_CFG_FILES = (
    ("payload/extra_cfg/config", ".ssh/config"),
    ("payload/extra_cfg/settings.xml", ".m2/settings.xml"),
    ("payload/extra_cfg/settings-qfree.xml", ".m2/settings-qfree.xml"),
    ("payload/extra_cfg/settings-tieto.xml", ".m2/settings-tieto.xml"),
)
ENV_NAMES = ("JAVA_HOME", "MAVEN_HOME", "DOCKER_HOST", "DSFXN_WORK", "MICOS_WORK_ROOT",
             "MICOS_REPOS", "MICOS_VENDOR", "XDG_CACHE_HOME", "UV_CACHE_DIR",
             "PLAYWRIGHT_BROWSERS_PATH", "TESTCONTAINERS_RYUK_DISABLED",
             "TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED",
             "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE", "SYBASE", "SQLANY16", "IQDIR16")
# Reported as set or unset only, never by value.
ENV_SECRET_NAMES = ("ARTIFACTORY_TOKEN",)
TOOLS = (
    ("java", "java -version 2>&1 | head -1"),
    ("mvn", "mvn -v 2>&1 | head -1"),
    ("uv", "uv --version"),
    ("d2", "d2 --version"),
    ("syft", "syft version 2>/dev/null | grep -m1 '^Version'"),
    ("shfmt", "shfmt --version"),
    ("python3", "python3 --version"),
    ("node", "node --version"),
    ("claude", "claude --version"),
    ("git", "git --version"),
    ("git-lfs", "git lfs version"),
    ("podman", "podman --version"),
    ("direnv", "direnv version"),
    ("psql", "psql --version"),
    ("syncthing", "syncthing --version | cut -d' ' -f1-2"),
    ("isql", "true"),
    ("dbisql", "true"),
    ("liquibase", "true"),
)
# Reported when present, but not part of the image: their absence is "info".
# node: no project needs it; VS Code Server and the Claude CLI carry their own.
OPTIONAL_TOOLS = {"node": "not installed (not in the image)"}

# -- secrets ---------------------------------------------------------------------
_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
                        re.DOTALL)
_SECRET_VALUE = re.compile(
    r"(?i)(password|passwd|passphrase|secret|token|apikey|api_key|api-key)"
    r"(\s*[=:]\s*|\s*>\s*)"
    r"(?!\$\{|\*\*\*)([^\s<\"']+)")
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)<apikey>(?!\*\*\*)[^<]+</apikey>"),
    re.compile(r"(?i)x-api-key:\s*(?!\*\*\*)\S+"),
    re.compile(r"(?i)\b(password|passwd|token|secret|apikey)\b\s*[=:]\s*(?!\*\*\*|\$\{)[^\s'\"]{8,}"),
)


def mask(text):
    """Remove private key blocks and the values of secret-looking settings."""
    text = _KEY_BLOCK.sub("[private key block removed]", text)
    return _SECRET_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


def secret_scan(directory):
    """Redact, in place, every line of every bundle file that still matches a
    secret pattern. Returns [(relative path, line number)]."""
    hits = []
    for path in sorted(Path(directory).rglob("*")):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        except (UnicodeDecodeError, OSError):
            continue
        changed = False
        in_key = False
        for i, line in enumerate(lines):
            # A key block is redacted whole, BEGIN to END: the body lines match
            # no pattern on their own.
            starts_key = bool(SECRET_PATTERNS[0].search(line))
            if in_key or starts_key or any(p.search(line) for p in SECRET_PATTERNS):
                if starts_key or not in_key:
                    hits.append((str(path.relative_to(directory)), i + 1))
                in_key = (in_key or starts_key) and not re.search(r"-----END [A-Z0-9 ]*PRIVATE KEY-----", line)
                lines[i] = "[line redacted by secret scan]\n"
                changed = True
        if changed:
            path.write_text("".join(lines), encoding="utf-8")
    return hits


# -- commands --------------------------------------------------------------------
class Runner:
    def __init__(self, use_sudo):
        self.is_root = os.geteuid() == 0
        self.use_sudo = use_sudo
        self._sudo_ok = None

    def sudo_ok(self):
        if self.is_root:
            return True
        if not self.use_sudo or shutil.which("sudo") is None:
            return False
        if self._sudo_ok is None:
            self._sudo_ok = self.run(["sudo", "-n", "true"])[0] == 0
        return self._sudo_ok

    def run(self, cmd, sudo=False, timeout=120, shell=False, env=None):
        """(returncode, stdout, stderr). Never prompts: no stdin, no controlling
        terminal. returncode -1 means the command could not run at all."""
        if sudo and not self.is_root:
            if not self.sudo_ok():
                return -2, "", "sudo -n not available"
            cmd = ["sudo", "-n"] + list(cmd)
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=timeout, start_new_session=True,
                               shell=shell, check=False, env=env)
            return p.returncode, p.stdout, p.stderr
        except FileNotFoundError:
            return -1, "", f"not found: {cmd[0]}"
        except subprocess.TimeoutExpired:
            return -3, "", f"timeout after {timeout}s"

    def login(self, script, timeout=120):
        """Run in a login + interactive bash, from the clean environment an ssh
        login starts with. Inheriting the caller's environment would count
        what the caller's own login already added: every profile.d entry
        twice."""
        return self.run(["bash", "-lic", script], timeout=timeout, env=login_env())

    def read(self, path, sudo=False):
        """File text, or None when unreadable (with sudo -n as a fallback)."""
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except PermissionError:
            if sudo:
                rc, out, _ = self.run(["cat", str(path)], sudo=True)
                return out if rc == 0 else None
            return None
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    def du(self, path, sudo=False):
        """Bytes used under path (one filesystem), or None."""
        if not os.path.lexists(path):
            return None
        _, out, _ = self.run(["du", "-sxb", str(path)], sudo=sudo, timeout=600)
        if not out.strip():
            _, out, _ = self.run(["du", "-sxb", str(path)], sudo=False, timeout=600)
        try:
            return int(out.split()[0])
        except (IndexError, ValueError):
            return None


# What pam and sshd hand a new login, before any profile script runs.
LOGIN_KEEP = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "XDG_RUNTIME_DIR")
DEFAULT_LOGIN_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin"


def login_env(environ=None, etc_environment="/etc/environment"):
    """The environment of a fresh login: a few variables kept, PATH from
    /etc/environment (pam_env), TERM dumb."""
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in LOGIN_KEEP if k in environ}
    path = DEFAULT_LOGIN_PATH
    try:
        m = re.search(r'^PATH="?([^"\n]*)"?$', Path(etc_environment).read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            path = m.group(1)
    except OSError:
        pass
    env["PATH"] = path
    env["TERM"] = "dumb"
    return env


def gib(n):
    return "n/a" if n is None else f"{n / 2**30:.2f} GiB"


def mib(n):
    return "n/a" if n is None else f"{n / 2**20:.0f} MiB"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stat_line(path):
    st = os.lstat(path)
    import grp
    import pwd
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return f"{stat.S_IMODE(st.st_mode):04o} {owner}:{group}"


# -- bundle ----------------------------------------------------------------------
class Bundle:
    def __init__(self, out_dir):
        self.out = Path(out_dir)
        self.raw_dir = self.out / "raw"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.items = []

    def add(self, section, check, status, value, note=None):
        assert status in STATUSES, status
        item = {"section": section, "check": check, "status": status, "value": value}
        if note:
            item["note"] = note
        self.items.append(item)

    def raw(self, name, text):
        path = self.raw_dir / name
        path.write_text(mask(text if text.endswith("\n") or not text else text + "\n"),
                        encoding="utf-8")
        return f"raw/{name}"


# -- sections --------------------------------------------------------------------
def s_build(b, r, ctx):
    sec = "build"
    b.add(sec, "hostname", "info", socket.gethostname())
    b.add(sec, "kernel", "info", os.uname().release)
    osr = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', r.read("/etc/os-release") or "", re.MULTILINE))
    b.add(sec, "os", "info", osr.get("PRETTY_NAME", "unknown"))
    env = dict(re.findall(r"^(\w+)=(.*)$", r.read("/etc/image-build-info.env") or "", re.MULTILINE))
    b.add(sec, "image", "info" if env else "missing", env.get("IMAGE_INFO", "no /etc/image-build-info.env"))
    for k in ("BUILD_TIMESTAMP", "INSTALL_TIMESTAMP"):
        if k in env:
            b.add(sec, k.lower(), "info", env[k])
    ctx["install_ts"] = env.get("INSTALL_TIMESTAMP")
    master = (REPO / "00.host-config" / "build_version").read_text().strip()
    ctx["master_version"] = master
    try:
        man = json.loads(Path("/etc/image-build-manifest.json").read_text())
        ver = man.get("recipe", {}).get("version")
        b.add(sec, "recipe-version", "ok" if ver == master else "differs",
              f"guest {ver}, master {master}")
        conv = man.get("converge") or man.get("converges")
        if conv:
            b.add(sec, "converge-records", "info", conv)
    except (OSError, ValueError) as e:
        b.add(sec, "recipe-version", "not-readable", str(e))
    rc, head, _ = r.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"])
    _, dirty, _ = r.run(["git", "-C", str(REPO), "status", "--porcelain"])
    b.add(sec, "master-checkout", "info",
          f"{REPO} at {head.strip() if rc == 0 else 'unknown'}"
          f"{' (uncommitted changes)' if dirty.strip() else ''}")


def s_hardware(b, r, ctx):
    sec = "hardware"
    b.add(sec, "vcpus", "info", os.cpu_count())
    mem = re.search(r"MemTotal:\s+(\d+) kB", r.read("/proc/meminfo") or "")
    b.add(sec, "memory", "info", gib(int(mem.group(1)) * 1024) if mem else "unknown")
    _, out, _ = r.run(["lscpu"])
    model = re.search(r"Model name:\s+(.*)", out)
    b.add(sec, "host-cpu", "info", model.group(1).strip() if model else "unknown")
    _, out, _ = r.run(["vmware-toolbox-cmd", "-v"])
    b.add(sec, "vmware-tools", "info", out.strip() or "not found")
    _, out, _ = r.run(["lsblk", "-b", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"])
    b.add(sec, "block-devices", "info", b.raw("lsblk.txt", out))


def disk_usage(st):
    """Size, used, available and use% as df reports them. Used is what files
    hold (blocks - bfree): the root reserve (5% on ext4) is not use. Before
    1.2.3, used was blocks - bavail, which counted the reserve as used."""
    total = st.f_blocks * st.f_frsize
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    pct = round(100 * used / (used + avail)) if used + avail else 0
    return total, used, avail, pct


def s_os_disk(b, r, ctx):
    sec = "os-disk"
    total, used, free, used_pct = disk_usage(os.statvfs("/"))
    b.add(sec, "root-usage", "warn" if used_pct > 75 else "ok",
          f"{used_pct}% used, {gib(used)} of {gib(total)}, {gib(free)} free", "G-21")
    swap = Path("/swap.img")
    _, swapon, _ = r.run(["swapon", "--show", "--noheadings"])
    if swap.exists():
        b.add(sec, "swap-file", "warn", f"/swap.img {gib(swap.stat().st_size)}, "
              f"{'active' if swapon.strip() else 'not active'}", "G-28")
    else:
        b.add(sec, "swap-file", "ok", "no /swap.img")
    journal = r.du("/var/log/journal", sudo=True)
    b.add(sec, "journal", "warn" if (journal or 0) > 2**30 else ("ok" if journal is not None else "not-readable"),
          gib(journal), "G-29")
    jconf = r.read("/etc/systemd/journald.conf") or ""
    for f in sorted(Path("/etc/systemd/journald.conf.d").glob("*.conf")) if Path("/etc/systemd/journald.conf.d").is_dir() else []:
        jconf += r.read(f) or ""
    cap = re.findall(r"^\s*SystemMaxUse\s*=\s*(\S+)", jconf, re.MULTILINE)
    b.add(sec, "journal-cap", "ok" if cap else "warn", cap[-1] if cap else "default (10% of filesystem)", "G-29")
    apt_cache = r.du("/var/cache/apt", sudo=True)
    b.add(sec, "apt-cache", "warn" if (apt_cache or 0) > 2**28 else "ok", mib(apt_cache), "G-29")
    for p in ("/usr", "/opt", "/boot"):
        b.add(sec, f"du {p}", "info", gib(r.du(p, sudo=True)))
    home = Path.home()
    rows = []
    for child in sorted(home.iterdir(), key=lambda p: p.name):
        n = r.du(child)
        if n and n >= 10 * 2**20:
            rows.append((n, child.name))
    rows.sort(reverse=True)
    b.add(sec, "du home", "info", gib(sum(n for n, _ in rows)))
    b.add(sec, "home-top", "info", [f"{gib(n)} {name}" for n, name in rows[:12]])
    cache = home / ".cache"
    if cache.is_dir():
        crow = sorted(((r.du(c) or 0, c.name) for c in cache.iterdir()), reverse=True)
        b.add(sec, "cache-top", "info", [f"{mib(n)} {name}" for n, name in crow[:8]], "G-37, D4")
    servers = sorted((home / ".vscode-server" / "cli" / "servers").glob("Stable-*"))
    if servers:
        size = sum(r.du(s) or 0 for s in servers)
        b.add(sec, "vscode-server-builds", "warn" if len(servers) > 2 else "ok",
              f"{len(servers)} builds, {gib(size)}", "G-37")
    vsix = home / ".vscode-server" / "data" / "CachedExtensionVSIXs"
    if vsix.is_dir():
        b.add(sec, "vscode-cached-vsix", "info", mib(r.du(vsix)), "G-37")
    # Package buckets (G-36).
    _, out, _ = r.run(["dpkg-query", "-W", "-f", "${db:Status-Abbrev}\t${Installed-Size}\t${Package}\n"])
    pk = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].startswith("ii") and parts[1].isdigit():
            pk[parts[2]] = int(parts[1]) * 1024
    ctx["dpkg"] = pk
    buckets = {
        "firmware": r"^(linux-firmware|firmware-sof|amd64-microcode|intel-microcode)",
        "kernel-images-modules": r"^linux-(image|modules)-\d",
        "kernel-headers": r"^linux-headers",
        "kernel-accessories": r"^(ubuntu-kernel-accessories|bpftrace|bpfcc-tools|libbpfcc|python3-bpfcc|"
                              r"libllvm|libclang|linux-perf|linux-tools|kdump-tools|makedumpfile)",
        "snapd": r"^snapd$",
    }
    for name, pat in buckets.items():
        hits = sorted(p for p in pk if re.match(pat, p))
        kept = [p for p in hits if re.match(KEPT_PACKAGES.get(name, r"(?!)"), p)]
        counted = [p for p in hits if p not in kept]
        size = sum(pk[p] for p in counted)
        status = "info"
        if name in ("firmware", "kernel-headers", "kernel-accessories") and size > 50 * 2**20:
            status = "warn"
        value = f"{mib(size)} in {len(counted)} packages" + (f": {' '.join(counted)}" if counted and len(counted) <= 8 else "")
        note = "G-36" + (f"; kept by decision: {' '.join(kept)}" if kept else "")
        b.add(sec, f"pkg {name}", status, value, note)
    b.add(sec, "pkg total", "info", f"{gib(sum(pk.values()))} in {len(pk)} packages")
    flavour = [p for p in ("linux-generic", "linux-virtual", "linux-image-virtual", "linux-image-generic") if p in pk]
    b.add(sec, "kernel-flavour", "ok" if "linux-image-virtual" in pk and "linux-firmware" not in pk else "warn",
          ", ".join(flavour) or "none", "G-36, D14")
    ck = re.search(r"crashkernel=\S+", r.read("/proc/cmdline") or "")
    b.add(sec, "crashkernel", "warn" if ck else "ok", ck.group(0) if ck else "no reservation", "G-36, D13")


def s_packages(b, r, ctx):
    sec = "packages"
    want = [l.strip() for l in (COMMON / "packages.list").read_text().splitlines()
            if l.strip() and not l.lstrip().startswith("#")]
    pk = ctx.get("dpkg")
    if pk is None:
        _, out, _ = r.run(["dpkg-query", "-W", "-f", "${db:Status-Abbrev}\t${Package}\n"])
        pk = {l.split("\t")[1]: 0 for l in out.splitlines() if l.startswith("ii")}
    missing = [p for p in want if p not in pk]
    b.add(sec, "packages.list", "missing" if missing else "ok",
          f"{len(want) - len(missing)} of {len(want)} installed"
          + (f"; missing: {' '.join(missing)}" if missing else ""))
    pw_missing = [p for p in PLAYWRIGHT_LIBS if p not in pk]
    b.add(sec, "playwright-libs", "missing" if pw_missing else "ok",
          f"{len(PLAYWRIGHT_LIBS) - len(pw_missing)} of {len(PLAYWRIGHT_LIBS)} installed"
          + (f"; missing: {' '.join(pw_missing)}" if pw_missing else ""), "G-25")
    # Hand installs after the image (apt history, unattended upgrades excluded).
    since = ctx.get("install_ts") or ""
    since_dt = None
    if since:
        try:
            since_dt = dt.datetime.strptime(since, "%Y%m%dT%H%M%SZ")
        except ValueError:
            pass
    logs = sorted(Path("/var/log/apt").glob("history.log*"))
    lines = []
    for log in logs:
        try:
            opener = gzip.open if log.suffix == ".gz" else open
            with opener(log, "rt", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for block in text.split("\n\n"):
            start = re.search(r"^Start-Date: (.*)$", block, re.MULTILINE)
            cmd = re.search(r"^Commandline: (.*)$", block, re.MULTILINE)
            if not start or not cmd or "unattended-upgr" in block:
                continue
            try:
                when = dt.datetime.strptime(start.group(1).strip(), "%Y-%m-%d  %H:%M:%S")
            except ValueError:
                when = None
            if since_dt and when and when <= since_dt:
                continue
            lines.append(f"{start.group(1).strip()}  {cmd.group(1).strip()}")
    lines.sort()
    b.add(sec, "apt-after-install", "info" if not lines else "differs",
          f"{len(lines)} apt runs after the install", b.raw("apt-history-after-install.txt", "\n".join(lines)))


def _strip_lfs(text):
    """/etc/gitconfig gains git-lfs's [filter "lfs"] stanza after install."""
    return re.sub(r'(?ms)^\[filter "lfs"\].*?(?=^\[|\Z)', "", text).strip()


def s_installed_files(b, r, ctx):
    sec = "installed-files"
    for rel, dest in INSTALLED_FILES:
        src = COMMON / rel
        if not Path(dest).exists():
            b.add(sec, dest, "missing", f"master {rel}")
            continue
        mine = r.read(dest, sudo=True)
        if mine is None:
            b.add(sec, dest, "not-readable", "")
            continue
        master = src.read_text(errors="replace")
        if dest == "/etc/gitconfig":
            same = _strip_lfs(mine) == _strip_lfs(master)
        else:
            same = mine == master
        if same:
            b.add(sec, dest, "ok", stat_line(dest))
        else:
            name = "diff-" + dest.strip("/").replace("/", "_") + ".txt"
            diff = "".join(difflib.unified_diff(master.splitlines(True), mine.splitlines(True),
                                                f"master/{rel}", dest))
            b.add(sec, dest, "differs", b.raw(name, diff))
    lines = []
    for f in sorted(Path("/etc/profile.d").glob("*.sh")):
        lines.append(f"{sha256(f)[:12]}  {f.name}")
    b.add(sec, "/etc/profile.d", "info", b.raw("profile.d.txt", "\n".join(lines)))
    bashrc = r.read("/etc/bash.bashrc") or ""
    b.add(sec, "direnv-hook", "ok" if "direnv hook bash" in bashrc else "missing", "/etc/bash.bashrc")
    rc, out, err = r.run(["testparm", "-s", "--section-name", "dsfxn"])
    if rc == 0:
        b.add(sec, "samba [dsfxn]", "info", b.raw("testparm-dsfxn.txt", out))
        for key in ("nt acl support", "force group", "force create mode", "force directory mode"):
            b.add(sec, f"samba {key}", "ok" if re.search(rf"^\s*{key}\s*=", out, re.MULTILINE) else "missing", "", "closure 1.5")
    else:
        b.add(sec, "samba [dsfxn]", "not-readable", err.strip()[:200])


def s_home_overlay(b, r, ctx):
    sec = "home-overlay"
    home = Path.home()
    overlay = COMMON / "payload" / "extra_home"
    for src in sorted(p for p in overlay.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        rel = src.relative_to(overlay)
        dest = home / rel
        want_mode = 0o755 if (rel.parts[0] == "bin" or (rel.parent.name == "scripts" and rel.suffix == ".py")) else 0o644
        if not dest.exists():
            b.add(sec, f"~/{rel}", "missing", "")
            continue
        mode = stat.S_IMODE(dest.stat().st_mode)
        same = sha256(src) == sha256(dest)
        note = None if mode == want_mode else f"mode {mode:04o}, recipe sets {want_mode:04o}"
        b.add(sec, f"~/{rel}", "ok" if same and not note else "differs",
              "content equal" if same else "content differs", note)
    for rel, dest_rel in HOME_CFG_FILES:
        src, dest = COMMON / rel, home / dest_rel
        if not dest.exists():
            b.add(sec, f"~/{dest_rel}", "missing", f"master {rel}")
            continue
        master, mine = src.read_text(errors="replace"), dest.read_text(errors="replace")
        if master == mine:
            b.add(sec, f"~/{dest_rel}", "ok", stat_line(dest))
        else:
            name = "diff-home_" + dest_rel.replace("/", "_") + ".txt"
            diff = "".join(difflib.unified_diff(master.splitlines(True), mine.splitlines(True),
                                                f"master/{rel}", f"~/{dest_rel}"))
            b.add(sec, f"~/{dest_rel}", "differs", b.raw(name, diff), stat_line(dest))
    m2 = home / ".m2"
    if m2.is_dir():
        extra = sorted(p.name for p in m2.iterdir() if p.is_file() and p.name not in
                       ("settings.xml", "settings-qfree.xml", "settings-tieto.xml"))
        if extra:
            b.add(sec, "~/.m2 extra files", "info", extra)
        repos = sorted(p.name for p in m2.iterdir() if p.is_dir())
        b.add(sec, "~/.m2 repositories", "warn" if repos else "ok",
              [f"{mib(r.du(m2 / n))} {n}" for n in repos], "G-23: on the OS disk")
    tc = home / ".testcontainers.properties"
    b.add(sec, "~/.testcontainers.properties", "ok" if tc.exists() else "missing",
          b.raw("testcontainers.properties", tc.read_text()) if tc.exists() else "", "G-26")


def s_shell(b, r, ctx):
    sec = "shell"
    names = " ".join(ENV_NAMES)
    secret = " ".join(ENV_SECRET_NAMES)
    script = (
        'printf "\\n__PATH__=%s\\n" "$PATH"; '
        f'for v in {names}; do printf "__ENV__%s=%s\\n" "$v" "${{!v-__unset__}}"; done; '
        f'for v in {secret}; do if [ -n "${{!v-}}" ]; then printf "__SEC__%s=set\\n" "$v"; '
        'else printf "__SEC__%s=unset\\n" "$v"; fi; done'
    )
    rc, out, _ = r.login(script)
    path = re.search(r"^__PATH__=(.*)$", out, re.MULTILINE)
    if path:
        entries = path.group(1).split(":")
        dups = sorted({e for e in entries if entries.count(e) > 1})
        b.add(sec, "login-path", "warn" if dups else "ok",
              f"{len(entries)} entries, duplicates: {', '.join(dups) or 'none'}", "G-20")
        local_bin = str(Path.home() / ".local" / "bin")
        b.add(sec, "~/.local/bin on PATH", "ok" if local_bin in entries else "missing", "", "G-20")
        b.raw("login-path.txt", "\n".join(entries))
    else:
        b.add(sec, "login-path", "not-readable", f"bash -lic exited {rc}")
    env = dict(re.findall(r"^__ENV__(\w+)=(.*)$", out, re.MULTILINE))
    b.add(sec, "environment", "info", {k: v for k, v in env.items() if v != "__unset__"})
    for k, v in re.findall(r"^__SEC__(\w+)=(\w+)$", out, re.MULTILINE):
        # The check name must not end in the variable name: "TOKEN: x" reads as a secret to mask().
        b.add(sec, f"{k} (presence)", "info", "present" if v == "set" else "absent", "value not recorded")
    skel, mine = r.read("/etc/skel/.bashrc") or "", r.read(Path.home() / ".bashrc") or ""
    added = [l[1:] for l in difflib.unified_diff(skel.splitlines(), mine.splitlines(), lineterm="", n=0)
             if l.startswith("+") and not l.startswith("+++")]
    b.add(sec, "~/.bashrc hand lines", "differs" if added else "ok",
          f"{len(added)} lines beyond the skeleton", b.raw("bashrc-added-lines.txt", "\n".join(added)))


def s_data_disk(b, r, ctx):
    sec = "data-disk"
    rc, out, _ = r.run(["/usr/local/bin/data-disk", "status"], sudo=True)
    if rc != 0 or not out:
        rc, out, _ = r.run(["/usr/local/bin/data-disk", "status"])
    state = re.search(r"^\s*state\s+(\S+)", out, re.MULTILINE)
    b.add(sec, "state", "info" if state else "not-readable",
          state.group(1) if state else out.strip()[:200], b.raw("data-disk-status.txt", out))
    ctx["unlocked"] = bool(state and state.group(1) == "unlocked")
    rc, out, err = r.run(["cryptsetup", "status", "dsfxn_data"], sudo=True)
    if rc == 0:
        flags = re.search(r"^\s*flags:\s*(.*)$", out, re.MULTILINE)
        # D5: no discards. Workstation offers none, so the flag only shows the
        # host which blocks are free. A mapper opened before 2.6.2 keeps it.
        on = bool(flags and "discards" in flags.group(1))
        b.add(sec, "luks-discards", "warn" if on else "ok",
              flags.group(1).strip() if flags else "no flags (discards off)", "G-35, D5")
    else:
        b.add(sec, "luks-discards", "not-readable", (err or out).strip()[:200])
    _, out, _ = r.run(["systemctl", "is-enabled", "fstrim.timer"])
    b.add(sec, "fstrim.timer", "info", out.strip() or "unknown", "G-35")
    if not ctx["unlocked"]:
        return
    for entry in sorted(DATA_ROOT.iterdir(), key=lambda p: p.name):
        line = stat_line(entry)
        note = None
        if entry.name == "podman-storage" and line.startswith("2"):
            note = "setgid inherited from the data root (G-27)"
        b.add(sec, f"layout {entry.name}", "warn" if note else "info", line, note)
    has_wd, has_w = (DATA_ROOT / "work-data").exists(), (DATA_ROOT / "work").exists()
    b.add(sec, "work-area", "ok" if has_wd and not has_w else "differs",
          f"work-data {'present' if has_wd else 'absent'}, work {'present' if has_w else 'absent'}", "G-22, D2")


def s_node_local(b, r, ctx):
    sec = "node-local"
    if not ctx.get("unlocked"):
        b.add(sec, "skipped", "not-readable", "data disk not unlocked")
        return
    for entry in sorted(DATA_ROOT.iterdir(), key=lambda p: p.name):
        if entry.name in ("share", "lost+found"):
            continue
        b.add(sec, f"du {entry.name}", "info", gib(r.du(entry, sudo=True)))
    b.add(sec, "du share/.stversions", "info", gib(r.du(SHARE / ".stversions", sudo=True)))
    b.add(sec, "du share", "info", gib(r.du(SHARE, sudo=True)))
    for wname in ("work-data", "work"):
        wdir = DATA_ROOT / wname
        if wdir.is_dir():
            rows = sorted(((r.du(c, sudo=True) or 0, c.name) for c in wdir.iterdir()), reverse=True)
            b.add(sec, f"{wname} entries", "info", f"{len(rows)} entries",
                  b.raw(f"{wname}-sizes.txt", "\n".join(f"{mib(n):>10}  {name}" for n, name in rows)))
    rc, out, err = r.run(["podman", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.Size}}"])
    b.add(sec, "podman images", "info" if rc == 0 else "not-readable",
          f"{len(out.splitlines())} images" if rc == 0 else err.strip()[:200],
          b.raw("podman-images.txt", out) if rc == 0 else None)
    rc, out, err = r.run(["podman", "volume", "ls", "--format", "{{.Name}}\t{{.Mountpoint}}"])
    if rc == 0:
        rows = []
        for line in out.splitlines():
            name, _, mp = line.partition("\t")
            rows.append(f"{gib(r.du(mp, sudo=True)):>12}  {name}")
        b.add(sec, "podman volumes", "info", f"{len(rows)} volumes", b.raw("podman-volumes.txt", "\n".join(rows)))
    else:
        b.add(sec, "podman volumes", "not-readable", err.strip()[:200])


def s_podman(b, r, ctx):
    sec = "podman"
    rc, out, err = r.run(["podman", "info", "--format", "json"])
    if rc == 0:
        info = json.loads(out)
        store = info.get("store", {})
        b.add(sec, "version", "info", info.get("version", {}).get("Version"))
        b.add(sec, "graphroot", "ok" if str(store.get("graphRoot", "")).startswith(str(DATA_ROOT)) else "differs",
              store.get("graphRoot"))
        b.add(sec, "rootless", "info", info.get("host", {}).get("security", {}).get("rootless"))
    else:
        b.add(sec, "podman info", "error", err.strip()[:300])
    _, out, _ = r.run(["systemctl", "--user", "is-active", "podman.socket"])
    b.add(sec, "podman.socket", "ok" if out.strip() == "active" else "differs", out.strip() or "unknown", "G-26")
    _, out, _ = r.run(["loginctl", "show-user", os.environ.get("USER", "kymf"), "-p", "Linger", "--value"])
    b.add(sec, "linger", "ok" if out.strip() == "yes" else "differs", out.strip() or "unknown", "G-26")
    found = []
    candidates = [Path("/etc/containers/registries.conf"), Path.home() / ".config/containers/registries.conf"]
    for d in (Path("/etc/containers/registries.conf.d"), Path.home() / ".config/containers/registries.conf.d"):
        if d.is_dir():
            candidates += sorted(d.glob("*.conf"))
    for f in candidates:
        for line in (r.read(f) or "").splitlines():
            if re.match(r"\s*(unqualified-search-registries|short-name-mode)\s*=", line):
                found.append(f"{f}: {line.strip()}")
    b.add(sec, "short-names", "ok" if any("unqualified-search-registries" in l for l in found) else "missing",
          found or "no unqualified-search-registries", "G-26")


def _sync_config(r):
    text = r.read(SYNC_CONFIG, sudo=True)
    if text is None:
        return None
    root = ET.fromstring(text)
    gui = root.find("gui")
    cfg = {
        "apikey": (gui.findtext("apikey") or "") if gui is not None else "",
        "address": (gui.findtext("address") or "127.0.0.1:8384") if gui is not None else "127.0.0.1:8384",
        "tls": gui is not None and gui.get("tls") == "true",
        "folders": [], "devices": [],
    }
    for f in root.findall("folder"):
        cfg["folders"].append({"id": f.get("id"), "type": f.get("type"), "path": f.get("path")})
    for d in root.findall("device"):
        cfg["devices"].append({"id": d.get("id"), "name": d.get("name"),
                               "introducer": d.get("introducer")})
    return cfg


def s_syncthing(b, r, ctx):
    sec = "syncthing"
    _, out, _ = r.run(["/usr/local/bin/sync-node", "status"], sudo=True)
    b.add(sec, "sync-node status", "info", b.raw("sync-node-status.txt", out))
    try:
        cfg = _sync_config(r)
    except ET.ParseError as e:
        b.add(sec, "config", "error", f"config.xml does not parse: {e}")
        return
    if cfg is None:
        b.add(sec, "config", "not-readable", str(SYNC_CONFIG))
        return
    host, _, port = cfg["address"].rpartition(":")
    if host in ("0.0.0.0", "[::]", ""):
        host = "127.0.0.1"
    base = f"{'https' if cfg['tls'] else 'http'}://{host}:{port}"
    b.add(sec, "gui-address", "ok" if cfg["address"].startswith("0.0.0.0") else "differs",
          cfg["address"], "closure 1.6.3")
    tls_ctx = ssl._create_unverified_context() if cfg["tls"] else None

    def get(path):
        req = urllib.request.Request(base + path, headers={"X-API-Key": cfg["apikey"]})
        with urllib.request.urlopen(req, timeout=15, context=tls_ctx) as resp:
            return json.loads(resp.read().decode())

    def save(name, data):
        return b.raw(name, json.dumps(data, indent=1, sort_keys=True))

    try:
        ver = get("/rest/system/version")
    except Exception as e:  # noqa: BLE001 - any failure means the API is unreachable
        b.add(sec, "api", "not-readable", f"{base}: {e}")
        return
    b.add(sec, "version", "info", ver.get("version"))
    devices = {d["id"]: d["name"] for d in cfg["devices"]}
    hub = next((d for d in cfg["devices"] if d.get("introducer") == "true"), None)
    conns = get("/rest/system/connections").get("connections", {})
    save("connections.json", {devices.get(k, k): {"connected": v.get("connected"),
                                                   "clientVersion": v.get("clientVersion"),
                                                   "type": v.get("type")} for k, v in conns.items()})
    if hub:
        hc = conns.get(hub["id"], {})
        b.add(sec, "hub-connected", "ok" if hc.get("connected") else "warn",
              f"{hub['name']}: {'connected' if hc.get('connected') else 'not connected'}, "
              f"{hc.get('clientVersion', '?')}")
    for folder in cfg["folders"]:
        fid = folder["id"]
        st = get(f"/rest/db/status?folder={fid}")
        save(f"db-status-{fid}.json", st)
        need = (st.get("needFiles", 0), st.get("needDirectories", 0), st.get("needDeletes", 0), st.get("needBytes", 0))
        b.add(sec, f"{fid} state", "ok" if st.get("state") == "idle" else "warn", st.get("state"))
        b.add(sec, f"{fid} pull-errors", "ok" if not st.get("pullErrors") else "warn", st.get("pullErrors"))
        b.add(sec, f"{fid} need", "ok" if not any(need) else "warn",
              f"files {need[0]}, dirs {need[1]}, deletes {need[2]}, bytes {need[3]}")
        b.add(sec, f"{fid} local-vs-global", "info",
              f"local {st.get('localFiles')} files {gib(st.get('localBytes'))}, "
              f"global {st.get('globalFiles')} files {gib(st.get('globalBytes'))}")
        if st.get("receiveOnlyTotalItems"):
            b.add(sec, f"{fid} receive-only changes", "warn", st.get("receiveOnlyTotalItems"))
        errs = get(f"/rest/folder/errors?folder={fid}").get("errors") or []
        causes = sorted({re.sub(r"/srv/dsfxn/\S*", "<path>", e.get("error", ""))[:80] for e in errs})
        b.add(sec, f"{fid} folder-errors", "ok" if not errs else "warn",
              f"{len(errs)}" + (f"; causes: {' | '.join(causes[:3])}" if errs else ""),
              save(f"folder-errors-{fid}.json", errs) if errs else None)
        fc = get(f"/rest/config/folders/{fid}")
        save(f"config-folder-{fid}.json", fc)
        b.add(sec, f"{fid} type", "info", fc.get("type"))
        b.add(sec, f"{fid} marker", "ok" if fc.get("markerName") == ".dsfxn-share-marker" else "differs",
              fc.get("markerName"), "read from the daemon")
        b.add(sec, f"{fid} versioning", "info", (fc.get("versioning") or {}).get("type") or "none")
        for dev_id, name in devices.items():
            try:
                comp = get(f"/rest/db/completion?folder={fid}&device={dev_id}")
            except Exception as e:  # noqa: BLE001
                b.add(sec, f"{fid} completion {name}", "not-readable", str(e)[:200])
                continue
            if comp.get("remoteState") == "unknown" and dev_id in conns and not conns[dev_id].get("connected"):
                # Hub-and-spoke: a guest never connects to the other guests, so it
                # has no view of their state. 0% here means "no data", not "empty".
                b.add(sec, f"{fid} completion {name}", "info", "no direct connection; see the hub")
                continue
            status = "ok" if comp.get("completion", 0) >= 100 and not comp.get("needItems") else "info"
            if hub and dev_id == hub["id"] and status != "ok":
                status = "warn"
            b.add(sec, f"{fid} completion {name}", status,
                  f"{comp.get('completion', 0):.2f}%, need items {comp.get('needItems')}, "
                  f"need deletes {comp.get('needDeletes')}, remote state {comp.get('remoteState')}")
        ign = get(f"/rest/db/ignores?folder={fid}")
        b.add(sec, f"{fid} .stignore", "info", save(f"ignores-{fid}.json", ign))
        lines = ign.get("ignore") or []
        b.add(sec, f"{fid} ignore-include", "ok" if "#include .stglobalignore" in lines else "differs",
              lines[:3], "closure 4.6")
    glob_ign = r.read(SHARE / ".stglobalignore", sudo=True)
    b.add(sec, ".stglobalignore", "ok" if glob_ign else "missing",
          b.raw("stglobalignore.txt", glob_ign) if glob_ign else "")


def _ssh_g(r, alias):
    _, out, _ = r.run(["ssh", "-G", alias])
    vals = {}
    for line in out.splitlines():
        key, _, val = line.partition(" ")
        if key in SSH_FIELDS:
            vals.setdefault(key, []).append(val)
    return {k: v if len(v) > 1 else v[0] for k, v in vals.items()}


def _key_fingerprint(r, path):
    rc, out, _ = r.run(["ssh-keygen", "-l", "-f", str(path)], timeout=10)
    return out.strip() if rc == 0 else "no fingerprint without a passphrase"


def s_ssh(b, r, ctx):
    sec = "ssh"
    for alias in SSH_ALIASES:
        vals = _ssh_g(r, alias)
        note = None
        status = "info"
        if "cosng" in alias:
            if vals.get("identitiesonly") != "yes" or vals.get("forwardagent") != "no":
                status, note = "warn", "cosng needs identitiesonly yes and forwardagent no (G-10)"
            else:
                status = "ok"
        b.add(sec, f"ssh -G {alias}", status, vals, note)
    home = Path.home()
    rows = []
    for d in (home / ".ssh", home / ".ssh" / "keys"):
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if not f.is_file():
                continue
            line = f"{stat_line(f)}  {f.relative_to(home)}"
            head = f.read_bytes()[:60] if os.access(f, os.R_OK) else b""
            if b"PRIVATE KEY" in head:
                line += f"  private  {_key_fingerprint(r, f)}"
            rows.append(line)
    b.add(sec, "~/.ssh files", "info", b.raw("ssh-files.txt", "\n".join(rows)))
    keys_dir = home / ".ssh" / "keys"
    b.add(sec, "~/.ssh/keys", "ok" if keys_dir.is_dir() else "missing", "", "closure 1.4")
    sync_script = (COMMON / "payload" / "extra_home" / "bin" / "ssh-keys-sync").read_text()
    # Each entry is a share path with an optional ":NAME" for the copy.
    share_keys = re.findall(r'^\s*"([^":]+/security-keys/[^":]+)(?::[^"]*)?"', sync_script,
                            re.MULTILINE) + list(EXTRA_SHARE_KEYS)
    if ctx.get("unlocked"):
        for k in share_keys:
            p = SHARE / k
            if p.exists():
                mode = stat_line(p)
                ok = mode.startswith("0640")
                b.add(sec, f"share key {Path(k).name}", "ok" if ok else "differs", mode, "share copies are 0640")
            else:
                b.add(sec, f"share key {Path(k).name}", "missing", k)
    agent = home / ".ssh" / "agent"
    if agent.is_dir():
        socks = list(agent.iterdir())
        now = dt.datetime.now().timestamp()
        stale = [s for s in socks if now - s.lstat().st_mtime > 86400]
        b.add(sec, "forwarded-agent sockets", "warn" if stale else "info",
              f"{len(socks)} sockets, {len(stale)} older than a day", "G-15")
    for tree in REPO_TREES:
        root = REPOS_DIR / tree
        repo = next((p for p in sorted(root.iterdir()) if (p / ".git").exists()), None) if root.is_dir() else None
        if repo is None:
            b.add(sec, f"git identity {tree}", "not-readable", "no repository found")
            continue
        _, out, _ = r.run(["git", "-C", str(repo), "config", "user.email"])
        email = out.strip()
        want = IDENTITY_DOMAINS.get(tree)
        if not email:
            status = "missing"
        elif want and not email.lower().endswith("@" + want):
            status = "differs"
        else:
            status = "ok"
        b.add(sec, f"git identity {tree}", status, email, f"{repo.name}, expect @{want}" if want else repo.name)
    tb = REPOS_DIR / "gh-tb"
    if tb.is_dir():
        if not shutil.which("direnv"):
            b.add(sec, "gh-tb MAVEN_ARGS", "missing", "direnv is not installed", "direnv")
        else:
            rc, out, err = r.login(f"cd {tb} && direnv exec {tb} printenv MAVEN_ARGS", timeout=60)
            # bash -i on a pipe prints job-control warnings: keep only the real error.
            err_lines = [ln for ln in err.splitlines()
                         if ln.strip() and "job control" not in ln and "terminal process group" not in ln]
            b.add(sec, "gh-tb MAVEN_ARGS", "ok" if "settings-tieto.xml" in out else "differs",
                  out.strip().splitlines()[-1] if out.strip() else "\n".join(err_lines)[-200:], "direnv")
    if ctx.get("network"):
        for alias in ("github-dsfxn", "github-qf", "github-tb"):
            rc, out, err = r.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias], timeout=30)
            msg = (err or out).strip().splitlines()
            ok = any("successfully authenticated" in m for m in msg)
            b.add(sec, f"ssh -T {alias}", "ok" if ok else "warn", msg[-1] if msg else f"exit {rc}")


def s_toolchain(b, r, ctx):
    sec = "toolchain"
    parts = []
    for name, cmd in TOOLS:
        parts.append(
            f'p=$(command -v {name} 2>/dev/null); if [ -n "$p" ]; then '
            f'v=$({cmd} 2>/dev/null | head -1); printf "__TOOL__{name}\\t%s\\t%s\\n" "$p" "$v"; '
            f'else printf "__TOOL__{name}\\t\\t\\n"; fi')
    _, out, _ = r.login("; ".join(parts), timeout=180)
    for name, path, ver in re.findall(r"^__TOOL__([\w-]+)\t([^\t]*)\t(.*)$", out, re.MULTILINE):
        if path:
            b.add(sec, name, "info", f"{ver.strip() or '-'}  ({path})")
        elif name in OPTIONAL_TOOLS:
            b.add(sec, name, "info", OPTIONAL_TOOLS[name])
        else:
            b.add(sec, name, "missing", "")
    browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache" / "ms-playwright")
    p = Path(browsers)
    b.add(sec, "playwright-browsers", "info",
          f"{browsers}: {', '.join(sorted(c.name for c in p.iterdir()))}" if p.is_dir() else "none")
    sys_libs = Path.home() / ".cache" / "ms-playwright-syslibs"
    if sys_libs.exists():
        b.add(sec, "playwright-syslibs workaround", "warn", str(sys_libs), "G-25")


def s_samba(b, r, ctx):
    sec = "samba"
    rc, out, err = r.run(["smbstatus", "--json"], sudo=True)
    if rc == 0:
        try:
            st = json.loads(out)
            b.add(sec, "sessions", "info", len(st.get("sessions") or {}))
            b.add(sec, "open-files", "info", len(st.get("open_files") or {}))
        except ValueError:
            b.add(sec, "smbstatus", "error", "output is not JSON")
    else:
        b.add(sec, "smbstatus", "not-readable", err.strip()[:200])
    rc, out, _ = r.run(["pdbedit", "-L"], sudo=True)
    if rc == 0:
        users = [l.split(":")[0] for l in out.splitlines() if l]
        b.add(sec, "smb users", "ok" if users else "missing", users)
    else:
        b.add(sec, "smb users", "not-readable", "")


def s_network(b, r, ctx):
    sec = "network"
    _, out, _ = r.run(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    b.add(sec, "ipv4", "info", [l.split()[1] + " " + l.split()[3] for l in out.splitlines() if len(l.split()) > 3])
    if ctx.get("network"):
        try:
            addr = socket.gethostbyname("sync.disfix.net")
            b.add(sec, "sync.disfix.net", "info", addr)
            with socket.create_connection((addr, 22000), timeout=5):
                b.add(sec, "hub port 22000", "ok", "reachable")
        except OSError as e:
            b.add(sec, "hub port 22000", "warn", str(e))


def _load_share_scan():
    """guest/share_scan.py, loaded by path: the tests load this file by path
    too, so the guest directory need not be on sys.path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("share_scan", HERE.parent / "share_scan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The gap or closure-plan step each share check relates to (G-02). Group and
# ACLs are local, so a fresh data disk clears them. Mode bits replicate, so
# their faults come back from the hub unless one node repairs them first.
_LOCAL = "G-02: local, a fresh data disk clears it"
_MODES = "G-02: replicates; sudo sync-node normalise on one node before the refresh"
SHARE_NOTES = {
    "wrong_group": _LOCAL, "dirs_not_2770": _MODES, "files_no_group_read": _MODES,
    "files_no_group_rw": _MODES, "keys_no_group_read": _MODES,
    "keys_world_access": "G-02, closure 4.1: keys to 0640 after the last refresh",
    "world_writable": "G-45", "exec_mismatch": "G-02, closure 4.5",
    "acl": _LOCAL + "; closure 1.5", "subuid_owner": _LOCAL,
}


def s_share(b, r, ctx):
    """The permission model of the share (share_scan.py). Runs as the named
    user, never through sudo: the scan is code from the group-writable share.
    A directory the user cannot list shows under 'unreadable'."""
    sec = "share"
    if not ctx.get("unlocked"):
        b.add(sec, "skipped", "not-readable", "data disk not unlocked")
        return
    import grp
    try:
        gid = grp.getgrnam("dsfxn").gr_gid
    except KeyError:
        b.add(sec, "group dsfxn", "missing", "no such group")
        return
    ss = _load_share_scan()
    res = ss.scan(str(SHARE), gid)
    t = res["totals"]
    b.add(sec, "scan", "info",
          f"{t['dirs']} directories, {t['files']} files, {t['symlinks']} symlinks in {res['elapsed_s']} s, "
          f"as uid {res['uid']}", b.raw("share-scan.txt", "\n".join(ss.report_lines(res))))
    for name, _ in ss.CHECKS:
        n = res["faults"][name]["count"]
        b.add(sec, name, "ok" if n == 0 else "warn", n, SHARE_NOTES.get(name))
    b.add(sec, "key modes", "info", res["key_modes"] or "no keys")


SECTIONS = {
    "build": s_build, "hardware": s_hardware, "os-disk": s_os_disk, "packages": s_packages,
    "installed-files": s_installed_files, "home-overlay": s_home_overlay, "shell": s_shell,
    "data-disk": s_data_disk, "node-local": s_node_local, "podman": s_podman,
    "syncthing": s_syncthing, "ssh": s_ssh, "toolchain": s_toolchain, "samba": s_samba,
    "network": s_network,
}
# Run only when named: --share, or --sections share.
OPTIONAL_SECTIONS = {"share": s_share}


# -- output ----------------------------------------------------------------------
def write_summary(b, meta):
    order = {"warn": 0, "differs": 1, "missing": 2, "error": 3, "not-readable": 4, "ok": 5, "info": 6}
    counts = {s: sum(1 for i in b.items if i["status"] == s) for s in STATUSES}
    lines = [f"Assessment bundle: {meta['host']} {meta['collected_at']}",
             f"Collector {meta.get('collector_id', COLLECTOR_ID)}",
             f"Schema {meta.get('schema', SCHEMA)}, master {meta['master']}, options {meta['options']}",
             "Counts: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v), ""]
    lines.append("== Needs attention")
    for i in sorted(b.items, key=lambda i: (order[i["status"]], i["section"])):
        if order[i["status"]] > 4:
            continue
        lines.append(_fmt(i))
    lines += ["", "== All checks"]
    section = None
    for i in b.items:
        if i["section"] != section:
            section = i["section"]
            lines.append(f"-- {section}")
        lines.append(_fmt(i))
    (b.out / "collect.txt").write_text(mask("\n".join(lines) + "\n"), encoding="utf-8")


def _fmt(i):
    val = i["value"]
    if isinstance(val, (list, dict)):
        val = json.dumps(val, sort_keys=True)
    note = f"  [{i['note']}]" if i.get("note") else ""
    return f"{i['status']:>12}  {i['section']}/{i['check']}: {val}{note}"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only assessment collector for a tech-vm guest.")
    ap.add_argument("--network", action="store_true", help="also run network probes (GitHub ssh -T, hub port)")
    ap.add_argument("--out", help="bundle directory (default: <assessments>/<yyyymmdd>/<host>)")
    ap.add_argument("--sections", help="comma list, default all: " + ",".join(SECTIONS)
                    + "; optional: " + ",".join(OPTIONAL_SECTIONS))
    ap.add_argument("--share", action="store_true",
                    help="also scan the share's permission model (share_scan.py, seconds)")
    ap.add_argument("--no-sudo", action="store_true", help="never call sudo; root-only facts read not-readable")
    args = ap.parse_args(argv)
    sections = {**SECTIONS, **OPTIONAL_SECTIONS}

    if not COMMON.is_dir():
        sys.exit(f"collect-guest: not inside a tech-vm checkout: {COMMON} is missing")
    host = socket.gethostname()
    now = dt.datetime.now(dt.UTC)
    if args.out:
        out = Path(args.out)
    else:
        base = DEFAULT_OUT_BASE if DEFAULT_OUT_BASE.parent.is_dir() else Path.cwd() / "assessments"
        out = base / now.strftime("%Y%m%d") / host
    if out.exists() and any(out.iterdir()):
        out = out.with_name(out.name + now.strftime("-%H%M%S"))
    names = args.sections.split(",") if args.sections else list(SECTIONS)
    if args.share and "share" not in names:
        names.append("share")
    unknown = [n for n in names if n not in sections]
    if unknown:
        sys.exit(f"collect-guest: unknown section(s): {', '.join(unknown)}")
    # data-disk sets ctx['unlocked'], which node-local, ssh and share read.
    if any(n in names for n in ("node-local", "ssh", "share")) and "data-disk" not in names:
        names.insert(0, "data-disk")

    old_umask = os.umask(0o002)
    try:
        b = Bundle(out)
        r = Runner(use_sudo=not args.no_sudo)
        ctx = {"network": args.network}
        print(f"==> {COLLECTOR_ID}")
        print(f"==> Collecting {len(names)} section(s) into {out}")
        for name in names:
            print(f"    {name}", flush=True)
            try:
                sections[name](b, r, ctx)
            except Exception as e:  # noqa: BLE001 - one failed section must not lose the rest
                b.add(name, "collector-error", "error", f"{type(e).__name__}: {e}")
        _, head, _ = r.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"])
        meta = {
            "schema": SCHEMA, "host": host, "collected_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "collector": str(HERE), "collector_version": COLLECTOR_VERSION, "collector_sha256": SELF_SHA,
            "master": f"{head.strip()} recipe {ctx.get('master_version', '?')}",
            "options": {"network": args.network, "sections": names, "sudo": r.sudo_ok()},
        }
        (out / "collect.json").write_text(json.dumps({**meta, "items": b.items}, indent=1, default=str) + "\n",
                                          encoding="utf-8")
        write_summary(b, meta)
        hits = secret_scan(out)
    finally:
        os.umask(old_umask)
    counts = {s: sum(1 for i in b.items if i["status"] == s) for s in STATUSES}
    print("==> " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
    if hits:
        print("    WARNING: the secret scan redacted lines in:", file=sys.stderr)
        for f, n in hits:
            print(f"      {f}:{n}", file=sys.stderr)
    print(f"==> Summary: {out / 'collect.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
