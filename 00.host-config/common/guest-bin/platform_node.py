#!/usr/bin/env python3
"""platform_node.py - shared library for the platform guest commands.

One home for the conventions that data-disk, sync-node, make-manifest.py and
guest-firstboot.sh share: /etc/platform.env, the seven-state disk vocabulary and
its classifier, marker-name and folder-id resolution, and the template
placeholder scanner. Installed beside the commands in /usr/local/bin, staged
under /opt/vm-init for make-manifest.py. Design:
capability.encrypted-datadisk.md, capability.data-synchronisation.md.

Also a small CLI so bash callers share the code instead of duplicating it:

  platform_node.py data-device
  platform_node.py state --device /dev/sdb --partition /dev/sdb1 \\
      --mapper /dev/mapper/dsfxn_data --mount /srv/dsfxn
  platform_node.py marker-name [--config PATH] [--template PATH]

The refresh tooling of sync-node (verify, identity export and import,
folder-type) keeps its decisions here as pure functions, so the tests run
without a VM, a daemon or root. Procedure: vm-gaps-2, 03.procedure.vm-total-refresh.md.
"""

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr

PLATFORM_ENV_PATH = "/etc/platform.env"

# The seven-state disk vocabulary, in classifier test order.
STATES = ("absent", "unlocked", "opened", "occupied", "uninitialised",
          "unknown", "locked")

# The data disk is the disk in VMware slot scsi0:1, found by its udev path
# rather than its kernel name. create-vm-instance.py writes the core disk to
# scsi0:0 and the data disk to scsi0:1, and the autoinstall matches the core
# disk by the same rule (`id_path: "*-scsi-0:0:0:0"`). The glob leaves out the
# PCI address, which depends on the virtual hardware. One SCSI controller only:
# a second one has its own target 1, and the match becomes ambiguous.
DATA_DISK_BY_PATH = "/dev/disk/by-path/*-scsi-0:0:1:0"

# Fallbacks only; the live values come from the rendered config or template.
MARKER_NAME_DEFAULT = ".dsfxn-share-marker"
FOLDER_ID_DEFAULT = "dsfxn-share"
SYNC_TEMPLATE_PATH = "/etc/syncthing/node-config.xml.template"


class PlatformEnvError(RuntimeError):
    """Raised when /etc/platform.env is missing or unreadable - fatal for
    every consumer, because all platform identity derives from it."""


