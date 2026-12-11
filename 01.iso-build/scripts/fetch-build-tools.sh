#!/usr/bin/env bash
#
# fetch-build-tools.sh
#
# Fetch the standalone build tools the guest cannot get from apt: syft, shfmt,
# uv and d2. Each download is checksum-verified and staged under
# .cache/build-tools/bin (git-ignored, not committed).
#
# Also fetches the pinned Claude CLI into .cache/build-tools/claude, apart from
# bin/: guest-install.sh puts it in the named user's home, not /usr/local/bin.
#
# Also fetches the pinned Syncthing .deb into .cache/build-tools/deb.
# build-custom-iso.sh moves it into the guest's extra_deb. It is fetched, not
# committed, because *.deb is git-ignored: the pin below is what makes the
# version reproducible from a clean clone.
#
# Every tool is pinned below, so a rerun stages the same binaries.
# --uv-version latest still resolves the newest uv at run time, for a deliberate
# bump: run it once, test, then copy the version it reports into UV_VERSION.
#
# Requirements: curl, tar, sha256sum.
#
# Usage:
#   ./fetch-build-tools.sh [--uv-version <X.Y.Z|latest>] [--out <dir>]
#
# Defaults:
#   --uv-version  the UV_VERSION pin below
#   --out         ../.cache/build-tools

set -euo pipefail

_cprint() { printf '\033[0;3%sm%s\033[0m\n' "$1" "$2" ; }
_die()    { _cprint 1 "$1" >&2 ; exit 1 ; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="$(dirname "${SCRIPT_DIR}")"          # 01.iso-build

# --- Pins ------------------------------------------------------------------
# syft: keep in sync with build-image.base/build.sh (SYFT_VERSION/SYFT_SHA256).
SYFT_VERSION="1.44.0"
SYFT_SHA256="0e91737aee2b5baf1d255b959630194a302335d848ff97bb07921eb6205b5f5a"
SYFT_URL="https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/syft_${SYFT_VERSION}_linux_amd64.tar.gz"

# shfmt: keep in sync with build-image.script (SHFMT_VERSION/SHFMT_SHA256).
SHFMT_VERSION="3.10.0"
SHFMT_SHA256="1f57a384d59542f8fac5f503da1f3ea44242f46dff969569e80b524d64b71dbc"
SHFMT_URL="https://github.com/mvdan/sh/releases/download/v${SHFMT_VERSION}/shfmt_v${SHFMT_VERSION}_linux_amd64"

# d2: the diagramming CLI. Standalone release tarball; only bin/d2 out of it
# is staged, the Makefile-based install is not needed for a single static binary.
D2_VERSION="v0.9.0"
D2_SHA256="5669ddc46b99e942cc96078f4a4e36d5e62103348f4c05179ede27802fdd87a9"
D2_URL="https://github.com/d2lang/d2/releases/download/${D2_VERSION}/d2-${D2_VERSION}-linux-amd64.tar.gz"

# syncthing: the version is the pin; guest-install.sh globs syncthing_*_amd64.deb.
# The official .deb is a GitHub release asset. Not a packages.list entry on
# purpose (see 00.host-config/README.md, "packages.list"). To bump: change the
# version, download once, and set the sha256 from the file you inspected.
SYNCTHING_VERSION="2.1.3"
SYNCTHING_SHA256="ed148130661a27cd3961fda58bd91c17b205fa3d7ab312a1d6cbf21e59731f30"
SYNCTHING_DEB="syncthing_${SYNCTHING_VERSION}_amd64.deb"
SYNCTHING_URL="https://github.com/syncthing/syncthing/releases/download/v${SYNCTHING_VERSION}/${SYNCTHING_DEB}"

# uv: pinned like the others, so two builds of one recipe stage the same uv.
# Integrity is checked against the release-published .sha256 sidecar.
UV_VERSION="0.12.5"
UV_TRIPLE="x86_64-unknown-linux-gnu"

# claude: the Claude CLI, one binary. guest-install.sh lays it out as a native
# install in the named user's home, so it updates itself from there; this pin
# sets only the version a new node starts with. The sha256 is the linux-x64
# checksum in the version's manifest.json. To bump: take the version from
# ${CLAUDE_BASE}/stable, read ${CLAUDE_BASE}/<version>/manifest.json, download
# the binary once and check it against that checksum, then set both pins.
CLAUDE_VERSION="2.1.332"
CLAUDE_SHA256="a2df1f41bb00250992926420d0063f89b127cb81abdd284dbefb80c50ff1d026"
CLAUDE_BASE="https://downloads.claude.ai/claude-code-releases"
CLAUDE_URL="${CLAUDE_BASE}/${CLAUDE_VERSION}/linux-x64/claude"

OUT_DIR="${BUILD_DIR}/.cache/build-tools"

# --- Args ------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uv-version) UV_VERSION="$2"; shift 2 ;;
    --out)        OUT_DIR="$2";    shift 2 ;;
    -h|--help)    grep '^#' "$0" | sed 's/^# \{0,1\}//' ; exit 0 ;;
    *) _die "Unknown argument: $1" ;;
  esac
