#!/bin/sh
# shellcheck shell=sh
# =============================================================================
# collect-nas.sh - the NAS half of the NAS assessment collector. Read-only.
#
# collect-nas.py sends it to the NAS and reads its output:
#   ssh -T -o ForwardAgent=no -o ClearAllForwardings=yes <user>@sync.disfix.net 'sh -s' < collect-nas.sh
# It needs busybox sh and the QTS tools only, and writes nothing on the NAS.
# It prints raw facts in blocks, which collect-nas.py turns into checks:
#   @@ <block name>
#   <output>
#   @@rc <exit status>
#
# The hub API key is read from config.xml into a shell variable and handed to
# curl as a config file on stdin, through a here-document. It is in no argv,
# no file and no output. Of config.xml only the folder and device lines are
# printed, never the gui section.
#
# The paths are those of docker-compose.syncthing-hub.yml. Environment
# variables override them, for a test run.
# =============================================================================

DATA_SHARE=${DATA_SHARE:-/share/ZFS23_DATA/data-sync/share}
DEVICE_SHARE=${DEVICE_SHARE:-/share/ZFS20_DATA/device-sync/share}
CONFIG_DIR=${CONFIG_DIR:-/share/ZFS22_DATA/Container/syncthing/config}
CONTAINER=${CONTAINER:-syncthing-hub}
HUB_URL=${HUB_URL:-http://127.0.0.1:8384}
# Example paths printed for each finding.
EXAMPLES=${EXAMPLES:-20}
TAB=$(printf '\t')

block() {
    printf '@@ %s\n' "$1"
}

end() {
    printf '\n@@rc %s\n' "$1"
}

# run <block name> <command...>: one block with the output and exit status.
run() {
    name=$1
    shift
    block "$name"
    "$@" 2>&1
    end "$?"
}

# Lines from find: the first $EXAMPLES paths, then the counts. find's own
# errors (an unreadable directory) are counted apart, not as paths.
count_paths() {
    awk -v max="$EXAMPLES" '
        /^find: / { e++; if (e <= 5) print "error " $0; next }
        { n++; if (n <= max) print "path " $0 }
        END { print "count " n + 0; print "errors " e + 0 }'
}

qts_version() {
    for k in Model Version "Build Number"; do
        printf '%s=' "$k"
        getcfg System "$k" -f /etc/config/uLinux.conf
    done
}

docker_bin() {
    if command -v docker 2>/dev/null; then
        return 0
    fi
    for d in /share/*/.qpkg/container-station/bin/docker; do
        if [ -x "$d" ]; then
            printf '%s\n' "$d"
            return 0
        fi
    done
    return 1
}

# The container's image, state and mounts, and only the named environment
# variables: the others may hold secrets.
docker_facts() {
    d=$(docker_bin) || {
        echo "docker: not found"
        return 127
    }
    out=$("$d" inspect --format '
image={{.Config.Image}}
state={{.State.Status}}
health={{if .State.Health}}{{.State.Health.Status}}{{end}}
started={{.State.StartedAt}}
restarts={{.RestartCount}}
network={{.HostConfig.NetworkMode}}
{{range .Mounts}}mount={{.Source}}:{{.Destination}}
{{end}}{{range .Config.Env}}env={{.}}
{{end}}' "$CONTAINER" 2>&1)
    rc=$?
    printf '%s\n' "$out" | awk '/./ && (!/^env=/ || /^env=(PUID|PGID|UMASK|STGUIADDRESS|TZ)=/)'
    return "$rc"
}

# .@__thumb directories, the versioner's tree left out: Syncthing never sends it.
thumbs() {
    find "$1" -path "$1/.stversions" -prune -o -type d -name '.@__thumb' -print 2>&1 | count_paths
}

# Directories with o+w, the versioner's tree left out (G-45).
world_writable_dirs() {
    find "$1" -path "$1/.stversions" -prune -o -type d -perm -0002 -print 2>&1 | count_paths
}

# The folder and device lines of config.xml, tab-separated:
#   folder <id> label=<label> path=<path> type=<type> ignorePerms=<bool>
#   member <folder id> <device id>
#   device <device id> name=<name>
# The defaults section is skipped. Nothing else of the file is printed.
hub_config() {
    awk -v OFS="$TAB" '
        function attr(s, n) {
            if (match(s, n "=\"[^\"]*\""))
                return substr(s, RSTART + length(n) + 2, RLENGTH - length(n) - 3)
            return ""
        }
        /<defaults>/ { skip = 1 }
        /<\/defaults>/ { skip = 0; next }
        skip { next }
        /<folder / {
            f = attr($0, "id")
            print "folder", f, "label=" attr($0, "label"), "path=" attr($0, "path"),
                "type=" attr($0, "type"), "ignorePerms=" attr($0, "ignorePerms")
            next
        }
        /<\/folder>/ { f = ""; next }
        /<device / {
            if (f != "") print "member", f, attr($0, "id")
            else print "device", attr($0, "id"), "name=" attr($0, "name")
        }' "$CONFIG_DIR/config.xml"
}

# rest <block name> <path>: one hub REST call. The key reaches curl on stdin.
rest() {
    block "rest $1"
    curl -sS -m 30 -K - "$HUB_URL$2" 2>&1 <<EOF
header = "X-API-Key: $key"
EOF
    end "$?"
}

main() {
    run host hostname
    run date date -u +%s
    run id id
    run qts qts_version
    run df df -kP "$DATA_SHARE" "$DEVICE_SHARE" "$CONFIG_DIR"

    for share in "$DATA_SHARE" "$DEVICE_SHARE"; do
        run "snapshots $share" ls -1 "$(dirname "$share")/@Recently-Snapshot"
    done

    run container docker_facts
    run health curl -fsS -m 5 "$HUB_URL/rest/noauth/health"

    for root in "$DATA_SHARE" "$DEVICE_SHARE"/*; do
        [ -d "$root" ] || continue
        run "listing $root" ls -la "$root"
        run "stignore $root" cat "$root/.stignore"
        run "stglobalignore $root" cat "$root/.stglobalignore"
        run "thumbs $root" thumbs "$root"
        run "world-writable-dirs $root" world_writable_dirs "$root"
        run "du $root" du -sk "$root" "$root/.stversions"
    done

    # Names and modes only: the folder holds the API key and the device key.
    run config-dir ls -ln "$CONFIG_DIR"
    cfg=$(hub_config 2>&1)
    rc=$?
    block hub-config
    printf '%s\n' "$cfg"
    end "$rc"

    key=$(sed -n 's:.*<apikey>\([^<]*\)</apikey>.*:\1:p' "$CONFIG_DIR/config.xml" 2>/dev/null)
    if [ -z "$key" ]; then
        block rest
        echo "no API key: $CONFIG_DIR/config.xml is not readable"
        end 1
        return 0
    fi
    rest version /rest/system/version
    rest status /rest/system/status
    rest connections /rest/system/connections
    rest errors /rest/system/error
    printf '%s\n' "$cfg" | while IFS="$TAB" read -r kind a b _; do
        case "$kind" in
        folder)
            rest "db-status $a" "/rest/db/status?folder=$a"
            rest "folder-errors $a" "/rest/folder/errors?folder=$a"
            ;;
        member)
            rest "completion $a $b" "/rest/db/completion?folder=$a&device=$b"
            ;;
        esac
    done
    key=
}

# The script arrives on stdin ('sh -s'): main reads /dev/null, so that no
# command inside it can swallow the rest of the script.
main "$@" </dev/null