def load_platform_env(path=PLATFORM_ENV_PATH):
    """Parse the plain KEY=value file written by guest-install.sh."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise PlatformEnvError(f"{path} missing or unreadable") from exc
    env = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


def derived(env):
    """The derived platform values, with the same fallbacks the bash consumers
    used, in one place."""
    namespace = env["PLATFORM_NAMESPACE"]
    data_root = env["PLATFORM_DATA_ROOT"]
    return {
        "namespace": namespace,
        "data_root": data_root,
        "share": env.get("PLATFORM_DATA_SHARE") or f"{data_root}/share",
        "state_dir": env.get("PLATFORM_DATA_STATE") or f"{data_root}/.platform",
        "podman_storage": f"{data_root}/podman-storage",
        # Node-local container and build output, off Syncthing (D2, G-22).
        "work": f"{data_root}/work-data",
        # The 2.5.0 name. data-disk removes it when empty.
        "work_old": f"{data_root}/work",
        "core_user": env["PLATFORM_CORE_USER"],
        "sync_user": env.get("PLATFORM_SYNC_USER") or "stsync",
        "named_user": env.get("PLATFORM_NAMED_USER") or "kymf",
        "luks_name": f"{namespace}_data",
    }


# -- Data disk device ------------------------------------------------------

class DataDeviceError(RuntimeError):
    """More than one disk answers to the data slot."""


def data_device(pattern=DATA_DISK_BY_PATH):
    """Kernel name of the disk in the data slot, e.g. /dev/sdb. With the slot
    empty, the pattern itself: no block device has that name, so every caller
    classifies the disk `absent` without a special case."""
    hits = sorted(glob.glob(pattern))
    if len(hits) > 1:
        raise DataDeviceError(
            f"{len(hits)} disks match {pattern}: " + ", ".join(hits))
    if not hits:
        return pattern
    return os.path.realpath(hits[0])


def partition_of(device):
    """First partition of a disk: sdb -> sdb1, nvme0n1 -> nvme0n1p1."""
    return f"{device}p1" if device[-1:].isdigit() else f"{device}1"


# -- Disk state ------------------------------------------------------------

class DiskProbes:
    """The questions the classifier asks, isolated so tests can fake them."""

    def is_block_device(self, path):
        try:
            return stat.S_ISBLK(os.stat(path).st_mode)
        except OSError:
            return False

    def is_readable(self, path):
        return os.access(path, os.R_OK)

    def is_mounted(self, mountpoint):
        return subprocess.run(
            ["findmnt", "-rn", "--mountpoint", mountpoint],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0

    def is_luks(self, partition):
        return subprocess.run(
            ["cryptsetup", "isLuks", partition],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0

    def mounts_on(self, device):
        """Mountpoints (swap shows as [SWAP]) on the device and everything
        under it. lsblk reads sysfs, so this needs no root."""
        result = subprocess.run(
            ["lsblk", "-J", "-p", "-o", "NAME,MOUNTPOINTS", device],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            return []
        try:
            tree = json.loads(result.stdout).get("blockdevices", [])
        except ValueError:
            return []
        found = []

        def walk(nodes):
            for node in nodes:
                for point in node.get("mountpoints") or []:
                    if point:
                        found.append(f"{node['name']} on {point}")
                walk(node.get("children") or [])

        walk(tree)
        return found


def disk_state(device, partition, mapper, mount, probes=None):
    """One word for the whole disk. Observable states first (mounted/open are
    true whatever the header says and readable by anyone); only then the
    header. `unknown` when it cannot be read - never a guess, because "no
    header" invites init, which reformats."""
    p = probes or DiskProbes()
    if not p.is_block_device(device):
        return "absent"
    if p.is_mounted(mount):
        return "unlocked"
    if p.is_block_device(mapper):
        return "opened"
    # Something else is mounted from it: the root or EFI filesystem when the
    # installer chose this disk, or swap. Not a data disk, and never one to
    # call uninitialised, because that state invites init.
    if p.mounts_on(device):
        return "occupied"
    if not p.is_block_device(partition):
        return "uninitialised"
    if not p.is_readable(partition):
        return "unknown"
    if p.is_luks(partition):
        return "locked"
    return "uninitialised"


# -- Template and config reading --------------------------------------------

_XML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def strip_xml_comments(text):
    return _XML_COMMENT_RE.sub("", text)


def pending_tokens(text, prefix):
    """Sorted unique placeholder tokens still standing outside XML comments.
    Comments name the tokens freely, so they are stripped first."""
    return sorted(set(re.findall(prefix + r"[A-Z0-9_]*",
                                 strip_xml_comments(text))))


def scan_template(path):
    """(autofill, manual) token lists for a template file."""
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    return pending_tokens(text, "AUTOFILL_"), pending_tokens(text, "MANUALLY_FIX_")


