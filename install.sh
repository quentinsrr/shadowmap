#!/usr/bin/env bash
# Install shadowmap for the current user, in its own Python environment.
#
#   ./install.sh               install or upgrade, from this folder when it is a clone of shadowmap
#   ./install.sh --uninstall   remove the environment, the command and the menu entry
#
# Without a clone:
#   curl -fsSL https://raw.githubusercontent.com/quentinsrr/shadowmap/main/install.sh | bash
#
# Nothing is installed system-wide and nothing goes into another Python environment.
# Your projects, mappings and workspaces are never touched.
set -euo pipefail

ARCHIVE="https://github.com/quentinsrr/shadowmap/archive/refs/heads/main.tar.gz"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" && pwd)"
if grep -qs '^name = "shadowmap"' "$HERE/pyproject.toml"; then
    SOURCE="$HERE"            # a clone: install what is in it
else
    SOURCE="${SHADOWMAP_SOURCE:-$ARCHIVE}"   # piped from curl: install the published version
fi
PREFIX="${SHADOWMAP_HOME:-$HOME/.local/share/shadowmap}"
BIN="${SHADOWMAP_BIN:-$HOME/.local/bin}"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP="$APPS/shadowmap.desktop"

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -rf "$PREFIX/venv"
    if [[ -L "$BIN/shadowmap" ]]; then rm -f "$BIN/shadowmap"; fi
    rm -f "$DESKTOP"
    say "shadowmap removed. Your projects and ~/.config/shadowmap are left untouched."
    exit 0
fi
[[ $# -eq 0 ]] || fail "unknown option $1 (use --uninstall or nothing)"

# A Python 3.11 or newer: the system one first, so that no conda/mamba environment is involved.
PYTHON="${SHADOWMAP_PYTHON:-}"
for candidate in /usr/bin/python3.13 /usr/bin/python3.12 /usr/bin/python3.11 /usr/bin/python3 \
                 python3.13 python3.12 python3.11 python3; do
    [[ -z "$PYTHON" ]] || break
    path="$(command -v "$candidate" || true)"
    [[ -n "$path" ]] || continue
    if "$path" -c 'import sys, venv; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        PYTHON="$path"
    fi
done
[[ -n "$PYTHON" ]] || fail "Python 3.11 or newer is needed (sudo apt install python3 python3-venv)"
say "Source: $SOURCE"
say "Python: $PYTHON ($("$PYTHON" -c 'import platform; print(platform.python_version())'))"

mkdir -p "$PREFIX" "$BIN" "$APPS"
if [[ ! -x "$PREFIX/venv/bin/python" ]]; then
    "$PYTHON" -m venv "$PREFIX/venv" || fail "cannot create a virtual environment (sudo apt install python3-venv)"
fi
"$PREFIX/venv/bin/python" -m pip install --quiet --upgrade pip
"$PREFIX/venv/bin/python" -m pip install --quiet --upgrade "$SOURCE"
ln -sfn "$PREFIX/venv/bin/shadowmap" "$BIN/shadowmap"

cat > "$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=shadowmap
Comment=Let a coding agent work on a data project without seeing its real names
Exec=$BIN/shadowmap gui
Icon=utilities-terminal
Terminal=false
Categories=Development;Database;
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" >/dev/null 2>&1 || true

say "Installed: $("$BIN/shadowmap" --help >/dev/null && "$PREFIX/venv/bin/python" -c 'import shadowmap; print("shadowmap", shadowmap.__version__)')"
say "  command:    $BIN/shadowmap"
say "  menu entry: shadowmap (opens the local page in your browser)"

case ":$PATH:" in
    *":$BIN:"*) ;;
    *) say "note: $BIN is not in your PATH. Add this line to ~/.bashrc, then open a new terminal:"
       say "      export PATH=\"$BIN:\$PATH\"" ;;
esac
if alias shadowmap >/dev/null 2>&1 || grep -qs "alias shadowmap=" "$HOME/.bashrc"; then
    say "note: ~/.bashrc defines an alias named shadowmap: remove it to use this installation."
fi
missing=()
command -v bwrap >/dev/null || missing+=(bubblewrap)
command -v socat >/dev/null || missing+=(socat)
if [[ ${#missing[@]} -gt 0 ]]; then
    say "note: \`shadowmap agent\` and \`shadowmap sandbox\` also need: sudo apt install ${missing[*]}"
fi
"$BIN/shadowmap" doctor || say "note: fix the lines above before starting an agent (the page works without them)."
say "Start: shadowmap gui   (or the shadowmap entry of your applications menu)"
