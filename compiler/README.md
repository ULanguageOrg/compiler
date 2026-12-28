# U compiler

`u2c.com` is the self-hosted U compiler. It checks U programs, translates
them to C and accepts local library declarations through `--abi`. The
single executable includes 99 standard-library modules and 81 runtime
headers. Copy it on its own to check or translate source. To build a
runnable application, also install a C compiler.

For a build from the editable source or from U itself, see [Build the U
compiler](BUILD.md). Both routes produce the same portable executable.

## Run the first example

Start in the extracted `compiler` directory on Linux. Use a fresh output
directory on a filesystem that allows execution. The first launch caches
a small Cosmopolitan loader there. The `sh` invocation works without a
system-wide APE loader.

```sh
mkdir -m 700 demo
export TMPDIR="$PWD/demo"
chmod +x u2c.com
sh ./u2c.com --version
sh ./u2c.com --check U/compiler/examples/hello.u
sh ./u2c.com U/compiler/examples/hello.u -o demo/hello.c
sh ./u2c.com build U/compiler/examples/hello.u -o demo/hello
./demo/hello
```

The compiler reports `u2c 0.1.0`. The program prints `Hello from U!`
to standard error and returns 0. The translation step writes the C file
and all 81 headers in `demo/`. Give generated files their own directory
to avoid replacing local headers. Use `CC=gcc` or pass `--cc` to select a
compiler for the build step.

For a new program, put a tab before each statement in the function body.

```u
f main() -> I
	log("hello U")
	r => 0
```

The portable file includes x86-64 and ARM64 code. We exercised it on
Linux x86-64 and under Linux ARM64 emulation. Native macOS and Windows
were outside these checks. On Windows copy the same file as `u2c.exe`
and check for zero on success.

## Find the source

| Path | Contents |
| --- | --- |
| [U/compiler/u2c](U/compiler/u2c/) | Lexer, parser, linter, optimizer, code generators and CLI |
| [U/u2c.py](U/u2c.py) | Python launcher, compiler API and typed bootstrap bindings |
| [abi](abi/) | ABI entry point, Python bootstrap, example and tests |
| [U/tools/py2u.py](U/tools/py2u.py) | Translation of the Python modules to U |
| [selfhost/compiler.u](selfhost/compiler.u) | Complete translated U source for this binary |
| [selfhost/manifest.json](selfhost/manifest.json) | Module hashes and mapping from U symbols to source lines |
| [U/stdlib](U/stdlib/) | Standard-library source |
| [U/compiler/u2c/runtime](U/compiler/u2c/runtime/) | Compiler resources, including the embedded headers |
| [U/runtime](U/runtime/) | Shared runtime headers and tests used by other U components |
| [U/compiler/examples](U/compiler/examples/) and [U/examples](U/examples/) | Six working programs |
| [U/compiler/tests](U/compiler/tests/) and [U/tests](U/tests/) | Compiler and runtime tests |
| [maintenance](maintenance/) | Optional patches for two range-handler issues |
| [verify/NOTICES.txt](verify/NOTICES.txt) | Third-party notices also embedded in the executable |

Use the [manuals index](docs/README.md) to browse the language guides.
The [language primer](U/compiler/U-LLM-PRIMER.md) and
[grammar](U/compiler/GRAMMAR.md) are also in the source tree. For other
commands, run `sh ./u2c.com --help`.

## Call a C library

Use ABI files only from trusted sources. Their expressions become C code.
[abi/libc.json](abi/libc.json) binds `strlen` and the quotient field of
`ldiv` to the U declarations in [abi/example.u](abi/example.u). From the
same directory and shell used above, run the following commands.

```sh
sh ./u2c.com --abi abi/libc.json abi/example.u -o demo/answer.c
cc -std=gnu11 demo/answer.c -lm -lpthread -o demo/answer
status=0
./demo/answer || status=$?
printf 'Result %s\n' "$status"
test "$status" -eq 42
```

The program returns 42, the sum of the string length 7 and the integer
quotient 35. For the same ABI-aware interface in Python, use
`python3 -B abi/bootstrap.py` in place of `sh ./u2c.com`.

## Use the JSON API

The `--api` command accepts one request or an array. In the same shell,
run this batch to check a program and write its generated C.

```sh
cat > demo/jobs.json <<'JSON'
[
  {"op":"lint","args":{"source":"f main() -> I\n\tr => 42\n"}},
  {"op":"transpile","args":{"source":"f main() -> I\n\tr => 42\n"},"output":"demo/forty-two.c"}
]
JSON
sh ./u2c.com --api demo/jobs.json
```

The replies are in request order. Each contains `errors` and `warnings`.
Omit the output path to receive the generated C in the JSON reply.
The API writes only the requested files. Ordinary CLI translation with
`-o` also stages the runtime headers.

## Check the package

With CPython 3.12 and GCC installed, run `python3 -B verify/check.py`.
It compares the installed compiler with the Python source on 20 small
programs, six examples, a batch of 69 API requests and 11 ABI cases.
The tests include errors that must be rejected and applications with
deliberate nonzero exit values.
