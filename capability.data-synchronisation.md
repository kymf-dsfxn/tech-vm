# Capability: data synchronisation

The platform share replicates across an estate of Windows laptops, the Ubuntu
guests and a NAS hub, using Syncthing. This document is the design record for
the whole capability - estate topology included - because the guest is only one
peer in it. The guest-side implementation is `sync-node` (on the shared
`platform_node.py` library), the config template and the systemd drop-in under
`00.host-config/common/`, all shipped by the ISO. The disk the replica lives
on is `capability.encrypted-datadisk.md`.

## The estate and its topology

| Node | Runs | Role |
| ---- | ---- | ---- |
| laptops A, B, C | Windows, VMware Workstation | user workstations, roaming |
| guests 0010/0020/0030 | Ubuntu behind VMware NAT (`10.66.81/82/83.x`) | the replica that matters, on LUKS |
| QNAP TS-673A | `syncthing/syncthing` container, host networking | hub and introducer, always on |
| OPNsense | home LAN edge | NAT, DDNS, the port forward, and the split-horizon DNS override that resolves the hub name to its LAN address inside the house |

Hub-and-spoke, and it is the only shape that survives the constraints. Each
laptop is sometimes on the home LAN, sometimes on open internet, sometimes
inside a corporate NAT, and any two may or may not share a network. No design
that depends on laptops reaching each other survives that; the hub does. Every
node dials out to one name, and nothing on a laptop or a guest is ever dialled
into.

The hub is a replica, not a backup: a delete propagates to it by design.
Backup is a snapshot of the hub volume, somewhere the mesh cannot reach.

## What replicates

The synced root is never the top of a shared folder or a data disk; it is
always one directory inside it. On the guests, `/srv/dsfxn/share` is synced
and `/srv/dsfxn/.platform` is a sibling holding Syncthing's own state. On the
NAS the container mounts one level below the QTS shared folder root, so QTS's
own `@Recycle`, `@Recently-Snapshot` and `.@__thumb` sit structurally outside
the tree.

Structural exclusion beats ignore patterns for that job: an ignore list is per
device and is not itself synced, so a new node starts with none, and a
forgotten pattern is a data event rather than a warning. A `.stignore` still
earns its place for build output every node wants excluded - put the shared
list in a file inside the share and have each node's `.stignore` contain
`#include ignorepatterns`, since `.stignore` itself does not sync but an
included file does.

## Identity and state placement

The image carries mechanism only: the binary (payload `.deb`, version-pinned by
filename), the packaged unit, the drop-in, the config template, the `stsync`
account and `sync-node`. It carries no device identity and no rendered config,
because both are unique to a node and secret. Baked into an image the identity
would be identical on all three guests, which makes them one device to the hub,
and it would sit on the OS disk where a stolen disk gives it away. The operator
creates both once, on the encrypted disk, after `data-disk unlock`.

The packaged `syncthing@.service` is used as-is, so its sandboxing and upgrades
come for free. The drop-in
(`payload/extra_cfg/syncthing/data-disk.conf`, installed to
`/etc/systemd/system/syncthing@stsync.service.d/`) adds two start conditions
and four service settings and runs no privileged process of its own. The unit
is left disabled: `data-disk unlock` starts it, and the conditions skip it -
skip, not fail - while the disk is locked or the node has no rendered config.
The condition-versus-hook reasoning is in `capability.encrypted-datadisk.md`,
"Consuming the data root".

`stsync` (UID/GID 502) keeps a private primary group so its own state stays
`0700` under a group nothing else joins, and joins `dsfxn` as a supplementary
group, which is what lets it write into the share at all. Its home is
`/nonexistent`, which the packaged unit expects
(`InaccessiblePaths=-/nonexistent`); `STHOMEDIR` in the drop-in names the real
home on the encrypted disk, and in 2.x that one variable covers both the config
and the separate data directory.

## The folder marker invariant

Syncthing refuses a folder whose marker is missing. The marker lives *inside*
the share, on the encrypted disk, so it is absent exactly while the disk is
locked - which is precisely when the folder must be refused, because to a peer
a bare mountpoint reads as "everything was deleted". Measured on 2.1.3: a
fresh node with an empty index against a share with no marker reports state
`error`, error `folder marker missing`, and creates nothing on disk.

Three rules keep the guard load-bearing:

- **The name is non-default on purpose.** It is `.dsfxn-share-marker`, not
  `.stfolder`. Syncthing auto-creates only the default name, so a custom one is
  never recreated behind your back - including on a first start with an empty
  index, which is the case a default marker leaves open.
- **The marker is created only where an empty share is provably a fact.**
  `data-disk init` creates it right after `mkfs.ext4`, the one moment that
  holds (mechanically, by calling `sync-node marker --create --force`).
  Everywhere else, `sync-node marker --create` refuses an empty share without
  `--force`, and never creates the share directory at all: creating the marker
  over an empty share is how a locked disk becomes a mass delete at every peer.
