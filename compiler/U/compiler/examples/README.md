# U examples

Small programs that compile and run. Each is a single `.u` file.

| file | shows |
|------|-------|
| `hello.u` | the smallest complete program |
| `fib.u` | recursion, the ternary `cond ? then ! else` |
| `json.u` | a class and its auto-generated `__pack__` |
| `errors.u` | a typed error and the `cond \| e Err(...)` guard |

## Build and run

```sh
./build.sh hello     # → Hello from U!
./build.sh fib        # → computes fib(10), exit code 55
./build.sh json       # → packs a Point
./build.sh errors     # → checked passes for 50
```

Each U `run()` function compiles to `u_run` in the generated C. The build
script wraps it with a C `main()`; a full `u2c build` does this for you.

## The one sharp edge worth knowing

The guard operator `|` is **or-else** — it runs the right side when the left
is *falsy*:

```
nn <= 100 | e TooBig(value: nn)   // throws when nn > 100
```

Read it as "nn must be ≤ 100, or else throw." This trips everyone once.
