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
  (`0750 root:dsfxn`), `podman-storage/` and `work/` (both `0755 kymf:kymf`).
  They write `share/.stignore` (`#include .stglobalignore`) only when
  `.stglobalignore` exists and `.stignore` does not, and never rewrite it.
- `unlock` then runs `~/bin/ssh-keys-sync` as the named user when it is
  executable. A failure warns and the unlock still succeeds.

## sync-node

- Commands: `identity | id | render | ensure | marker | status | gui |
  normalise`; options `--force`, `--quiet`, `--create` (marker), `--check`
  (normalise), `--brief` (status), `-h/--help`.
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
