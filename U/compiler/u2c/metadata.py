"""
U Binary Metadata — .u.meta section generator

Extracts declared structure from a U program's AST and produces:
  1. A structured dict for embedding in ELF .u.meta section
  2. A JSON manifest for external tools, LLMs, registries
  3. A C string constant for baking into the binary

The metadata carries the compiler-verified properties that let an LLM
(or any tool) reason about a binary without seeing the source:
  - function signatures, effects, error surfaces, purity
  - class hierarchies, field types, mutability
  - module capability surface (o declarations)
  - compiler version and source hash

Section 10 of the U Intermediate Form paper: "the source doesn't need
to be published for the safety claim to hold — the claim is carried
by the declared, compiler-verified symbols."
"""
from __future__ import annotations

import json
import hashlib
import time
from u2c.ast_nodes import (
    FuncDecl, ClassDecl, VarDecl, Import, Assignment
)


def _type_str(t: object):
    """Convert a ModType or string to a display string."""
    if t is None:
        return "none"
    return str(t)


def _is_pure(mods: list):
    """Check if modifiers declare the function as effect-free."""
    return '+C' not in mods or any(m == '-C' for m in mods)


def _is_deterministic(mods: list):
    """Check if modifiers declare the function as deterministic."""
    return '-D' in mods or any(m == '-D' for m in mods)


def _effects(mods: list):
    """Extract declared capabilities from modifiers like +C(Email.SMTP)."""
    effects = []
    for m in mods:
        if isinstance(m, str) and m.startswith('+C'):
            if '(' in m:
                inner = m[m.index('(')+1:m.rindex(')')]
                effects.extend(e.strip() for e in inner.split(','))
            else:
                effects.append('_unspecified')
    return effects


def _func_meta(func: Node, is_method: bool=False):
    """Extract metadata from a FuncDecl."""
    params = []
    for pname, ptype in func.params:
        params.append({
            "name": pname,
            "type": _type_str(ptype),
        })

    meta = {
        "name": func.name,
        "params": params,
        "returns": _type_str(func.ret),
        "modifiers": [str(m) for m in func.mods],
        "errors": [str(e) for e in (func.error_types or [])],
        "pure": _is_pure(func.mods),
        "deterministic": _is_deterministic(func.mods),
        "async": func.is_async,
    }

    eff = _effects(func.mods)
    if eff:
        meta["effects"] = eff

    if func.is_compiletime:
        meta["compiletime"] = True

    return meta


def _class_meta(cls: str):
    """Extract metadata from a ClassDecl."""
    fields = []
    methods = []

    for m in cls.members:
        if isinstance(m, VarDecl):
            field = {
                "name": m.name,
                "type": _type_str(m.typ),
            }
            # Extract modifiers from the type
            if hasattr(m.typ, 'mods') and m.typ.mods:
                field["modifiers"] = [str(mod) for mod in m.typ.mods]
            fields.append(field)
        elif isinstance(m, FuncDecl):
            methods.append(_func_meta(m, is_method=True))

    meta = {
        "name": cls.name,
        "fields": fields,
        "methods": methods,
    }

    if cls.parent:
        meta["parent"] = str(cls.parent)
    if cls.mods:
        meta["modifiers"] = [str(m) for m in cls.mods]
    if cls.interfaces:
        meta["interfaces"] = [str(i) for i in cls.interfaces]
    if cls.type_params:
        meta["type_params"] = [str(tp) for tp in cls.type_params]

    return meta


