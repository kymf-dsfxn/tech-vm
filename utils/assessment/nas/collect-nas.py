#!/usr/bin/env python3
# =============================================================================
# collect-nas.py - the NAS assessment collector. Read-only.
#
# Runs on a guest, as the named user. It sends collect-nas.sh to the NAS over
# ssh ('sh -s', nothing is copied to the NAS), reads the raw facts it prints,
# and writes a bundle in the guest collector's form:
#   wd.virtual-machines/assessments/<yyyymmdd>/NAS/{collect.json,collect.txt,raw/}
#
# ssh runs with agent and every other forwarding off. The hub API key never
# leaves the NAS: collect-nas.sh uses it there and prints only the answers.
#
#   collect-nas.py [--target dsfxn@sync.disfix.net] [--out DIR]
#   collect-nas.py --from-transcript FILE     # re-read a saved raw/transcript.txt
# =============================================================================

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import re
import socket
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Bump on every change to this file or collect-nas.sh: patch for a fix, minor
# for a new check, major with SCHEMA.
COLLECTOR_VERSION = "1.1.0"
SCHEMA = "tech-vm.assessment.nas/1"

HERE = Path(__file__).resolve()
SCRIPT = HERE.with_name("collect-nas.sh")
# One hash over both halves: a stale copy of either shows.
SELF_SHA = hashlib.sha256(HERE.read_bytes() + SCRIPT.read_bytes()).hexdigest()[:12]
COLLECTOR_ID = f"collect-nas {COLLECTOR_VERSION} (sha256 {SELF_SHA})"
# The hub's platform name: the guests resolve it to the NAS on the home LAN.
# The NAS host name (nas-01) is not in DNS.
DEFAULT_TARGET = "dsfxn@sync.disfix.net"
SSH_OPTS = ("-T", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ClearAllForwardings=yes", "-o", "RequestTTY=no")

_SPEC = importlib.util.spec_from_file_location("collect_guest", HERE.parents[1] / "guest" / "collect-guest.py")
cg = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cg)

# Thresholds.
DF_WARN_PCT = 85
SNAPSHOT_MAX_AGE_H = 26      # a daily snapshot, with slack
SNAPSHOT_MIN_RETENTION_D = 14  # G-42: the refresh needs a 14-day point
GLOBAL_INCLUDE = "#include .stglobalignore"
THUMB_RULE = "(?d).@__thumb"


# -- transcript ------------------------------------------------------------------
def parse(text):
    """{block name: {"out": text, "rc": int or None}} from collect-nas.sh output.
    rc None means the block was cut off. Lines outside blocks are ignored."""
    blocks, name, lines = {}, None, []
    for line in text.splitlines():
        if name is not None and line.startswith("@@rc "):
            rc = line[5:].strip()
            blocks[name] = {"out": "\n".join(lines).rstrip("\n"), "rc": int(rc) if rc.lstrip("-").isdigit() else None}
            name = None
        elif line.startswith("@@ "):
            if name is not None:
                blocks[name] = {"out": "\n".join(lines).rstrip("\n"), "rc": None}
            name, lines = line[3:], []
        elif name is not None:
            lines.append(line)
    if name is not None:
        blocks[name] = {"out": "\n".join(lines).rstrip("\n"), "rc": None}
    return blocks


def _json(block):
    if not block or block["rc"] != 0:
        return None
    try:
        return json.loads(block["out"])
    except ValueError:
        return None


def _short(block, n=200):
    if block is None:
        return "block absent"
    return (block["out"].strip().splitlines() or [f"exit {block['rc']}"])[-1][:n]


def root_label(root):
    """/share/ZFS23_DATA/data-sync/share -> data-sync,
    /share/ZFS20_DATA/device-sync/share/common -> device-sync/common."""
    parts = PurePosixPath(root).parts
    if parts[-1] == "share":
        return parts[-2]
    return f"{parts[-3]}/{parts[-1]}" if len(parts) >= 3 else root


def _counts(out):
    """count_paths output: (count, errors, example paths)."""
    count = re.search(r"^count (\d+)$", out, re.MULTILINE)
    errors = re.search(r"^errors (\d+)$", out, re.MULTILINE)
    paths = [l[5:] for l in out.splitlines() if l.startswith("path ")]
    return (int(count.group(1)) if count else None, int(errors.group(1)) if errors else 0, paths)


# QTS names a snapshot by its local time and zone: GMT+01_2026-12-11_1400.
_SNAP_TIME = re.compile(r"(?:GMT([+-]\d{1,2}):?(\d\d)?_)?"
                        r"(20\d\d)[-_.]?(\d\d)[-_.]?(\d\d)[-_.T ]?(\d\d)[-_.:]?(\d\d)")


