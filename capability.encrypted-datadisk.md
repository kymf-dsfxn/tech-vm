# Capability: encrypted data disk

The platform data root (`/srv/dsfxn`) lives on a LUKS-encrypted second disk
(VMware slot `scsi0:1`, normally `/dev/sdb`), unlocked only by a deliberate
operator action after an SSH login.
This document is the design record. The implementation is
`00.host-config/common/guest-bin/data-disk` (the operator command),
`provision/guest-install.sh` (install-time mechanism),
`provision/guest-firstboot.sh` (first-boot detection), the shared
`guest-bin/platform_node.py` library, and the drop-ins of the services that
consume the data root.

## Threat model and premise

Two facts drive everything here.

A stolen or copied disk must carry nothing. The data root and every consumer's
state under it - including the Syncthing identity, config and index database
(see `capability.data-synchronisation.md`) - live on the encrypted disk. The OS
disk carries mechanism only: commands, units, templates, accounts.

A VM must boot unattended. `vmrun` start/stop cycles run with no console
window, so nothing at boot may ever wait for a passphrase. The data root is
simply absent until someone unlocks it, and every service that needs it is
built to tolerate that.

The passphrase is only ever typed at the `data-disk` prompts. Nothing persists
it: no keyfile, no crypttab, no host-side escrow. Lose it and the data is gone.

LUKS is opened without `--allow-discards` (decision D5). VMware Workstation
offers the guest no discards: on the canary, `lsblk -D` showed `DISC-MAX 0B`
for a pvscsi disk with `virtualSSD` and for an NVMe disk. Discards would show
an observer of the vmdk which blocks are free and would return no space. So
the sparse data vmdk only grows, and freed space inside LUKS stays allocated
on the host. A total refresh, which creates a new data disk, is the way to
shrink it.

For the same reason, ext4's own metadata costs host disk from the first
mount: its inode tables and journal are written through LUKS. `init` formats
with one inode per 64 KiB instead of the default one per 16 KiB. On a
512 GB disk that is 8.4 M inodes and 2 GiB of tables instead of 33.5 M and
8 GiB. 0020 used 0.85 M inodes in December 2026.

## Never unlocked at boot

Three installation choices enforce this, all made by `guest-install.sh`:

- No `/etc/crypttab` entry, so nothing can trigger a `systemd-ask-password`
  prompt during boot.
- The `/etc/fstab` entry is `noauto`, so the mount is not pulled into
  `local-fs.target`. It still gives systemd enough to derive a
  `srv-dsfxn.mount` unit that services can bind to, which is why the entry is
  written at install time rather than at first boot.
- `cryptsetup-bin` is installed rather than `cryptsetup`, so there are no
  initramfs unlock hooks either.

`guest-firstboot.sh` detects and records the disk state but never touches the
disk: no format, no unlock, no mount. Detection needs the running kernel, which
is why it happens at first boot rather than at install.

## Lifecycle

```sh
sudo data-disk init      # one-time per disk: partition, luksFormat, mkfs.ext4,
                         # share layout and folder marker
sudo data-disk unlock    # cryptsetup open, mount, permissions, gated services up
sudo data-disk lock      # idle SMB clients off, gated services down, umount,
                         # cryptsetup close
     data-disk status    # current state; runs without root, see below
sudo data-disk lock --force   # kill the holders when umount says busy
```

`init` refuses a disk that already carries a LUKS header unless `--force`,
which is what makes attaching an existing data disk safe. `unlock` is
idempotent. `lock` refuses a busy mount and prints the `fuser -vm` holder list
rather than doing anything destructive, then restarts the gated services, so a
refused lock leaves the node as it found it. An idle SMB connection is not a
holder, and `lock` ends it itself (see "Samba: the deliberate exception").

`data-disk status --brief` also runs at login via
`/etc/update-motd.d/98-data-disk`: with manual unlock, "is the data disk up
right now?" is the first thing an operator wants to know.

## Honest reporting without root

`status` runs as any user, but two of the facts it reports are privileged, and
it says so rather than guessing:

| Fact | Readable by | Why |
| ---- | ----------- | --- |
| device, partition, mapper nodes | anyone | `[[ -b ]]`, a stat |
| mount, permissions, usage | anyone | mount table and `df` |
| LUKS header and UUID | root | `/dev/sdb1` is `brw-rw---- root:disk`, so `cryptsetup isLuks` gets EACCES |
| SMB password set? | root | `pdbedit` reads the tdbsam under `/var/lib/samba/private/` |

The distinction matters because the two answers have opposite remedies. An
unreadable header is not "no header": reporting the latter invites
`data-disk init`, which reformats. So an unprivileged caller sees
`not readable as kymf - run: sudo data-disk status`, and the state reads
`unknown` rather than `uninitialised`.

This is a general rule for every status surface on the platform: **never
report "absent" for "not allowed to look"** when the two have different
remedies. `sync-node status` follows it for the identity, config and daemon
readback behind `0700` on the encrypted disk.

