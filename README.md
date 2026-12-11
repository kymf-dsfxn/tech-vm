# tech-vm

Build a per-host VM from a stock Ubuntu ISO with no operator action. The
pipeline has three numbered stages, and the numbers state the order.

- `00.host-config` holds every input that defines a host: the boot control, the
  guest payload, and the provisioning scripts. One tree answers "what makes this
  host this host".
- `01.iso-build` reads `00.host-config` and bakes a per-host Ubuntu 26.04 ISO
  that installs fully offline. The ISO carries the autoinstall control, an
  offline apt repository, the guest payload, and the provisioning scripts.
- `02.vm-create` reads the ISO that stage 01 built and creates the VMware
  Workstation VM.

A booted VM installs and provisions itself: `guest-install.sh` runs at install
and `guest-firstboot.sh` runs at first boot, both staged onto the ISO by stage
01. Each stage has its own README, kept to what the stage is and how it is
used.

Three technical capabilities span the stages, and each has its own design
document - the rationale lives there, not in READMEs or code comments:

- `capability.encrypted-datadisk.md` - the LUKS data disk: never unlocked at
  boot, the operator lifecycle, the invariants, and the gated-service pattern.
- `capability.data-synchronisation.md` - the Syncthing replication: estate
  topology, the folder marker invariant, permission replication, node
  bring-up, connectivity and operations.
- `capability.host-data-access.md` - data between host and guest: the guest
  serves its share over SMB, and reads the host drives over HGFS at
  /mnt/C, /mnt/X, /mnt/S.

Four more capabilities define what the built VM is for as a development
machine:

- `capability.multi-company-build.md` - one guest, three companies: the
  neutral Maven default, a settings file and local repository per company
  selected by direnv, and the git author identity selected by directory tree.

- `capability.db-development-ase.md` - C, Python and command-line development
  against SAP ASE: Open Client (`isql`, `bcp`, CT-Lib), the ODBC driver
  registration pyodbc rides on, and the environment contract.
- `capability.db-development-iq.md` - C, Python, JDBC and command-line
  development against SAP IQ: the SQL Anywhere client layer, the IQ network
  client (`dbisql`, `iqdsn`) with its bundled SAPJRE, sacapi, sqlanydb and
  jConnect.
- `capability.db-development.pg.md` - C, Python, JDBC and command-line
  development against PostgreSQL: libpq and `psql` from the archive, pgJDBC
  linked into the Liquibase library directory, and why no driver is bundled
  for Python.

`03.host-windows` is not a build stage. It holds what each Windows host needs by
hand: its SSH config, rendered from the same template as the guests', and the
steps that keep the host's agent out of the VMs.

`utils/assessment` holds read-only collectors for the guests and the Windows
hosts. They compare a running estate with this repository and feed the gap
assessments. Its README states the rules and the bundle format.
