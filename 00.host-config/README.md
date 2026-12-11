# 00.host-config

Every input that defines a host. One tree answers "what makes this host this
host". `01.iso-build` reads this tree and bakes it onto the ISO.

## Layout

The subdirectories group by role - what determines a file's handling - not by
file type. The ISO stages the assets FLAT under /autoinstall/vm-init, so
/opt/vm-init in the guest keeps its layout whatever this tree does.

```text
build_version                  Recipe version, N.N.N. One file versions all hosts.
common/
  control/                     What steers GRUB and the installer.
    grub.cfg.template          The autoinstall GRUB entry.
    loopback.cfg               Loopback entry; deliberately no autoinstall.
  provision/                   What runs at install and first boot.
    guest-install.sh           Install-time provisioning, run in the target.
    guest-firstboot.sh         First-boot provisioning: data disk detection,
                               SMB share. Non-interactive by design.
    vm-init-firstboot.service  Oneshot unit that runs guest-firstboot.sh once.
    guest-converge.sh          Repo-only, not staged. Brings a running guest
                               built from an older recipe up to this checkout:
                               missing packages, the SAP/ODBC/JDBC stanzas cut
                               out of guest-install.sh, the operator commands,
                               and a `converged` entry in the manifest. Run
                               `sudo guest-converge.sh [--dry-run]`.
    make-manifest.py           Builds the planned manifest and completes it.
  guest-bin/                   The operator command surface; every file here
                               lands in /usr/local/bin.
    data-disk                  Encrypted data disk: init/unlock/lock/status.
    sync-node                  Syncthing replica on that disk: identity/id/
                               render/ensure/marker/status/gui/normalise.
    host-drives                HGFS host drive mounts: status/mount/reset.
    platform_node.py           Shared library: platform.env, the seven-state
                               classifier, marker/template resolution, the
                               share permission scan.
    image-build-info           Prints identity, timestamp, and with
                               --manifest the full build manifest.
    vscode-server-prune        Removes old VS Code server builds; a weekly
                               user timer runs it. --dry-run reports only.
  packages.list                Every apt package the guest installs. At the
                               top on purpose: the most-edited input.
  tests/                       Unit tests for platform_node.py, plus the CLI
                               contract the commands honour. Repo-only, not
                               staged onto the ISO.
    db-clients/                Integration test for the ASE/IQ/Postgres client
                               toolchain: run.sh drives a container of the
                               target release, runs the SAP stanzas straight
                               out of guest-install.sh, and compiles the three
                               smoke clients against the result.
  payload/                     Files that land in the guest, common to all
                               hosts, copied by the verbatim merge.
    extra_cfg/                 apt-minimal.conf, gitconfig (safe.directory and
                               the per-tree identity includes), ssh config,
                               the three Maven settings files, and so on.
      syncthing/               node-config.xml.template and the syncthing@
                               data-disk.conf drop-in.
    extra_deb/                 Company CA .deb. The Syncthing .deb is not
                               committed: fetch-build-tools.sh pins and fetches
                               it, and the ISO build stages it here.
    extra_tgz/                 Maven, Liquibase, and the SAP ASE client, ASE
                               ODBC driver and SQL Anywhere client bundles.
    extra_keys/                Public keys (kymf.pub).
    extra_home/                Overlay onto the named user's home. Contents are
                               copied verbatim; modes are set by
                               guest-install.sh (0755 directories, 0644 files,
                               0755 for bin/* and scripts/*.py). Currently
                               .claude/skills/kymf-expression, .config/direnv
                               (the .envrc whitelist), .config/git (identity
                               per company tree) and bin/ (git-ds.* scripts
                               and ssh-keys-sync, put on PATH).
<host>/
  autoinstall/user-data        Autoinstall control. Per-host network and identity.
  autoinstall/meta-data        instance-id and local-hostname.
  payload/                     Optional per-host payload overrides (win over common).
                               extra_cfg/smb-veto.list, if present, adds names
                               to the SMB share's veto list. No host ships one.
```

## Three kinds of thing

