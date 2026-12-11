# utils/assessment

Read-only collectors that gather the facts a gap assessment needs, in a fixed
form, so that each assessment compares like with like. They live in tech-vm
because they read the master definition (`packages.list`, the payload,
`build_version`, the vm-definitions) and must change in the same commit as the
recipe.

| Collector | Runs on | Reads |
| --- | --- | --- |
| `guest/collect-guest.py` | each Ubuntu guest, as the named user | build identity, OS disk use, packages, installed and home files against the master, shell environment, data disk and node-local state, podman, Syncthing (REST, read-only), SSH, toolchain, Samba |
| `windows/Collect-Host.ps1` | each Windows laptop | CPU core classes, power and virtualisation settings, free space, VMware Workstation and `vmnet8`, the VM inventory with real and nominal disk sizes, ISOs, the SSH setup and agent use |
| `nas/collect-nas.py` | a guest, against the NAS over ssh | QTS version, volume free space, snapshots and their age, the hub container, the hub folder roots (ignore files, `.@__thumb`, world-writable entries, size), the modes of the hub's config folder, and the hub's REST view: version, connections, folder state, completion for each device |

`guest/share_scan.py` is the permission-model scan of the share. `collect-guest.py --share`
runs it. Its first five checks are those of `sync-node normalise`, with the same rules.

`manifest/share-manifest.py` is not a collector. It is the content check of
the VM total refresh: a list of every file in the share before the refresh,
compared with the list after it.

## Rules

1. Read-only. A collector changes nothing. The guest collector uses `sudo -n`
   for reads only. Without it, a root-only fact reads `not-readable`, never
   `missing`. It never asks Syncthing to scan, pause or change anything.
   The share scan runs as the named user, never through `sudo`, because it is
   code from the group-writable share.
2. No secrets in the bundle. Keys are reported as present, mode, owner and
   fingerprint. API keys are used in memory and never written. Every raw file
   passes a mask, and a final scan redacts any line that still matches a
   secret pattern and prints where.
3. Offline by default. `--network` (`-Network`) adds probes: GitHub `ssh -T`
   and the hub port. Nothing connects to the cosng hosts. The NAS collector
   connects to the NAS only, with agent and every other forwarding off.
4. Each check has one status: `ok`, `differs`, `missing`, `not-readable`,
   `warn`, `info` or `error`. A note names the gap ID it relates to.
5. The schema carries a version (`tech-vm.assessment.guest/1`,
   `tech-vm.assessment.windows-host/1`, `tech-vm.assessment.nas/1`).
6. Each collector carries its own version, and prints it with a short SHA-256
   of its own file as the first console line and the second line of
   `collect.txt`. Bump the version in every change to a collector: patch for
   a fix, minor for a new check, major with the schema.

## Current versions

| Collector | Version |
| --- | --- |
| `guest/collect-guest.py` | 1.2.2 (with `guest/share_scan.py`) |
| `windows/Collect-Host.ps1` | 1.1.0 |
| `nas/collect-nas.py` | 1.1.0 (one hash over it and `collect-nas.sh`) |
| `manifest/share-manifest.py` | 1.0.0 (`--version`, and line 1 of each manifest) |

A copy that prints an older version, or the same version with a different
hash, is stale. `Collect-Host.ps1` compares itself with the share copy on
`S:` when that drive is up, and warns when they differ. Without `S:`, compare
the first console line with this table.

## Running

Guest, from the share checkout:

```bash
/srv/dsfxn/share/10.dev/10.repos/gh-dsfxn/tech-vm/utils/assessment/guest/collect-guest.py
```

It takes under a minute. The bundle goes to
`wd.virtual-machines/assessments/<yyyymmdd>/<host>/` in the share when that
folder exists, else to `./assessments/`. `--out DIR` overrides it.
`--sections build,syncthing` runs a subset. `--no-sudo` skips every `sudo`.
`--share` adds the permission-model scan of the share: about 6 seconds for
190,000 files, with up to 10 example paths for each check in
`raw/share-scan.txt`. It runs alone too:
`guest/share_scan.py [--root DIR] [--json]`.

NAS, from a guest, as the named user:

```bash
/srv/dsfxn/share/10.dev/10.repos/gh-dsfxn/tech-vm/utils/assessment/nas/collect-nas.py
```

It runs `collect-nas.sh` on `dsfxn@sync.disfix.net`, the hub's name, which
resolves to the NAS on the home LAN, through `ssh ... 'sh -s'`
(`--target` changes the account), so nothing is copied to the NAS, and asks
for the password if no key works. The bundle goes to
`assessments/<yyyymmdd>/NAS/`. The hub API key stays on the NAS: the script
reads it from the hub's `config.xml` and gives it to `curl` on stdin, never
in an argument. Without read access to `config.xml` the REST checks read
`not-readable`, and without access to `docker` so do the container checks.
The health check needs neither. `--from-transcript raw/transcript.txt`
rebuilds a bundle from a saved run.

Windows host, in a normal PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\Collect-Host.ps1
```

The bundle goes to `C:\local-data\k-vm\_assessments\<yyyyMMdd>\<COMPUTERNAME>\`.
Copy it into `wd.virtual-machines\assessments\<yyyymmdd>\` beside the guest
bundles. An elevated run adds BitLocker, Defender and, on some builds, the
power-throttling list.

Share manifest, on a guest, as the named user (no root without `--hash`):

```bash
M=/srv/dsfxn/share/10.dev/10.repos/gh-dsfxn/tech-vm/utils/assessment/manifest/share-manifest.py
$M make --root /srv/dsfxn/share --out manifest.pre.txt
$M diff manifest.pre.txt manifest.post.txt --since 2026-12-11T10:00:00Z
```

`make` takes about 6 seconds for 190,000 files. `--hash` reads every file and
takes as long as reading the whole share. `diff` exits 0 when nothing needs an
answer. Every file only in the old manifest needs one, and so does every file
in the new manifest that changed before `--since`.

## The bundle

```text
collect.json   schema, host, time, options, and one item per check
collect.txt    the checks that need attention first, then all checks by section
raw/           command outputs and diffs, one file each, masked
```

An item:

```json
{"section": "os-disk", "check": "swap-file", "status": "warn",
 "value": "/swap.img 4.00 GiB, not active", "note": "G-28"}
```

## Tests

```bash
python3 -m unittest discover utils/assessment/tests
```

The tests cover the mask, the secret scan, the `/etc/gitconfig` comparison
and the summary order, and for `share-manifest.py` the ignore rules, the
skipped entries, odd file names and the diff sections. The share scan tests
build a fixture tree, one entry for each check, and prove that the five
shared checks give the same paths as `sync-node normalise`. The NAS tests run
`collect-nas.sh` under dash, busybox sh and bash against a fake NAS tree with
stub `curl` and `docker`. They check every section, that the API key is in no
`curl` argument, no output and no bundle file, and that shellcheck and
`shfmt -d -i 4` pass. `Collect-Host.ps1` parses cleanly and passes
PSScriptAnalyzer 1.22 at warning level, apart from `Write-Host` for console
progress. A Linux PowerShell container proves that a failed section does not
stop the run. Its first run on a real Windows host is its real test.
