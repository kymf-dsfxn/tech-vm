#!/usr/bin/env bash
# =============================================================================
# guest-install.sh - install-time guest provisioning.
#
# Run inside the target by the autoinstall late-commands (`curtin in-target`):
# a chroot on the installed root, guest paths, no network needed. Installs
# packages from the on-ISO repo, places the payload, establishes the platform
# identity (/etc/platform.env), and installs mechanism only - it never touches
# the data disk and never creates sync state. Detection is guest-firstboot.sh's
# job; identity and config are the operator's, on the encrypted disk. Design:
# capability.encrypted-datadisk.md, capability.data-synchronisation.md.
#
# Idempotent enough to re-run during development; meant to run once.
# =============================================================================

set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

VM_INIT_DIR="/opt/vm-init"
APT_REPO_DIR="${VM_INIT_DIR}/apt-repo"
PAYLOAD_CFG="${VM_INIT_DIR}/extra_cfg"
PAYLOAD_DEB="${VM_INIT_DIR}/extra_deb"
PAYLOAD_TGZ="${VM_INIT_DIR}/extra_tgz"
PAYLOAD_KEYS="${VM_INIT_DIR}/extra_keys"
PAYLOAD_HOME="${VM_INIT_DIR}/extra_home"
PACKAGES_LIST="${VM_INIT_DIR}/packages.list"
BUILD_TOOLS_DIR="${VM_INIT_DIR}/build-tools"

NAMED_USER="kymf"
# Pinned for the same reason as the platform UIDs below: a data disk moved to a
# rebuilt node keeps valid ownership for files the named user owns there (the
# podman graphroot, the work area). 1000 is free because the installer's
# recovery user moves to 404 first.
NAMED_USER_UID=1000

# --- Platform layer identity -------------------------------------------------
# One label, the platform_namespace, derives the platform users, groups and
# data root. This is the single place the label is written; everything
# guest-side reads it back from /etc/platform.env. UID/GID are pinned so a data
# disk carried between nodes keeps valid ownership across a rename.
PLATFORM_ENV="/etc/platform.env"
PLATFORM_NAMESPACE="dsfxn"
PLATFORM_CORE_USER="${PLATFORM_NAMESPACE}"
PLATFORM_CORE_UID=500
PLATFORM_NODE_MGMT_USER="${PLATFORM_NAMESPACE}_node_mgmt"
PLATFORM_NODE_MGMT_UID=501
PLATFORM_SYNC_USER="stsync"
PLATFORM_SYNC_UID=502
PLATFORM_DATA_ROOT="/srv/${PLATFORM_NAMESPACE}"
# The share replicates and is served over SMB; the state directory holds each
# consumer's own state. data-disk creates both, sync-node reads them from here.
PLATFORM_DATA_SHARE="${PLATFORM_DATA_ROOT}/share"
PLATFORM_DATA_STATE="${PLATFORM_DATA_ROOT}/.platform"

log()  { echo "==> $*"; }
info() { echo "    $*"; }

# --- Identity from the hostname the installer already set --------------------
HOSTNAME_FULL="$(cat /etc/hostname)"
# e.g. xd00-lde-0010 -> INSTANCE_ENV=xd00-lde, HOST_ID=0010
HOST_ID="${HOSTNAME_FULL##*-}"
INSTANCE_ENV="${HOSTNAME_FULL%-*}"

log "Guest install starting for ${HOSTNAME_FULL}"

# --- APT: no recommends, then point APT at the on-ISO repo -------------------
log "Configure APT (offline, on-ISO repo)"
# apt-minimal.conf carries the no-recommends/no-suggests pair.
install -m 0644 "${PAYLOAD_CFG}/apt-minimal.conf" /etc/apt/apt.conf.d/99minimal

# The node's own archive sources, for unattended-upgrades and guest-converge
# after first boot. Written here, not left to the installer: the autoinstall
# points the installer at a dummy mirror to force an offline install (see the
# apt section of user-data), and the target may have inherited it.
VERSION_CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME}")"
cat > /etc/apt/sources.list.d/ubuntu.sources <<EOF
Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: ${VERSION_CODENAME} ${VERSION_CODENAME}-updates ${VERSION_CODENAME}-backports
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: ${VERSION_CODENAME}-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
chmod 0644 /etc/apt/sources.list.d/ubuntu.sources
# One-line-style entries the installer may have left beside it (the dummy
# mirror, or a cdrom line) would duplicate or break those sources.
if [[ -f /etc/apt/sources.list ]]; then
    sed -i -E 's|^([[:space:]]*deb)|# disabled by guest-install.sh: \1|' /etc/apt/sources.list
fi
info "Archive sources for ${VERSION_CODENAME}: archive.ubuntu.com, security.ubuntu.com"

# Local flat repo. [trusted=yes] because the debs are staged, not signed.
APT_LOCAL_LIST=/etc/apt/sources.list.d/vm-init-local.list
printf 'deb [trusted=yes] file://%s ./\n' "${APT_REPO_DIR}" > "${APT_LOCAL_LIST}"
# Every apt-get below reads the local repo and nothing else. The install is
# offline and the base system holds release versions, which is what the local
# repo holds. The archive sources above would offer newer -updates versions
# and send apt to the network: on a node with no route out, every fetch waits
# out its timeout. The options leave those sources in place for after first
# boot; List-Cleanup=0 keeps any index files already fetched.
APT_LOCAL=(
    -o "Dir::Etc::sourcelist=${APT_LOCAL_LIST}"
    -o "Dir::Etc::sourceparts=-"
    -o "APT::Get::List-Cleanup=0"
)
apt-get "${APT_LOCAL[@]}" update

# --- Recovery user: shift to UID/GID 404 -------------------------------------
log "Shift recovery user to UID/GID 404"
usermod  -u 404 recovery
groupmod -g 404 recovery
find /home/recovery -user 1000 -exec chown 404:404 {} + 2>/dev/null || true
find /var/mail      -user 1000 -exec chown 404:404 {} + 2>/dev/null || true

# --- Disable snapd and swap --------------------------------------------------
log "Disable snapd and swap"
systemctl mask snapd.socket snapd.service || true
sed -i '/[[:space:]]swap[[:space:]]/d' /etc/fstab
# The installer's swap file, now unused: 4 to 7 GB on the OS disk (G-28).
rm -f /swap.img

# --- Packages (all from the on-ISO repo) -------------------------------------
log "Install packages from the on-ISO repo"
mapfile -t PKGS < <(grep -vE '^\s*(#|$)' "${PACKAGES_LIST}")
info "Installing: ${PKGS[*]}"
apt-get "${APT_LOCAL[@]}" install -y --no-install-recommends "${PKGS[@]}"