The tree holds three kinds of input, and the ISO build treats each one
differently.

Control steers the installer: `user-data`, `meta-data`, and the GRUB files. The
build places these where the installer reads them.

Payload lands in the guest: the debs, tarballs, keys, config files, and the
`image-build-info`, `data-disk` and `sync-node` commands. The build stages these
on the ISO. The install copies them into the guest.

Logic installs the payload and provisions the hardware: `guest-install.sh` and
`guest-firstboot.sh`. The build ships them on the ISO. The install and the first
boot run them.

## Per-host user-data

Each host keeps its own full `user-data`. The head carries the real per-host
data: the static IP and the hostname. The `late-commands` block is the same for
every host, because everything else it needs it reads at install from the ISO or
the guest. The block copies the payload into the target and runs
`guest-install.sh`.

## Platform namespace

OS-level customisations and service deployment choices belong to the *platform
layer*, not to a company. One label, the `platform_namespace`, identifies that
layer and derives everything named after it:

| Derived from the label | Today (`dsfxn`) | UID/GID |
| ---------------------- | --------------- | ------- |
| Platform shared user and group | `dsfxn` | 500 |
| Platform node management user and group | `dsfxn_node_mgmt` | 501 |
| Platform shared data root | `/srv/dsfxn` | - |

`guest-install.sh` holds the one literal (`PLATFORM_NAMESPACE`) and writes the
derived set to `/etc/platform.env` in the guest. Everything guest-side reads it
back from there: `guest-firstboot.sh`, `/usr/local/bin/data-disk` and
`/usr/local/bin/sync-node`. To rename the platform layer, change the label in
`guest-install.sh` and rebuild.

`/etc/platform.env` also carries four things that are not derived from the
label but belong to the same one-file contract: `PLATFORM_SYNC_USER` (`stsync`,
UID/GID 502, the Syncthing service account), `PLATFORM_DATA_SHARE`,
`PLATFORM_DATA_STATE` and `PLATFORM_NAMED_USER` (`kymf`).

The UID/GID are pinned at 500-502 on purpose. A data disk moved between nodes
keeps valid file ownership across a rename, because `chown dsfxn:dsfxn`
resolves to the same `500:500` the previous name did.

The rename applies at install time, under `curtin in-target`. Existing VMs keep
whatever names they were built with until they are rebuilt.

### Deliberately not renamed

These look like the same naming but are not. They are live external endpoints
and artifact filenames, and changing them breaks things:

- `Host github-qf` in `common/payload/extra_cfg/config` - an SSH host alias
  bound to a specific company identity file. (`github-dsfxn` sits beside it.)
  `guest-install.sh` installs this file to the named user's `~/.ssh/config`
  (0600). It holds no secrets: the key paths point into the encrypted share.
- `<id>qf-nexus</id>` and `nexus.q-free.com` in
  `common/payload/extra_cfg/settings.xml` - a real Maven mirror.
- The `ca-certificates-qfree_*_all.deb` glob in `guest-install.sh` - the literal
  filename of the artifact in `common/payload/extra_deb/`. Renaming the glob
  without rebuilding the .deb silently skips the CA install, and the package
  name inside the control data stays `ca-certificates-qfree` regardless.
- The `syncthing_*_amd64.deb` glob in `guest-install.sh` - same reasoning. The
  version pin is `SYNCTHING_VERSION` and `SYNCTHING_SHA256` in
  `01.iso-build/scripts/fetch-build-tools.sh`; the filename carries the version
  (see `capability.data-synchronisation.md`).
  Renaming the glob silently skips the install, and `guest-install.sh` only
  prints "No Syncthing .deb in payload, skipping".

## The capabilities

The capabilities this tree implements are designed in their own documents at
the repo root, and the rationale lives there:

- **`../capability.encrypted-datadisk.md`** - the data disk (slot `scsi0:1`) is LUKS encrypted,
  never unlocked at boot, and holds the platform data root. `data-disk` is the
  operator lifecycle; services that consume the data root register in its
  `DATA_DISK_SERVICES` array and gate themselves with a systemd drop-in (the
  gated-service pattern, including why conditions beat `ExecStartPre` hooks).
  Samba is the deliberate exception: always up, gating the share itself.