done

for tool in curl tar sha256sum; do
  command -v "${tool}" >/dev/null 2>&1 || _die "Need '${tool}' on PATH."
done

BIN_DIR="${OUT_DIR}/bin"
mkdir -p "${BIN_DIR}" "${OUT_DIR}/deb" "${OUT_DIR}/claude"
OUT_ABS="$(cd "${OUT_DIR}" && pwd)"
BIN_ABS="${OUT_ABS}/bin"
DEB_ABS="${OUT_ABS}/deb"
CLAUDE_ABS="${OUT_ABS}/claude"
MANIFEST="${OUT_ABS}/build-tools-manifest.txt"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

_cprint 6 "Out: ${OUT_ABS}"

# verify_sha <file> <expected-sha256>
verify_sha() {
  local file="$1" expected="$2" actual
  actual="$(sha256sum "${file}" | cut -d' ' -f1)"
  [[ "${actual}" == "${expected}" ]] \
    || _die "Checksum mismatch for ${file##*/}: expected ${expected}, got ${actual}"
}

# --- syft ------------------------------------------------------------------
_cprint 6 "Fetching syft ${SYFT_VERSION}"
curl -fsSL "${SYFT_URL}" -o "${TMP_DIR}/syft.tar.gz"
verify_sha "${TMP_DIR}/syft.tar.gz" "${SYFT_SHA256}"
tar -xzf "${TMP_DIR}/syft.tar.gz" -C "${BIN_ABS}" syft
chmod 0755 "${BIN_ABS}/syft"

# --- shfmt -----------------------------------------------------------------
_cprint 6 "Fetching shfmt ${SHFMT_VERSION}"
curl -fsSL "${SHFMT_URL}" -o "${BIN_ABS}/shfmt"
verify_sha "${BIN_ABS}/shfmt" "${SHFMT_SHA256}"
chmod 0755 "${BIN_ABS}/shfmt"

# --- d2 ----------------------------------------------------------------------
_cprint 6 "Fetching d2 ${D2_VERSION}"
curl -fsSL "${D2_URL}" -o "${TMP_DIR}/d2.tar.gz"
verify_sha "${TMP_DIR}/d2.tar.gz" "${D2_SHA256}"
tar -xzf "${TMP_DIR}/d2.tar.gz" -O "d2-${D2_VERSION}/bin/d2" > "${BIN_ABS}/d2"
chmod 0755 "${BIN_ABS}/d2"

# --- syncthing .deb ------------------------------------------------------------
_cprint 6 "Fetching syncthing ${SYNCTHING_VERSION}"
rm -f "${DEB_ABS}"/syncthing_*_amd64.deb   # a bumped pin must not leave the old deb to be globbed
curl -fsSL "${SYNCTHING_URL}" -o "${TMP_DIR}/${SYNCTHING_DEB}"
verify_sha "${TMP_DIR}/${SYNCTHING_DEB}" "${SYNCTHING_SHA256}"
install -m 0644 "${TMP_DIR}/${SYNCTHING_DEB}" "${DEB_ABS}/${SYNCTHING_DEB}"

