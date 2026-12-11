# shellcheck shell=sh
# Shell paths and environment for every user. tech-vm guest-install.sh
# installs this as /etc/profile.d/platform-paths.sh and replaces @DATA_ROOT@
# with the platform data root.
#
# /etc/profile sources this for login shells, and /etc/bash.bashrc for every
# interactive bash, so a login shell reads it twice. Each step is idempotent.
# POSIX sh: dash reads /etc/profile too.

# User bin directories, front of PATH, once each (G-20). The guest's
# /etc/skel/.profile no longer adds them, so a login PATH has no duplicates.
for _pp_dir in "$HOME/.local/bin" "$HOME/bin"; do
    if [ -d "$_pp_dir" ]; then
        case ":$PATH:" in
            *":$_pp_dir:"*) ;;
            *) PATH="$_pp_dir:$PATH" ;;
        esac
    fi
done
unset _pp_dir
export PATH

# The node-local work area on the data disk (D2). Rebuildable bulk goes there,
# not on the small OS disk (D4, G-21). The caches move only when the area is
# writable: the disk is unlocked and this user owns it. Otherwise the tools
# keep their defaults under ~/.cache. A shell started before unlock sees the
# defaults until a new shell starts.
export DSFXN_WORK="@DATA_ROOT@/work-data"
if [ -d "$DSFXN_WORK" ] && [ -w "$DSFXN_WORK" ]; then
    export UV_CACHE_DIR="$DSFXN_WORK/cache/uv"
    export PLAYWRIGHT_BROWSERS_PATH="$DSFXN_WORK/cache/ms-playwright"
fi

# Docker-API clients and Testcontainers on rootless podman (G-26, D8). The
# per-user socket comes from podman.socket. Ryuk mounts that socket and needs
# privileged mode under rootless podman. ~/.testcontainers.properties says the
# same for test runners that start without a shell.
if command -v podman > /dev/null 2>&1; then
    _pp_sock="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock"
    export DOCKER_HOST="unix://$_pp_sock"
    export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE="$_pp_sock"
    export TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED=true
    unset _pp_sock
fi
