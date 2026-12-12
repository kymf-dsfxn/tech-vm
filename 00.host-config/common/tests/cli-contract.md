# CLI contract for the guest operator commands

The behaviour the Python ports must preserve. Message wording is a design
artifact (cause before symptom; "not readable" is never reported as absent)
and is ported verbatim; deviations are listed in the port's commit message.

## data-disk

- Commands: `init | unlock | lock | status`; options `--force`, `--brief`
  (status), `-h/--help`. Unknown command or option: usage to stderr, exit 1.
- `status` runs without root; every other command requires root and says
  "needs root. Try: sudo data-disk <cmd>".
- Exit codes: 0 success (including a skipped gated service), 1 on `die`.
  `status` (and `status --brief`) instead exits per disk state, so login
  tooling can act on it without parsing text: `unlocked`=0, `locked`=1,
  `opened`=2, `uninitialised`=3, `absent`=4, `unknown`=5, `occupied`=6.
- States: the seven-word vocabulary in `platform_node.STATES`, classified
  observable-first.
- `init` refuses an `occupied` device even with `--force`, and refuses to
  reuse a partition that carries a filesystem other than LUKS unless `--force`.
- Output prefixes: `==> ` (log), four spaces (info), `    WARNING: ` to
  stderr (warn), `ERROR: ` to stderr (die).
- `lock` refuses, before stopping anything, while a live smbd process holds
  files open on the data disk (unless `--force`). It then ends any smbd
  process still holding the mount (an idle connection) with SIGTERM, but only
  when `smbstatus --json` answered. A busy `umount` without `--force` prints
  the `fuser -vm` list, restarts the gated services, and exits 1.
- MOTD consumes `status --brief` (one line, `data disk: ...`), followed by
  `sync-node status --brief`.
- `init` and `unlock` create `share/` (`2775 dsfxn:dsfxn`), `.platform/`
  (`0750 root:dsfxn`), `podman-storage/` and `work-data/` (both `00755
  kymf:kymf`, so no setgid). An empty `work/` (the 2.5.0 name) is removed; one
  with content stays, with a warning. Nothing is moved.
- `init` and `unlock` open LUKS without `--allow-discards` (D5). A mapper that
  is already open keeps its flags.
- `init` formats with one inode per 64 KiB (`mkfs.ext4 -i 65536`). A disk
  formatted before 2.6.3 keeps its inode count.
  They write `share/.stignore` (`#include .stglobalignore`) only when
  `.stglobalignore` exists and `.stignore` does not, and never rewrite it.
- `unlock` then runs `~/bin/ssh-keys-sync` as the named user when it is
  executable. A failure warns and the unlock still succeeds.

## ssh-keys-sync and the SSH config

- `ssh-keys-sync` copies each `KEYS` entry from the share to `~/.ssh/keys` at
  `0600`. An entry is a share-relative path with an optional `:NAME` for the
  copy; without it the copy keeps the file name. Exit 1 when a key is absent
  or unreadable. It never changes the share copy.
- `~/.ssh/config` and `03.host-windows/ssh/config` are renderings of
  `ssh/ssh_config.template` by `ssh/render-ssh-config.py`, never edited by
  hand. `--check` exits 1 when a committed rendering is stale.
- In both renderings the cosng block comes first, and every cosng host
  resolves to `identitiesonly yes`, `forwardagent no` and one key. The guest
  rendering names exactly the keys that `ssh-keys-sync` copies. ControlMaster
  is in the guest rendering only. The VM blocks, with `forwardagent no`, are in
  the Windows rendering only.

## sync-node

- Commands: `identity | id | render | ensure | marker | status | gui |
  normalise | verify | folder-type`, and `identity export | identity import`;
  options `--force`, `--quiet`, `--create` (marker), `--check` (normalise,
  identity export), `--brief` (status), `--progress` (verify), `--out FILE`
  (identity export), `-h/--help`. A command that takes no argument refuses one.
- `status`, `gui` and `marker` (report mode) run without root. `id` refuses
  without root (identity behind 0700), and never says "no identity" to an
  unprivileged caller: that would send the operator to `identity`.
  `normalise` needs root.
- The GUI address is read from the rendered config, then the template, then
  the default `0.0.0.0:8384`. Never a constant.
- `status --brief` prints one line only when the folder has pull errors, and
  nothing otherwise, including when it cannot ask the daemon. Exit 0 always.
- `normalise` never changes `.stversions`, symlinks, git objects or private
  keys (`*/security-keys/*`, `*.key`), and never removes a mode bit.
  `normalise --check` changes nothing and exits 1 when any fault is found.
- `--quiet` silences log/info, never warn.
- Refusal semantics that must not change: `identity` refuses to replace
  without `--force`; `render` refuses to overwrite without `--force`, refuses
  surviving MANUALLY_FIX_ (names the file to edit, repository copy) and
  surviving AUTOFILL_ (says fix the build, not the node); `marker --create`
  refuses an empty share without `--force`.
  The shipped template holds no MANUALLY_FIX_ token, so that refusal is
  normally unreachable. It stays in the contract regardless: it is the guard
  for any value a later change adds, and an empty token set is the normal
  state, not a retired check.