def snapshot_times(names):
    """UTC timestamps parsed from QTS snapshot names, in name order."""
    times = []
    for n in names:
        m = _SNAP_TIME.search(n)
        if not m:
            continue
        hours, minutes, *parts = m.groups()
        try:
            t = dt.datetime(*map(int, parts), tzinfo=dt.UTC)
        except ValueError:
            continue
        if hours:
            sign = -1 if hours.startswith("-") else 1
            t -= dt.timedelta(hours=int(hours), minutes=sign * int(minutes or 0))
        times.append(t)
    return times


def hub_config(blocks):
    """(folders {id: attrs}, members [(folder, device)], names {device: name})
    from the hub-config block, or None when it could not be read."""
    cfg = blocks.get("hub-config")
    if not cfg or cfg["rc"] != 0:
        return None
    folders, members, names = {}, [], {}
    for line in cfg["out"].splitlines():
        f = line.split("\t")
        if f[0] == "folder" and len(f) >= 6:
            folders[f[1]] = {k: v for k, _, v in (x.partition("=") for x in f[2:])}
        elif f[0] == "member" and len(f) >= 3:
            members.append((f[1], f[2]))
        elif f[0] == "device" and len(f) >= 3:
            names[f[1]] = f[2].partition("=")[2]
    return folders, members, names


def ls_entries(ls_out):
    """[(name, mode string)] from ls -l output, without . and .."""
    found = []
    for line in ls_out.splitlines():
        f = line.split(None, 8)
        if len(f) == 9 and len(f[0]) >= 10 and f[8] not in (".", ".."):
            found.append((f[8], f[0]))
    return found