def first_element_text(path, xpath):
    """Text of the first matching element, or None when the file is absent,
    unreadable or malformed. Element-based on purpose: a markerName written as
    an attribute is accepted and ignored by Syncthing, and must be ignored
    here too."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    node = root.find(xpath)
    if node is None or node.text is None:
        return None
    return node.text.strip() or None


def marker_name_configured(config_path=None, template_path=SYNC_TEMPLATE_PATH):
    """The marker name the files say: rendered config first, then the
    template, then the default. Not authoritative - the daemon readback is -
    but correct for callers that cannot ask the daemon."""
    for path in (config_path, template_path):
        if not path:
            continue
        name = first_element_text(path, ".//markerName")
        if name:
            return name
    return MARKER_NAME_DEFAULT


def folder_id(config_path=None, template_path=SYNC_TEMPLATE_PATH):
    """The folder id from the config, else the template, skipping placeholder
    values (an unfilled template answers with its own placeholder, which is
    not an id), else the last-resort default."""
    for path in (config_path, template_path):
        if not path:
            continue
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        node = root.find(".//folder[@id]")
        if node is None:
            continue
        value = (node.get("id") or "").strip()
        if value and not value.startswith(("MANUALLY_FIX_", "AUTOFILL_")):
            return value
    return FOLDER_ID_DEFAULT


# -- Share permission model ---------------------------------------------------

# The share's model: every entry group dsfxn, directories 2775, files group
# read-write. Tools that set modes themselves (cp -a, rsync -a, tar -x, mkstemp,
# pytest, a build that moves a tree in from /tmp) break it, and Syncthing then
# replicates the broken mode to every Linux node, where stsync owns the copy and
# the named user is locked out. Design: capability.data-synchronisation.md,
# "Keeping the model: sync-node normalise".

SHARE_FAULTS = (
    "wrong_group",          # not a symlink, group is not the platform group
    "dirs_not_2770",        # directory without g+rwxs
    "files_no_group_rw",    # regular file without g+rw (git objects, keys excepted)
    "files_no_group_read",  # regular file without g+r (keys excepted): cannot sync
    "keys_no_group_read",   # private key without g+r: unreadable on other nodes
)


def is_key_path(path):
    """Private keys are 0640 by rule: group-readable, never group-writable, so
    the normaliser leaves their write bit alone."""
    return "/security-keys/" in path or path.endswith(".key")


def is_git_object(path):
    """Git writes objects 0444 on purpose."""
    return "/.git/objects/" in path


def scan_share_modes(share, gid, skip_top=(".stversions",)):
    """One walk of the share, returning {fault: [path, ...]} for SHARE_FAULTS.
    Symlinks are never followed and never mode-checked: a chmod through one
    acts on its target. skip_top names top-level entries left out, by default
    the versioner's tree, which Syncthing owns."""
    faults = {name: [] for name in SHARE_FAULTS}
    for top, dirs, files in os.walk(share, topdown=True, followlinks=False):
        if top == share:
            dirs[:] = [d for d in dirs if d not in skip_top]
            files = [f for f in files if f not in skip_top]
        for name in dirs + files:
            path = os.path.join(top, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if st.st_gid != gid:
                faults["wrong_group"].append(path)
            mode = st.st_mode
            if stat.S_ISDIR(mode):
                if mode & 0o2070 != 0o2070:
                    faults["dirs_not_2770"].append(path)
            elif stat.S_ISREG(mode):
                key = is_key_path(path)
                if key:
                    if not mode & 0o040:
                        faults["keys_no_group_read"].append(path)
                    continue
                if not mode & 0o040:
                    faults["files_no_group_read"].append(path)
                if mode & 0o060 != 0o060 and not is_git_object(path):
                    faults["files_no_group_rw"].append(path)
    return faults


# -- Syncthing device IDs -----------------------------------------------------

_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _luhn_base32(text):
    """Syncthing's check character for one 13-character group."""
    factor, total = 1, 0
    for char in text:
        addend = factor * _B32.index(char)
        factor = 1 if factor == 2 else 2
        total += addend // 32 + addend % 32
    return _B32[(32 - total % 32) % 32]


def device_id_from_cert(pem_text):
    """The device ID of a Syncthing certificate: SHA-256 of the DER form, in
    base32, a check character after each 13 characters, dashes every 7.
    Computed here so a bundle can be checked without the daemon."""
    der = ssl.PEM_cert_to_DER_cert(pem_text)
    plain = base64.b32encode(hashlib.sha256(der).digest()).decode().rstrip("=")
    groups = [plain[i:i + 13] for i in range(0, 52, 13)]
    checked = "".join(group + _luhn_base32(group) for group in groups)
    return "-".join(checked[i:i + 7] for i in range(0, 56, 7))


def device_id_valid(device_id):
    """True when each of the four groups carries its correct check character."""
    flat = device_id.replace("-", "")
    if len(flat) != 56 or any(c not in _B32 for c in flat):
        return False
    return all(_luhn_base32(flat[i:i + 13]) == flat[i + 13]
               for i in range(0, 56, 14))


# -- The hub, and folder elements of a config --------------------------------

def hub_device(config_path):
    """(id, name) of the hub: the one device that the config marks as an
    introducer (the template sets introducer="true" only on the guest's entry
    for the hub). None when the config is unreadable or holds no single one."""
    try:
        root = ET.parse(config_path).getroot()
    except (OSError, ET.ParseError):
        return None
    hubs = [d for d in root.findall("./device")
            if (d.get("introducer") or "").lower() == "true"]
    if len(hubs) != 1:
        return None
    return hubs[0].get("id"), hubs[0].get("name") or hubs[0].get("id")


def _folder_tag(config_text, folder):
    """The start tag of the folder with this id: (match) or None. Exactly one
    is required; the folder template under <defaults> carries no id."""
    pattern = re.compile(r'<folder\b[^>]*\bid="' + re.escape(folder) + r'"[^>]*>')
    hits = list(pattern.finditer(config_text))
    return hits[0] if len(hits) == 1 else None


def folder_marker(config_text, folder):
    """The markerName child element of the folder, or None."""
    try:
        root = ET.fromstring(config_text)
    except ET.ParseError:
        return None
    for node in root.findall("./folder"):
        if node.get("id") == folder:
            name = node.findtext("markerName")
            return name.strip() if name and name.strip() else None
    return None


def set_folder_type(config_text, folder, folder_type):
    """Config text with the folder's type attribute set. Only that start tag
    changes, so the rest of the file stays byte for byte. Raises ValueError
    when the folder is not there exactly once or the result does not parse."""
    if folder_type not in FOLDER_TYPES:
        raise ValueError(f"unknown folder type {folder_type}")
    match = _folder_tag(config_text, folder)
    if match is None:
        raise ValueError(f"the config does not hold folder {folder} exactly once")
    tag = match.group(0)
    if re.search(r'\btype="[^"]*"', tag):
        new_tag = re.sub(r'\btype="[^"]*"', f'type="{folder_type}"', tag, count=1)
    else:
        new_tag = tag.replace("<folder", f'<folder type="{folder_type}"', 1)
    text = config_text[:match.start()] + new_tag + config_text[match.end():]
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"the changed config does not parse: {exc}") from exc
    types = [n.get("type") for n in root.findall("./folder") if n.get("id") == folder]
    if types != [folder_type]:
        raise ValueError("the changed config does not read back the new type")
    return text