- **The effective name must be read back from the daemon, not the file.**
  `markerName` is a child element; written as an attribute it is accepted and
  silently ignored, and the guard reverts to `.stfolder` with nothing to say
  so. `sync-node status` and `sync-node marker` ask the running daemon and warn
  when config and daemon disagree.

The third rule generalises: **a silently ignored config element removes a guard
without saying so.** Read the effective config back through the daemon after
the first start of every node, as part of bring-up, not as a diagnostic.

Two layers turn a mistake with this invariant - or any bad delete, or
ransomware on one laptop - into an inconvenience. Each node runs simple
versioning: when a change from a peer deletes or replaces a file, the node
keeps the old copy in `.stversions`, at most 5 versions of a file and none
older than 7 days. That is the quick, local net. The backup is the hub's
snapshots: 24 hourly, 7 daily, 4 weekly and 12 monthly. A longer floor on every node cost
7.8 GiB on one guest and duplicated what the snapshots already hold (vm-gaps-2
D16, G-44). Versioning catches only changes that arrive from a peer, so a
delete made on a node itself is recovered from another node's `.stversions` or
from a snapshot. The node template sets the versioning. A refresh keeps the
old node's `config.xml`, so `sync-node identity import` copies the template's
versioning into it.

Recovery is not automatic. A folder already in error stays in error until a
rescan or a service restart, even once the marker is back. The SMB share vetoes
the marker (`veto files = /.dsfxn-share-marker/`) so a tidy-up from a client
cannot delete the guard; `guest-firstboot.sh` reads the name out of the
template (with a fallback literal) so there is one primary source of truth.

## Permission replication

Syncthing replicates contents, names, modification times and permission bits.
It does not replicate ownership: uid/gid move only with `syncOwnership`, which
needs extra capabilities on both ends and is deliberately off. Each device owns
its own copy - `stsync` here, the container uid on the NAS, NTFS ACLs on
Windows - and nothing chosen on one node constrains another.

Permission bits do replicate, and should: the share holds scripts, and the
executable bit is part of the shared view of a file. `ignorePerms` is false on
every Linux node. Measured between two Linux nodes: `0755`, `0640` and `0664`
all replicated exactly.

That only works because every Linux node writes with umask 0002. Files are
then created `0664` and directories `2775`, and those are the modes that
replicate, so faithful permissions and platform group access agree instead of
fighting. At upstream's default a file lands `0640`, that mode replicates
faithfully, and no other account can edit it on any node: one node's hardening
becomes every node's lockout. Hence `UMASK=002` in the hub compose file and
`UMask=0002` in the guest drop-in, overriding the packaged `UMask=7027`. Both
are load-bearing. The umask also decides the mode of files arriving from a node
that ignores permissions - which is every Windows node. What is given up is
that files in the share are world-readable on this guest, on an encrypted disk
whose accounts are the platform's own.

### Setgid does not replicate, and the sandbox must allow it anyway

Only the low nine bits cross the wire; Syncthing masks the mode to `0777`
before sending it. The `2` in `2775` therefore never arrives from anywhere.
Each node regenerates it locally, because the kernel copies both the group and
the setgid bit onto every directory created inside a setgid directory. That is
why group `dsfxn` inheritance holds without anything replicating it, and it is
also why a node that has lost the bit somewhere up its tree quietly stops
inheriting below that point.

Syncthing still has to *set* the bit locally, though: it creates a directory
with `mkdir`, whose mode the umask trims, then chmods it to the intended mode
with the special bits it observed re-applied - `chmod 02775`. An earlier
version of this document treated upstream's `RestrictSUIDSGID=true` as a
harmless leftover of `UMask=7027`. It is not. It is a seccomp filter that
returns `EPERM` for any chmod carrying `S_ISUID` or `S_ISGID`, so it refuses
exactly that call, on every directory, forever.

The failure is quiet in the worst way: permissions on disk are already correct,
so nothing looks wrong, but the mkdir/chmod pair never completes and the
directory is never recorded as done. Measured on `xd00-lde-0030` before the
fix - `needFiles 0` and `inSyncFiles 138206`, so every byte of content was
present, against `needDirectories 1806` and `pullErrors 1806` that never
decreased. A full strace showed 747 distinct `fchmodat` calls in one pass, all
of them `02775`, all of them refused. A setgid tree and this filter cannot both
stand. The drop-in sets `RestrictSUIDSGID=false`.

Most of what the filter protected against is unreachable anyway. Syncthing has
no ambient `CAP_CHOWN` - verified, a `chown` as `stsync` is refused even with
`CAP_FOWNER` held - so it cannot create or give away a file owned by anything
but `stsync`, and a setuid bit on a file it wrote confers `stsync`, the uid it
already runs as. No root-owned setuid file is reachable from here.

