#!/bin/bash
# Build the selfhosted U compiler for multiple targets.
# Usage: bash build-selfhost.sh [target]
#   Targets: linux, macos, wasm, all (default: auto-detect)
#
# Prerequisites:
#   linux/macos: gcc or clang (usually pre-installed)
#   wasm: emcc (Emscripten) OR clang with wasm32 target
#   portable: cosmocc (Cosmopolitan — downloads if missing)
#
# Output: selfhost/u2c (native) and/or selfhost/u2c.wasm

set -euo pipefail
cd "$(dirname "$0")"

TARGET="${1:-auto}"
SELFHOST_DIR="selfhost"
BUILD_DIR="$SELFHOST_DIR/build"
mkdir -p "$BUILD_DIR"

echo "── Step 1: Generate C from compiler.u (with platform helpers) ──"
if [ ! -f "$BUILD_DIR/compiler.c" ] || [ "$SELFHOST_DIR/compiler.u" -nt "$BUILD_DIR/compiler.c" ]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -c "
import sys, os
sys.path.insert(0, 'U/compiler')
os.environ['U_SOURCE_DIR'] = os.path.abspath('U')
from u2c.cli import main
sys.argv = ['u2c', '--selfhost', '$SELFHOST_DIR/compiler.u', '-o', '$BUILD_DIR/compiler.c', '--runtime-dir', '$BUILD_DIR']
sys.exit(main())
"
    echo "  Generated $BUILD_DIR/compiler.c"
else
    echo "  $BUILD_DIR/compiler.c is up to date"
fi

# Auto-detect target
if [ "$TARGET" = "auto" ]; then
    case "$(uname -s)" in
        Linux*)  TARGET="linux" ;;
        Darwin*) TARGET="macos" ;;
        MINGW*|MSYS*|CYGWIN*) TARGET="windows" ;;
        *)       TARGET="linux" ;;
    esac
    echo "  Auto-detected target: $TARGET"
fi

build_native() {
    local CC="$1" FLAGS="$2" OUT="$3"
    echo "── Building native: $OUT ($(basename $CC)) ──"
    $CC $FLAGS -D_GNU_SOURCE \
        -I"$BUILD_DIR" \
        "$BUILD_DIR/compiler.c" \
        -o "$OUT" \
        -lm
    strip "$OUT" 2>/dev/null || true
    local SIZE=$(ls -lh "$OUT" | awk '{print $5}')
    echo "  Built $OUT ($SIZE)"
    echo "  Testing..."
    "$OUT" --help >/dev/null 2>&1 && echo "  PASS: --help" || echo "  FAIL: --help"
    echo 'f hello() -> S
	r => "hello"
' > /tmp/_u_test.u
    "$OUT" /tmp/_u_test.u > /tmp/_u_test.c 2>/dev/null && echo "  PASS: transpile" || echo "  FAIL: transpile"
    rm -f /tmp/_u_test.u /tmp/_u_test.c
}

build_wasm() {
    echo "── Building WASM ──"
    if command -v emcc >/dev/null 2>&1; then
        echo "  Using Emscripten"
        emcc -Os -s WASM=1 -s ALLOW_MEMORY_GROWTH=1 \
            -s EXPORTED_FUNCTIONS='["_main"]' \
            -s EXPORTED_RUNTIME_METHODS='["callMain","FS"]' \
            -D_GNU_SOURCE \
            -I"$BUILD_DIR" \
            "$BUILD_DIR/compiler.c" \
            -o "$SELFHOST_DIR/u2c.js" \
            -lm
        local SIZE=$(ls -lh "$SELFHOST_DIR/u2c.wasm" | awk '{print $5}')
        echo "  Built $SELFHOST_DIR/u2c.wasm ($SIZE) + u2c.js"
        echo "  Test: node $SELFHOST_DIR/u2c.js --help"
    elif command -v clang >/dev/null 2>&1 && clang --print-targets 2>/dev/null | grep -q wasm32; then
        echo "  Using clang wasm32 target (no Emscripten)"
        echo "  Note: this produces a bare .wasm without JS glue"
        clang --target=wasm32-unknown-wasi -Os \
            -D_GNU_SOURCE -D__wasi__ \
            -I"$BUILD_DIR" \
            "$BUILD_DIR/compiler.c" \
            -o "$SELFHOST_DIR/u2c.wasm" \
            -lm 2>&1 || echo "  clang wasm32 failed — install Emscripten for full WASM support"
    else
        echo "  No WASM toolchain found. Install Emscripten:"
        echo "    git clone https://github.com/emscripten-core/emsdk.git"
        echo "    cd emsdk && ./emsdk install latest && ./emsdk activate latest"
        echo "    source emsdk_env.sh"
        return 1
    fi
}

case "$TARGET" in
    linux)
        CC="${CC:-gcc}"
        build_native "$CC" "-Os" "$SELFHOST_DIR/u2c"
        ;;
    macos)
        CC="${CC:-clang}"
        build_native "$CC" "-Os" "$SELFHOST_DIR/u2c"
        ;;
    windows)
        CC="${CC:-gcc}"
        build_native "$CC" "-Os" "$SELFHOST_DIR/u2c.exe"
        ;;
    wasm)
        build_wasm
        ;;
    all)
        CC="${CC:-gcc}"
        build_native "$CC" "-Os" "$SELFHOST_DIR/u2c"
        build_wasm || true
        ;;
    *)
        echo "Unknown target: $TARGET"
        echo "Valid targets: linux, macos, windows, wasm, all"
        exit 1
        ;;
esac

echo ""
echo "── Done ──"
ls -lh "$SELFHOST_DIR/u2c"* 2>/dev/null
