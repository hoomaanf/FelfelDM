#!/usr/bin/env bash
# Builds a standalone FelfelDM binary with Nuitka.
#
# Usage:
#   ./build.sh [--output-dir DIR] [--venv DIR]
#
# Output: a self-contained directory under DIR (default: ./build) that can be
# copied to /opt/felfeldm. Python and PyQt6 do not need to be installed on the
# machine that runs the built app.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST_DIR="${FELFELDM_DIST_DIR:-$SCRIPT_DIR/build}"
BUILD_VENV="${FELFELDM_BUILD_VENV:-$SCRIPT_DIR/.build-venv}"
JOBS="${FELFELDM_JOBS:-$(nproc 2>/dev/null || echo 2)}"

while [ $# -gt 0 ]; do
    case "$1" in
        --output-dir)
            DIST_DIR="$2"
            shift 2
            ;;
        --venv)
            BUILD_VENV="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--output-dir DIR] [--venv DIR]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

cd "$SCRIPT_DIR"

echo "🔨 Building FelfelDM with Nuitka..."

if [ ! -x "$BUILD_VENV/bin/python" ]; then
    echo "📦 Creating build virtual environment..."
    python3 -m venv "$BUILD_VENV"
fi

BUILD_PY="$BUILD_VENV/bin/python"

echo "📦 Installing build dependencies..."
"$BUILD_PY" -m pip install --quiet --upgrade pip
"$BUILD_PY" -m pip install --quiet nuitka ordered-set zstandard -r requirements.txt

# Nuitka needs patchelf to rewrite ELF rpaths on Linux. Use the system one
# when available, otherwise install the wheel into the build venv.
if [ "$(uname -s)" = "Linux" ] && ! command -v patchelf >/dev/null 2>&1; then
    if [ ! -x "$BUILD_VENV/bin/patchelf" ]; then
        "$BUILD_PY" -m pip install --quiet patchelf || true
    fi
fi
export PATH="$BUILD_VENV/bin:$PATH"

rm -rf "$DIST_DIR"
mkdir -p "$DIST_DIR"

echo "⚙️  Compiling (jobs=$JOBS)..."
"$BUILD_PY" -m nuitka \
    --standalone \
    --enable-plugin=pyqt6 \
    --include-data-dir=logo=logo \
    --include-data-dir=FelfelDM-extension=FelfelDM-extension \
    --include-data-files=utils/net_routing_helper.py=utils/net_routing_helper.py \
    --output-dir="$DIST_DIR" \
    --output-filename=FelfelDM \
    --jobs="$JOBS" \
    --lto=yes \
    --python-flag=no_docstrings \
    --assume-yes-for-downloads \
    --remove-output \
    main.py

echo "✅ Build finished: $DIST_DIR"
