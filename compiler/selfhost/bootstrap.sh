#!/bin/bash
# bootstrap.sh — Staged self-compilation of the U compiler.
#
# Stage 0: Use the Python compiler to generate C from the MINI compiler (~20K lines)
# Stage 1: Compile the mini-compiler to a native binary (fast — small file)
# Stage 2: Use the native mini-compiler to compile the FULL compiler (~275K lines)
# Stage 3: Compile the full compiler to a native binary
# Stage 4: Verify the full native compiler can compile a test program
#
# Usage:
#   ./bootstrap.sh                  # full bootstrap
#   ./bootstrap.sh --stage 0-1      # just build the mini-compiler
#   ./bootstrap.sh --clean          # remove build artifacts
#
# Requirements: Python 3.8+, gcc (or $CC), zlib, pcre2 (optional)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
COMPILER_DIR="$(dirname "$SCRIPT_DIR")"
BUILD_DIR="$SCRIPT_DIR/build"
RUNTIME_DIR="$COMPILER_DIR/../runtime/compiler/u2c/runtime"

# Fall back to in-tree runtime if sibling repo not present
if [ ! -d "$RUNTIME_DIR" ]; then
    RUNTIME_DIR="$COMPILER_DIR/U/compiler/u2c/runtime"
fi

CC="${CC:-gcc}"
CFLAGS="${CFLAGS:--Os -DPX_SELFHOST -D_GNU_SOURCE -w}"
TIMEOUT="${U_BOOTSTRAP_TIMEOUT:-300}"  # 5 min default for full compile

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'

info()  { echo -e "${GREEN}[bootstrap]${NC} $*"; }
warn()  { echo -e "${YELLOW}[bootstrap]${NC} $*"; }
fail()  { echo -e "${RED}[bootstrap]${NC} $*" >&2; exit 1; }
timer() { date +%s; }

if [ "${1:-}" = "--clean" ]; then
    rm -rf "$BUILD_DIR"
    info "Cleaned build directory."
    exit 0
fi

mkdir -p "$BUILD_DIR"

# ── Detect libraries ───────────────────────────────────────────────
LTM_FLAGS=""
if pkg-config --exists libtommath 2>/dev/null; then
    LTM_FLAGS="$(pkg-config --cflags --libs libtommath)"
elif [ -f /tmp/ltm/libtommath.a ]; then
    LTM_FLAGS="-I /tmp/ltm /tmp/ltm/libtommath.a"
else
    warn "libtommath not found — building from source..."
    git clone --depth 1 https://github.com/libtom/libtommath.git "$BUILD_DIR/ltm" 2>/dev/null || true
    if [ -d "$BUILD_DIR/ltm" ]; then
        (cd "$BUILD_DIR/ltm" && $CC -O2 -c *.c && ar rcs libtommath.a *.o)
        LTM_FLAGS="-I $BUILD_DIR/ltm $BUILD_DIR/ltm/libtommath.a"
    fi
fi

LIBS="-lm"
pkg-config --exists zlib 2>/dev/null    && LIBS="$LIBS -lz"       || CFLAGS="$CFLAGS -DPXR_NO_ZLIB"
pkg-config --exists libpcre2-8 2>/dev/null && LIBS="$LIBS -lpcre2-8" || CFLAGS="$CFLAGS -DPXR_NO_PCRE2"
pkg-config --exists libsodium 2>/dev/null  && LIBS="$LIBS -lsodium"  || CFLAGS="$CFLAGS -DPXR_NO_SODIUM"

# ── Stage 0: Generate C from mini-compiler ─────────────────────────
info "Stage 0: Generating C from mini-compiler (Python → U → C)..."
T0=$(timer)

PYTHONDONTWRITEBYTECODE=1 python3 -I -c "
import sys, os
sys.path.insert(0, '$COMPILER_DIR/U/compiler')
os.environ['U_SOURCE_DIR'] = os.path.abspath('$COMPILER_DIR/U')
from u2c.cli import main
sys.argv = ['u', '--selfhost', '$SCRIPT_DIR/mini_compiler.u', '-o', '$BUILD_DIR/mini_compiler.c', '--runtime-dir', '$BUILD_DIR']
main()
" 2>&1 || true

if [ ! -f "$BUILD_DIR/mini_compiler.c" ]; then
    # Mini compiler doesn't exist yet — use the full compiler source
    # but with a timeout that should work for a ~20K line file
    info "No mini_compiler.u found — generating from full source..."
    PYTHONDONTWRITEBYTECODE=1 python3 -I -c "