- `status` reports unfilled template values as work to do only when the node
  has no config. With a config present the template cannot reach the node
  (`render` will not overwrite), and the row must say so instead of naming an
  edit. Unprivileged callers cannot read the config and must get the
  conditional wording, never a guess.

### sync-node refresh commands (vm-gaps-2, procedure 03)

- `verify`, `identity export --out`, `identity import` and `folder-type` need
  root. `identity export --check FILE` does not.
- `verify` rescans, waits for idle, then passes only when: state `idle`; no
  local need; no pull errors, folder errors or folder error text; no
  receive-only changed items; the hub connected; the hub's completion 100 with
  need items 0, need deletes 0 and remote state `valid`. Exit 0 only on a pass.
  The hub is the one device with `introducer="true"` in the config; none or
  two is an error. `--progress` only reports: no rescan, no wait, no walk.
  verify changes nothing but the rescan.
- The identity bundle holds `cert.pem`, `key.pem` and `config.xml`, plus
  `https-cert.pem` and `https-key.pem` when present, and a manifest with each
  file's SHA-256 and the device ID. Never the index database. Encrypted with
  `openssl enc -aes-256-cbc -pbkdf2 -iter 600000`; the passphrase (12
  characters or more) goes through a pipe, never argv or the environment.
- `identity export` refuses to replace FILE without `--force`, refuses when
  cert.pem does not give the daemon's device ID, and reads the written file
  back before it reports success.
- `identity import` refuses, and writes nothing, unless: the disk is mounted;
  the share holds the bundle config's marker and nothing else; the state
  directory is empty; the service is not active. No option overrides this. It
  writes the files `0600 stsync:dsfxn`, sets the folder to `receiveonly`
  (only that attribute changes), and never starts the service. A device ID
  that differs after the write is an error.
- `identity import` also copies the versioning of the image's template into
  the folder and the folder defaults of the imported config, and prints each
  entry it changed. Only those two elements change; a second run changes
  nothing. A template without versioning, or a folder with two versioning
  elements, stops the import before it writes anything.
- `folder-type sendreceive` refuses unless the folder is idle, needs nothing
  and has no locally changed items; `--force` overrides. The type is changed
  through the REST API and read back.

## share-clean

- Usage: `share-clean [PATH ...] [--venvs] [--dist] [--build] [--all] [--apply]`.
  PATH defaults to the current directory. Dry run unless `--apply`.
- Default kinds: `target` beside a `pom.xml`, and `__pycache__`,
  `.pytest_cache`, `.ruff_cache`, `.mypy_cache`. Opt-in: `.venv` (with a
  `pyvenv.cfg`), `dist` (beside `pyproject.toml`, `setup.py`, `setup.cfg` or
  `package.json`), `.build`.
- Refuses a PATH outside the share or inside `.stversions` (exit 1 with a
  message). Never follows a symlink, never descends into `.git`,
  `.stversions` or `node_modules`, never descends into a chosen directory.
  A venv (a directory with `pyvenv.cfg`) is one unit: removed whole with
  `--venvs`, else never entered.
- Keeps, and lists with the reason, a candidate that holds a tracked file,
  that git does not ignore, or that is outside a git work tree. The
  tracked-file check runs first.
- Runs without root. Under sudo, git runs with `safe.directory=*`, read-only.
- Exit 0 when nothing failed, 1 when a removal failed (usually permissions).

## vscode-server-prune

- Usage: `vscode-server-prune [--dry-run] [--keep N]`. Runs as the user, from
  the weekly `vscode-server-prune.timer` (enabled globally, user units).
- Keeps the N newest builds in `~/.vscode-server/cli/servers` (default 2, at
  least 1), in the order of the server's `lru.json`, then by mtime, and every
  build a process of this user runs from. Removes the other builds, their
  `code-<commit>` launchers, and cached extension installers older than one
  day. Rewrites `lru.json` to the kept builds.
- Touches only names of the form `Stable-<40 hex>` (or Insiders, Exploration)
  and `code-<40 hex>`, never follows or removes a symlink, and works only below
  `~/.vscode-server`. `--dry-run` changes nothing.
- Exit 0 when done, also without `~/.vscode-server`; exit 1 on an error.

## The machine-consumed interfaces (must stay stable)

- `data-disk init` invokes `sync-node marker --create --force`, tolerating
  failure with a warning.
- `guest-firstboot.sh` invokes `platform_node.py data-device` (the data disk
  and its partition on one line, exit 1 when the slot is ambiguous),
  `platform_node.py state --device ... --partition ... --mapper ... --mount ...`
  (one of the seven states on stdout) and
  `platform_node.py marker-name --template ...`.
- `make-manifest.py` imports `platform_node.STATES` for `--data-state`.
- systemd: the drop-in conditions test the mount and the rendered config
  path; nothing else machine-parses these commands' output.