def guest_syncthing_version(runner):
    _, out, _ = runner.run(["syncthing", "--version"])
    m = re.search(r"v(\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


# -- checks ----------------------------------------------------------------------
def assess(b, blocks, guest_version=None):
    """Add the checks to bundle b from the parsed blocks."""
    now_block = blocks.get("date")
    try:
        now = dt.datetime.fromtimestamp(int(now_block["out"].strip()), dt.UTC)
    except (TypeError, ValueError):
        now = dt.datetime.now(dt.UTC)

    sec = "platform"
    b.add(sec, "host", "info", _short(blocks.get("host")))
    b.add(sec, "user", "info", _short(blocks.get("id")))
    qts = blocks.get("qts")
    vals = dict(re.findall(r"^([\w ]+)=(.*)$", qts["out"], re.MULTILINE)) if qts and qts["rc"] == 0 else {}
    if vals.get("Version"):
        b.add(sec, "qts", "info", f"{vals.get('Version')} build {vals.get('Build Number', '?')}, "
              f"model {vals.get('Model', '?')}")
    else:
        b.add(sec, "qts", "not-readable", _short(qts))
    df = blocks.get("df")
    seen = set()
    for line in (df["out"].splitlines()[1:] if df else []):
        f = line.split()
        if len(f) < 6 or not f[4].rstrip("%").isdigit() or f[5] in seen:
            continue
        seen.add(f[5])
        pct = int(f[4].rstrip("%"))
        b.add(sec, f"df {f[5]}", "warn" if pct > DF_WARN_PCT else "ok",
              f"{pct}% used, {cg.gib(int(f[3]) * 1024)} free of {cg.gib(int(f[1]) * 1024)}", "capacity")
    if not seen:
        b.add(sec, "df", "not-readable", _short(df))

    sec = "snapshots"
    for name, block in blocks.items():
        if not name.startswith("snapshots "):
            continue
        label = root_label(name[len("snapshots "):])
        if block["rc"] != 0:
            b.add(sec, label, "not-readable", _short(block), "G-42")
            continue
        entries = [l for l in block["out"].splitlines() if l.strip()]
        names = [l for l in entries if _SNAP_TIME.search(l)]
        others = [l for l in entries if l not in names]
        times = sorted(snapshot_times(names))
        b.add(sec, f"{label} list", "info",
              f"{len(names)} snapshots" + (f"; other entries: {', '.join(others)}" if others else ""),
              b.raw(f"snapshots-{label.replace('/', '_')}.txt", block["out"]))
        if not times:
            b.add(sec, f"{label} newest", "warn" if not names else "info",
                  "no snapshots" if not names else "names not parsed", "G-42")
            continue
        age_h = (now - times[-1]).total_seconds() / 3600
        b.add(sec, f"{label} newest", "ok" if age_h <= SNAPSHOT_MAX_AGE_H else "warn",
              f"{times[-1]:%Y-%m-%d %H:%M}, {age_h:.0f} h old", "G-42")
        days = (now - times[0]).days
        b.add(sec, f"{label} retention", "ok" if days >= SNAPSHOT_MIN_RETENTION_D else "warn",
              f"oldest {times[0]:%Y-%m-%d}, {days} days", "G-42: 14 days needed")
    b.add(sec, "schedule", "info", "not visible over ssh: read it in Storage & Snapshots", "G-42")

    sec = "container"
    block = blocks.get("container")
    if not block or block["rc"] != 0:
        b.add(sec, "inspect", "not-readable", _short(block), "G-40")
    else:
        facts = {}
        for line in block["out"].splitlines():
            k, _, v = line.partition("=")
            facts.setdefault(k, []).append(v)
        image = (facts.get("image") or [""])[0]
        tag = image.rpartition(":")[2] if ":" in image else ""
        if guest_version:
            b.add(sec, "image", "ok" if tag == guest_version else "differs",
                  f"{image}, guests run {guest_version}", "G-40")
        else:
            b.add(sec, "image", "info", image, "G-40")
        state = (facts.get("state") or [""])[0]
        b.add(sec, "state", "ok" if state == "running" else "warn", state or "unknown")
        health = (facts.get("health") or [""])[0]
        b.add(sec, "health", "ok" if health == "healthy" else ("info" if not health else "warn"),
              health or "no healthcheck")
        for k in ("started", "restarts", "network"):
            b.add(sec, k, "info", (facts.get(k) or ["?"])[0])
        b.add(sec, "environment", "info", facts.get("env", []))
        b.add(sec, "mounts", "info", facts.get("mount", []))
    health = _json(blocks.get("health"))
    b.add(sec, "rest health", "ok" if health and health.get("status") == "OK" else "warn",
          health or _short(blocks.get("health")))

    sec = "share-root"
    hub = hub_config(blocks)
    folders, members, names = hub if hub else ({}, [], {})
    roots = [n[len("listing "):] for n in blocks if n.startswith("listing ")]
    for root in roots:
        label = root_label(root)
        data_root = "/" not in label
        # A folder that ignores permissions never sends its modes: a mode
        # fault there stays on the NAS.
        ignores = any(f.get("path") == "/" + label and f.get("ignorePerms") == "true" for f in folders.values())
        listing = blocks[f"listing {root}"]["out"]
        b.add(sec, f"{label} listing", "info", root, b.raw(f"listing-{label.replace('/', '_')}.txt", listing))
        writable = [n for n, m in ls_entries(listing) if m[0] == "-" and m[8] == "w"]
        if writable:
            b.add(sec, f"{label} world-writable files", "info" if ignores else "warn", writable, "G-45")
        ign = blocks.get(f"stignore {root}")
        if ign and ign["rc"] == 0:
            has = any(l.strip() == GLOBAL_INCLUDE for l in ign["out"].splitlines())
            b.add(sec, f"{label} .stignore", "ok" if has or not data_root else "differs",
                  ign["out"].splitlines() or ["(empty)"], "G-40")
        else:
            b.add(sec, f"{label} .stignore", "missing" if data_root else "info", "absent", "G-40")
        glob_ign = blocks.get(f"stglobalignore {root}")
        if glob_ign and glob_ign["rc"] == 0:
            has = any(l.strip() == THUMB_RULE for l in glob_ign["out"].splitlines())
            b.add(sec, f"{label} .stglobalignore", "ok" if has else "differs",
                  f"{'has' if has else 'lacks'} {THUMB_RULE}", "G-43, D17")
        elif data_root:
            b.add(sec, f"{label} .stglobalignore", "missing", "absent", "G-43, D17")
        for check, note in (("thumbs", "G-43"), ("world-writable-dirs", "G-45")):
            block = blocks.get(f"{check} {root}")
            count, errors, paths = _counts(block["out"]) if block else (None, 0, [])
            if count is None:
                b.add(sec, f"{label} {check}", "not-readable", _short(block), note)
                continue
            raw = b.raw(f"{check}-{label.replace('/', '_')}.txt", "\n".join(paths)) if paths else None
            status = "ok" if count == 0 and not errors else "warn"
            if status == "warn" and check == "world-writable-dirs" and ignores and not errors:
                status, note = "info", note + ": local only, the folder ignores permissions"
            b.add(sec, f"{label} {check}", status,
                  f"{count}" + (f", {errors} unreadable directories" if errors else ""),
                  f"{note}" + (f"; examples {raw}" if raw else ""))
        du = blocks.get(f"du {root}")
        sizes = re.findall(r"^(\d+)\s", du["out"], re.MULTILINE) if du else []
        if sizes:
            b.add(sec, f"{label} size", "info", cg.gib(int(sizes[0]) * 1024)
                  + (f", .stversions {cg.gib(int(sizes[1]) * 1024)}" if len(sizes) > 1 else ""))

    sec = "hub"
    cdir = blocks.get("config-dir")
    if cdir and cdir["rc"] == 0:
        # Files: any world bit. Directories: o+w only, o+rx is the norm.
        exposed = [n for n, m in ls_entries(cdir["out"])
                   if (m[0] == "-" and (m[7] == "r" or m[8] == "w")) or (m[0] == "d" and m[8] == "w")]
        b.add(sec, "config folder modes", "warn" if exposed else "ok",
              f"world access: {', '.join(exposed)}" if exposed else "no world access",
              "holds the API key, the GUI password hash and the device key")
    else:
        b.add(sec, "config folder modes", "not-readable", _short(cdir))
    if hub is None:
        b.add(sec, "folders", "not-readable", _short(blocks.get("hub-config")))
    for fid, fol in folders.items():
        # data-sync syncs to Linux nodes and keeps permissions. device-sync
        # syncs to Windows nodes only and ignores them (baseline, G-45).
        want = "true" if fol.get("path", "").startswith("/device-sync") else "false"
        b.add(sec, f"folder {fol.get('label') or fid}", "ok" if fol.get("ignorePerms") == want else "differs",
              f"{fid}, {fol.get('type')}, {fol.get('path')}, ignorePerms {fol.get('ignorePerms')}",
              f"G-45: ignorePerms {want} expected")
    if blocks.get("rest") is not None:
        b.add(sec, "rest", "not-readable", _short(blocks["rest"]))
        return
    ver = _json(blocks.get("rest version"))
    if ver:
        v = str(ver.get("version", "")).lstrip("v")
        b.add(sec, "version", ("ok" if v == guest_version else "differs") if guest_version else "info",
              f"{ver.get('version')}" + (f", guests run {guest_version}" if guest_version else ""), "G-40")
    else:
        b.add(sec, "version", "not-readable", _short(blocks.get("rest version")), "G-40")
    status = _json(blocks.get("rest status")) or {}
    my_id = status.get("myID", "")
    if status:
        b.add(sec, "uptime", "info", f"{int(status.get('uptime', 0)) // 3600} h")
    conns = (_json(blocks.get("rest connections")) or {}).get("connections")
    if conns is None:
        b.add(sec, "connections", "not-readable", _short(blocks.get("rest connections")))
    else:
        for dev, name in names.items():
            if dev == my_id:
                continue
            c = conns.get(dev, {})
            b.add(sec, f"connection {name or dev[:7]}", "ok" if c.get("connected") else "warn",
                  f"connected {c.get('clientVersion', '')}".strip() if c.get("connected") else "not connected",
                  None if c.get("connected") else "a laptop that is off shows here")
    errs = _json(blocks.get("rest errors"))
    if errs is not None:
        lst = errs.get("errors") or []
        b.add(sec, "system errors", "ok" if not lst else "warn", f"{len(lst)} errors",
              b.raw("hub-system-errors.json", json.dumps(lst, indent=1)) if lst else None)
    for fid, fol in folders.items():
        label = fol.get("label") or fid
        st = _json(blocks.get(f"rest db-status {fid}"))
        if st is None:
            b.add(sec, f"{label} status", "not-readable", _short(blocks.get(f"rest db-status {fid}")))
        else:
            need = st.get("needTotalItems", 0)
            errors = st.get("errors", 0) + st.get("pullErrors", 0)
            b.add(sec, f"{label} status", "ok" if st.get("state") == "idle" and not need and not errors else "warn",
                  f"{st.get('state')}, {st.get('globalFiles')} files, need {need} items "
                  f"({st.get('needDeletes', 0)} deletes), {errors} errors", "G-02")
        fe = _json(blocks.get(f"rest folder-errors {fid}"))
        if fe is not None:
            lst = fe.get("errors") or []
            b.add(sec, f"{label} folder errors", "ok" if not lst else "warn", f"{len(lst)} errors",
                  b.raw(f"hub-folder-errors-{fid}.json", json.dumps(lst, indent=1)) if lst else None)
    for fid, dev in members:
        if dev == my_id:
            continue
        label = folders.get(fid, {}).get("label") or fid
        c = _json(blocks.get(f"rest completion {fid} {dev}"))
        name = names.get(dev) or dev[:7]
        if c is None:
            b.add(sec, f"{label} completion {name}", "not-readable", _short(blocks.get(f"rest completion {fid} {dev}")))
            continue
        pct = c.get("completion", 0)
        b.add(sec, f"{label} completion {name}", "ok" if pct >= 100 else "warn",
              f"{pct:.1f}%, need {c.get('needItems', 0)} items ({c.get('needDeletes', 0)} deletes), "
              f"remote {c.get('remoteState', '?')}", "G-43: held deletes")


# -- run -------------------------------------------------------------------------
def run_remote(target, timeout):
    """(ssh exit status, stdout). stderr stays on the terminal, so a password
    prompt and ssh's own errors show."""
    cmd = ["ssh", *SSH_OPTS, target, "sh -s"]
    p = subprocess.run(cmd, input=SCRIPT.read_bytes(), stdout=subprocess.PIPE, timeout=timeout, check=False)
    return p.returncode, p.stdout.decode("utf-8", errors="replace")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only assessment collector for the NAS hub.")
    ap.add_argument("--target", default=DEFAULT_TARGET, help=f"ssh destination (default {DEFAULT_TARGET})")
    ap.add_argument("--out", help="bundle directory (default: <assessments>/<yyyymmdd>/NAS)")
    ap.add_argument("--timeout", type=int, default=1800, help="seconds for the whole remote run")
    ap.add_argument("--from-transcript", metavar="FILE", help="read a saved transcript instead of running ssh")
    args = ap.parse_args(argv)

    now = dt.datetime.now(dt.UTC)
    if args.out:
        out = Path(args.out)
    else:
        base = cg.DEFAULT_OUT_BASE if cg.DEFAULT_OUT_BASE.parent.is_dir() else Path.cwd() / "assessments"
        out = base / now.strftime("%Y%m%d") / "NAS"
    if out.exists() and any(out.iterdir()):
        out = out.with_name(out.name + now.strftime("-%H%M%S"))
    print(f"==> {COLLECTOR_ID}")

    if args.from_transcript:
        text, ssh_rc = Path(args.from_transcript).read_text(encoding="utf-8"), 0
    else:
        print(f"==> Running collect-nas.sh on {args.target} (agent forwarding off)", flush=True)
        try:
            ssh_rc, text = run_remote(args.target, args.timeout)
        except subprocess.TimeoutExpired:
            sys.exit(f"collect-nas: no answer from {args.target} within {args.timeout} s")
    blocks = parse(text)
    if not blocks:
        sys.exit(f"collect-nas: no output from {args.target} (ssh exit {ssh_rc})")

    runner = cg.Runner(use_sudo=False)
    old_umask = cg.os.umask(0o002)
    try:
        b = cg.Bundle(out)
        print(f"==> Writing the bundle to {out}")
        b.raw("transcript.txt", text)
        try:
            assess(b, blocks, guest_syncthing_version(runner))
        except Exception as e:  # noqa: BLE001 - keep the transcript and what was checked
            b.add("collector", "collector-error", "error", f"{type(e).__name__}: {e}")
        if ssh_rc != 0:
            b.add("collector", "ssh", "warn", f"ssh exit {ssh_rc}")
        _, head, _ = runner.run(["git", "-C", str(cg.REPO), "rev-parse", "--short", "HEAD"])
        master = (cg.REPO / "00.host-config" / "build_version").read_text().strip()
        meta = {
            "schema": SCHEMA, "host": _short(blocks.get("host")), "collected_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "collector": str(HERE), "collector_version": COLLECTOR_VERSION, "collector_sha256": SELF_SHA,
            "collector_id": COLLECTOR_ID, "master": f"{head.strip()} recipe {master}",
            "options": {"target": args.target, "from_transcript": bool(args.from_transcript),
                        "run_from": socket.gethostname()},
        }
        (out / "collect.json").write_text(json.dumps({**meta, "items": b.items}, indent=1, default=str) + "\n",
                                          encoding="utf-8")
        cg.write_summary(b, meta)
        hits = cg.secret_scan(out)
    finally:
        cg.os.umask(old_umask)
    counts = {s: sum(1 for i in b.items if i["status"] == s) for s in cg.STATUSES}
    print("==> " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
    if hits:
        print("    WARNING: the secret scan redacted lines in:", file=sys.stderr)
        for f, n in hits:
            print(f"      {f}:{n}", file=sys.stderr)
    print(f"==> Summary: {out / 'collect.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
