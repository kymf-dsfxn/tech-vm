# 03.host-windows

The Windows side of each laptop that runs a VM: what tech-vm cannot install
from inside the guest. Do these steps by hand on each host (DSPC, TBPC, QFPC).

## SSH config

`ssh/config` is rendered from `00.host-config/common/ssh/ssh_config.template`,
the same template as the guests' `~/.ssh/config`. Never edit it here: edit the
template and run `00.host-config/common/ssh/render-ssh-config.py`.

It differs from the guest rendering in three ways:

- Keys are read from `C:\local-data\k-data\node\security-keys\ssh`, on the
  local disk. `S:` is the VM's share and is absent while the VM is locked or
  off. Windows OpenSSH, which VS Code uses, cannot read the `/s/...` paths of
  the old config at all.
- It has the VM blocks (`10.66.81.101`, `10.66.82.102`, `10.66.83.103`) with
  `ForwardAgent no`.
- It has no ControlMaster block. Windows OpenSSH does not support it.

### Apply it

1. Copy the keys into `C:\local-data\k-data\node\security-keys\ssh`, under
   these names. The share paths are relative to `S:\`.

   | Name in the folder | From the share |
   | --- | --- |
   | `kymf.disfixian-dev.id_ed25519` | already there (VM access) |
   | `kymf.disfixian-github.id_ed25519` | `00.kymf\security-keys\ssh\kymf\` |
   | `id_eddsa.kym.farrell@q-free.com.openssh-private` | `02.clients\qf\security-keys\ssh\qfree-git\` |
   | `kymf.tb-github.id_ed25519` | `02.clients\tb\security-keys\ssh\tb-git\` |
   | `e799118.cosng.id_rsa` | `02.clients\tb\security-keys\ssh\tb-linux-ssh\id_rsa` (renamed) |

   A host needs only the keys of the aliases it uses. ssh reports a missing
   key only when an alias needs it.

2. Close every key to other accounts. Windows OpenSSH refuses a key that
   another account can read:

   ```bat
   cd /d C:\local-data\k-data\node\security-keys\ssh
   for %f in (*.id_ed25519 *.id_rsa *.openssh-private) do icacls "%f" /inheritance:r /grant:r "%USERNAME%:F"
   ```

3. Keep the old config, then put the new one in place:

   ```bat
   copy %USERPROFILE%\.ssh\config %USERPROFILE%\.ssh\config.before-2.6.0
   copy S:\10.dev\10.repos\gh-dsfxn\tech-vm\03.host-windows\ssh\config %USERPROFILE%\.ssh\config
   ```

4. Check it. `ssh -G` reads the config and connects to nothing:

   ```bat
   ssh -G ssh.cosng.net | findstr /b "identitiesonly forwardagent identityfile"
   ssh -G 10.66.82.102 | findstr /b "forwardagent identityfile"
   ```

   Expected: `identitiesonly yes`, `forwardagent no`, and one `identityfile`
   under `C:\local-data\k-data\node\security-keys\ssh`.

## Agent forwarding off (D7)

The VMs have their own key copies and need no agent. A forwarded agent offers
its keys to every hop, and secure production systems log them as wrong-key
attempts. The VMs refuse forwarding (`AllowAgentForwarding no` from 2.6.0),
and the host stops asking:

- VS Code, user settings: `"remote.SSH.enableAgentForwarding": false`. VS Code
  asks for forwarding itself, whatever the SSH config says.
- PuTTY and WinSCP: in each saved session, clear "Attempt authentication using
  Pageant". On TBPC this includes the session to `e799118@ssh.cosng.net`.

`Collect-Host.ps1` reports the VS Code setting, the PuTTY and WinSCP sessions,
and the keys that the config names.

## VM performance (G-31)

Two Windows features can slow the guest for no visible reason. On the hybrid
hosts (TBPC, QFPC) power throttling can move a background `vmware-vmx.exe`
onto E-cores. Virtualisation-based security (VBS) puts Hyper-V underneath
Workstation on every host.

1. Exclude the VM process from power throttling. In an elevated prompt:

   ```text
   powercfg /powerthrottling disable /path "C:\Program Files\VMware\VMware Workstation\x64\vmware-vmx.exe"
   powercfg /powerthrottling list
   ```

   The list must show the path. The setting is per application and survives a
   reboot; a Workstation upgrade that moves the file needs it again.
2. On mains, use a performance power plan where the host allows it. DSPC uses
   Performance. TBPC and QFPC are managed Enterprise installs with Balanced
   plans, which may be outside your control.
3. Record the VBS state. It runs on all three hosts (2026-12-11 baseline).
   Turning it off is a host security decision outside this repository; on the
   managed hosts it may not be yours to make.

`Collect-Host.ps1` reports all three: the throttling exclusion (an elevated run
reads it on some builds), the power plan and VBS.

## VMware NAT network (G-32)

Each host's `vmnet8` serves its own subnet, and the guest's static address in
`00.host-config/<host>/autoinstall/user-data` depends on it. Set it in the
Virtual Network Editor (Edit > Virtual Network Editor, as administrator):
`vmnet8`, NAT, subnet IP and mask, and under NAT Settings the gateway.

| Host | VM | `vmnet8` subnet | NAT gateway and DNS | Guest address |
| --- | --- | --- | --- | --- |
| DSPC (NYX) | `xd00-lde-0010` | `10.66.81.0/24` | `10.66.81.2` | `10.66.81.101` |
| TBPC (WPF4LFQAY) | `xd00-lde-0020` | `10.66.82.0/24` | `10.66.82.2` | `10.66.82.102` |
| QFPC (PF5PLPHCQF) | `xd00-lde-0030` | `10.66.83.0/24` | `10.66.83.2` | `10.66.83.103` |

The canary `xd00-lde-debug` runs on DSPC at `10.66.81.100`. The guest addresses
are static, below the default DHCP range (`.128` to `.254`), so keep that range
where it is. The SSH config names the three guest addresses
(`ssh/ssh_config.template`). `Collect-Host.ps1` reports the `vmnet8` NAT
address of each host.