# --- Kernel: virtual flavour, no bare-metal parts (G-36, D13, D14) -----------
# packages.list brings linux-image-virtual: the same kernel image, with no
# firmware, headers or microcode. The installer's linux-generic pulls those in,
# and ubuntu-kernel-accessories (bpftrace, bcc and their LLVM and clang).
# Measured on 0020: 1.27 GB. The removals are named, because 01autoremove never
# autoremoves linux-firmware and Recommends keep the headers and microcode.
# The module packages stay: linux-modules depends on the zfs and v4l2loopback
# ones. kdump-tools stays too, because ubuntu-server-minimal depends on it; it
# is off, and the crash-kernel reservation goes below.
log "Kernel: linux-image-virtual; remove firmware, headers and accessories"
mapfile -t KERNEL_DROP < <(dpkg-query -W -f='${db:Status-Status} ${Package}\n' \
    linux-generic linux-image-generic linux-headers-generic ubuntu-kernel-accessories \
    bpftrace bpfcc-tools linux-perf intel-microcode amd64-microcode \
    'linux-firmware*' 'linux-headers-*' 'linux-tools-*' 2> /dev/null |
    awk '$1 == "installed" { print $2 }')
if ((${#KERNEL_DROP[@]})); then
    info "Removing: ${KERNEL_DROP[*]}"
    apt-get "${APT_LOCAL[@]}" purge -y --autoremove "${KERNEL_DROP[@]}"
fi
for pkg in linux-image-virtual ubuntu-server-minimal kdump-tools; do
    if ! dpkg-query -W -f='${db:Status-Status}' "${pkg}" 2> /dev/null | grep -qx installed; then
        echo "guest-install: ${pkg} is not installed after the kernel step" >&2
        exit 1
    fi
done
compgen -G '/boot/vmlinuz-*' > /dev/null || {
    echo "guest-install: no kernel in /boot after the kernel step" >&2
    exit 1
}
info "Kernels: $(cd /boot && echo vmlinuz-*)"

# No crash-kernel reservation (D13): 512 MB of guest RAM. kdump-tools ships
# /etc/default/grub.d/kdump-tools.cfg, which adds crashkernel= whether kdump is
# on or not. This file is read after it (grub-mkconfig sources the directory
# in glob order, and a name starting with a digit would sort first) and takes
# the parameter out, so a kdump-tools upgrade cannot bring it back.
echo 'kdump-tools kdump-tools/use_kdump boolean false' | debconf-set-selections
systemctl disable kdump-tools.service 2> /dev/null || true
install -m 0644 "${PAYLOAD_CFG}/grub-no-crashkernel.cfg" \
    /etc/default/grub.d/zz-dsfxn-no-crashkernel.cfg
update-grub || info "update-grub failed: crashkernel= stays until the next update-grub"

# --- OS disk limits (G-29) ----------------------------------------------------
# journald keeps 10% of the filesystem by default (3 GB on 0020). apt keeps
# every package that unattended-upgrades downloads; CleanInterval empties the
# cache weekly (AutocleanInterval would keep the current versions).
log "Cap the journal at 500M, clean the apt cache weekly"
install -d -m 0755 /etc/systemd/journald.conf.d
printf '# tech-vm guest-install.sh (G-29)\n[Journal]\nSystemMaxUse=500M\n' \
    > /etc/systemd/journald.conf.d/50-size.conf
chmod 0644 /etc/systemd/journald.conf.d/50-size.conf
printf '// tech-vm guest-install.sh (G-29): apt-get clean once a week.\nAPT::Periodic::CleanInterval "7";\n' \
    > /etc/apt/apt.conf.d/52dsfxn-clean
chmod 0644 /etc/apt/apt.conf.d/52dsfxn-clean

# --- Mask nmbd ---------------------------------------------------------------
# smb.conf sets `disable netbios = yes`, so nmbd has nothing to serve. Masked
# after the install above: samba's postinst enables it.
log "Mask nmbd"
systemctl mask nmbd.service || true

# --- Locale ------------------------------------------------------------------
log "Harden locale to en_US.UTF-8, TZ=UTC"
printf 'export LANG=en_US.UTF-8\nexport LC_ALL=en_US.UTF-8\nexport TZ=UTC\n' \
    > /etc/profile.d/locale.sh
chmod 0644 /etc/profile.d/locale.sh
printf '\nexport LANG=en_US.UTF-8\nexport LC_ALL=en_US.UTF-8\nexport TZ=UTC\n' \
    >> /etc/skel/.bashrc
locale-gen en_US.UTF-8
find /usr/share/i18n/locales -mindepth 1 -maxdepth 1 -type f \
    ! -name 'en_US' ! -name 'C' ! -name 'POSIX' -exec rm -f {} +

# --- Skeleton ~/.profile ------------------------------------------------------
# Ubuntu's skeleton .profile prepends ~/bin and ~/.local/bin without a guard,
# after profile.d has already added them, so every login PATH holds them twice
# (G-20). /etc/profile.d/platform-paths.sh adds them now. Keep only the
# .bashrc include. Before useradd, so every new home gets this copy.
log "Skeleton .profile without the PATH prepends"
cat > /etc/skel/.profile <<'EOF'
# ~/.profile: executed by the command interpreter for login shells.
# This file is not read by bash(1), if ~/.bash_profile or ~/.bash_login
# exists.
#
# tech-vm guest-install.sh: ~/bin and ~/.local/bin come from
# /etc/profile.d/platform-paths.sh, once each. Add PATH entries there, not here.

# if running bash
if [ -n "$BASH_VERSION" ]; then
    # include .bashrc if it exists
    if [ -f "$HOME/.bashrc" ]; then
        . "$HOME/.bashrc"
    fi
fi
EOF
chmod 0644 /etc/skel/.profile

# --- Users -------------------------------------------------------------------
log "Create platform users (namespace ${PLATFORM_NAMESPACE})"

# Record the platform layer identity first, so it is on disk for the guest-side
# consumers even if a later step of this script fails. Plain KEY=value: safe to
# source from bash, parseable by anything else.
cat > "${PLATFORM_ENV}" <<EOF
# Platform layer identity for this node. Written by guest-install.sh.
# One label, the platform_namespace, derives the rest.
PLATFORM_NAMESPACE=${PLATFORM_NAMESPACE}
PLATFORM_CORE_USER=${PLATFORM_CORE_USER}
PLATFORM_CORE_UID=${PLATFORM_CORE_UID}
PLATFORM_NODE_MGMT_USER=${PLATFORM_NODE_MGMT_USER}
PLATFORM_NODE_MGMT_UID=${PLATFORM_NODE_MGMT_UID}
PLATFORM_SYNC_USER=${PLATFORM_SYNC_USER}
PLATFORM_SYNC_UID=${PLATFORM_SYNC_UID}
PLATFORM_DATA_ROOT=${PLATFORM_DATA_ROOT}
PLATFORM_DATA_SHARE=${PLATFORM_DATA_SHARE}
PLATFORM_DATA_STATE=${PLATFORM_DATA_STATE}
PLATFORM_NAMED_USER=${NAMED_USER}
EOF
chmod 0644 "${PLATFORM_ENV}"
info "Wrote ${PLATFORM_ENV}"

# Platform layer shared user & group (${PLATFORM_CORE_USER}, 500)
groupadd --gid "${PLATFORM_CORE_UID}" "${PLATFORM_CORE_USER}"
useradd --comment "${PLATFORM_CORE_USER}" --create-home --system --shell /bin/bash \
    --uid "${PLATFORM_CORE_UID}" --gid "${PLATFORM_CORE_UID}" --groups sudo \
    "${PLATFORM_CORE_USER}"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "${PLATFORM_CORE_USER}" \
    > "/etc/sudoers.d/010-${PLATFORM_CORE_USER}-nopw"
chmod 0440 "/etc/sudoers.d/010-${PLATFORM_CORE_USER}-nopw"

# Platform layer node management user & group (${PLATFORM_NODE_MGMT_USER}, 501)
groupadd --gid "${PLATFORM_NODE_MGMT_UID}" "${PLATFORM_NODE_MGMT_USER}"
useradd --comment "${PLATFORM_NODE_MGMT_USER}" --create-home --system --shell /bin/bash \
    --uid "${PLATFORM_NODE_MGMT_UID}" --gid "${PLATFORM_NODE_MGMT_UID}" \
    --groups "${PLATFORM_CORE_USER}",sudo "${PLATFORM_NODE_MGMT_USER}"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "${PLATFORM_NODE_MGMT_USER}" \
    > "/etc/sudoers.d/010-${PLATFORM_NODE_MGMT_USER}-nopw"
chmod 0440 "/etc/sudoers.d/010-${PLATFORM_NODE_MGMT_USER}-nopw"
install --directory --mode=0700 \
    --owner="${PLATFORM_NODE_MGMT_USER}" --group="${PLATFORM_NODE_MGMT_USER}" \
    "/home/${PLATFORM_NODE_MGMT_USER}/.ssh"
printf '# PLACEHOLDER\n' > "/home/${PLATFORM_NODE_MGMT_USER}/.ssh/authorized_keys"
chmod 0600 "/home/${PLATFORM_NODE_MGMT_USER}/.ssh/authorized_keys"
chown "${PLATFORM_NODE_MGMT_USER}:${PLATFORM_NODE_MGMT_USER}" \
    "/home/${PLATFORM_NODE_MGMT_USER}/.ssh/authorized_keys"

# Syncthing service account, not a login. Private primary group keeps its own
# state 0700 under a group nothing else joins; supplementary
# ${PLATFORM_CORE_USER} is what lets it write into the share. /nonexistent as
# home is what the packaged unit expects (InaccessiblePaths=-/nonexistent);
# STHOMEDIR in the drop-in names the real home on the encrypted disk.
groupadd --gid "${PLATFORM_SYNC_UID}" "${PLATFORM_SYNC_USER}"
useradd --comment "syncthing service account" --system \
    --uid "${PLATFORM_SYNC_UID}" --gid "${PLATFORM_SYNC_UID}" \
    --groups "${PLATFORM_CORE_USER}" \
    --shell /usr/sbin/nologin --home-dir /nonexistent --no-create-home \
    "${PLATFORM_SYNC_USER}"

# Named user: a person, not a platform concept. Only the group it joins is
# derived.
useradd --comment "${NAMED_USER}" --create-home --shell /bin/bash \
    --uid "${NAMED_USER_UID}" --groups "${PLATFORM_CORE_USER}",sudo "${NAMED_USER}"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "${NAMED_USER}" \
    > "/etc/sudoers.d/011-${NAMED_USER}-nopw"
chmod 0440 "/etc/sudoers.d/011-${NAMED_USER}-nopw"
install --directory --mode=0700 --owner="${NAMED_USER}" --group="${NAMED_USER}" \
    "/home/${NAMED_USER}/.ssh"
install -m 0600 -o "${NAMED_USER}" -g "${NAMED_USER}" \
    "${PAYLOAD_KEYS}/${NAMED_USER}.pub" \
    "/home/${NAMED_USER}/.ssh/authorized_keys"
# Host aliases and tunnels, rendered from 00.host-config/common/ssh/
# ssh_config.template. No secrets: IdentityFile paths name the copies that
# ssh-keys-sync makes in ~/.ssh/keys at unlock, so the config is inert until
# the data disk is unlocked.
install -m 0600 -o "${NAMED_USER}" -g "${NAMED_USER}" \
    "${PAYLOAD_CFG}/config" "/home/${NAMED_USER}/.ssh/config"

# No agent forwarding into the VM (D7, G-15). The VM has its own key copies,
# and a forwarded agent offers keys that production systems log as wrong-key
# attempts. sshd refuses it whatever the client asks, and VS Code asks by
# default (remote.SSH.enableAgentForwarding). The file sorts before
# 50-cloud-init.conf, and sshd keeps the first value it reads.
install -d -m 0755 /etc/ssh/sshd_config.d
printf '# tech-vm guest-install.sh (D7, G-15): the VM needs no forwarded agent.\nAllowAgentForwarding no\n' \
    > /etc/ssh/sshd_config.d/20-dsfxn-no-agent-forwarding.conf
chmod 0644 /etc/ssh/sshd_config.d/20-dsfxn-no-agent-forwarding.conf

# --- Home directory overlay (from payload) -----------------------------------
# Verbatim copy onto the named user's home (dotfiles, tool config, skills);
# cp -a keeps the payload's ownership, so fix it up after.
log "Install home directory overlay for ${NAMED_USER}"
if [[ -d "${PAYLOAD_HOME}" ]]; then
    cp -a "${PAYLOAD_HOME}/." "/home/${NAMED_USER}/"
    chown -R "${NAMED_USER}:${NAMED_USER}" "/home/${NAMED_USER}"
    # cp -a also keeps the payload's modes, and those are the share's: setgid
    # directories and 0764 files from the Syncthing tree, or 0644 scripts from a
    # git checkout. Set the modes here instead, for the overlaid paths only.
    # 00755, not 0755: chmod keeps a directory's setgid bit unless the numeric
    # mode has the extra leading zero.
    (
        cd "${PAYLOAD_HOME}"
        find . -mindepth 1 -type d -printf '%P\0' |
            xargs -0 -r -I{} chmod 00755 "/home/${NAMED_USER}/{}"
        find . -type f -printf '%P\0' |
            xargs -0 -r -I{} chmod 0644 "/home/${NAMED_USER}/{}"
        find . -type f \( -path './bin/*' -o -path '*/scripts/*.py' \) -printf '%P\0' |
            xargs -0 -r -I{} chmod 0755 "/home/${NAMED_USER}/{}"
    )
    info "Overlaid $(find "${PAYLOAD_HOME}" -mindepth 1 -maxdepth 1 -printf '%f ')"
else
    info "No home directory overlay in payload, skipping"
fi

# ~/.local/bin is where uv tool, pipx and the Claude CLI install. It exists
# from the start, so platform-paths.sh puts it on PATH at the first login.
install -d -o "${NAMED_USER}" -g "${NAMED_USER}" -m 0755 \
    "/home/${NAMED_USER}/.local" "/home/${NAMED_USER}/.local/bin"

# --- Shell paths: user bins, work area ----------------------------------------
# One snippet for every user (G-20, G-21, D4): ~/.local/bin and ~/bin on PATH
# once each, DSFXN_WORK, the uv and Playwright caches in the work area when
# it is writable, and DOCKER_HOST with the Testcontainers variables (G-26).
# profile.d covers login shells; /etc/bash.bashrc covers the interactive
# shells that are not login shells. Replaces home-bin.sh and
# podman-docker-host.sh (2.5.0).
log "Install shell paths snippet (PATH, DSFXN_WORK, caches, DOCKER_HOST)"
sed "s|@DATA_ROOT@|${PLATFORM_DATA_ROOT}|g" "${PAYLOAD_CFG}/platform-paths.sh" \
    > /etc/profile.d/platform-paths.sh
chmod 0644 /etc/profile.d/platform-paths.sh
rm -f /etc/profile.d/home-bin.sh
PATHS_HOOK='[ -r /etc/profile.d/platform-paths.sh ] && . /etc/profile.d/platform-paths.sh'
if ! grep -qF "${PATHS_HOOK}" /etc/bash.bashrc; then
    printf '\n# User bins and the work area (tech-vm guest-install.sh, G-20)\n%s\n' \
        "${PATHS_HOOK}" >> /etc/bash.bashrc
fi

# --- direnv hook --------------------------------------------------------------
# In /etc/bash.bashrc, not profile.d: profile.d runs for login shells only, and
# the hook must run in every interactive shell. Guarded, so a missing package
# leaves the shell working. The trust list ships in the home overlay
# (~/.config/direnv/direnv.toml). Design: capability.multi-company-build.md.
log "Hook direnv into interactive bash"
DIRENV_HOOK='command -v direnv >/dev/null 2>&1 && eval "$(direnv hook bash)"'
if ! grep -qF "${DIRENV_HOOK}" /etc/bash.bashrc; then
    printf '\n# direnv: per-directory environment (capability.multi-company-build.md)\n%s\n' \
        "${DIRENV_HOOK}" >> /etc/bash.bashrc
fi

# --- JAVA_HOME ---------------------------------------------------------------
log "Set JAVA_HOME"
JAVA_HOME_DISCOVERED="$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")"
printf 'export JAVA_HOME=%s\nexport PATH="${JAVA_HOME}/bin:${PATH}"\n' \
    "${JAVA_HOME_DISCOVERED}" > /etc/profile.d/java.sh
chmod 0644 /etc/profile.d/java.sh
info "JAVA_HOME=${JAVA_HOME_DISCOVERED}"

# --- Maven (from payload tarball) --------------------------------------------
log "Install Maven"
MAVEN_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'apache-maven-*-bin.tar.gz' | head -1)"
if [[ -n "${MAVEN_TARBALL}" ]]; then
    mkdir -p /opt/maven
    tar -xzf "${MAVEN_TARBALL}" --strip-components=1 -C /opt/maven
    printf 'export MAVEN_HOME=/opt/maven\nexport PATH="/opt/maven/bin:${PATH}"\n' \
        > /etc/profile.d/maven.sh
    chmod 0644 /etc/profile.d/maven.sh
    info "Maven at /opt/maven"

    # settings.xml for the named user
    install --directory --owner="${NAMED_USER}" --group="${NAMED_USER}" \
        "/home/${NAMED_USER}/.m2"
    # settings.xml is the neutral default (no mirror, Maven Central). The
    # company files are selected per tree by MAVEN_ARGS from a direnv .envrc,
    # and are 0600 because a deploy adds credentials to them.
    # Design: capability.multi-company-build.md.
    install -m 0644 --owner="${NAMED_USER}" --group="${NAMED_USER}" \
        "${PAYLOAD_CFG}/settings.xml" "/home/${NAMED_USER}/.m2/settings.xml"
    for company_settings in settings-qfree.xml settings-tieto.xml; do
        install -m 0600 --owner="${NAMED_USER}" --group="${NAMED_USER}" \
            "${PAYLOAD_CFG}/${company_settings}" "/home/${NAMED_USER}/.m2/${company_settings}"
    done
    info "settings.xml, settings-qfree.xml, settings-tieto.xml installed for ${NAMED_USER}"
else
    info "No Maven tarball in payload, skipping"
fi

# --- Liquibase (from payload tarball) ----------------------------------------
log "Install Liquibase"
LIQUIBASE_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'liquibase-*.tar.gz' | head -1)"
if [[ -n "${LIQUIBASE_TARBALL}" ]]; then
    mkdir -p /opt/liquibase
    tar -xzf "${LIQUIBASE_TARBALL}" -C /opt/liquibase
    printf 'export PATH="/opt/liquibase:${PATH}"\n' > /etc/profile.d/liquibase.sh
    chmod 0644 /etc/profile.d/liquibase.sh
    info "Liquibase at /opt/liquibase"