# --- claude ------------------------------------------------------------------
# 400 MB, so a staged copy that already matches the pin is kept. The download
# goes to the out dir, not TMP_DIR, which may be a small tmpfs.
_cprint 6 "Fetching claude ${CLAUDE_VERSION}"
if [[ -f "${CLAUDE_ABS}/claude" ]] \
    && [[ "$(cat "${CLAUDE_ABS}/version" 2>/dev/null)" == "${CLAUDE_VERSION}" ]] \
    && [[ "$(sha256sum "${CLAUDE_ABS}/claude" | cut -d' ' -f1)" == "${CLAUDE_SHA256}" ]]; then
  _cprint 6 "  already staged, checksum matches"
else
  rm -f "${CLAUDE_ABS}/claude" "${CLAUDE_ABS}/version"
  curl -fsSL "${CLAUDE_URL}" -o "${CLAUDE_ABS}/claude.part"
  verify_sha "${CLAUDE_ABS}/claude.part" "${CLAUDE_SHA256}"
  mv "${CLAUDE_ABS}/claude.part" "${CLAUDE_ABS}/claude"
  chmod 0755 "${CLAUDE_ABS}/claude"
  printf '%s\n' "${CLAUDE_VERSION}" > "${CLAUDE_ABS}/version"
fi

# --- uv --------------------------------------------------------------------
if [[ "${UV_VERSION}" == "latest" ]]; then
  # Resolve the newest tag from the releases/latest redirect (no GitHub API).
  redirect="$(curl -fsSLI -o /dev/null -w '%{url_effective}' \
    https://github.com/astral-sh/uv/releases/latest)"
  UV_VERSION="${redirect##*/}"
  UV_VERSION="${UV_VERSION#v}"
  [[ -n "${UV_VERSION}" ]] || _die "Could not resolve latest uv version."
fi
_cprint 6 "Fetching uv ${UV_VERSION}"
UV_ASSET="uv-${UV_TRIPLE}.tar.gz"
UV_BASE="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
curl -fsSL "${UV_BASE}/${UV_ASSET}"         -o "${TMP_DIR}/uv.tar.gz"
curl -fsSL "${UV_BASE}/${UV_ASSET}.sha256"  -o "${TMP_DIR}/uv.tar.gz.sha256"
# The sidecar is "<sha>  <filename>"; verify against the hash field only.
UV_SHA256="$(cut -d' ' -f1 "${TMP_DIR}/uv.tar.gz.sha256")"
[[ -n "${UV_SHA256}" ]] || _die "Empty uv checksum sidecar."
verify_sha "${TMP_DIR}/uv.tar.gz" "${UV_SHA256}"
# Asset lays out uv-<triple>/{uv,uvx}; flatten both into bin/.
tar -xzf "${TMP_DIR}/uv.tar.gz" --strip-components=1 -C "${BIN_ABS}" \
    "uv-${UV_TRIPLE}/uv" "uv-${UV_TRIPLE}/uvx"
chmod 0755 "${BIN_ABS}/uv" "${BIN_ABS}/uvx"

# --- Manifest --------------------------------------------------------------
{
  printf 'tool\tversion\tsha256\n'
  printf 'syft\t%s\t%s\n'  "${SYFT_VERSION}"  "${SYFT_SHA256}"
  printf 'shfmt\t%s\t%s\n' "${SHFMT_VERSION}" "${SHFMT_SHA256}"
  printf 'd2\t%s\t%s\n'    "${D2_VERSION}"    "${D2_SHA256}"
  printf 'uv\t%s\t%s\n'    "${UV_VERSION}"    "${UV_SHA256}"
  printf 'syncthing\t%s\t%s\n' "${SYNCTHING_VERSION}" "${SYNCTHING_SHA256}"
  printf 'claude\t%s\t%s\n' "${CLAUDE_VERSION}" "${CLAUDE_SHA256}"
} > "${MANIFEST}"

_cprint 2 "Staged build tools in ${BIN_ABS}:"
ls -1 "${BIN_ABS}" "${DEB_ABS}" "${CLAUDE_ABS}"
_cprint 6 "Manifest: ${MANIFEST}"
_cprint 2 "uv resolved to ${UV_VERSION} (sha256 ${UV_SHA256})"
