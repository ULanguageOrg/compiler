#!/bin/sh
# Build and run a U example.
#   ./build.sh hello    → compiles examples/hello.u and runs it
#
# This wraps the generated `u_run` with a C main(). A real `u2c build`
# does this for you; the script shows the mechanism explicitly.
set -e
NAME="${1:-hello}"
DIR="$(dirname "$0")"
SRC="$DIR/$NAME.u"
[ -f "$SRC" ] || { echo "no such example: $NAME"; exit 1; }

# Find the u2c package (parent of examples/, or PYTHONPATH)
U2C_ROOT="$(cd "$DIR/.." && pwd)"
export PYTHONPATH="$U2C_ROOT:$PYTHONPATH"

TMP="$(mktemp -d)"
# Transpile U → C
python3 -c "from u2c.cli import main; import sys; sys.exit(main(['$SRC','-o','$TMP/gen.c','--runtime-dir','$TMP']))"
# Append a C main() that calls the generated u_run
printf '\nint main(void){ return (int)u_run(); }\n' >> "$TMP/gen.c"
# Compile and run. The program's own exit code is meaningful (fib returns
# 55, errors returns 50), so don't let `set -e` treat it as a failure.
cc -O1 -o "$TMP/prog" "$TMP/gen.c" -I "$TMP" -lm
set +e
"$TMP/prog"; RC=$?
set -e
echo "(exit code: $RC)"
rm -rf "$TMP"