else
    info "No Liquibase tarball in payload, skipping"
fi

# --- SAP ASE Open Client + SDK (from payload tarball) ------------------------
# isql/bcp against ASE, and the CT-Lib headers and libraries to build C clients
# against it. Unlike Maven and Liquibase the prefix is not ours to choose: the
# bundle is rooted at ./sap and the SYBASE.sh it carries hard-codes
# SYBASE=/opt/sap, so it unpacks to /opt and nowhere else.
log "Install SAP ASE Open Client"
ASE_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'sap.ase-client.*.tgz' | head -1)"
if [[ -n "${ASE_TARBALL}" ]]; then
    # --no-same-owner: the bundled JRE carries the packager's numeric uid/gid,
    # which means nothing on this node. Everything is world-readable anyway.
    tar -xzf "${ASE_TARBALL}" --no-same-owner -C /opt
    # SYBASE_OCS is a directory name that moves with the release (16_1 here,
    # not the 16_0 the docs assume), so read it off the bundle.
    ASE_OCS="$(find /opt/sap -maxdepth 1 -name 'OCS-*' -printf '%f\n' | head -1)"

    # $SYBASE is not decoration: CT-Lib reads the locale and charset trees
    # under it at cs_ctx_alloc time, so anything built against Client-Library
    # fails at startup without it, however well the libraries resolve.
    # SYBPLATFORM is the SDK's own name for the build target and is fixed for
    # this image - the sample makefiles refuse to run without it. Threaded
    # applications want nthread_linuxamd64 and the _r64 libraries instead.
    cat > /etc/profile.d/sap-ase.sh <<EOF