- **`../capability.data-synchronisation.md`** - Syncthing replicates the share
  to the hub. The image carries mechanism only; identity and config are created
  by the operator on the encrypted disk with `sync-node`. The folder marker
  invariant, the permission model behind `UMask=0002`, the template's two
  placeholder namespaces, and the GUI/API access model are all there.
- **`../capability.host-data-access.md`** - the guest reads the host drives
  over HGFS at `/mnt/C`, `/mnt/X`, `/mnt/S` (automounted on access, tolerant
  of absence; `guest-install.sh` writes the fstab block, and `host-drives`
  reports why a share is not there). The host reads the guest share over SMB,
  covered by the datadisk document.
- **`../capability.db-development-ase.md`**,
  **`../capability.db-development-iq.md`** and
  **`../capability.db-development.pg.md`** - what the SAP client bundles, the
  ODBC registrations below and the Postgres entries in `packages.list` add up
  to: a developer can build and run C, Python, JDBC and command-line work
  against ASE, IQ and PostgreSQL on a fresh VM with nothing to install. The
  bundle mechanics live in this README; the capability documents own the
  contract.

On a new guest the first `data-disk unlock` starts nothing, and says so. That
is the node reporting that it is not set up yet, not a fault.

## Unattended upgrades

`unattended-upgrades` stays enabled on every guest, as Ubuntu ships it, and
security upgrades install daily from the archive. That is a decision, not an
omission: the image pins what it installs at build time, and the archive keeps
those packages patched between rebuilds. The payload `.deb` packages
(Syncthing, the company CA) and the standalone tools in `/usr/local/bin` do not
take part; they change only with a rebuild.

## The OS disk

The OS disk holds the image, never data. Since 2.6.0 `guest-install.sh` keeps
it small and stops it growing (vm-gaps-2 G-21, G-28, G-29, G-36, G-37):

- The kernel is `linux-image-virtual`: the generic kernel and its modules, with
  no firmware, headers or microcode. The installer's `linux-generic` goes, and
  with it `ubuntu-kernel-accessories` (bpftrace, bcc, perf, and their LLVM and
  clang). `kdump-tools` stays installed, because `ubuntu-server-minimal`
  depends on it, but it is off, and `grub.d/zz-dsfxn-no-crashkernel.cfg` takes
  out the 512 MB crash-kernel reservation. unattended-upgrades follows the
  virtual kernel. No module that the guest uses is missing: `vmxnet3`,
  `vmw_pvscsi`, `vmw_balloon`, `vmw_vmci` and `dm-crypt` are all in
  `linux-modules`.
- The installer's `/swap.img` is deleted; swap is off.
- The journal is capped at 500 MB, and the apt package cache is emptied weekly.
- A weekly user timer, `vscode-server-prune.timer`, keeps the two newest VS Code
  server builds and any running one, and removes the rest with old extension
  installers. Run `vscode-server-prune --dry-run` to see what it would remove.
- The C/C++ extension's caches go to the work area on the data disk (the home
  overlay's `.vscode-server/data/Machine/settings.json`), as do the uv and
  Playwright caches and the company Maven repositories.

## packages.list

The one source of truth for guest packages. `build-package-repo.sh` resolves the
dependency closure of this list into an offline repo. `guest-install.sh`
installs exactly these names from that repo. Add a package here, rebuild the
repo, rebuild the ISO.

Packages that ship as a payload `.deb` are the exception and must **not** be
listed: naming `syncthing` here would make `build-package-repo.sh` resolve a
second, different Syncthing out of the Ubuntu archive into the offline repo.
Their dependencies still belong here - `procps` is listed for exactly that
reason. `make-manifest.py apply` records them separately, under
`applied.payload_packages`, via repeatable `--payload-package NAME` arguments,
so the manifest can still answer "which Syncthing is on this VM".

