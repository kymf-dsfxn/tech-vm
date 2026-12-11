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