One case is not nil and is recorded rather than glossed. `CAP_FOWNER`, granted
below, also lets Syncthing chmod files it does *not* own, so a peer pushing
mode `4755` for a path that happens to be `kymf`-owned locally would produce a
setuid-`kymf` binary - and `kymf` holds NOPASSWD sudo. That needs an already
compromised trusted device, which at that point can equally push a malicious
script into a tree `kymf` runs things from; the pre-existing exposure dominates
and is not created by this change. Worth knowing before `syncOwnership` or an
untrusted peer is ever contemplated.

### Ownership is local, and the daemon needs CAP_FOWNER to live with it

Because ownership never replicates, each node's copy is owned by whoever wrote
it. Anything arriving over the wire is `stsync`; anything authored on the guest
by the named user is `kymf`, group `dsfxn` via setgid, mode `0664`. Nothing
about that reaches another node - a `kymf`-authored file lands on the next
laptop owned by that laptop's Syncthing account, and on the NAS by the
container uid.

The cost is local. `chmod` and `utimensat` with explicit times need ownership
or `CAP_FOWNER`, and the service runs with an empty effective capability set,
so a permission change arriving for a path that happens to be `kymf`-owned
fails and sticks in the same way as above. Upstream anticipated this: the unit
ships `CapabilityBoundingSet=CAP_CHOWN CAP_FOWNER` while leaving
`AmbientCapabilities` empty, scoping the capability without granting it. The
drop-in grants `AmbientCapabilities=CAP_FOWNER` and deliberately not
`CAP_CHOWN`, which is what keeps the paragraph above true.

The same ownership split is what makes git refuse every repository in the
share - the working tree is group-writable, but the repository is `stsync`'s.
`/etc/gitconfig` carries `safe.directory = /srv/dsfxn/share/*` for that, scoped
to the share rather than the blanket `*`.

The Windows nodes keep Ignore Permissions set on their copy, which is what
Syncthing recommends, because the alternative is Windows synthesising Unix
modes from its own attributes and pushing those. `ignorePerms` is per-device,
so the Linux nodes stay faithful while Windows stays quiet. The consequence is
inherent, not a misconfiguration, and it is permanent: measured, a `0755`
script edited on a permission-ignoring node became `0664` on every
permission-respecting node, and a later Linux edit did not restore the bit. The
SMB path into the guest does the same via `create mask = 0664`. Two ways to
live with it: keep executables in git, which records the bit (first choice), or
keep mode-sensitive content in a second Linux-only folder (only if the first
proves insufficient - a second folder is a second thing to operate).

### Where the model breaks: tools that set modes themselves

Umask 0002 decides the mode only for a writer that lets it. A tool that sets
the mode itself bypasses it, and the mode it sets replicates like any other.
The gap assessments of 2026-11-11 measured five such entries on every Linux
node:

- **Mode-preserving copies.** `cp -a`, `rsync -a`, `scp -p`, `tar -x` as the
  owner, unzip and release tarballs all carry their source modes. About 940
  directories per node were `2755` (the kernel still adds the setgid bit) and
  about 2,400 files had no group write. Where `stsync` owns the copy, the
  named user cannot create, rename or delete in such a directory, or edit
  such a file in place. `git pull` and editor saves then fail with `EACCES`.
- **`mkstemp` and rename.** A tool that writes through a temporary file gets
  `0600` and keeps it. `stsync` cannot read the file, so it never leaves the
  node, and Syncthing reports a pull error. `CAP_FOWNER` lets Syncthing chmod
  a file, not read one.
- **Explicit chmod on directories.** pytest 8.1 and later chmods
  `.pytest_cache` to `0777 & ~umask`, and some build steps chmod staged trees
  to `0775`. Both clear the setgid bit, so files created below get the
  writer's private group. A `kymf:kymf 0775` directory gives `stsync` only
  read and execute: a delete arriving from a peer then fails, because the
  versioner cannot move the file out. Measured: 28 pull errors on one node
  from this alone.
- **Trees moved in from outside the share.** `mv` from `/tmp` keeps the
  source group (`kymf`), where a directory created in the share would have
  inherited `dsfxn`.
- **Rootless containers writing into the share.** Files land owned by a
  subordinate uid (165536 + n), which the named user cannot delete without
  `podman unshare`.

The rule for anything copied into the share: copy without modes and without
ownership, and never move a tree in from outside.

```bash
cp -r --no-preserve=mode,ownership <src> <share path>
tar -x --no-same-permissions --no-same-owner -f <archive> -C <share path>
rsync -rlt <src> <share path>        # no -a: without -p, -o, -g it keeps the umask's modes
```

In Python, `shutil.copytree(src, dst, copy_function=shutil.copy)` keeps the
umask's modes. Container work output belongs in `/srv/dsfxn/work-data`, which does
not replicate. A container that must write into the share runs with
`--userns=keep-id`.

