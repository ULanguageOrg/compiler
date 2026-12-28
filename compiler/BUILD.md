# Build the U compiler from source

Start in the extracted `compiler` directory. Use the first build to work
on the Python implementation and the second to compile U with U. Both
include the `--abi` entry point. Each build writes to a new directory and
leaves the supplied executable alone.

## 1. Prepare the toolchain once

The build host used here is Linux x86-64. Use a writable, executable
filesystem, paths without spaces, at least 3 GiB of free disk and several
GiB of RAM. Allow tens of minutes for the full self-build. You need Bash,
CPython, GCC with development headers, GNU make, GNU binutils, coreutils,
curl, tar, unzip, gzip, xz, patch, Autoconf, Automake and Libtool. The
Python build uses the standard library. For a byte comparison, use
CPython 3.12.14 with Unicode 15.0.0. The translator embeds Unicode and
HTML entity tables from that interpreter.

```bash
set -euo pipefail
root="$PWD"
toolchain="$root/toolchain"
mkdir -p -m 700 "$root/build-tmp"
export TMPDIR="$root/build-tmp"
python3 -c 'import sys, unicodedata; print(sys.version, unicodedata.unidata_version)'
python3 verify/fetch-toolchain.py "$root/cache"
bash verify/prepare-portable.sh "$root/cache" "$toolchain"
```

The first script fetches about 425 MiB and verifies the seven SHA-256
digests in [portable-inputs.json](verify/portable-inputs.json). For an
offline build, place the seven named files in `cache/` and add `--offline`
to the fetch command. Preparation unpacks Cosmopolitan 5.0.0 and builds
static PCRE2 10.46, LibTomMath 1.3.0 and libsodium 1.0.18 with the pinned
distribution patches for x86-64 and ARM64.

If you already prepared this toolchain, skip the two scripts. Set
`root="$PWD"` and `toolchain=/absolute/path/to/toolchain` in Bash.
That directory must contain `cosmo/bin/cosmocc` and `portable-libs/`.
Use the same shell for the following commands.

To check all six static archives against the release toolchain, run

```bash
(cd "$toolchain/portable-libs" && sha256sum --quiet -c "$root/verify/libraries.sha256")
```

## 2. Build entirely from the Python sources

This path uses neither the supplied `u2c.com` nor `selfhost/compiler.u`
as an input to the build. The output is `from-source/portable/u2c.com`.

```bash
bash build.sh "$toolchain" "$root/from-source"
sh "$root/from-source/portable/u2c.com" --version
```

The build script stages the source under `from-source/U` and restores
the modes used by the embedded files. It translates [abi/platform_entry.py](abi/platform_entry.py),
[U/u2c.py](U/u2c.py) and the compiler modules with [U/tools/py2u.py](U/tools/py2u.py).
This produces `compiler.u` and `manifest.json`. The Python bootstrap
translates that U program into `compiler.c` and 81 headers. Cosmopolitan
compiles the C directly for both architectures and links the notices into
the result. No Python runtime ships inside the program.

To check an unchanged build against the supplied files, run the following
commands. A successful `cmp` prints nothing.

```bash
cmp selfhost/compiler.u from-source/compiler.u
cmp selfhost/manifest.json from-source/manifest.json
(cd from-source && sha256sum --quiet -c "$root/verify/source.sha256")
cmp u2c.com from-source/portable/u2c.com
python3 -B verify/check.py from-source/portable/u2c.com
```

If you are changing compiler behavior, edit the source in `U/` or
`abi/platform_entry.py` and rebuild into a fresh directory. Use the new
manifest to locate generated functions. The equality checks above are for
the unchanged source.

## 3. Build directly from the U source

With the prepared toolchain, the following build needs no Python. It
starts with the supplied executable and [the complete U translation](selfhost/compiler.u).
The translation process runs with an empty tool search path. The link
step uses the same static libraries and flags as the first route.

```bash
ulimit -s 65536
bash verify/selfhost-portable.sh "$toolchain" ./u2c.com selfhost/compiler.u "$root/from-u"
(cd from-u/self && sha256sum --quiet -c "$root/verify/source.sha256")
cmp u2c.com from-u/relinked/u2c.com
```

The output is `from-u/relinked/u2c.com`. For a self-build of your own
edits, pass your rebuilt executable and matching newly translated U
instead of the two supplied files. To stop after emitting C, append
`--emit-only` and omit the final executable comparison.

## Reference hashes

| File | SHA-256 |
| --- | --- |
| `u2c.com` | `e9ae34bb88eca22af5fbc0eb288c4eb666d53e757c8e50e8e05f0ee3d4a0dffd` |
| `selfhost/compiler.u` | `57cf1354877ae827a2bdc1f6fd455dc7865e434526a1a8db0275d0aaf52c7eda` |
| `selfhost/manifest.json` | `3ebd445a0ac161eb58a5766d1dd4c9be287dd29da1c37093fbb078114ee84a2b` |
| Generated `compiler.c` | `ae3263956506a39c29701b596ebc0af900707d2f699871ff1aaa2bf187a5ec78` |

[verify/source.sha256](verify/source.sha256) covers the U program, the C
output and every staged header. Keep the distributed line endings. The
scripts set `SOURCE_DATE_EPOCH=1700000000`, `PYTHONHASHSEED=0` and the
locale for each build stage. A different Python, toolchain or input can
change the bytes.

If a shell launch fails on a host with a read-only home directory, set
`TMPDIR` to a private writable directory on a filesystem that permits
execution. On Linux x86-64 you can also invoke the prepared loader directly.

```bash
"$toolchain/cosmo/bin/ape-x86_64.elf" ./u2c.com --version
```