def extract_metadata(program_body: list, source_code: str, filename: str,
                     imports: dict=None, compiler_version: str="0.9.1"):
    """
    Extract metadata from a parsed+linted U program.

    Args:
        program_body: list of AST nodes (program.body)
        source_code: the original U source (for hashing)
        filename: source filename
        imports: list of import paths (o declarations)
        compiler_version: compiler version string

    Returns:
        dict with full metadata
    """
    classes = []
    functions = []
    capabilities = set()

    for node in program_body:
        if isinstance(node, ClassDecl):
            classes.append(_class_meta(node))
        elif isinstance(node, FuncDecl):
            functions.append(_func_meta(node))
        elif isinstance(node, Import):
            cap = getattr(node, 'path', None) or getattr(node, 'name', None)
            if cap:
                capabilities.add(str(cap))

    # Extract capabilities from imports list too
    if imports:
        for imp in imports:
            capabilities.add(str(imp))

    source_hash = hashlib.sha256(source_code.encode('utf-8')).hexdigest()

    meta = {
        "u_meta_version": 1,
        "compiler": f"u2c {compiler_version}",
        "compiled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_hash": f"sha256:{source_hash}",
        "source_file": filename,
        "capabilities": sorted(capabilities),
        "classes": classes,
        "functions": functions,
    }

    return meta


def metadata_to_json(meta: dict, indent: int=2):
    """Serialize metadata to JSON."""
    return json.dumps(meta, indent=indent, ensure_ascii=False)


def metadata_to_c_section(meta: dict):
    """
    Generate C code that embeds metadata in a .u.meta ELF section.

    The section is a null-terminated JSON string in a custom ELF section
    that can be read by: objcopy --dump-section .u.meta=/dev/stdout binary
    or: readelf -p .u.meta binary
    """
    json_str = json.dumps(meta, separators=(',', ':'), ensure_ascii=True)
    # Escape for C string literal
    escaped = json_str.replace('\\', '\\\\').replace('"', '\\"')

    return f'''
/* ── .u.meta: compiler-verified binary metadata ───────────────────────
 * This section carries the declared structure of every function and class
 * in the binary. An LLM, registry, or Safebox can read it to reason about
 * the code without seeing the source.
 *
 * Extract with: objcopy --dump-section .u.meta=/dev/stdout <binary>
 * Or: u2c inspect <binary>
 * Or programmatically: read the .u.meta ELF section.
 */
__attribute__((used, section(".u.meta")))
static const char _u_meta_blob[] = "{escaped}";
'''


def metadata_summary(meta: dict):
    """
    Generate a human-readable summary of the metadata.
    Used by `u2c inspect` command.
    """
    lines = []
    lines.append(f"module: {meta['source_file']}")
    lines.append(f"hash:   {meta['source_hash']}")
    lines.append(f"built:  {meta['compiler']} at {meta['compiled_at']}")

    if meta['capabilities']:
        lines.append(f"capabilities: {', '.join(meta['capabilities'])}")
    else:
        lines.append("capabilities: none (pure computation)")

    lines.append("")

    for cls in meta['classes']:
        parent = f" : {cls['parent']}" if cls.get('parent') else ""
        lines.append(f"  d {cls['name']}{parent}")
        for f in cls['fields']:
            mods = ' '.join(f.get('modifiers', []))
            lines.append(f"    {f['name']}: {f['type']}{' ' + mods if mods else ''}")
        for m in cls['methods']:
            sig = _format_func_sig(m)
            lines.append(f"    {sig}")
        lines.append("")

    for func in meta['functions']:
        sig = _format_func_sig(func)
        lines.append(f"  {sig}")

    return '\n'.join(lines)


def _format_func_sig(m: dict):
    """Format a function metadata dict as a U-style signature."""
    mods = ''.join(m['modifiers'])
    params = ', '.join(f"{p['name']}: {p['type']}" for p in m['params'])
    ret = f" -> {m['returns']}" if m['returns'] != 'none' else ""
    errs = ' '.join(f"! {e}" for e in m.get('errors', []))
    effects = m.get('effects', [])
    eff_str = f"+E({','.join(effects)})" if effects else ""

    flags = []
    if m['pure']:
        flags.append("-C")
    if m['deterministic']:
        flags.append("-D")
    if m['async']:
        flags.append("+A")

    flag_str = ''.join(flags)
    prefix = f"f{mods}{eff_str}{flag_str}"
    return f"{prefix} {m['name']}({params}){ret} {errs}".rstrip()