export SYBASE=/opt/sap
export SYBASE_OCS=${ASE_OCS}
export SYBPLATFORM=linuxamd64
export PATH="\${SYBASE}/\${SYBASE_OCS}/bin:\${PATH}"
EOF
    chmod 0644 /etc/profile.d/sap-ase.sh

    # Resolve CT-Lib for programs built against it without every caller having
    # to export LD_LIBRARY_PATH. Safe to put on the system path: every soname
    # here is libsyb*/libsap*, none of which collides with the archive.
    # lib3p64 holds the crypto providers libsybfssl64 loads for SSL logins.
    printf '/opt/sap/%s/lib\n/opt/sap/%s/lib3p64\n' "${ASE_OCS}" "${ASE_OCS}" \
        > /etc/ld.so.conf.d/sap-ase.conf
    chmod 0644 /etc/ld.so.conf.d/sap-ase.conf
    info "SAP ASE Open Client at /opt/sap (${ASE_OCS})"
    # No interfaces file is written: server names and addresses are config, and
    # config is the operator's, on the encrypted disk. `dscp` builds one.
else
    info "No SAP ASE client tarball in payload, skipping"
fi

# --- SAP ASE ODBC driver (from payload tarball) ------------------------------
# The ASE ODBC driver is not part of OCS-*; it ships in the SDK's DataAccess64
# tree, which the Open Client bundle above does not carry. Same constraint on
# the prefix: it is rooted at ./sap and unpacks into /opt/sap beside the client.
# The driver itself needs only libc/libstdc++, so unixODBC loads it by the
# absolute path registered below; the ld.so entry exists for odbcversion, which
# links against it by soname.
log "Install SAP ASE ODBC driver"
ASE_ODBC_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'sap.ase-odbc.*.tgz' | head -1)"
if [[ -n "${ASE_ODBC_TARBALL}" ]]; then
    tar -xzf "${ASE_ODBC_TARBALL}" --no-same-owner -C /opt
    ASE_ODBC_LIB=/opt/sap/DataAccess64/ODBC/lib

    printf '%s\n' "${ASE_ODBC_LIB}" > /etc/ld.so.conf.d/sap-ase-odbc.conf
    chmod 0644 /etc/ld.so.conf.d/sap-ase-odbc.conf

    # "Adaptive Server Enterprise" is the label the migration-project's ASE
    # extraction scripts pass as their default --driver.
    ASE_ODBC_DEF="$(mktemp)"
    cat > "${ASE_ODBC_DEF}" <<EOF
