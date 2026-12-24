# Building U

Two binaries ship: the **compiler** (`u2c`) and the **webserver**. Each comes in a Cosmopolitan flavor (one portable binary, runs on Linux/macOS/Windows/FreeBSD from a single file) and a native flavor (smaller, faster, platform-specific). This doc covers how to build both and what to expect.

## Size summary

| Binary | Cosmo | Native | WASM |
|--------|-------|--------|------|
| Compiler (`u2c`) | 17 MB | 300–500 KB | 200–400 KB |
| Webserver | 130 MB (assets embedded) | 1–3 MB | — |

The Cosmopolitan compiler is 17 MB because cosmocc statically links libtommath, libsodium, and pcre2 (dead code from py2u's whole-program transpilation — the compiler never calls them) plus Cosmopolitan libc itself (~4 MB for the multi-platform loader). A native `gcc -Os` + `strip` build links only `-lm`.

The Cosmopolitan webserver is 130 MB because it embeds assets in a zip section (redbean-style): SafeSpace (22 MB), U-platform (5 MB), compact server (2.5 MB), frameworks, benchmarks. The actual code section is ~380 KB. A native build serves assets from the filesystem and links sqlite3, pcre2, and openssl dynamically.

## Compiler

### Native (recommended for development)

```bash
bash build-selfhost.sh
```

Auto-detects platform. Explicit targets: `linux`, `macos`, `windows`, `wasm`, `all`.

Manual build:

```bash
# 1. Generate C from compiler.u
python3 -c "
import sys, os
sys.path.insert(0, 'U/compiler')
os.environ['U_SOURCE_DIR'] = os.path.abspath('U')
from u2c.cli import main
sys.argv = ['u2c', '--selfhost', 'selfhost/compiler.u', '-o', 'selfhost/build/compiler.c', '--runtime-dir', 'selfhost/build']
sys.exit(main())
"

# 2. Compile
gcc -Os -D_GNU_SOURCE -I selfhost/build selfhost/build/compiler.c -o selfhost/u2c -lm
strip selfhost/u2c

# 3. Test
./selfhost/u2c --help
echo 'f main() -> I
	r => 0
' > /tmp/test.u
./selfhost/u2c /tmp/test.u
```

| Target | Toolchain | Pre-installed? | Output |
|--------|-----------|----------------|--------|
| Linux | gcc or clang | Yes | `selfhost/u2c` |
| macOS | clang (Xcode CLI tools) | Yes | `selfhost/u2c` |
| Windows | gcc (MinGW/MSYS2) | No | `selfhost/u2c.exe` |

### WASM (for browser JIT / embedded webserver)

```bash
# One-time: install Emscripten
git clone https://github.com/emscripten-core/emsdk.git
cd emsdk && ./emsdk install latest && ./emsdk activate latest
source emsdk_env.sh && cd ..

# Build
emcc -Os -s WASM=1 -s ALLOW_MEMORY_GROWTH=1 \
    -s EXPORTED_FUNCTIONS='["_main"]' \
    -s EXPORTED_RUNTIME_METHODS='["callMain","FS"]' \
    -D_GNU_SOURCE -I selfhost/build \
    selfhost/build/compiler.c \
    -o selfhost/u2c.js -lm

# Test
node selfhost/u2c.js --help
```

Output: `u2c.wasm` (~200–400 KB) + `u2c.js` (~30 KB glue). This is the target for embedding in the webserver's JIT pipeline and for browser-based compilation.

### Cosmopolitan (portable binary)

Requires the cosmocc toolchain and portable-libs (libtommath, libsodium, pcre2 built for Cosmopolitan). The release ships a prebuilt `u2c.com` (17 MB).

```bash
# Requires: cosmocc toolchain at $TOOLCHAIN, prepared with verify/prepare-portable.sh
bash build.sh $TOOLCHAIN output_dir
# Produces: output_dir/portable/u2c.com
```

The resulting `u2c.com` runs directly on Linux, macOS, Windows, and FreeBSD with no installation.

## Webserver

### Native

The webserver is 29,393 lines of U across 131 source files (`webserver_u/src/`) plus an 18,682-line stdlib. It transpiles to C via the compiler, then links against system libraries.

```bash
# 1. Transpile server modules to C
./selfhost/u2c webserver_u/src/main.u -o build/server.c --runtime-dir build/

# 2. Compile and link
gcc -O2 -D_GNU_SOURCE -I build/ build/server.c -o u-server \
    -lm -lpthread -lsqlite3 -lpcre2-8 -lssl -lcrypto
strip u-server
```

Dependencies (install via package manager):

| Dependency | Why | Package |
|-----------|-----|---------|
| sqlite3 | Embedded database engine | `libsqlite3-dev` / `sqlite-devel` |
| pcre2 | PHP-compatible regex | `libpcre2-dev` / `pcre2-devel` |
| openssl | TLS, ACME auto-certs, crypto | `libssl-dev` / `openssl-devel` |

On macOS these are available via Homebrew (`brew install sqlite pcre2 openssl`). On most Linux distributions they are pre-installed or one `apt install` away.

Expected binary size: 1–3 MB stripped, depending on how much of the stdlib is linked.

### Cosmopolitan (portable, assets embedded)

The Cosmopolitan webserver works like redbean: a single `.com` file that is also a zip archive. The binary's code section is ~380 KB; the rest is embedded assets (SafeSpace UI, PHP runtime, frameworks, benchmarks).

```bash
# Requires: cosmocc toolchain, portable-libs
# 1. Transpile
./selfhost/u2c webserver_u/src/main.u -o build/server.c --runtime-dir build/

# 2. Compile with cosmocc (statically links everything)
cosmocc -O2 -D_GNU_SOURCE -DMP_64BIT -DSODIUM_STATIC -DPCRE2_STATIC \
    -I build/ -I $PORTABLE_LIBS/libtommath \
    -I $PORTABLE_LIBS/libsodium/src/libsodium/include \
    -I $PORTABLE_LIBS/pcre2/src -DPCRE2_CODE_UNIT_WIDTH=8 \
    build/server.c -o u-server.com \
    $PORTABLE_LIBS/libtommath/libtommath.a \
    $PORTABLE_LIBS/libsodium/src/libsodium/.libs/libsodium.a \
    $PORTABLE_LIBS/pcre2/.libs/libpcre2-8.a \
    -lm -lpthread

# 3. Embed assets as zip payload
zip -j u-server.com webserver/SafeSpace/* site/* ...
```

The resulting `u-server.com` is a self-contained deployment: drop it on any machine, run it, and it serves everything from itself. No runtime dependencies, no package manager, no installation.

## JIT pipeline

The webserver uses the compiler for JIT compilation of PHP and U files on first request:

1. `.php` file requested → `php2u` transpiles PHP → U source
2. Selfhost compiler (`u2c` native or `u2c.wasm`) transpiles U → C
3. System `gcc` or `tcc` compiles C → `.so` shared object
4. Server `dlopen`s the result and routes requests to it

The native `u2c` binary is fastest for this. The WASM version works in environments without a native build (sandboxed hosting, browser-based preview). `tcc` is preferred over `gcc` for JIT because it compiles ~10× faster at the cost of slower generated code — acceptable for first-request latency.

## Shrinking further

The transpiled `compiler.u` is 271K lines (9 MB source) because py2u pulled in every Python module the compiler imports. The core compiler is roughly 54K lines; the rest is library shims for `cryptography`, `hashlib`, and other modules the compiler never calls. Tree-shaking `compiler.u` to only reachable code from `main()` would roughly halve both the source and the binary. U's package manager can do this once it is wired into the selfhost pipeline.