The observable states are also tested first. A mounted filesystem means
`unlocked` and an open mapper means `opened` whatever the header says, and both
are readable by anyone, so only a disk that is neither needs the header at all.

Both disks are chosen by VMware slot, not by size or kernel name.
`create-vm-instance.py` puts the core disk in `scsi0:0` and the data disk in
`scsi0:1`. The autoinstall installs the OS on the disk whose udev `ID_PATH`
matches `*-scsi-0:0:0:0`, and stops if there is none. `platform_node.py
data-device` resolves `/dev/disk/by-path/*-scsi-0:0:1:0` to the data disk for
`data-disk` and `guest-firstboot.sh`, and refuses if two disks match (a second
SCSI controller). Before 2.5.0 the autoinstall took the smallest disk, and a
canary with a data disk smaller than its core disk got the OS on the data disk.

A disk with anything else mounted from it is `occupied`, tested before the
header for the same reason. This is the OS disk in the data slot: its EFI
partition has no LUKS header, and calling that `uninitialised` invites `init`
onto the EFI partition. `init` refuses an `occupied` disk even with `--force`.

The state vocabulary is seven words - `absent` / `unlocked` / `opened` /
`occupied` / `uninitialised` / `unknown` / `locked` - and there is exactly one classifier:
`platform_node.py`, used by `data-disk status`, called by `guest-firstboot.sh`
through its CLI, and imported by the manifest's `--data-state`. It is
unit-tested without a VM (`00.host-config/common/tests/`).

## The bare mountpoint invariant

While the disk is locked, `/srv/dsfxn` is an ordinary empty directory on the
root filesystem. Anything written there lands on the OS disk and is silently
shadowed the moment the real disk mounts - and to a sync tool, that shadowing
reads as "the user deleted everything".

So the bare mountpoint is created `0500 root:root`, and `data-disk lock`
re-asserts that after unmounting and warns if it finds stray entries. Once
mounted, the ext4 root inode carries its own `2775 dsfxn:dsfxn`; the two
permission sets are independent, so this costs nothing while unlocked.

The folder marker invariant in `capability.data-synchronisation.md` is the same
hazard guarded from the other side: this invariant stops writes landing on the
OS disk, that one stops a sync tool reading a bare mountpoint as a mass delete
at every peer.

## Layout and ownership

Four directories on the mounted filesystem, created by `data-disk` and
nothing else:

- `/srv/dsfxn/share`, `2775 dsfxn:dsfxn` - what replicates and what SMB serves.
- `/srv/dsfxn/.platform`, `0750 root:dsfxn` - each consumer's own state,
  invisible over SMB.
- `/srv/dsfxn/podman-storage`, `0755 kymf:kymf` - the named user's podman
  graphroot (`~/.config/containers/storage.conf`, written by
  `guest-install.sh`). Node-local, not replicated: it sits beside `share/`,
  not inside it.
- `/srv/dsfxn/work-data`, `0755 kymf:kymf` - the work area for container and build
  output that must not replicate: test databases, migration work trees, test
  results with generated names. Node-local, like the graphroot. A container
  that writes here needs no `--userns=keep-id`, because nothing here
  replicates; a container that must write into the share does.

`init` creates them on the provably new filesystem; `unlock` re-asserts them.
The two node-local directories get mode `00755`, which also clears the setgid
bit that the data root would hand down. `unlock` removes an empty
`/srv/dsfxn/work`, the name before 2.6.0, and warns about one with content.

Nothing else creates a directory beside `share/`. The data root is
`2775 dsfxn:dsfxn`, so a directory a tool creates there itself inherits group
`dsfxn` and the setgid bit. That broke rootless podman on one node: podman
created its graphroot as `2700 kymf:dsfxn`, gid 500 has no mapping in the
named user's user namespace, and every overlay mount failed. Put new
node-local output under `work-data/`, or add the directory to `ensure_data_layout`
in `data-disk` with explicit ownership.
No consumer command may create the share: a command that can conjure an empty
share is a command that can tell every peer the share was emptied. (There is
also a mechanical block: a consumer running inside the packaged Syncthing
unit's sandbox could not set the setgid bit anyway - see the seccomp note
below.)

The platform UID/GIDs are pinned (`dsfxn` 500, `dsfxn_node_mgmt` 501, `stsync`
502) so a data disk moved between nodes keeps valid file ownership across a
platform rename: `chown dsfxn:dsfxn` resolves to the same `500:500` the
previous name did.

## Consuming the data root: the gated-service pattern

Any service that consumes the data root must not run while it is locked. Three
steps; the first two are always required, the third applies to any service that
needs setup before it can start.