[Adaptive Server Enterprise]
Driver=${ASE_ODBC_LIB}/libsybdrvodb.so
FileUsage=1
EOF
    odbcinst -i -d -f "${ASE_ODBC_DEF}"
    rm -f "${ASE_ODBC_DEF}"
    info "Registered ODBC driver 'Adaptive Server Enterprise' -> ${ASE_ODBC_LIB}/libsybdrvodb.so"
else
    info "No SAP ASE ODBC tarball in payload, skipping"
fi

# --- SAP SQL Anywhere client + SDK (from payload tarball) --------------------
# The client side of IQ: ODBC/JDBC drivers, the sacapi C API headers, and the
# dbisqlc/dbping/dbdsn commands. Rooted at ./sqlanywhere16, and its sa_config.sh
# hard-codes SQLANY16=/opt/sqlanywhere16, so this one also unpacks to /opt.
log "Install SAP SQL Anywhere client"
SQLANY_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'sap.sql-anywhere-client.*.tgz' | head -1)"
if [[ -n "${SQLANY_TARBALL}" ]]; then
    tar -xzf "${SQLANY_TARBALL}" --no-same-owner -C /opt
    SQLANY_HOME="$(find /opt -maxdepth 1 -name 'sqlanywhere*' -type d | head -1)"
    SQLANY_VER="${SQLANY_HOME##*/sqlanywhere}"

    # SQLANY${SQLANY_VER} is the variable name the runtime itself looks for, and
    # it too is load-bearing: sqlany_init resolves the message catalogues under
    # it, so a C client that links fine still fails to initialise without it.
    cat > /etc/profile.d/sap-sqlanywhere.sh <<EOF
export SQLANY${SQLANY_VER}=${SQLANY_HOME}
export PATH="${SQLANY_HOME}/bin64:\${PATH}"
EOF
    chmod 0644 /etc/profile.d/sap-sqlanywhere.sh

    printf '%s/lib64\n' "${SQLANY_HOME}" > /etc/ld.so.conf.d/sap-sqlanywhere.conf
    chmod 0644 /etc/ld.so.conf.d/sap-sqlanywhere.conf

    # dbisqlc is the one binary in the bundle still linked against the ncurses 5
    # soname, which Ubuntu no longer ships. The link has to sit in the system
    # library directory rather than beside the bundle: ldconfig indexes by
    # SONAME, so a libncurses.so.5 in lib64 would be cached as libncurses.so.6
    # and never resolve. Nothing in the archive owns or wants the .so.5 name.
    if [[ ! -e /usr/lib/x86_64-linux-gnu/libncurses.so.5 ]]; then
        ln -s libncurses.so.6 /usr/lib/x86_64-linux-gnu/libncurses.so.5
        info "Linked libncurses.so.5 -> libncurses.so.6 for dbisqlc"
    fi

    # Register the ODBC driver with unixODBC so pyodbc (and any DSN-less
    # DRIVER={...} connection string) resolves it without a manual odbcinst
    # step per VM. "SQL Anywhere 16" is an alias the migration-project's
    # extraction scripts need when invoking with --driver; it is just a label in
    # odbcinst.ini, not tied to the bundle's actual SQLANY_VER.
    #
    # "SQL Anywhere 17" is a second alias for the same driver: the IQ
    # extraction scripts in micos-migration-project and tech-data-mig use it
    # as their default --driver.
    ODBC_DRIVER_DEF="$(mktemp)"
    for odbc_alias in "SQL Anywhere 16" "SQL Anywhere 17"; do
        cat > "${ODBC_DRIVER_DEF}" <<EOF
[${odbc_alias}]
Driver=${SQLANY_HOME}/lib64/libdbodbc${SQLANY_VER}_r.so
Setup=${SQLANY_HOME}/lib64/libdbodbcinst${SQLANY_VER}_r.so
FileUsage=1
EOF
        odbcinst -i -d -f "${ODBC_DRIVER_DEF}"
        info "Registered ODBC driver '${odbc_alias}' -> ${SQLANY_HOME}/lib64/libdbodbc${SQLANY_VER}_r.so"
    done
    rm -f "${ODBC_DRIVER_DEF}"

    info "SAP SQL Anywhere client at ${SQLANY_HOME}"
else
    info "No SAP SQL Anywhere client tarball in payload, skipping"
fi