## The SAP client bundles

`extra_tgz/sap.ase-client.16.tgz`, `extra_tgz/sap.sql-anywhere-client.16.tgz`
and `extra_tgz/sap.iq-client.16.tgz` (with its companion
`sap.iq-client-jre.7.tgz`) are self-contained trees, unpacked by
`guest-install.sh` into `/opt`. The prefix
is not a choice: `sap/SYBASE.sh` hard-codes `SYBASE=/opt/sap` and
`sqlanywhere16/bin64/sa_config.sh` hard-codes `SQLANY16=/opt/sqlanywhere16`, so
they go to `/opt` or nowhere. `SYBASE_OCS` is read off the bundle rather than
hard-coded, because it moves with the release (`OCS-16_1` today, not the
`OCS-16_0` most documentation assumes).

Both are installed as mechanism only. No `interfaces` file is written: server
names and addresses are configuration, and configuration is the operator's, on
the encrypted disk. `dscp` builds one; `dsedit` is the same tool with a Motif
UI and cannot run on a headless server.

**The ASE bundle is a repacked subset of the vendor install, not the vendor
install.** The full tree is 261 MiB compressed and 520 MiB on disk, over
GitHub's 100 MiB per-file limit and mostly irrelevant here. What ships is the
client and the SDK - `OCS-16_1` entire, plus the `config`, `locales`, `collate`
and `charsets` trees CS-Lib reads at `cs_ctx_alloc` - at 45 MiB compressed and
125 MiB on disk. Dropped: two bundled JREs (`shared/`, `jre64/`) on a VM that
already has openjdk-25, an uninstaller for an install that never happened
(`sybuninstall/`), the jConnect JDBC driver, the DBISQL Motif GUI, the Ribo TDS
tracer, and the vendor's install logs. The kept trees are byte-identical to the
vendor's.

Repack from the full bundle again if a dropped component turns out to be
needed - jConnect is the likely candidate, if anything here ever talks JDBC.

`tests/db-clients/run.sh` is what proves all of this still holds.

### ASE ODBC driver bundle

`extra_tgz/sap.ase-odbc.16.tgz` is a third, separate bundle, rooted at `./sap`
so it unpacks into `/opt/sap` beside the client. The ASE ODBC driver is not part
of `OCS-*`: the vendor ships it in the SDK's `DataAccess64` tree, which the
repacked client bundle above does not carry.

It is cut from `SDK.16.1.SP00.PL02.linuxamd64161002.TGZ` (the SDK installer
image, ODBC component 16.1.000.0200), not from the ASE server bundle, whose
ODBC component is the older 16.0 SP02 PL07. It holds:

- `DataAccess64/ODBC/lib/libsybdrvodb.so`, the SQLLEN=8 build (the SDK names it
  `libsybdrvodb-sqllen8.so` and installs it under the plain name), which is the
  one that matches unixODBC's 8-byte `SQLLEN`;
- the crypto libraries it loads for SSL (`libsapcrypto`, `libsapssfs`,
  `libslcryptokernel` and its `.sha256`) and `locales/*/sybdrv.lcu`;
- `DataAccess64/ODBC/include/sybasesqltypes.h` and `DataAccess64/bin/odbcversion`.

Left out: the vendor's own driver manager (`dm/`, redundant with unixODBC) and
the server-side stored procedures (`sp/`). The driver itself needs only libc,
libstdc++ and friends, so unixODBC loads it by absolute path.

To rebuild it, the driver is nested two archives deep in the installer image:
`ebf31273/archives/odbc_mm/odbc.iam.zip` contains
`conn_ase_odbc64.manifest_zg_ia_sf.jar`, which is a zip of the install tree.
Extract that, copy the paths above under a `sap/` root, and
`tar --sort=name --owner=0 --group=0 --numeric-owner -czf`.

### IQ network client bundle