### Keeping the model: `sync-node normalise`

`sudo sync-node normalise` repairs what the tools above break, outside
`.stversions`: group `dsfxn` on every entry, `g+rwxs` on every directory,
`g+rw` on every file. It only adds bits, never removes one. It leaves git
objects alone (`0444` by design), and private keys (`*/security-keys/*`,
`*.key`), which are `0640` by the rule below. It lists files without group
read, because those cannot sync, and keys without group read, because those
are unreadable on every other node.

`--check` reports and changes nothing, and exits 1 when anything needs
repair. Mode changes replicate, so one node's run fixes the modes everywhere.
Group changes do not replicate, so run it on each node. A full scan of the
share takes about two seconds.

### Ignore files

Some content must not replicate at all: virtual environments (they carry
absolute symlinks to the local Python), caches, build output, and the QNAP
thumbnail folders the NAS writes. Syncthing never syncs `.stignore` itself, so
the shared patterns live in a synced `.stglobalignore` at the top of the
share, and each node's `.stignore` holds one line, `#include .stglobalignore`.
`data-disk unlock` writes that line when `.stglobalignore` exists and
`.stignore` does not, and never rewrites it. The order matters: Syncthing
stops the folder when an `#include` target is missing.

```text
(?d).@__thumb
(?d).venv
(?d).pytest_cache
(?d)__pycache__
(?d)**/.build
(?d)**/dist
(?d)**/target
```

`(?d)` lets Syncthing delete an ignored file when it blocks the delete of its
parent directory. Ignoring a path stops replication; it does not remove the
copies already on each node.

### SSH keys

The share is the store for SSH private keys, and Syncthing replicates them.
It is never the path ssh reads. Ownership does not replicate, so the same key
is `kymf`-owned on the node that wrote it and `stsync`-owned everywhere else,
and OpenSSH fails either way. A `kymf`-owned key at a group-readable mode is
refused ("UNPROTECTED PRIVATE KEY FILE"). A `0600` key that `stsync` owns is
unreadable to `kymf`.

So the rule has two halves. In the share, private keys are `0640`: readable by
`kymf` through group `dsfxn` on every node, closed to other accounts, and the
mode replicates. On each node, `~/bin/ssh-keys-sync` copies the keys to
`~/.ssh/keys/` at `0600 kymf:kymf`, and `~/.ssh/config` names only those
copies. `data-disk unlock` runs `ssh-keys-sync` as the named user; run it by
hand after a key changes in the share. The same `0640` rule applies to every
other private key in the share, such as DNS update keys.

A key list entry can name its copy: the cosng key `tb-linux-ssh/id_rsa` is
copied as `e799118.cosng.id_rsa`, because `id_rsa` is also an OpenSSH default
name. `~/.ssh/config` is rendered from
`00.host-config/common/ssh/ssh_config.template`, which also renders the
Windows hosts' config (`03.host-windows/ssh/config`). A test checks that the
guest rendering names exactly the keys that `ssh-keys-sync` copies.

The VMs refuse agent forwarding (`AllowAgentForwarding no` in
`/etc/ssh/sshd_config.d/20-dsfxn-no-agent-forwarding.conf`). They read their
own copies, and a forwarded agent offers keys that production systems log as
wrong-key attempts.

## Node bring-up

```sh
sudo sync-node identity  # one-time: the device key, on the encrypted disk
sudo sync-node id        # print the device ID, to paste into the hub
sudo sync-node render    # config.xml from the template; never overwrites
     sync-node status    # current state; runs without root, reports what it
                         # cannot read as "not readable", never as "absent"
     sync-node marker    # the marker name the daemon is really using
     sync-node gui       # the SSH tunnel that reaches the web interface
```

(`id` needs root in practice: the identity sits behind `0700` on the encrypted
disk. `status`, `marker` reporting and `gui` run unprivileged.)

`identity` and `id` are different commands whose output on a second run is not:
`identity` creates the keypair; `id` prints the device ID, which is stored
nowhere and derived from the certificate on demand. When `identity` finds a
keypair already there it prints the ID as a convenience, the one case where the
two look alike.

`render` refuses to overwrite, because Syncthing owns `config.xml` once it has
run: the template is a starting point, not something to re-apply, and anything
changed through the GUI lives only in that file (so it belongs to the backup of
the encrypted disk, not the repo). `sync-node ensure` is `identity` and
`render`, each only if absent. Nothing runs it automatically - the drop-in's
`ConditionPathExists` guards the same hazard instead, because Syncthing started
without a config does not fail: it generates a fresh identity and a default
config, and the node comes up as a stranger to the hub with global discovery
on. The config must exist before the binary is ever reached.

