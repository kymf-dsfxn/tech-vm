#!/usr/bin/env python3
# =============================================================================
# share_scan.py - permission-model scan of a synced share. Read-only.
#
# The share's access model (capability.encrypted-datadisk.md): every entry in
# the platform group, directories 2770 or wider, files group-readable and
# group-writable, private keys 0640, no POSIX ACLs. This walks the share once
# and counts each departure, with a few example paths per check.
#
# The first five checks are platform_node.scan_share_modes, with the same
# rules, so that the scan and the normaliser agree. The rest only report.
#
# Usable as a module (scan()) and stand-alone:
#   share_scan.py [--root /srv/dsfxn/share] [--group dsfxn] [--json]
# collect-guest.py --share calls it, as root through sudo -n when it can.
# =============================================================================

import argparse
import grp
import json
import os
import stat
import sys
import time

DEFAULT_ROOT = "/srv/dsfxn/share"
DEFAULT_GROUP = "dsfxn"
# Top-level entries left out: the versioner's tree, which Syncthing owns.
SKIP_TOP = (".stversions",)
EXAMPLES = 10
ACL_XATTRS = ("system.posix_acl_access", "system.posix_acl_default")
# The first subordinate uid when /etc/subuid cannot be read.
SUBUID_FLOOR = 100000

# (name, what it means). The order is the report order.
CHECKS = (
    ("wrong_group", "entry not in the platform group"),
    ("dirs_not_2770", "directory without g+rwxs"),
    ("files_no_group_read", "file without g+r (keys excepted): cannot sync"),
    ("files_no_group_rw", "file without g+rw (git objects, keys excepted)"),
    ("keys_no_group_read", "private key without g+r: unreadable on other nodes"),
    ("keys_world_access", "private key (not .pub, .crt, .cer) with any world bit"),
    ("world_writable", "entry with o+w"),
    ("exec_mismatch", "file with u+x and without g+x"),
    ("acl", "entry with a POSIX ACL (Samba nt acl support)"),
    ("subuid_owner", "entry owned by a subordinate uid (rootless container)"),
    ("unreadable", "directory the scan could not list"),
)
# The checks platform_node.scan_share_modes also makes.
NORMALISER_CHECKS = CHECKS[0][0], CHECKS[1][0], CHECKS[2][0], CHECKS[3][0], CHECKS[4][0]


def is_key_path(path):
    """Same rule as platform_node.is_key_path."""
    return "/security-keys/" in path or path.endswith(".key")


# Public halves under security-keys: readable by anyone on purpose.
PUBLIC_SUFFIXES = (".pub", ".crt", ".cer")


def is_git_object(path):
    """Same rule as platform_node.is_git_object."""
    return "/.git/objects/" in path


def subuid_ranges(path="/etc/subuid"):
    """[(first, last)] from /etc/subuid, or one open range from SUBUID_FLOOR."""
    ranges = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split(":")
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    first = int(parts[1])
                    ranges.append((first, first + int(parts[2]) - 1))
    except OSError:
        pass
    return ranges or [(SUBUID_FLOOR, 2**32 - 1)]


def has_acl(path):
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError:
        return False
    return any(n in names for n in ACL_XATTRS)


def scan(root=DEFAULT_ROOT, gid=None, skip_top=SKIP_TOP, examples=EXAMPLES, subuids=None):
    """Walk root once. Symlinks are counted and never followed or checked.
    Returns a dict: totals, {check: {"count", "examples"}}, and the mode count
    of the private keys. Example paths are relative to root."""
    if gid is None:
        gid = grp.getgrnam(DEFAULT_GROUP).gr_gid
    subuids = subuid_ranges() if subuids is None else subuids
    root = os.fspath(root)
    faults = {name: {"count": 0, "examples": []} for name, _ in CHECKS}
    totals = {"dirs": 0, "files": 0, "symlinks": 0, "other": 0}
    key_modes = {}

    def hit(name, path):
        f = faults[name]
        f["count"] += 1
        if len(f["examples"]) < examples:
            f["examples"].append(os.path.relpath(path, root))

    def onerror(err):
        hit("unreadable", err.filename or root)

    started = time.monotonic()
    for top, dirs, files in os.walk(root, topdown=True, onerror=onerror, followlinks=False):
        if top == root:
            dirs[:] = [d for d in dirs if d not in skip_top]
            files = [f for f in files if f not in skip_top]
        for name in dirs + files:
            path = os.path.join(top, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                totals["symlinks"] += 1
                continue
            if st.st_gid != gid:
                hit("wrong_group", path)
            if any(lo <= st.st_uid <= hi for lo, hi in subuids):
                hit("subuid_owner", path)
            if mode & 0o002:
                hit("world_writable", path)
            if has_acl(path):
                hit("acl", path)
            if stat.S_ISDIR(mode):
                totals["dirs"] += 1
                if mode & 0o2070 != 0o2070:
                    hit("dirs_not_2770", path)
            elif stat.S_ISREG(mode):
                totals["files"] += 1
                if mode & 0o100 and not mode & 0o010:
                    hit("exec_mismatch", path)
                if is_key_path(path):
                    perm = f"{stat.S_IMODE(mode):04o}"
                    key_modes[perm] = key_modes.get(perm, 0) + 1
                    if not mode & 0o040:
                        hit("keys_no_group_read", path)
                    if mode & 0o007 and not path.endswith(PUBLIC_SUFFIXES):
                        hit("keys_world_access", path)
                    continue
                if not mode & 0o040:
                    hit("files_no_group_read", path)
                if mode & 0o060 != 0o060 and not is_git_object(path):
                    hit("files_no_group_rw", path)
            else:
                totals["other"] += 1
    return {
        "root": root, "gid": gid, "skipped_top": list(skip_top), "uid": os.geteuid(),
        "elapsed_s": round(time.monotonic() - started, 1),
        "totals": totals, "faults": faults, "key_modes": dict(sorted(key_modes.items())),
    }


def report_lines(result):
    """Plain-text report: totals, then each check with its examples."""
    t = result["totals"]
    lines = [(f"root {result['root']}, gid {result['gid']}, scanned as uid {result['uid']} "
              f"in {result['elapsed_s']} s"),
             (f"{t['dirs']} directories, {t['files']} files, {t['symlinks']} symlinks, {t['other']} other; "
              f"skipped at the top: {', '.join(result['skipped_top']) or 'none'}"),
             "key modes: " + (", ".join(f"{m} x{n}" for m, n in result["key_modes"].items()) or "no keys"),
             ""]
    for name, meaning in CHECKS:
        f = result["faults"][name]
        lines.append(f"{name}: {f['count']}  ({meaning})")
        lines += [f"    {p}" for p in f["examples"]]
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only permission-model scan of a synced share.")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--group", default=DEFAULT_GROUP, help="the platform group (name or gid)")
    ap.add_argument("--examples", type=int, default=EXAMPLES, help="example paths per check")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    args = ap.parse_args(argv)
    gid = int(args.group) if args.group.isdigit() else grp.getgrnam(args.group).gr_gid
    if not os.path.isdir(args.root):
        print(f"share_scan: not a directory: {args.root}", file=sys.stderr)
        return 2
    result = scan(args.root, gid, examples=args.examples)
    print(json.dumps(result, indent=1) if args.json else "\n".join(report_lines(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
