#!/usr/bin/env python3
"""share-manifest.py - the content check of the VM total refresh.

  share-manifest.py make --root /srv/dsfxn/share [--hash] --out FILE
  share-manifest.py diff OLD NEW [--since 2026-12-11T10:00:00Z]

`make` walks a synced tree and writes one sorted line per file and symlink:
type, size, mtime (UTC, whole seconds), SHA-256 (with --hash, else "-") and
path. It leaves out what never syncs: the top-level .stversions and .stignore,
Syncthing's temporary files, and the patterns of the tree's .stglobalignore.
Without --hash it reads no file content, so it runs without root.

`diff` lists files only in OLD, files only in NEW, and files that differ. With
--since, each list of NEW files splits into "changed after" (expected: other
nodes kept working) and "changed before" (needs an answer). Every file only in
OLD needs an answer, because a manifest cannot tell a delete on another node
from a loss: confirm each on the hub. Exit 0 when nothing needs an answer.

The refresh procedure (vm-gaps-2, 03.procedure.vm-total-refresh.md) runs it in
step 1.6 and check C3. Python 3 stdlib only. Read-only on the tree.
"""

import argparse
import datetime as dt
import hashlib
import os
import re
import socket
import stat
import sys

VERSION = "1.0.0"
SKIP_TOP = (".stversions", ".stignore")
TEMP_FILE = re.compile(r"^(\.syncthing\..*\.tmp|~syncthing~.*\.tmp)$")
HASH_CHUNK = 1 << 20


# -- Ignore patterns ------------------------------------------------------------
# The same glob rules as the daemon, applied to the raw .stglobalignore file:
# a pattern without a leading / matches at any depth, and a pattern that
# matches a directory ignores everything under it.

def _glob_regex(pattern):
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
                out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
                i = end
        elif char == "\\" and i + 1 < len(pattern):
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


def parse_ignores(text):
    """([(regex, ignore)], notes) from .stglobalignore text. First match wins.
    An #include line is not followed, and is noted."""
    rules, notes = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            notes.append(f"not followed: {line}")
            continue
        if line.startswith("#"):
            continue
        ignore, flags = True, 0
        while True:
            if line.startswith("!"):
                ignore, line = False, line[1:]
            elif line.startswith("(?d)"):
                line = line[4:]
            elif line.startswith("(?i)"):
                flags, line = re.IGNORECASE, line[4:]
            else:
                break
        anchored = line.startswith("/")
        body = _glob_regex(line.strip("/"))
        regex = body if anchored else f"(?:.*/)?{body}"
        rules.append((re.compile(regex, flags), ignore))
    return rules, notes


def is_ignored(relpath, rules):
    for regex, ignore in rules:
        if regex.fullmatch(relpath):
            return ignore
    return False


# -- make --------------------------------------------------------------------------

def _escape(path):
    return path.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def _unescape(text):
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append({"t": "\t", "n": "\n"}.get(text[i + 1], text[i + 1]))
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _mtime(st):
    return dt.datetime.fromtimestamp(int(st.st_mtime), dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def walk(root, rules, with_hash):
    """Yield (type, size, mtime, sha, relpath) and collect read errors."""
    errors = []
    entries = []
    for top, dirs, files in os.walk(root, topdown=True, followlinks=False,
                                    onerror=lambda e: errors.append(f"{e.filename}: {e.strerror}")):
        rel_top = os.path.relpath(top, root)
        rel_top = "" if rel_top == "." else rel_top + "/"
        if top == root:
            dirs[:] = [d for d in dirs if d not in SKIP_TOP]
            files = [f for f in files if f not in SKIP_TOP]
        dirs[:] = sorted(d for d in dirs if not is_ignored(rel_top + d, rules))
        # A symlink to a directory appears in dirs; os.walk does not enter it.
        names = files + [d for d in dirs if os.path.islink(os.path.join(top, d))]
        for name in names:
            rel = rel_top + name
            if TEMP_FILE.match(name) or is_ignored(rel, rules):
                continue
            path = os.path.join(top, name)
            try:
                st = os.lstat(path)
            except OSError as exc:
                errors.append(f"{rel}: {exc.strerror}")
                continue
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.readlink(path).encode()
                except OSError as exc:
                    errors.append(f"{rel}: {exc.strerror}")
                    continue
                entries.append(("l", len(target), _mtime(st),
                                hashlib.sha256(target).hexdigest(), rel))
            elif stat.S_ISREG(st.st_mode):
                sha = "-"
                if with_hash:
                    try:
                        sha = _sha256(path)
                    except OSError as exc:
                        errors.append(f"{rel}: {exc.strerror}")
                        sha = "ERR"
                entries.append(("f", st.st_size, _mtime(st), sha, rel))
    entries.sort(key=lambda e: e[4])
    return entries, errors


def cmd_make(args):
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"ERROR: {root} is not a directory", file=sys.stderr)
        return 2
    rules, notes = [], []
    ignore_file = os.path.join(root, ".stglobalignore")
    if os.path.isfile(ignore_file):
        with open(ignore_file, encoding="utf-8") as handle:
            rules, notes = parse_ignores(handle.read())
    for note in notes:
        print(f"    note: .stglobalignore {note}", file=sys.stderr)

    started = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries, errors = walk(root, rules, args.hash)
    out_tmp = args.out + ".partial"
    with open(out_tmp, "w", encoding="utf-8") as out:
        out.write(f"# share-manifest {VERSION}\n# root {root}\n# host {socket.gethostname()}\n"
                  f"# started {started}\n# hash {'yes' if args.hash else 'no'}\n"
                  f"# ignore {len(rules)} patterns from .stglobalignore\n")
        out.writelines(f"{kind}\t{size}\t{mtime}\t{sha}\t{_escape(rel)}\n"
                       for kind, size, mtime, sha, rel in entries)
    os.replace(out_tmp, args.out)
    total = sum(e[1] for e in entries if e[0] == "f")
    print(f"==> {len(entries)} entries, {total:,} bytes: {args.out}")
    for line in errors[:20]:
        print(f"    WARNING: {line}", file=sys.stderr)
    if errors:
        print(f"    WARNING: {len(errors)} entries could not be read", file=sys.stderr)
        return 1
    return 0