import sys, os
sys.path.insert(0, '$COMPILER_DIR/U/compiler')
os.environ['U_SOURCE_DIR'] = os.path.abspath('$COMPILER_DIR/U')
from u2c.cli import main
sys.argv = ['u', '--selfhost', '$SCRIPT_DIR/compiler.u', '-o', '$BUILD_DIR/compiler_stage0.c', '--runtime-dir', '$BUILD_DIR']
main()
" 2>&1
    T1=$(timer)
    info "Stage 0 done in $((T1-T0))s — $(wc -l < "$BUILD_DIR/compiler_stage0.c") lines of C"
else
    T1=$(timer)
    info "Stage 0 done in $((T1-T0))s — $(wc -l < "$BUILD_DIR/mini_compiler.c") lines of C"
fi

# ── Stage 1: Compile mini-compiler to native ───────────────────────
info "Stage 1: Compiling mini-compiler to native binary..."
T2=$(timer)

STAGE0_C="$BUILD_DIR/mini_compiler.c"
[ -f "$STAGE0_C" ] || STAGE0_C="$BUILD_DIR/compiler_stage0.c"

$CC $CFLAGS \
    -I "$RUNTIME_DIR" -I "$BUILD_DIR" \
    -o "$BUILD_DIR/u-stage1" \
    "$STAGE0_C" $LTM_FLAGS $LIBS

strip "$BUILD_DIR/u-stage1" 2>/dev/null || true
T3=$(timer)
STAGE1_SIZE=$(ls -lh "$BUILD_DIR/u-stage1" | awk '{print $5}')
info "Stage 1 done in $((T3-T2))s — $STAGE1_SIZE binary"

# ── Stage 2: Use native mini-compiler for full compiler ────────────
info "Stage 2: Compiling full compiler with native mini-compiler..."
T4=$(timer)

timeout "$TIMEOUT" "$BUILD_DIR/u-stage1" \
    "$SCRIPT_DIR/compiler.u" \
    -o "$BUILD_DIR/compiler_stage2.c" \
    --runtime-dir "$BUILD_DIR" 2>&1 || {
    RC=$?
    if [ $RC -eq 124 ]; then
        fail "Stage 2 timed out after ${TIMEOUT}s. Try: U_BOOTSTRAP_TIMEOUT=600 ./bootstrap.sh"
    fi
    fail "Stage 2 failed with exit code $RC"
}

T5=$(timer)
info "Stage 2 done in $((T5-T4))s — $(wc -l < "$BUILD_DIR/compiler_stage2.c") lines of C"

# ── Stage 3: Compile full compiler to native ───────────────────────
info "Stage 3: Compiling full compiler to native binary..."
T6=$(timer)

$CC $CFLAGS \
    -I "$RUNTIME_DIR" -I "$BUILD_DIR" \
    -o "$BUILD_DIR/u" \
    "$BUILD_DIR/compiler_stage2.c" $LTM_FLAGS $LIBS

strip "$BUILD_DIR/u" 2>/dev/null || true
T7=$(timer)
FINAL_SIZE=$(ls -lh "$BUILD_DIR/u" | awk '{print $5}')
info "Stage 3 done in $((T7-T6))s — $FINAL_SIZE binary"

# ── Stage 4: Smoke test ────────────────────────────────────────────
info "Stage 4: Smoke test..."
cat > "$BUILD_DIR/test.u" << 'U_EOF'
f main(args: [S]) -> I
	log("bootstrap ok")
	r => 0
U_EOF

if "$BUILD_DIR/u" "$BUILD_DIR/test.u" -o "$BUILD_DIR/test.c" 2>/dev/null; then
    if $CC -w -I "$RUNTIME_DIR" -I "$BUILD_DIR" -o "$BUILD_DIR/test" "$BUILD_DIR/test.c" $LTM_FLAGS $LIBS 2>/dev/null; then
        OUTPUT=$("$BUILD_DIR/test" 2>&1 || true)
        if echo "$OUTPUT" | grep -q "bootstrap ok"; then
            info "Stage 4: PASS ✓"
        else
            warn "Stage 4: binary compiled but output unexpected: $OUTPUT"
        fi
    else
        warn "Stage 4: gcc failed on generated C"
    fi
else
    warn "Stage 4: compiler failed on test program"
fi

# ── Summary ────────────────────────────────────────────────────────
T_TOTAL=$((T7 - T0))
echo ""
info "Bootstrap complete in ${T_TOTAL}s"
info "  Binary: $BUILD_DIR/u ($FINAL_SIZE)"
info "  To install: cp $BUILD_DIR/u /usr/local/bin/u"
echo ""