# -- Versioning, from the template (G-44, D16) ---------------------------------
# The identity bundle carries the old node's config.xml, and with it the old
# versioning. The template is the design, so import copies the template's
# versioning into the share folder and the folder defaults.

def versioning_of(node):
    """(type, {param: value}) of a <folder> element's versioning, or None."""
    v = node.find("versioning") if node is not None else None
    if v is None:
        return None
    return v.get("type") or "", {p.get("key"): p.get("val") for p in v.findall("param")}


def template_versioning(template_text):
    """The versioning element of the template's share folder, as a dict with
    type, params, cleanupIntervalS, fsPath and fsType. Raises ValueError when
    the template has none."""
    try:
        root = ET.fromstring(template_text)
    except ET.ParseError as exc:
        raise ValueError(f"the template does not parse: {exc}") from exc
    v = root.find("./folder/versioning")
    if v is None or not v.get("type"):
        raise ValueError("the template's folder has no versioning type")
    return {
        "type": v.get("type"),
        "params": [(p.get("key"), p.get("val")) for p in v.findall("param")],
        "cleanupIntervalS": (v.findtext("cleanupIntervalS") or "3600").strip(),
        "fsPath": (v.findtext("fsPath") or "").strip(),
        "fsType": (v.findtext("fsType") or "basic").strip(),
    }