# --- SAP IQ network client (from payload tarballs) ----------------------------
# What the SQL Anywhere bundle above does not carry: dbisql (the Java
# Interactive SQL console, the one that scripts IQ sensibly), iqdsn, iqsqlpp,
# and the jConnect JDBC driver. Rooted at ./sap like the ASE bundles - the
# vendor installs IQ-16_0 under $SYBASE - so it unpacks into /opt/sap beside
# OCS-16_1 with no shared files (SYBASE.sh stays the ASE bundle's).
#
# Two deliberate absences. No ld.so.conf.d fragment: every native binary in
# IQ-16_0/bin64 carries an RPATH to its own lib64, and that lib64 duplicates
# the SQL Anywhere sonames already published from /opt/sqlanywhere16, so
# publishing it would make ldconfig pick one bundle's libraries for the other's
# tools. And dbisql does not run on the system openjdk: it needs the Java 7
# extension mechanism (removed in Java 9), so the vendor's own SAPJRE rides
# along in a second tarball and is referenced only via SYBASE_JRE7_64, never
# put on PATH.
log "Install SAP IQ network client"
IQ_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'sap.iq-client.*.tgz' | head -1)"
IQ_JRE_TARBALL="$(find "${PAYLOAD_TGZ}" -maxdepth 1 -name 'sap.iq-client-jre.*.tgz' | head -1)"
if [[ -n "${IQ_TARBALL}" ]]; then
    tar -xzf "${IQ_TARBALL}" --no-same-owner -C /opt
    # IQDIR16 is the variable the vendor's own IQ-16_0.sh exports and the
    # tools' documentation assumes; the directory name carries the release.
    IQ_DIR="$(find /opt/sap -maxdepth 1 -name 'IQ-*' -printf '%f\n' | head -1)"
    IQ_VER="${IQ_DIR#IQ-}"; IQ_VER="${IQ_VER%%_*}"

    IQ_JRE_HOME=""
    if [[ -n "${IQ_JRE_TARBALL}" ]]; then
        tar -xzf "${IQ_JRE_TARBALL}" --no-same-owner -C /opt
        IQ_JRE_HOME="$(find /opt/sap/shared -maxdepth 1 -name 'SAPJRE-*64BIT' -type d | head -1)"
    fi

    # PATH order is load-bearing: profile.d sources lexically, and every
    # fragment prepends, so sap-sqlanywhere.sh (later) lands ahead of this one.
    # The tools both bundles ship (dbisqlc, dbping, dblocate, dbvalid) keep
    # resolving from /opt/sqlanywhere16 exactly as before this stanza existed;
    # only the IQ-specific tools resolve from IQ-16_0/bin64.
    cat > /etc/profile.d/sap-iq.sh <<EOF
export IQDIR${IQ_VER}=/opt/sap/${IQ_DIR}
EOF
    if [[ -n "${IQ_JRE_HOME}" ]]; then
        printf 'export SYBASE_JRE7_64=%s\n' "${IQ_JRE_HOME}" >> /etc/profile.d/sap-iq.sh
    fi
    printf 'export PATH="/opt/sap/%s/bin64:${PATH}"\n' "${IQ_DIR}" >> /etc/profile.d/sap-iq.sh
    chmod 0644 /etc/profile.d/sap-iq.sh
    info "SAP IQ network client at /opt/sap/${IQ_DIR}${IQ_JRE_HOME:+ (JRE ${IQ_JRE_HOME})}"
else
    info "No SAP IQ client tarball in payload, skipping"
fi

# The IQ bundles were repacked inside the share, so their ./sap and
# ./sap/shared directory entries carry the share's setgid bit. Harmless under
# group root, but not this tree's mode, so clear it.
if [[ -d /opt/sap ]]; then
    find /opt/sap -type d -perm -2000 -exec chmod g-s {} +
fi

# Pick up whichever ld.so.conf.d fragments were written above. The warnings it
# emits are for the libslcryptokernel.so.sha256 files (lib3p64 and the ODBC lib
# dir), a checksum sidecar the bundles keep beside the library; it is not an ELF
# file and is not meant to be loaded.
ldconfig

# --- JDBC drivers for the Liquibase CLI ---------------------------------------
# Liquibase 5 ships no JDBC drivers: internal/lib holds the engine and H2 and
# nothing else. The launcher runs `java -jar liquibase-core.jar`, so a CLASSPATH
# in the environment is ignored; lib/ is the vendor's global library directory
# and its jars join every CLI run. Links, not copies, so the driver tracks
# whatever installed it. Runs here rather than in the Liquibase stanza because
# jConnect only exists once the IQ bundle above has unpacked.
log "Link JDBC drivers into the Liquibase library directory"
if [[ -d /opt/liquibase/lib ]]; then
    # PostgreSQL, from libpostgresql-jdbc-java. The unversioned name is the
    # archive's own symlink onto the versioned jar.
    if [[ -e /usr/share/java/postgresql.jar ]]; then
        ln -sf /usr/share/java/postgresql.jar /opt/liquibase/lib/postgresql.jar
        info "postgresql.jar -> $(readlink -f /usr/share/java/postgresql.jar)"
    else
        info "No PostgreSQL JDBC driver installed, skipping"
    fi

    # ASE and IQ, from the IQ bundle. One driver for both: jConnect speaks TDS.
    JCONN_JAR="$(find /opt/sap -maxdepth 3 -name 'jconn4.jar' | head -1)"
    if [[ -n "${JCONN_JAR}" ]]; then
        ln -sf "${JCONN_JAR}" /opt/liquibase/lib/jconn4.jar
        info "jconn4.jar -> ${JCONN_JAR}"
    else
        info "No jConnect JDBC driver installed, skipping"
    fi
else
    info "No Liquibase install, skipping JDBC driver links"
fi

# --- Standalone build tools (syft, shfmt, uv, d2) -----------------------------
# Not apt packages: fetched at ISO-build time by fetch-build-tools.sh, copied
# straight into /usr/local/bin.
log "Install standalone build tools"
if [[ -d "${BUILD_TOOLS_DIR}/bin" ]]; then
    install -m 0755 "${BUILD_TOOLS_DIR}/bin/"* /usr/local/bin/
    info "Installed: $(find "${BUILD_TOOLS_DIR}/bin" -maxdepth 1 -type f -printf '%f ' 2>/dev/null)"
else
    info "No build-tools payload, skipping (syft/shfmt/uv/d2 will be absent)"
fi