`extra_tgz/sap.iq-client.16.tgz` is the IQ-specific layer the SQL Anywhere
bundle does not carry: `dbisql` (the Java Interactive SQL console - the tool
that scripts IQ properly, where `dbisqlc` is the deprecated C subset), `iqdsn`,
`iqsqlpp`, the jConnect JDBC driver, and the `IQ-16_0` tree's own libraries and
SDK (including the vendor's `sqlanydb` Python driver source under
`sdk/python`). It is rooted at `./sap` because the vendor installs `IQ-16_0`
under `$SYBASE`; it shares no files with the ASE bundles - the IQ repack
deliberately drops `SYBASE.sh`/`SYBASE.env`/`SYBASE.csh` so the ASE bundle's
copies are never overwritten.

It is cut from `IQNC160011P_18-20011248.TGZ` (SAP IQ Network Client 16.0 SP11
PL18), which is an InstallAnywhere installer, not an archive: rebuild it by
running the installer silently in a throwaway container
(`./setup.bin -i silent -f <response file>` with `USER_INSTALL_DIR=/opt/sap`,
`AGREE_TO_SAP_LICENSE=true` and the Typical feature list), then repacking
`IQ-16_0`, `jConnect-7_0` and `ThirdPartyLegal` under a `sap/` root with
`tar --sort=name --owner=0 --group=0 --numeric-owner -czf`. Dropped: the
uninstaller, install registry and logs, the installer's own JRE, the 32-bit
SAPJRE, the PHP extension builds in `lib64`, and the pre-16 ODBC compat
sonames (`libdbodbc11.so`, `libdbodbc12.so`).

`extra_tgz/sap.iq-client-jre.7.tgz` is the 64-bit SAPJRE from the same
installer, split out only because client plus JRE together clear GitHub's
100 MiB per-file limit. It is not optional decoration: `dbisql` needs the Java
7 extension mechanism, which Java 9 removed, so the system openjdk-25 cannot
run it (`ClassNotFoundException: sybase.isql.ISQLLoader`). The JRE is reached
only through `SYBASE_JRE7_64` in `/etc/profile.d/sap-iq.sh` and is never on
`PATH` - nothing else on the image runs on it.

Unlike the other SAP bundles the IQ client gets **no `ld.so.conf.d` fragment**:
every native binary in `IQ-16_0/bin64` carries an RPATH to its own `lib64`, and
that `lib64` duplicates the SQL Anywhere sonames already published from
`/opt/sqlanywhere16/lib64`. Publishing both would let ldconfig pick one
bundle's libraries for the other's tools. For the same reason the tools both
bundles ship (`dbisqlc`, `dbping`, `dblocate`, `dbvalid`) keep resolving from
`/opt/sqlanywhere16`: profile.d fragments source lexically and each prepends,
so `sap-sqlanywhere.sh` lands ahead of `sap-iq.sh` on `PATH`.

### ODBC (unixODBC / pyodbc)

The ASE driver is registered with unixODBC as `Adaptive Server Enterprise`, the
name the migration-project's ASE extraction scripts default `--driver` to. A
pyodbc connection string can address the server either as
`SERVER=<host>;PORT=<port>` or `NetworkAddress=<host>,<port>`, with no
`interfaces` file needed. `/opt/sap/DataAccess64/ODBC/lib` is on the loader path
(`ld.so.conf.d`) only so that `odbcversion` resolves the driver.

The SQL Anywhere driver is also registered with unixODBC, twice, under the
aliases `SQL Anywhere 16` and `SQL Anywhere 17` (odbcinst.ini labels, not the
actual `SQLANY_VER` of the bundle). The migration-project's Python extraction
scripts pass `SQL Anywhere 16` via `--driver`; the IQ extraction scripts in
`micos-migration-project` and `tech-data-mig` default to `SQL Anywhere 17`. This is what lets Python's `pyodbc` connect
without any manual `odbcinst` step per VM. `unixodbc` and `odbcinst` are
separate packages on this release - `odbcinst` is not pulled in as a
dependency of `unixodbc` - so both are listed in `packages.list`.

## Payload merge

Common payload applies to every host. A per-host `payload/` overrides it on a
same-path collision.
