#!/usr/bin/env bash
# =============================================================================
# dovi_convert - one-shot installer for a Proxmox LXC (Debian/Ubuntu)
#
# Run inside the container as root:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/PoPcornKRISs/dovi_convert/main/install_lxc.sh)"
# or from a checkout of the repo:
#   bash install_lxc.sh [--yes] [media folder ...]
#
# What it does:
#   1. Installs python3 + curl if missing (apt).
#   2. Installs dovi_convert to /usr/local/bin/dovi_convert
#      (uses dovi_convert.py next to this script if present, else downloads it).
#   3. Runs `dovi_convert setup`, which installs ffmpeg, mkvtoolnix, mediainfo,
#      dovi_tool and finds your media folders.
# Safe to run again: everything already installed is left alone.
# =============================================================================
set -euo pipefail

REPO_RAW="${DOVI_CONVERT_RAW_URL:-https://raw.githubusercontent.com/PoPcornKRISs/dovi_convert/main}"
TARGET="/usr/local/bin/dovi_convert"

info()  { printf '\033[34m==>\033[0m %s\n' "$*"; }
ok()    { printf '\033[32m  ✓\033[0m %s\n' "$*"; }
fail()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null 2>&1 || fail "Run this as root (default in a Proxmox LXC) or install sudo."
    SUDO="sudo"
fi

command -v apt-get >/dev/null 2>&1 || fail "This installer supports Debian/Ubuntu (apt). On other systems download dovi_convert.py and run: python3 dovi_convert.py setup"

# --- 1. Base packages ---------------------------------------------------------
need=()
command -v python3 >/dev/null 2>&1 || need+=(python3)
command -v curl    >/dev/null 2>&1 || need+=(curl ca-certificates)
if [ ${#need[@]} -gt 0 ]; then
    info "Installing ${need[*]}"
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update -qq
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}" >/dev/null
fi
ok "python3 $(python3 -c 'import platform; print(platform.python_version())')"

# --- 2. dovi_convert itself ---------------------------------------------------
script_src="${BASH_SOURCE[0]:-}"
script_dir=""
if [ -n "$script_src" ] && [ -f "$script_src" ]; then
    script_dir="$(cd "$(dirname "$script_src")" 2>/dev/null && pwd || echo "")"
fi
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
if [ -n "$script_dir" ] && [ -f "$script_dir/dovi_convert.py" ]; then
    info "Installing dovi_convert from $script_dir"
    cp "$script_dir/dovi_convert.py" "$tmp"
else
    info "Downloading dovi_convert"
    curl -fsSL "$REPO_RAW/dovi_convert.py" -o "$tmp"
fi
python3 -m py_compile "$tmp" 2>/dev/null || fail "Downloaded dovi_convert.py is not valid Python."
$SUDO install -m 755 "$tmp" "$TARGET"
ok "$TARGET"
# `pct exec` from the Proxmox host runs with a PATH without /usr/local/bin
if [ ! -e /usr/bin/dovi_convert ]; then
    $SUDO ln -s "$TARGET" /usr/bin/dovi_convert 2>/dev/null || true
fi

# --- 3. Tools + media folders -------------------------------------------------
info "Running dovi_convert setup"
exec "$TARGET" setup "$@"