Order per node: unlock, `identity`, admit on the hub, `render`, start the
service, set the folder receive-only for first convergence, verify the marker
name comes back from the daemon, then switch to send-receive. No template
editing appears in that list, and that is the point - the shipped template is
already complete.

A node whose data disk was carried over from a previous VM skips most of it:
the identity, the rendered config and the index all survive on the encrypted
disk, so `data-disk unlock` alone brings the node back, with no `identity`, no
`render`, no re-admission on the hub and no first-convergence pass. See
`wd.virtual-machines/data-disk-preserving.vm-update.md`.

### The template ships complete

The estate values - folder ID, hub device ID, hub address - are literals in
the repository template, so a guest renders with no hand editing at all. None
of them is a secret (a device ID is a public key) and all three are identical
on every guest, so a repository is the right home for them. They are edited
there when the estate itself changes; editing only
`/etc/syncthing/node-config.xml.template` on a guest works for that guest and
loses the change at the next image.

That leaves one placeholder namespace live in the shipped file. `AUTOFILL_*`
are filled by `render`, on the node: `AUTOFILL_DEVICE_ID_SELF` from the
identity, `AUTOFILL_DEVICE_NAME` from the host name, `AUTOFILL_API_KEY` as 128
fresh random bits. They are per-node values that cannot exist in a repository.

The `MANUALLY_FIX_*` mechanism is retained rather than retired. `render` still
refuses to write while any such token survives, and that guard is what a value
added later relies on - the commented relay line is the standing example. An
empty `MANUALLY_FIX_` set is the normal state, not a disabled check. The two
namespaces keep separate refusals because they have separate remedies: a
surviving `MANUALLY_FIX_` value names the file to edit; a surviving `AUTOFILL_`
value means template and `sync-node` shipped out of step, so the message says
to fix the build, not the node.

`sync-node status` reports unfilled template values before the config line,
because on a node that will not start an unfinished template is the cause and
"not rendered" is only the symptom. That ordering holds only while there is no
config: once one exists, `render` refuses to overwrite it, so the template is
inert for that node and the row says so rather than naming work to do. The
case that makes this routine is a data disk carried onto a rebuilt VM - fresh
template on the new OS disk, rendered config surviving on the old data disk.
Because the check needs root, the unprivileged row states the condition
instead of guessing, the same rule the identity and config rows follow.

### Folders match by ID, and by nothing else

The template's folder ID (`wqa6q-yhpjx`) must equal the hub's character for
character. Syncthing pairs folders across devices by ID alone: not by path,
which differs on every node, and not by label, which is a local caption. It
cannot be changed after the folder is created, and the hub's ID is already
held by the laptops, so the guest is always the side that changes. Before ever
editing that literal, re-read the real value on the hub (Edit Folder, or
`syncthing cli config folders list`); expect a random pair like `abcde-12345`
even when the label reads like a name.

A mismatch does not error. The hub's folder arrives as a New Folder offer, the
guest's own folder sits idle because no peer shares it, and the offer's
suggested path nests inside the share and draws a red "subdirectory of an
existing folder" warning. That warning is the symptom; the mismatched ID is the
cause; accepting the offer creates a second overlapping folder rather than
fixing anything. The guest is the side to change, because the hub's ID is
already held by the laptops.

## Connectivity

### Addresses

The hub is the only device a guest is told about, marked as an introducer *on
the guest's entry for the hub* - introducer means "I trust this device to tell
me about others", so each spoke marks the hub and the hub marks nobody. Never
make two devices mutual introducers: removals then loop. `autoAcceptFolders`
stays off everywhere: introduction adds devices to folders you already hold,
never creates folders, so the local path is always a decision.

The hub entry carries two addresses - TCP and QUIC for one name,
`tcp|quic://sync.disfix.net:22000`. One name serves both paths, and which path
a dial takes is decided by DNS rather than by the address list:

- **At home**, the house resolver answers `sync.disfix.net` with the hub's LAN
  address, so the dial routes out through the VMware NAT gateway straight to
  the NAS - faster, and it survives the WAN being down.
- **Away from home**, the same name resolves publicly and the dial arrives
  through the port forward.

This rests on split-horizon DNS, and that assumption is load bearing. It lives
on OPNsense as an Unbound host override mapping `sync.disfix.net` to
`10.66.10.117`, not in any node's config. Without it the name resolves to the
WAN address from inside the house and the dial hairpins into the router, which
needs NAT reflection - off by default on OPNsense - so it fails. The symptom is
specific and worth recognising: home connections fail while remote ones work.
Check the override before anything else.

The earlier design carried a second, literal LAN pair in every node's address
list to avoid depending on the resolver. Moving the LAN answer into DNS trades
that for one authority instead of one-per-node: a hub that changes LAN address
is then a single Unbound edit rather than a template change and a re-render on
every guest. The cost is the new failure mode above, and it is silent until
someone is at home.

