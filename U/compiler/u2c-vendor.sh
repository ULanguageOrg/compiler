#!/bin/bash
# u2c-vendor.sh — Run the U → C compiler using a vendored or system Python.
#
# Usage:
#   ./u2c-vendor.sh input.u -o output.c
#
# This script finds a Python 3.9+ interpreter (vendored or system) and
# runs the u2c compiler. No selfhost binary needed.
#
# To vendor Python (one-time):
#   curl -L https://github.com/indygreg/python-build-standalone/releases/download/20240415/cpython-3.12.3+20240415-x86_64-unknown-linux-gnu-install_only.tar.gz | tar xz -C vendor/
#   # Result: vendor/python/bin/python3 (~25MB, runs anywhere)
#   # Or use PyRun (~5MB): https://www.egenix.com/products/python/PyRun/

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Try vendored Python first, then system Python:
if [ -x "$SCRIPT_DIR/vendor/python/bin/python3" ]; then
    PYTHON="$SCRIPT_DIR/vendor/python/bin/python3"
elif [ -x "$SCRIPT_DIR/vendor/pyrun" ]; then
    PYTHON="$SCRIPT_DIR/vendor/pyrun"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
else
    echo "Error: No Python 3 found. Install Python 3.9+ or run:" >&2
    echo "  cd $SCRIPT_DIR && mkdir -p vendor && curl -L <python-build-standalone-url> | tar xz -C vendor/" >&2
    exit 1
fi

# Check Python version:
PY_VER=$($PYTHON -c 'import sys; print(sys.version_info[:2] >= (3, 9))' 2>/dev/null)
if [ "$PY_VER" != "True" ]; then
    echo "Error: Python 3.9+ required, found $($PYTHON --version)" >&2
    exit 1
fi

exec $PYTHON -m u2c "$@"