# -- diff ---------------------------------------------------------------------------

def load(path):
    """{relpath: (type, size, mtime, sha)} and the header lines."""
    entries, header = {}, []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            line = line.rstrip("\n")
            if line.startswith("#"):
                header.append(line)
                continue
            parts = line.split("\t", 4)
            if len(parts) != 5:
                raise ValueError(f"{path}:{number}: not a manifest line")
            kind, size, mtime, sha, rel = parts
            entries[_unescape(rel)] = (kind, int(size), mtime, sha)
    return entries, header


def differs(old, new):
    if old[:3] != new[:3]:
        return True
    hashes = (old[3], new[3])
    return "-" not in hashes and "ERR" not in hashes and old[3] != new[3]


def diff(old, new, since=None):
    """{section: [(relpath, old, new)]}. Sections without --since: only_old,
    only_new, differ. With it, only_new and differ split into _before and
    _after by the NEW mtime."""
    sections = {"only_old": [(p, old[p], None) for p in sorted(set(old) - set(new))]}
    only_new = [(p, None, new[p]) for p in sorted(set(new) - set(old))]
    changed = [(p, old[p], new[p]) for p in sorted(set(old) & set(new)) if differs(old[p], new[p])]
    if since is None:
        sections["only_new"] = only_new
        sections["differ"] = changed
        return sections
    for name, rows in (("only_new", only_new), ("differ", changed)):
        sections[f"{name}_before"] = [r for r in rows if r[2][2] <= since]
        sections[f"{name}_after"] = [r for r in rows if r[2][2] > since]
    return sections


TITLES = {
    "only_old": "Only in OLD. Each needs an answer: deleted or moved on another node, or lost",
    "only_new": "Only in NEW",
    "differ": "Differ",
    "only_new_before": "Only in NEW, changed before --since. Needs an answer",
    "only_new_after": "Only in NEW, changed after --since. Expected",
    "differ_before": "Differ, changed before --since. Needs an answer",
    "differ_after": "Differ, changed after --since. Expected",
}
NEEDS_ANSWER = ("only_old", "only_new", "differ", "only_new_before", "differ_before")


def _side(entry):
    return "-" if entry is None else f"{entry[1]} bytes {entry[2]}"


def cmd_diff(args):
    since = args.since
    if since is not None and not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", since):
        print("ERROR: --since takes a UTC time such as 2026-12-11T10:00:00Z", file=sys.stderr)
        return 2
    old, _ = load(args.old)
    new, _ = load(args.new)
    sections = diff(old, new, since)
    print(f"==> OLD {len(old)} entries, NEW {len(new)} entries"
          + (f", since {since}" if since else ""))
    open_items = 0
    for name, rows in sections.items():
        print(f"\n== {TITLES[name]}: {len(rows)}")
        for rel, before, after in rows:
            print(f"   {rel}   [{_side(before)} -> {_side(after)}]")
        if name in NEEDS_ANSWER:
            open_items += len(rows)
    print(f"\n==> {open_items} entries need an answer")
    return 1 if open_items else 0


def main(argv):
    parser = argparse.ArgumentParser(prog="share-manifest.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)
    p_make = sub.add_parser("make", help="write the manifest of a tree")
    p_make.add_argument("--root", required=True)
    p_make.add_argument("--hash", action="store_true", help="add SHA-256 (reads every file)")
    p_make.add_argument("--out", required=True)
    p_diff = sub.add_parser("diff", help="compare two manifests")
    p_diff.add_argument("old")
    p_diff.add_argument("new")
    p_diff.add_argument("--since", help="UTC time the OLD manifest was made")
    args = parser.parse_args(argv)
    return cmd_make(args) if args.command == "make" else cmd_diff(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