Note that `alwaysLocalNet` carries more weight under this model, not less: at
home the connection is to `10.66.10.117`, and it is that setting - no longer
the address list - which makes Syncthing class the connection as LAN.

There is no `dynamic` entry for the hub, and that is a decision. `dynamic`
means "find it by discovery"; global discovery is off, and local discovery is
broadcast, which from a guest behind VMware NAT reaches only the vmnet - other
VMs on the same laptop and the laptop's own Syncthing, never the house LAN.
`dynamic` would resolve to nothing on every dial. It goes back in the day a
guest moves to bridged networking. `localAnnounceEnabled` stays true anyway,
because introduced devices are created with `dynamic` and do share the vmnet:
two guests on one laptop connect directly with no edit.

`alwaysLocalNet` is `10.66.0.0/16`: Syncthing classes LAN-ness from the host's
own interface subnets, so a guest at `10.66.83.x` would otherwise class the NAS
at `10.66.10.x` as WAN and give the path priority 30 instead of the LAN 10. The
guest is on a different subnet from the NAS by design, so this matters more on
a guest than on a laptop.

Listen addresses are explicit (`tcp|quic://0.0.0.0:22000`), never `default`:
`default` pulls in the public relay pool, the vendor dependency this design
removes. Global announce off, `natEnabled` off (the guest dials out; nothing
dials in), usage reporting declined, crash reporting off.

### Exposure

One forward: public TCP 22000 to the hub's 22000, deliberately untranslated.
The port is therefore a fixed 22000 on every path in every config, which keeps
the address lists uniform and stays within upstream's stated rule that
forwarded and destination ports match.

**Option, not taken: translate the external port.** Forwarding a non-default
high public port to the hub's 22000 was considered and documented as a
potential hardening win. It is cheap noise reduction, not a control: it
removes the drive-by traffic that only ever probes 22000, and does nothing
against anyone who scans (a full port sweep of one address takes seconds).
Taking the option later means changing the forward on the router and the
public-path port in the template's hub addresses on every node - and note that
upstream documents forwarded and destination ports as having to match; the
reading that translation is fine (the guidance covers UPnP and global
discovery, and no port travels in the protocol once every client holds an
explicit address) is untested here.

What limits the risk is that Syncthing authenticates with mutual TLS against a
device ID allow-list: no password to guess, no unauthenticated command surface.
What the port does reveal: anyone who connects completes a TLS handshake, so
the port is fingerprintable as Syncthing and discloses the hub's device ID -
a public key, not a secret - and an unknown peer is refused immediately after.
The residual risk is a pre-authentication defect in Syncthing itself, which
patch cadence addresses and a port number does not.

Stays closed, on every node: the GUI (8384) never faces the internet; local
discovery (21027) is link-local and never forwarded; UPnP off on the router. If
a corporate site blocks outbound 22000, the cheap answer is a second forward
(WAN TCP 443 to hub 22000) and one more address in the hub's list - not a
relay.
Neither survives deep TLS inspection, which rejects the protocol whatever the
port.

Carrier NAT at home is the one thing that breaks this design outright: no
forward works and the hub is unreachable from outside. Check it before
everything else (WAN address in `100.64.0.0/10`, or differing from a public
address lookup). The remedies are a public address from the ISP, a relay hosted
outside the house, or WireGuard with an external endpoint.

### The relay decision

There is no relay, and that is a decision rather than a gap. On the same box as
a reachable hub, a relay is very nearly redundant: if the house connection is
down they fail together, and if the hub is up every node already has a path
through it at the same cost. Three narrow cases where one would earn something:
the hub's folder in error while the container is fine (a state this design
deliberately introduces via the marker), the hub container down for upgrade,
and a site blocking outbound 22000 - and the third is solved cheaper by the 443
forward. Build a relay only when one of the first two bites, and host it
somewhere with its own public address, which is the only placement that adds a
capability the hub does not have.

Consequences in the template: `relaysEnabled` is false and no relay address is
listed. A relay listen address that resolves to nothing is not harmless -
measured on 2.1.3, the listener supervisor retries without limit and writes a
WRN line per attempt. A relay address also carries a shared token, which is a
secret and cannot ship in a git-tracked template; adding the relay later needs
a mechanism such as `/etc/syncthing/relay.env` read by `sync-node render`. The
commented-out relay line in the template names three `MANUALLY_FIX_RELAY_*`
tokens; note that `render` scans comment-stripped text, so those tokens only
start binding once the line is uncommented.

Expect introduced laptop peers to sit at Disconnected from a guest's point of
view when both are remote: with no global discovery and no relay, two spokes
connect directly only on the same network. Traffic flows through the hub, which
is the design, not a fault.

## GUI and API access

