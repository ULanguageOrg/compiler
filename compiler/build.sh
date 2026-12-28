#!/bin/bash
# Build the ABI-aware U compiler from the editable Python sources.
set -euo pipefail
if [[ $# -ne 2 ]]; then
    echo 'Usage: bash build.sh TOOLCHAIN NEW_OUTPUT_DIRECTORY' >&2
    exit 2
fi
root=$(cd "$(dirname "$0")" && pwd)
toolchain=$(cd "$1" && pwd)
kit="$root/verify"
if [[ ! -x "$toolchain/cosmo/bin/cosmocc" || ! -d "$toolchain/portable-libs" ]]; then
    echo 'Select a toolchain prepared with verify/prepare-portable.sh' >&2
    exit 1
fi
if [[ "$toolchain" =~ [[:space:]] || "$2" =~ [[:space:]] ]]; then
    echo 'Use toolchain and build paths without spaces.' >&2
    exit 1
fi
export PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0 SOURCE_DATE_EPOCH=1700000000 TZ=UTC LC_ALL=C.UTF-8
unset U_FORCE_CODEGEN U_NATIVE_STATS U_NATIVE_TRACE U_TRANSPILED PYTHONPATH PYTHONOPTIMIZE
ulimit -s 65536
mkdir "$2"
out=$(cd "$2" && pwd)
cd "$out"
mkdir tmp
export TMPDIR="$out/tmp"

# Preserve release resource permissions even when the ZIP extractor lost
# them. Stage the build inputs without modifying the user's checkout.
export U_SOURCE_DIR="$out/U"
mkdir -p U/compiler
cp -R "$root/U/"{stdlib,tools,u2c.py} U/
cp -R "$root/U/compiler/u2c" U/compiler/
find U/stdlib -type f -name '*.u' -exec chmod 0644 '{}' +
chmod 0644 U/compiler/u2c/runtime/*.h
chmod 0600 U/compiler/u2c/runtime/u_py_regex.h

echo 'Translating the Python compiler and ABI entry to U'
python3 "$root/abi/bootstrap.py" --translate-platform "$out"
mv platform.u compiler.u
echo 'Generating C from U with the Python bootstrap'
python3 "$root/abi/bootstrap.py" --bootstrap compiler.u -o compiler.c
sha256sum compiler.u compiler.c *.h >source.sha256
echo 'Compiling and linking both architectures'
bash "$kit/link-portable.sh" "$toolchain" "$out" "$out/portable"
"$toolchain/cosmo/bin/ape-x86_64.elf" "$out/portable/u2c.com" --version
echo "Built $out/portable/u2c.com"