def _versioning_element(spec, indent, step="    "):
    inner = indent + step
    lines = [f"{indent}<versioning type={quoteattr(spec['type'])}>"]
    lines += [f"{inner}<param key={quoteattr(k)} val={quoteattr(v)}></param>"
              for k, v in spec["params"]]
    lines += [f"{inner}<cleanupIntervalS>{xml_escape(spec['cleanupIntervalS'])}</cleanupIntervalS>",
              f"{inner}<fsPath>{xml_escape(spec['fsPath'])}</fsPath>",
              f"{inner}<fsType>{xml_escape(spec['fsType'])}</fsType>",
              f"{indent}</versioning>"]
    return "\n".join(lines)


_VERSIONING_RE = re.compile(r"(?P<indent>[ \t]*)<versioning\b[^>]*?(?:/>|>.*?</versioning>)",
                            re.DOTALL)


def _replace_versioning(text, start, end, spec):
    """Replace or add the versioning element inside text[start:end], the span
    of one <folder> element. Raises ValueError on two versioning elements."""
    span = text[start:end]
    hits = list(_VERSIONING_RE.finditer(span))
    if len(hits) > 1:
        raise ValueError("a folder holds more than one versioning element")
    if hits:
        hit = hits[0]
        new = _versioning_element(spec, hit.group("indent"))
        span = span[:hit.start()] + new + span[hit.end():]
    else:
        close = span.rindex("</folder>")
        line_start = span.rfind("\n", 0, close) + 1
        before_close = span[line_start:close]
        if before_close.strip():
            # </folder> shares its line with other content: open a line.
            base = re.match(r"[ \t]*", before_close).group(0)
            new = _versioning_element(spec, base + "    ")
            span = span[:close] + "\n" + new + "\n" + base + span[close:]
        else:
            new = _versioning_element(spec, before_close + "    ")
            span = span[:line_start] + new + "\n" + span[line_start:]
    return text[:start] + span + text[end:]


def set_versioning(config_text, folder, spec):
    """Config text with the template's versioning (spec, from
    template_versioning) in the folder with this id and in the folder defaults.
    Only those two elements change. Returns (text, changes): one line per entry
    whose versioning differed. Raises ValueError when the folder is not there
    exactly once or the result does not read back the spec."""
    match = _folder_tag(config_text, folder)
    if match is None:
        raise ValueError(f"the config does not hold folder {folder} exactly once")
    before = ET.fromstring(config_text)
    want = (spec["type"], dict(spec["params"]))
    entries = [(f"folder {folder}", next(n for n in before.findall("./folder")
                                          if n.get("id") == folder)),
               ("folder defaults", before.find("./defaults/folder"))]
    changes = [f"{name}: {_describe(versioning_of(node))} -> {_describe(want)}"
               for name, node in entries
               if node is not None and versioning_of(node) != want]

    text = config_text
    # The defaults folder first: it comes later in the file, so the folder's
    # offsets stay valid.
    defaults = re.search(r"<defaults\b[^>]*>.*?</defaults>", text, re.DOTALL)
    if defaults:
        dstart = text.find("<folder", defaults.start(), defaults.end())
        if dstart != -1:
            dend = text.index("</folder>", dstart) + len("</folder>")
            if defaults.start() < match.start():
                raise ValueError("the folder defaults come before the folder")
            text = _replace_versioning(text, dstart, dend, spec)
    fend = text.index("</folder>", match.start()) + len("</folder>")
    text = _replace_versioning(text, match.start(), fend, spec)

    try:
        after = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"the changed config does not parse: {exc}") from exc
    nodes = [n for n in after.findall("./folder") if n.get("id") == folder]
    nodes += [n for n in [after.find("./defaults/folder")] if n is not None]
    if any(versioning_of(n) != want for n in nodes):
        raise ValueError("the changed config does not read back the template versioning")
    return text, changes


def _describe(versioning):
    if versioning is None:
        return "none"
    vtype, params = versioning
    return vtype + "".join(f" {k}={v}" for k, v in sorted(params.items()))


# -- Ignore patterns, as the daemon expands them -------------------------------