The GUI and the REST API share one listener, bound to `0.0.0.0:8384` on every
guest, so the Windows host reaches the GUI over the VMware NAT without a
tunnel. The template carries that address, and `sync-node` reads it back from
the rendered config rather than holding a constant. The guest is reachable
only from the host's VMware network, but that is still a network: set a GUI
user and password on each node (Actions > Settings > GUI). `sync-node gui`
prints the URL and warns when no GUI user is set.

A node whose GUI address was set back to loopback gets the tunnel instead,
and `sync-node gui` prints it:

```sh
ssh -N -L 18384:127.0.0.1:8384 kymf@<guest ip>
```

Then browse `http://127.0.0.1:18384`. Three details decide whether that works,
all measured on 2.1.3:

- The local port is not 8384, because each laptop runs its own Syncthing there.
  Reusing it either fails to bind or shows you the laptop while you read it as
  the guest.
- Browse to `127.0.0.1` or `localhost`. Syncthing checks the `Host` header and
  answers 403 to a host name, on any port.
- Through the tunnel the access control is the SSH login. Every account on
  the guest can already sudo, so a GUI password adds nothing against them.

The GUI's red "Danger" panel appears when it is reachable off loopback with no
authentication - the check is literally whether the address starts `127.`,
`[::1]:` or `/` - so seeing it means the GUI address was changed. The green
"GUI Authentication" banner is a different mechanism: it is driven by
`unackedNotificationID` elements, where listing an ID makes the GUI *show* that
notification. The template deliberately carries none; an earlier draft listed
`authenticationUserAndPassword` believing it suppressed the nag, and produced
it instead.

The API key is a bearer token and nothing more: 128 random bits, generated per
node by `render`, sent in an `X-API-Key` header by programmatic callers, and
accepted with or without a GUI password. `?apikey=` in a URL is refused.
`sync-node status` reads the key from the config (so it needs root for the
folder rows) and asks `/rest/db/status` and `/rest/folder/errors` on loopback.
For everything else, `syncthing cli --home=/srv/dsfxn/.platform/syncthing`
reads the key itself and is always the same version as the daemon.

## Operations

**When a device shows Disconnected**, work down this list; it is ordered by
how often each one is the answer:

1. The folder state is irrelevant to this symptom - a missing marker holds the
   folder in error and devices still connect. Do not chase it here.
2. Is the hub's Addresses field still `dynamic` alone on that node? With global
   discovery off and no relay, that only works on the same broadcast domain.
   The most common cause.
3. **Failing at home but fine remotely?** That signature is the split-horizon
   DNS override, not Syncthing. `sync.disfix.net` must resolve to
   `10.66.10.117` from inside the house; if it returns the WAN address the dial
   hairpins and NAT reflection is off. Check the Unbound host override on
   OPNsense - see Connectivity, Addresses.
4. Windows Defender Firewall with no rule for a service-installed Syncthing
   (a service install gets no interactive prompt; add rules for TCP/UDP 22000
   and UDP 21027).
5. Where is the node? At home local discovery connects laptops in seconds;
   anywhere else only a configured address can.
6. Can it reach the port at all? `Test-NetConnection sync.disfix.net -Port
   22000` from both a home node and a hotspot - the two answers separate a DNS
   problem from a forwarding one.
7. Is the hub listening? Zero listeners on the hub's device panel means the
   container never bound the port - a conflict under host networking.
8. Does the forward have a firewall rule attached?
9. Is the WAN address actually public? Carrier NAT defeats every forward.
10. Both sides must hold the other's device ID; a one-sided entry shows
    Disconnected on that side only.

**Watches**: a watch per file is how `fsWatcherEnabled` sees changes, and
running out is quiet - Syncthing falls back to periodic scans and says so once.
The guests raise `fs.inotify.max_user_watches` to 524288 via
`/etc/sysctl.d/31-syncthing-watches.conf`; the filename must not be
`30-syncthing.conf`, which would replace the package's QUIC-buffer sysctl file
whole. Keep build output out of sync with `.stglobalignore` (see Permission
replication, Ignore files); syncing `node_modules` and `target/` is what
exhausts watches and the home upstream link.

**Upgrades**: `autoUpgradeIntervalH` is 0 - the image installs offline,
upgrades belong to the image, and the packaged binary is a `[noupgrade]` build
anyway. The payload `.deb` filename is the version pin; bumping it is a
deliberate act of replacing the file. Keep all three Linux nodes on one version
(the hub container tag is pinned to match) and move one node at a time.

**Applying the setgid fix to an already-imaged guest**: guests imaged before
the `RestrictSUIDSGID=false` / `AmbientCapabilities=CAP_FOWNER` drop-in carry
the deadlock described in Permission replication, and show it as a `pullErrors`
count in the thousands that never falls while `needFiles` sits at 0. Linux
guests only - the hub container has no systemd sandbox and Windows nodes ignore
permissions. Re-imaging fixes it too; this is the same change applied by hand.