# --- Claude CLI, as a native per-user install ----------------------------------
# The layout `claude install` makes: the binary in
# ~/.local/share/claude/versions/<version>, linked from ~/.local/bin/claude.
# The named user owns both, so background updates and `claude update` replace
# it. install.sh cannot run here, because the install is offline.
# fetch-build-tools.sh pins the version and its sha256.
log "Install the Claude CLI for ${NAMED_USER}"
CLAUDE_STAGE="${BUILD_TOOLS_DIR}/claude"
claude_version="$(cat "${CLAUDE_STAGE}/version" 2>/dev/null || true)"
if [[ -f "${CLAUDE_STAGE}/claude" && "${claude_version}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    claude_share="/home/${NAMED_USER}/.local/share/claude"
    install -d -o "${NAMED_USER}" -g "${NAMED_USER}" -m 0755 \
        "/home/${NAMED_USER}/.local/share" "${claude_share}" "${claude_share}/versions"
    install -o "${NAMED_USER}" -g "${NAMED_USER}" -m 0755 \
        "${CLAUDE_STAGE}/claude" "${claude_share}/versions/${claude_version}"
    ln -sfn "${claude_share}/versions/${claude_version}" "/home/${NAMED_USER}/.local/bin/claude"
    chown -h "${NAMED_USER}:${NAMED_USER}" "/home/${NAMED_USER}/.local/bin/claude"
    info "Claude CLI ${claude_version} in ~${NAMED_USER}/.local/share/claude"
else
    info "No Claude CLI payload, skipping (claude will be absent)"
fi

# --- Rootless podman socket (Docker-API compatibility) -----------------------
# Per-user podman socket for Docker-API clients (Testcontainers, fabric8).
# `--global` writes user-unit symlinks only, so it is safe in this chroot; the
# socket activates per user at login. Why on the VM and not wsl-kf: the
# project's build-container socket decision note.
log "Enable rootless podman socket for all users"
if [[ -f /usr/lib/systemd/user/podman.socket ]]; then
    systemctl --global enable podman.socket || info "podman.socket enable failed"
    info "podman.socket enabled globally"
else
    info "podman.socket unit not found, skipping"
fi
# DOCKER_HOST and the Testcontainers variables come from
# /etc/profile.d/platform-paths.sh, which every interactive shell reads (G-26).
# 2.5.0 set DOCKER_HOST here, for login shells only.
rm -f /etc/profile.d/podman-docker-host.sh

# --- Testcontainers on rootless podman (G-26, D8) -----------------------------
# Linger starts the named user's systemd instance at boot, so podman.socket
# exists without a login session: a test run from a detached job or an IDE
# finds it. `loginctl enable-linger` needs a running logind, which this chroot
# lacks; the flag file below is what it writes.
log "Testcontainers: linger, short names, ~/.testcontainers.properties"
install -d -m 0755 /var/lib/systemd/linger
touch "/var/lib/systemd/linger/${NAMED_USER}"
# Short names such as testcontainers/ryuk resolve to Docker Hub, the one search
# registry, so podman never has to ask which registry is meant.
install -d -m 0755 /etc/containers/registries.conf.d
cat > /etc/containers/registries.conf.d/50-dsfxn-unqualified.conf <<'EOF'
# tech-vm guest-install.sh (G-26): unqualified image names resolve to Docker Hub.
unqualified-search-registries = ["docker.io"]
EOF
chmod 0644 /etc/containers/registries.conf.d/50-dsfxn-unqualified.conf
# For test runners that start without a shell, so without the environment
# from platform-paths.sh. With docker.host a unix socket, Testcontainers mounts
# that socket into Ryuk; Ryuk needs privileged mode under rootless podman.
cat > "/home/${NAMED_USER}/.testcontainers.properties" <<EOF
# tech-vm guest-install.sh (G-26): Testcontainers on rootless podman.
docker.host=unix:///run/user/${NAMED_USER_UID}/podman/podman.sock
ryuk.container.privileged=true
EOF
chown "${NAMED_USER}:${NAMED_USER}" "/home/${NAMED_USER}/.testcontainers.properties"
chmod 0644 "/home/${NAMED_USER}/.testcontainers.properties"

# --- VS Code server cleanup (G-37) --------------------------------------------
# VS Code keeps every server build it installs (5 builds, 3.2 GB on 0020) and
# every extension installer. A weekly user timer keeps the two newest builds
# and any running one. Enabled for every user; the service does nothing for a
# user without ~/.vscode-server. Linger (above) runs it without a login.
# The C/C++ cache settings ship in the home overlay
# (.vscode-server/data/Machine/settings.json).
log "VS Code server cleanup timer"
install -m 0755 "${VM_INIT_DIR}/vscode-server-prune" /usr/local/bin/vscode-server-prune
install -d -m 0755 /etc/systemd/user
cat > /etc/systemd/user/vscode-server-prune.service <<'EOF'
# tech-vm guest-install.sh (G-37)
[Unit]
Description=Remove old VS Code server builds
ConditionPathIsDirectory=%h/.vscode-server

[Service]
Type=oneshot
ExecStart=/usr/local/bin/vscode-server-prune
Nice=10
IOSchedulingClass=idle
EOF
cat > /etc/systemd/user/vscode-server-prune.timer <<'EOF'
# tech-vm guest-install.sh (G-37)
[Unit]
Description=Weekly VS Code server cleanup

[Timer]
OnCalendar=weekly
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
chmod 0644 /etc/systemd/user/vscode-server-prune.service /etc/systemd/user/vscode-server-prune.timer
systemctl --global enable vscode-server-prune.timer || info "vscode-server-prune.timer enable failed"

# --- Podman storage relocated onto the platform data root --------------------
# graphroot on the encrypted disk, not the OS disk: image/layer churn does not
# belong on the root filesystem, and keeping it beside share/ rather than
# inside it keeps it off Syncthing too. The directory itself is created by
# `data-disk init`/`unlock` once the disk is a real filesystem, not here -
# podman has no usable storage until the operator unlocks the data disk.
log "Point ${NAMED_USER}'s podman storage at the data disk"
install -d -m 0755 -o "${NAMED_USER}" -g "${NAMED_USER}" "/home/${NAMED_USER}/.config"
install -d -m 0755 -o "${NAMED_USER}" -g "${NAMED_USER}" "/home/${NAMED_USER}/.config/containers"
cat > "/home/${NAMED_USER}/.config/containers/storage.conf" <<EOF
[storage]
driver = "overlay"
runroot = "/run/user/${NAMED_USER_UID}/containers"
graphroot = "${PLATFORM_DATA_ROOT}/podman-storage"
EOF
chown "${NAMED_USER}:${NAMED_USER}" "/home/${NAMED_USER}/.config/containers/storage.conf"
chmod 0644 "/home/${NAMED_USER}/.config/containers/storage.conf"
info "storage.conf: graphroot=${PLATFORM_DATA_ROOT}/podman-storage runroot=/run/user/${NAMED_USER_UID}/containers"

# --- Company CA (from payload .deb) ------------------------------------------
log "Install company CA certificate"
CA_DEB="$(find "${PAYLOAD_DEB}" -maxdepth 1 -name 'ca-certificates-qfree_*_all.deb' | head -1)"
if [[ -n "${CA_DEB}" ]]; then
    apt-get "${APT_LOCAL[@]}" install -y "${CA_DEB}"
    info "Installed ${CA_DEB##*/}"
else
    info "No CA .deb in payload, skipping"
fi

# --- Syncthing (from payload .deb) -------------------------------------------
# The filename is the version pin (not in packages.list on purpose). Mechanism
# only: no identity, no rendered config - the operator creates those on the
# encrypted disk. Unit left disabled; `data-disk unlock` starts it. Rationale:
# capability.data-synchronisation.md.
log "Install Syncthing from the payload .deb"
SYNCTHING_DEB="$(find "${PAYLOAD_DEB}" -maxdepth 1 -name 'syncthing_*_amd64.deb' | head -1)"
if [[ -n "${SYNCTHING_DEB}" ]]; then
    apt-get "${APT_LOCAL[@]}" install -y "${SYNCTHING_DEB}"
    install -m 0755 "${VM_INIT_DIR}/sync-node" /usr/local/bin/sync-node
    # Build output stays synced; share-clean removes it on demand (vm-gaps-2 D17).
    install -m 0755 "${VM_INIT_DIR}/share-clean" /usr/local/bin/share-clean
    install -d -m 0755 /etc/syncthing
    install -m 0644 "${PAYLOAD_CFG}/syncthing/node-config.xml.template" \
        /etc/syncthing/node-config.xml.template
    install -d -m 0755 \
        "/etc/systemd/system/syncthing@${PLATFORM_SYNC_USER}.service.d"
    install -m 0644 "${PAYLOAD_CFG}/syncthing/data-disk.conf" \
        "/etc/systemd/system/syncthing@${PLATFORM_SYNC_USER}.service.d/data-disk.conf"

    # Running out of watches is quiet (fallback to periodic scans). The
    # filename must not be 30-syncthing.conf: that would replace the package's
    # QUIC-buffer sysctl file whole rather than add to it.
    printf 'fs.inotify.max_user_watches = 524288\n' \
        > /etc/sysctl.d/31-syncthing-watches.conf
    chmod 0644 /etc/sysctl.d/31-syncthing-watches.conf

    info "Installed ${SYNCTHING_DEB##*/}, unit left disabled"
else
    info "No Syncthing .deb in payload, skipping"
fi

# --- Git: trust the share ----------------------------------------------------
# Repositories in the share are owned by stsync, not by the person editing
# them, so git's dubious-ownership check refuses all of them. Rationale in the
# file itself; capability.data-synchronisation.md, "Permission replication".
log "Install system gitconfig"
install -m 0644 "${PAYLOAD_CFG}/gitconfig" /etc/gitconfig

# The install above replaces /etc/gitconfig whole, taking git-lfs's own
# postinst stanza with it; --system puts the filter back there, --skip-repo
# because no repo exists yet in this chroot.
git lfs install --system --skip-repo

# --- Data disk lifecycle command ---------------------------------------------
# Never unlocked at boot: no crypttab, noauto fstab. The fstab entry is written
# here so the srv-<namespace>.mount unit systemd derives from it exists from
# image build onwards. Rationale: capability.encrypted-datadisk.md.
log "Install the data disk lifecycle command"
# platform_node.py is the shared library data-disk, sync-node and
# guest-firstboot.sh use; it lives beside the commands so Python finds it.
install -m 0755 "${VM_INIT_DIR}/platform_node.py" /usr/local/bin/platform_node.py
install -m 0755 "${VM_INIT_DIR}/data-disk" /usr/local/bin/data-disk
DATA_FSTAB_LINE="/dev/mapper/${PLATFORM_NAMESPACE}_data ${PLATFORM_DATA_ROOT} ext4 noauto 0 0"
if ! grep -qF " ${PLATFORM_DATA_ROOT} " /etc/fstab 2> /dev/null; then
    printf '%s\n' "${DATA_FSTAB_LINE}" >> /etc/fstab
    info "Added noauto fstab entry for ${PLATFORM_DATA_ROOT}"
fi
# Bare mountpoint closed while locked (the bare mountpoint invariant).
install -d -o root -g root -m 0500 "${PLATFORM_DATA_ROOT}"

# --- Host drive mounts (HGFS) --------------------------------------------
# Host drives shared by the .vmx, mounted on demand under /mnt/<letter>.
# An absent share (X: unplugged, S: BitLocker-locked, no shares configured)
# just errors and retries on the next access; idle mounts release after 300s.
# All three are rw here and host-side both. Design: capability.host-data-access.md.
log "Configure host drive mountpoints"
# Every automount failure looks like an empty directory, so the operator gets
# a command that distinguishes the causes and names the remedy.
install -m 0755 "${VM_INIT_DIR}/host-drives" /usr/local/bin/host-drives
install -d -m 0755 /mnt/C /mnt/X /mnt/S
if ! grep -qF " /mnt/C " /etc/fstab 2> /dev/null; then
    {
        printf '.host:/C /mnt/C fuse.vmhgfs-fuse rw,allow_other,noauto,x-systemd.automount,x-systemd.idle-timeout=300 0 0\n'
        printf '.host:/X /mnt/X fuse.vmhgfs-fuse rw,allow_other,noauto,x-systemd.automount,x-systemd.idle-timeout=300 0 0\n'
        printf '.host:/S /mnt/S fuse.vmhgfs-fuse rw,allow_other,noauto,x-systemd.automount,x-systemd.idle-timeout=300 0 0\n'
    } >> /etc/fstab
    info "Added HGFS automount fstab entries for /mnt/C /mnt/X /mnt/S"
fi

# --- MOTD banner (derived from the hostname) ---------------------------------
log "Write MOTD banner"
rm -f /etc/update-motd.d/10-help-text /etc/update-motd.d/60-unminimize
printf '#!/bin/bash\nfiglet -k "%s" && figlet -k "%s"\n' \
    "${INSTANCE_ENV}" "${HOST_ID}" > /etc/update-motd.d/99-banner
chmod 0755 /etc/update-motd.d/99-banner
# "Is the data disk up right now?" is the first thing to know at login.
# sync-node prints a line only when the folder has pull errors.
printf '#!/bin/bash\n/usr/local/bin/data-disk status --brief\n/usr/local/bin/sync-node status --brief 2>/dev/null || true\n' \
    > /etc/update-motd.d/98-data-disk
chmod 0755 /etc/update-motd.d/98-data-disk

# --- Build metadata and applied manifest -------------------------------------
log "Record build metadata and manifest"
install -m 0644 "${VM_INIT_DIR}/build-info.env" /etc/image-build-info.env
install -m 0755 "${VM_INIT_DIR}/image-build-info" /usr/local/bin/image-build-info
printf 'INSTALL_TIMESTAMP=%s\n' "$(date -u +%Y%m%dT%H%M%SZ)" \
    >> /etc/image-build-info.env
# --payload-package records what came from extra_deb rather than
# packages.list, so the manifest can answer "which Syncthing is on this VM".
python3 "${VM_INIT_DIR}/make-manifest.py" apply \
    --planned "${VM_INIT_DIR}/build-manifest.json" \
    --out /etc/image-build-manifest.json \
    --packages "${PACKAGES_LIST}" \
    --platform-namespace "${PLATFORM_NAMESPACE}" \
    --payload-package syncthing \
    --payload-package ca-certificates-qfree

# --- First-boot unit ---------------------------------------------------------
log "Enable first-boot provisioning unit"
install -m 0644 "${VM_INIT_DIR}/vm-init-firstboot.service" \
    /etc/systemd/system/vm-init-firstboot.service
systemctl enable vm-init-firstboot.service

# --- Reclaim space: drop the repo, tarballs and debs; keep the scripts -------
log "Clean up install-only payload"
rm -f /etc/apt/sources.list.d/vm-init-local.list
rm -rf "${APT_REPO_DIR}" "${PAYLOAD_TGZ}" "${PAYLOAD_DEB}" "${BUILD_TOOLS_DIR}"

log "Guest install complete"
