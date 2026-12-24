#!/usr/bin/env python3
"""Host entry for the optional U platform bindings and their native build."""
import importlib.util
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("U_SOURCE_DIR", HERE.parent / "U")).resolve()


def load_source(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def translate(dest):
    """Translate the new launcher plus the original compiler via the same path."""
    sys.path.insert(0, str(ROOT / "tools"))
    py2u = load_source("py2u", ROOT / "tools/py2u.py")
    sources = py2u._native_inventory(ROOT)
    sources["u_host"] = sources["__main__"]
    sources["__main__"] = (HERE / "platform_entry.py").read_text(encoding="utf-8")
    code, manifest = py2u.convert_native(sources, "__main__", root=ROOT, all_units=False)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "platform.u").write_text(code, encoding="utf-8")
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(manifest["output_sha256"], "platform.u")


def main():
    if sys.argv[1:2] == ["--translate-platform"]:
        if len(sys.argv) != 3:
            sys.exit("usage: bootstrap.py --translate-platform DIRECTORY")
        return translate(Path(sys.argv[2]))
    load_source("u_host", ROOT / "u2c.py")
    import platform_entry
    return platform_entry.main()


if __name__ == "__main__":
    sys.exit(main())