The node's data disk must be unlocked and the repository copy must have synced
first. Confirm that before touching anything - if the count is `0` the node has
not received the change yet, and the answer is to wait, not to hand-edit:

```bash
cd /srv/dsfxn/share/10.dev/10.repos/gh-dsfxn/tech-vm/00.host-config/common
grep -c 'RestrictSUIDSGID=false\|AmbientCapabilities=CAP_FOWNER' \
  payload/extra_cfg/syncthing/data-disk.conf    # expect 2
```

Then install both files and restart. This is the same `install` the provisioner
runs, so it is idempotent and safe to repeat:

```bash
sudo install -m 0644 payload/extra_cfg/syncthing/data-disk.conf \
  /etc/systemd/system/syncthing@stsync.service.d/data-disk.conf
sudo install -m 0644 payload/extra_cfg/gitconfig /etc/gitconfig
sudo systemctl daemon-reload
sudo systemctl restart syncthing@stsync.service
```

Three checks. The unit must report the overrides, the folder must drain, and
git must stop refusing the share:

```bash
systemctl show syncthing@stsync.service -p RestrictSUIDSGID -p AmbientCapabilities
# expect RestrictSUIDSGID=no  AmbientCapabilities=cap_fowner

KEY=$(sudo grep -oP '(?<=<apikey>)[^<]+' /srv/dsfxn/.platform/syncthing/config.xml | head -1)
curl -s -H "X-API-Key: $KEY" 'http://127.0.0.1:8384/rest/db/status?folder=wqa6q-yhpjx' \
  | python3 -c 'import sys,json;d=json.load(sys.stdin);print("pullErrors=%d needDirs=%d state=%s"%(d["pullErrors"],d["needDirectories"],d["state"]))'
# expect pullErrors=0 needDirs=0, after a full scan cycle

git -C /srv/dsfxn/share/10.dev/10.repos/gh-dsfxn/tech-vm status --short
# expect no "dubious ownership"
```

The drain is not instant on a large tree: the directories are re-handled on the
next scan, so allow a cycle before reading the count as a failure. Measured on
`xd00-lde-0030`, 1806 stuck directories cleared to 0 within a few minutes of the
restart, with no directory modes changed - the `2775` count was identical
before and after, which is the point. The bit was never wrong, only forbidden.

**Monitoring**: `sudo sync-node status` reports folder state, items needed,
pull errors with the first few paths, and connected peers. The login banner
runs `sync-node status --brief`, which prints one line only when the folder
has pull errors. A pull error is most often the permission model: run
`sudo sync-node normalise --check`. The hub's GUI shows the estate; an alarm
can poll `/rest/db/status` on the hub for a non-empty `errors` count.

**Test both paths, and test them separately**: a forward is not exercised from
inside the house, so remote access needs a mobile hotspot to prove. The home
path needs its own check, because one name now serves both - confirm that
`sync.disfix.net` resolves to `10.66.10.117` from a guest at home. A single
name that resolves correctly in only one location fails in exactly one
location, and neither test finds that on its own.

## Deployment record

Values that define the deployed estate. The hub device ID is a public key;
none of these are secrets. The first four are literals in the repository
template, so this table and
`00.host-config/common/payload/extra_cfg/syncthing/node-config.xml.template`
must agree - change one and change the other.

| Value | Setting |
| ----- | ------- |
| Hub device ID (`ds-nas-01`) | `IHWXMZT-6XMZUH6-YCR37GD-PFHI4NP-6ZNFLP4-2ZRYH2C-4IUONRQ-54FLLAC` |
| Hub name (both paths) | `sync.disfix.net` |
| Folder ID | `wqa6q-yhpjx` - must match the hub character for character; it cannot be changed after creation |
| Hub public port | `22000` - the forward is deliberately untranslated (see Exposure for the translation option, not taken) |
| Hub LAN address | `10.66.10.117` - no longer in any node config; it is the answer the OPNsense Unbound host override gives for `sync.disfix.net` inside the house (see Connectivity, Addresses) |
| Guest 0010 device ID | `RF23QED-KZ3HNUA-M5PQFQP-YVPZENC-3RN2B6O-IDM3WRQ-DKPC4NP-BOR5YAQ` |
| Guest 0020 device ID | `PNTK45N-BEIOIWC-UFB6QO5-QSQTDZV-3V26GZD-JLWCNIZ-2DQAFUP-EDN3NQJ` |
| Guest 0030 device ID | `ODE3I5W-DVMKNYJ-NK5EOYL-QXD3NWH-QNTSYDB-YM5PXL6-W6WM5GP-6CER3AY` |
| Marker name | `.dsfxn-share-marker` |
| Versioning | simple, 5 versions, 7-day cleanout, every node. Backup: the hub's snapshots |
| Version line | 2.x everywhere; guests and hub pinned 2.1.3 |