1. A systemd drop-in binding it to the mount, so an out-of-band `umount` takes
   it down too:

   ```ini
   # /etc/systemd/system/<svc>.service.d/data-disk.conf
   [Unit]
   After=srv-dsfxn.mount
   BindsTo=srv-dsfxn.mount
   ConditionPathIsMountPoint=/srv/dsfxn
   ```

   `BindsTo` handles teardown. The condition handles startup: it skips the unit
   while the disk is locked rather than letting it run against a bare
   mountpoint. A failed condition is not a failed unit - systemd logs
   "Condition check resulted in ... being skipped" and `systemctl start` still
   returns success. That is the point: a node that is not set up yet is not a
   broken node, and `data-disk unlock` should not report one as the other.
   `unlock` names skipped services explicitly, because the skip is otherwise
   silent.

2. An entry in the `DATA_DISK_SERVICES` array at the top of
   `common/guest-bin/data-disk`,
   so `unlock` starts it and `lock` stops it (in reverse order) around the
   mount.

3. If it needs state that only an operator can create, a second condition
   naming that state, not an `ExecStartPre` hook:

   ```ini
   ConditionPathExists=/srv/dsfxn/.platform/syncthing/config.xml
   ```

   The condition gives the same guarantee as a hook - the service cannot run
   before its state exists - without a privileged process, and it reports the
   state correctly. A node that is installed but not set up yet is skipped,
   where a failing hook makes it a failed unit, and upstream's
   `Restart=on-failure` then retries the same error until the start limit stops
   it. (Measured: `RestartSec=1` retried four times in two seconds.) Order the
   condition after the mount, so an absent path is a real answer rather than an
   artefact of testing too early.

   Reach for `ExecStartPre` only when something must happen on every start, and
   read what the `+` prefix does first. `+` lifts `User=`, `Group=`,
   `CapabilityBoundingSet=`, `AmbientCapabilities=` and the filesystem
   namespacing options. It does **not** lift the seccomp options, and
   `RestrictSUIDSGID=true` is one of them: under it, any `chmod` carrying the
   setgid bit is denied, even as root.

Syncthing is the worked example; its drop-in and settings are covered in
`capability.data-synchronisation.md`.

## Samba: the deliberate exception

`smbd` is enabled and stays running whether or not the disk is unlocked, so the
host always sees a live SMB server and gets a clear "share not available"
rather than "host unreachable". It is not in `DATA_DISK_SERVICES` and has no
`BindsTo` drop-in. The `[dsfxn]` share stanza gates itself instead:

```ini
root preexec = /usr/bin/findmnt --mountpoint /srv/dsfxn
root preexec close = yes
```

A non-zero `root preexec` with `root preexec close = yes` tears the connection
down before any I/O reaches the directory. The test is on the mount, not the
share directory, which is the right question: the share lives inside the mount,
so a bare mountpoint has no share to serve.

Staying up has one cost at `lock`. smbd serves each client connection from its
own process, and that process keeps its working directory in the share for as
long as the connection lives. Windows keeps an idle SMB connection open for
reuse after the drive is unmapped, so an idle client alone makes `umount`
report busy (seen on 2026-12-09: a `k-ctrl stop` failed three lock attempts on
exactly this). `lock` therefore separates the two cases before it stops
anything:

- Files a client still has open (from `smbstatus --json`, live smbd processes
  only) are a real holder. `lock` lists them and refuses, unless `--force`.
- Otherwise every smbd process still holding the mount is idle. `lock` ends
  it with SIGTERM, which looks to the client like a dropped connection. The
  client reconnects on demand, and `root preexec` refuses it once the disk is
  locked.

If `smbstatus` cannot answer, `lock` ends no smbd process and leaves it to the
ordinary busy check.

The share points at `/srv/dsfxn/share` (one level below the data root, so
`.platform` is never served). Four settings make every SMB write match the
platform permission model:

```ini
force group = dsfxn
force create mode = 0664
force directory mode = 2775
nt acl support = no
```

The masks (`create mask = 0664`, `directory mask = 2775`) only limit bits.
The `force` settings set them, and `force group` holds even below a directory
that lost its setgid bit, where a Windows save would otherwise land in the
named user's private group. `nt acl support = no` matters more than it looks.
Office copies the Windows security descriptor on save. With NT ACL support on,
Samba maps that descriptor to a POSIX ACL, and the ACL mask shows in the group
mode bits: a `0664` file reads as `0674`. Syncthing replicates the mode bits
but not the ACL, so the access model then differs from node to node. Measured
before the change: 21 to 37 files per node carried such ACLs.

`veto files` hides the folder marker, so a tidy-up from a client cannot delete
the guard, and `.stversions`, which the named user cannot delete in anyway. A
per-host list can add names; none ships (see `capability.host-data-access.md`,
"What the share serves").

The SMB password is not set during the build - `smbpasswd` is interactive and
`guest-firstboot.sh` must stay non-interactive. Set it once over SSH with
`sudo smbpasswd -a kymf`; `data-disk status` reports whether it is set.

From the Windows host: `net use X: \\<guest ip>\dsfxn /user:kymf`. While the
disk is locked the mapping is refused, which is the design reporting itself.
