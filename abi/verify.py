"""Compare the ABI-aware native compiler with its Python bootstrap driver."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import subprocess
import sys

BASE = Path(__file__).resolve().parent

# Both ordinary C library calls and by-value result fields are declared in U.
TEST = (BASE / "example.u").read_text(encoding="utf-8")
LIBRARY = json.loads((BASE / "libc.json").read_text(encoding="utf-8"))


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def exercise(compiler, output, loader=None, runner=None):
    output.mkdir(mode=0o700, parents=True)
    reference = [sys.executable, BASE / "bootstrap.py"]
    if compiler.suffix == ".com":
        native = [loader or "/bin/sh", compiler]
    elif compiler.suffix == ".py":
        native = [sys.executable, compiler]
    else:
        native = [compiler]
    if runner:
        native.insert(0, runner)
    env = dict(PATH="/no-tools", HOME=str(output), TMPDIR=str(output), PYTHONHASHSEED="0",
               LC_ALL="C.UTF-8", SOURCE_DATE_EPOCH="1700000000", TZ="UTC", PYTHONDONTWRITEBYTECODE="1")
    if compiler.suffix == ".com" and not loader:
        env["PATH"] = "/usr/bin:/bin"
    if os.getenv("U_SOURCE_DIR"):
        env["U_SOURCE_DIR"] = str(Path(os.environ["U_SOURCE_DIR"]).resolve())

    def run(cmd, cwd, scope=env):
        p = subprocess.run(cmd, env=scope, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        return dict(status=p.returncode, out=p.stdout.decode(), err=p.stderr.decode())

    cases = [
        ("version", ["--version"], None, 0),
        ("usage", ["--abi"], None, 2),
        ("missing", ["--abi", "absent.json", "input.u"], None, 1),
        ("array", [], [], 1),
        ("signature", [], {"length": ["s", "strlen", [None]]}, 1),
        ("type", [], {"length": ["s:x", "strlen", [None]]}, 1),
        ("name", [], {"0name": ["s:w", "strlen", [None]]}, 1),
        ("shape", [], {"length": ["s:w", "strlen"]}, 1),
        ("duplicate", [], {"alloc": ["s:w", "strlen", [None]]}, 1),
        ("field", [], {"test": ["ww:w", "ldiv", ["long", "long"], "int64_t", "0name"]}, 1),
        ("program", [], LIBRARY, 0),
    ]
    receipt = dict(compiler=digest(compiler), path=env["PATH"], results={})
    for title, args, abi, expected in cases:
        trial = {}
        for label, command in [("reference", reference), ("native", native)]:
            path = output / title / label
            path.mkdir(parents=True)
            (path / "input.u").write_text(TEST)
            if abi is not None:
                (path / "library.json").write_text(json.dumps(abi))
            trial[label] = result = run([*command, *(args or ["--abi", "library.json", "input.u", "-o", "output.c"])], path)
            result["outputs"] = {p.name:digest(p) for p in sorted(path.iterdir()) if p.suffix in (".h", ".c")}
        assert trial["reference"] == trial["native"], (title, trial)
        assert result["status"] == expected, (title, trial)
        if title == "program":
            assert "output.c" in result["outputs"] and len(result["outputs"]) == 82
            subprocess.run(["gcc", "-O2", "-g0", "output.c", "-lm", "-lpthread", "-o", "app"],
                           cwd=path, timeout=240, check=True)
            result["run"] = run([path / "app"], path)
            assert result["run"] == {"status":42,"out":"","err":""}
            assert digest(path / "output.c") == result["outputs"]["output.c"]
        else:
            assert not result["outputs"]
        receipt["results"][title] = result
        print(title, "matched", expected, flush=True)
    (output / "results.json").write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--loader", type=Path, help="APE loader for the selected target")
    parser.add_argument("--runner", type=Path, help="Optional QEMU user emulator")
    args = parser.parse_args()
    exercise(args.compiler.resolve(), args.output.resolve(),
             args.loader.resolve() if args.loader else None, args.runner.resolve() if args.runner else None)