def _glob_regex(pattern):
    """Syncthing glob to a regex over the whole relative path: ** crosses
    directories, * and ? do not, [..] is a class, a backslash escapes."""
    out, i = [], 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(char))
            else:
                body = pattern[i + 1:end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = end
        elif char == "\\" and i + 1 < len(pattern):
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


def compile_ignores(expanded):
    """[(regex, ignore)] from the daemon's expanded pattern list, in order.
    ignore is False for a ! pattern. The first match decides."""
    rules = []
    for raw in expanded or []:
        pattern, ignore, flags = raw.strip(), True, 0
        while True:
            if pattern.startswith("!"):
                ignore, pattern = False, pattern[1:]
            elif pattern.startswith("(?d)"):
                pattern = pattern[4:]
            elif pattern.startswith("(?i)"):
                flags, pattern = re.IGNORECASE, pattern[4:]
            else:
                break
        pattern = pattern.lstrip("/")
        if not pattern or pattern.startswith(("#", "//")):
            continue
        rules.append((re.compile(_glob_regex(pattern), flags), ignore))
    return rules


def is_ignored(relpath, rules):
    for regex, ignore in rules:
        if regex.fullmatch(relpath):
            return ignore
    return False


def _tree_bytes(path):
    total = 0
    for top, _, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(top, name)).st_size
            except OSError:
                pass
    return total


def ignored_present(share, rules, skip_top=(".stversions",)):
    """[(relpath, bytes)] of ignored entries on disk. An ignored directory is
    listed once, with the size of its tree, and not entered."""
    found = []
    if not rules:
        return found
    for top, dirs, files in os.walk(share, topdown=True, followlinks=False):
        rel_top = os.path.relpath(top, share)
        rel_top = "" if rel_top == "." else rel_top + "/"
        if top == share:
            dirs[:] = [d for d in dirs if d not in skip_top]
        keep = []
        for name in dirs:
            rel = rel_top + name
            if is_ignored(rel, rules):
                found.append((rel + "/", _tree_bytes(os.path.join(top, name))))
            else:
                keep.append(name)
        dirs[:] = keep
        for name in files:
            rel = rel_top + name
            if top == share and name in (".stignore",):
                continue
            if is_ignored(rel, rules):
                try:
                    found.append((rel, os.lstat(os.path.join(top, name)).st_size))
                except OSError:
                    pass
    return sorted(found)


# -- verify: is this node fully held by the hub? ------------------------------

FOLDER_TYPES = ("sendreceive", "sendonly", "receiveonly", "receiveencrypted")


def verify_checks(status, folder_errors, connections, completion, hub):
    """[(check, ok, detail)] for `sync-node verify`. Pure: the caller fetches
    /rest/db/status, /rest/folder/errors, /rest/system/connections and
    /rest/db/completion for the hub. A missing answer fails its check."""
    status = status or {}
    checks = []
    state = status.get("state", "no answer")
    checks.append(("folder state", state == "idle", state))

    need, need_bytes = status.get("needTotalItems", 0), status.get("needBytes", 0)
    checks.append(("local need", bool(status) and need == 0 and need_bytes == 0,
                   f"{need} items, {need_bytes} bytes"))

    pulls = status.get("pullErrors", 0)
    errors = len(folder_errors or [])
    detail = f"{pulls} pull, {errors} folder"
    if status.get("error"):
        detail += f", folder error: {status['error']}"
    checks.append(("errors", bool(status) and pulls == 0 and errors == 0
                   and not status.get("error"), detail))

    changed = status.get("receiveOnlyTotalItems", 0)
    checks.append(("locally changed items", bool(status) and changed == 0,
                   f"{changed}" + (" (receive-only changes, not sent)" if changed else "")))

    link = ((connections or {}).get("connections") or {}).get(hub) or {}
    checks.append(("hub connected", bool(link.get("connected")),
                   "yes" if link.get("connected") else "no"))

    if not completion:
        checks.append(("hub completion", False, "no answer"))
    else:
        pct = completion.get("completion", 0)
        items, deletes = completion.get("needItems", 0), completion.get("needDeletes", 0)
        remote = completion.get("remoteState", "unknown")
        ok = pct >= 100 and items == 0 and deletes == 0 and remote == "valid"
        detail = (f"{pct:.2f}%, need items {items}, need deletes {deletes}, "
                  f"remote state {remote}")
        checks.append(("hub completion", ok, detail))
    return checks


def sendreceive_refusals(status):
    """Why a receive-only folder must not become send-receive yet. Its local
    changes would go to every peer as real changes."""
    status = status or {}
    if not status:
        return ["the daemon gave no folder status"]
    reasons = []
    if status.get("state") != "idle":
        reasons.append(f"the folder is {status.get('state')}, not idle")
    if status.get("needTotalItems", 0):
        reasons.append(f"{status['needTotalItems']} items still to pull")
    if status.get("receiveOnlyTotalItems", 0):
        reasons.append(f"{status['receiveOnlyTotalItems']} locally changed items. Revert them "
                       "in the GUI (Revert Local Changes) first")
    return reasons


# -- Identity bundle -----------------------------------------------------------
# The refresh keeps a node's device ID across a new data disk. The bundle holds
# the identity and the config, and never the index database: an old index on an
# empty share makes the node announce a delete of every file.

IDENTITY_FILES = ("cert.pem", "key.pem", "config.xml", "https-cert.pem", "https-key.pem")
IDENTITY_REQUIRED = ("cert.pem", "key.pem", "config.xml")
IDENTITY_MANIFEST = "identity-manifest.json"
IDENTITY_FORMAT = "dsfxn-sync-identity/1"
OPENSSL_ARGS = ("enc", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-salt")


class IdentityBundleError(ValueError):
    """The bundle is damaged, holds something outside the allowlist, or does
    not decrypt."""


def identity_bundle_pack(files, meta):
    """An uncompressed tar of the allowlisted files plus a manifest with each
    file's SHA-256 and the device ID. meta adds fields (host, created)."""
    unknown = sorted(set(files) - set(IDENTITY_FILES))
    if unknown:
        raise IdentityBundleError(f"not on the allowlist: {', '.join(unknown)}")
    missing = [n for n in IDENTITY_REQUIRED if n not in files]
    if missing:
        raise IdentityBundleError(f"required files missing: {', '.join(missing)}")
    manifest = dict(meta)
    manifest.update({
        "format": IDENTITY_FORMAT,
        "device_id": device_id_from_cert(files["cert.pem"].decode("ascii")),
        "files": {n: hashlib.sha256(files[n]).hexdigest() for n in sorted(files)},
    })
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        entries = [(IDENTITY_MANIFEST, json.dumps(manifest, indent=2).encode() + b"\n")]
        entries += [(n, files[n]) for n in sorted(files)]
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def identity_bundle_unpack(data):
    """(files, manifest) from a decrypted bundle, read in memory and never
    extracted. Raises IdentityBundleError on anything but the exact shape."""
    files, manifest = {}, None
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            members = [(m, tar.extractfile(m).read() if m.isfile() else None)
                       for m in tar.getmembers()]
    except tarfile.TarError as exc:
        raise IdentityBundleError(f"not a bundle: {exc}") from exc
    for member, content in members:
        name = member.name
        seen = name in files or (name == IDENTITY_MANIFEST and manifest is not None)
        if not member.isfile() or "/" in name or seen:
            raise IdentityBundleError(f"unexpected entry {name!r}")
        if name == IDENTITY_MANIFEST:
            try:
                manifest = json.loads(content)
            except ValueError as exc:
                raise IdentityBundleError("the manifest does not parse") from exc
        elif name in IDENTITY_FILES:
            files[name] = content
        else:
            raise IdentityBundleError(f"not on the allowlist: {name!r}")
    if not isinstance(manifest, dict) or manifest.get("format") != IDENTITY_FORMAT:
        raise IdentityBundleError("no manifest of format " + IDENTITY_FORMAT)
    missing = [n for n in IDENTITY_REQUIRED if n not in files]
    if missing:
        raise IdentityBundleError(f"required files missing: {', '.join(missing)}")
    listed = manifest.get("files") or {}
    if set(listed) != set(files):
        raise IdentityBundleError("the manifest and the files disagree")
    for name, content in files.items():
        if hashlib.sha256(content).hexdigest() != listed[name]:
            raise IdentityBundleError(f"{name} does not match its checksum")
    try:
        cert_id = device_id_from_cert(files["cert.pem"].decode("ascii"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise IdentityBundleError("cert.pem is not a certificate") from exc
    if cert_id != manifest.get("device_id"):
        raise IdentityBundleError("cert.pem does not give the device ID in the manifest")
    return files, manifest


def openssl_crypt(data, passphrase, decrypt=False, openssl="openssl"):
    """AES-256-CBC with PBKDF2, the same settings as the procedure's work-area
    bundle. The passphrase goes through a pipe, never argv or the environment."""
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, passphrase.encode() + b"\n")
    finally:
        os.close(write_fd)
    cmd = [openssl, *OPENSSL_ARGS, "-pass", f"fd:{read_fd}"]
    if decrypt:
        cmd.insert(2, "-d")
    try:
        result = subprocess.run(cmd, input=data, capture_output=True,
                                pass_fds=(read_fd,), check=False)
    finally:
        os.close(read_fd)
    if result.returncode != 0:
        if decrypt:
            raise IdentityBundleError("decryption failed: wrong passphrase or damaged bundle")
        raise IdentityBundleError("encryption failed: "
                                  + result.stderr.decode(errors="replace").strip())
    return result.stdout


def import_refusals(facts):
    """Why `identity import` must not write. facts: mounted (bool),
    marker (name), share_entries (list or None when the share is absent),
    state_entries (list), service (systemctl is-active word)."""
    reasons = []
    if not facts.get("mounted"):
        reasons.append("the data disk is not mounted. Run 'sudo data-disk unlock'")
    marker = facts.get("marker")
    entries = facts.get("share_entries")
    if entries is None:
        reasons.append("the share directory does not exist. Run 'sudo data-disk init'")
    elif marker not in entries:
        reasons.append(f"the marker {marker} is not in the share")
    else:
        others = sorted(e for e in entries if e != marker)
        if others:
            shown = ", ".join(others[:5]) + (" ..." if len(others) > 5 else "")
            reasons.append(f"the share holds {len(others)} entries besides the marker: {shown}. "
                           "An identity goes only onto a new, empty share")
    state = sorted(facts.get("state_entries") or [])
    if state:
        shown = ", ".join(state[:5]) + (" ..." if len(state) > 5 else "")
        reasons.append(f"the Syncthing state directory is not empty: {shown}. "
                       "An old index or config there would come back with the identity")
    if facts.get("service") in ("active", "activating", "reloading"):
        reasons.append(f"the Syncthing service is {facts['service']}. Stop it first")
    return reasons


# -- CLI --------------------------------------------------------------------

def _cli(argv):
    parser = argparse.ArgumentParser(
        prog="platform_node.py",
        description="Shared platform helpers for bash callers.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "data-device",
        help="print the data disk and its partition, by VMware slot scsi0:1")

    p_state = sub.add_parser(
        "state", help="print the disk state (" + " / ".join(STATES) + ")")
    p_state.add_argument("--device", required=True)
    p_state.add_argument("--partition", required=True)
    p_state.add_argument("--mapper", required=True,
                         help="full mapper path, e.g. /dev/mapper/dsfxn_data")
    p_state.add_argument("--mount", required=True)

    p_marker = sub.add_parser(
        "marker-name", help="print the configured folder marker name")
    p_marker.add_argument("--config", default=None)
    p_marker.add_argument("--template", default=SYNC_TEMPLATE_PATH)

    args = parser.parse_args(argv)
    if args.command == "data-device":
        try:
            device = data_device()
        except DataDeviceError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(device, partition_of(device))
    elif args.command == "state":
        print(disk_state(args.device, args.partition, args.mapper, args.mount))
    elif args.command == "marker-name":
        print(marker_name_configured(args.config, args.template))
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
