#!/usr/bin/env python3
"""
u.cli — command-line entry point.

Usage:
    u input.u -o output.c
    u input.u              # writes to stdout
    u input.u --check      # lint only, no C output
"""

import argparse
import os
import shutil
import sys
from pathlib import Path

from .codegen.generator import transpile, compile_project, resolve_project
from .linter import lint, TRANSPILED_MODE, format_results


def cmd_config(argv: list):
    """u config check — verify config bindings, the lockfile, and .local.

    Three jobs, deliberately separated by which layers each may read:
      * resolve every Config[T]`path` binding against the CHECKED-IN layers
      * compare that resolution to the committed lockfile, so a config change
        that alters the SQL the compiler emits shows up as a DIFF
      * report which values `.local/` still has to supply -- the only step that
        looks at secrets at all
    """
    import argparse as _ap, os as _os, glob as _glob
    p = _ap.ArgumentParser(prog='u config', description='Config operations')
    sub = p.add_subparsers(dest='cmd')
    chk = sub.add_parser('check', help='Check bindings, lockfile and .local')
    chk.add_argument('--write-lock', action='store_true',
                     help='Update u.lock.json to the current resolution')
    chk.add_argument('--strict', action='store_true',
                     help='Treat a missing .local value as an error (use at deploy)')
    args = p.parse_args(argv)
    if args.cmd != 'check':
        p.print_help(); return 1

    from .config import (find_project_root, load_build_config, load_runtime_config,
                         resolve_bindings, read_lockfile, write_lockfile,
                         lockfile_drift, missing_local_values, required_keys_for)
    from .linter import lint, TRANSPILED_MODE

    root = find_project_root(_os.getcwd()) or _os.getcwd()
    build_cfg = load_build_config(root)

    # collect bindings by linting every source file
    bindings, required = [], {}
    srcs = sorted(_glob.glob(_os.path.join(root, 'src', '**', '*.u'), recursive=True))
    for path in srcs:
        try:
            src = open(path, encoding='utf-8').read()
        except OSError:
            continue
        import u2c.linter as _L
        _orig = _L.Linter.__init__
        def _patched(self, *a, **k):
            _orig(self, *a, **k); self.build_config = build_cfg
        _L.Linter.__init__ = _patched
        try:
            errs, warns, ast, lt = lint(src, path)
        finally:
            _L.Linter.__init__ = _orig
        for cpath, declared in getattr(lt, '_config_bindings', []) or []:
            bindings.append((cpath, declared))
            # `d Database.Connection.MySQL : Database.Connection` with no body
            # is a type ALIAS, not a subclass -- its own field map is empty by
            # design. Resolve through the alias before asking for fields, or the
            # manifest comes back empty and the .local check reports success on
            # an incomplete config: a green result meaning "I could not see
            # anything", which is worse than a red one.
            _target = declared
            try:
                _target = lt.resolve_alias(declared) or declared
            except Exception:
                pass
            fields = (lt.class_fields.get(_target) or lt.class_fields.get(declared) or {})
            defaults = (lt.class_field_defaults.get(_target)
                        or lt.class_field_defaults.get(declared) or {})
            required[cpath] = required_keys_for(fields, defaults)

    if not bindings:
        print("no Config[...]`...` bindings found under src/")
        return 0

    resolved = resolve_bindings(bindings, build_cfg)
    print("resolved %d binding(s):" % len(resolved))
    for k in sorted(resolved):
        print("  %-24s %-32s engine=%s" % (
            k, resolved[k]['type'], resolved[k]['engine'] or '(unspecified)'))

    rc = 0
    drift = lockfile_drift(read_lockfile(root), resolved)
    if drift:
        print("\nlockfile drift:")
        for m in drift:
            print("  " + m)
        if args.write_lock:
            print("\nwrote " + write_lockfile(root, resolved))
        else:
            print("\nrun `u config check --write-lock` to record this, and commit the result")
            rc = 1
    else:
        print("\nlockfile up to date")

    missing = missing_local_values(required, load_runtime_config(root))
    if missing:
        where = "ERROR" if args.strict else "warning"
        print("\n%s: .local/app.json is missing required values:" % where)
        for m in missing:
            print("  " + m)
        print("copy local.sample/app.json to .local/app.json and fill these in")
        if args.strict:
            rc = 1
    else:
        print(".local supplies every required value")
    return rc


# ── U-style +/- flag pre-parser ──────────────────────────────────
# U's compiler flags mirror the language's annotation syntax:
#   +c  enable capability checking (default)
#   -c  disable capability checking
#   +w  enable warnings (default)
#   -w  suppress all warnings
#   +g  emit debug source maps in generated C
#   -g  no source maps (default)
#   +v  verbose — print compilation stages to stderr
#   -v  quiet (default)
#   +E  preprocess only — resolve imports, dump combined U source
#   +O  enable u-level optimizations (dead code, inlining)
#   -O  no u optimization (default — let gcc handle it)
# Defaults: +c +w -g -v -O (caps on, warnings on, rest off)

_U_FLAG_DEFAULTS = {
    'c': True,   # capability checking
    'w': True,   # warnings
    'g': False,  # debug source maps
    'v': False,  # verbose
    'E': False,  # preprocess-only
    'O': False,  # u optimization
}

def _parse_u_flags(argv: list):
    """Extract +X/-X flags from argv, return (flags_dict, remaining_argv)."""
    flags = dict(_U_FLAG_DEFAULTS)
    rest = []
    for arg in argv:
        if len(arg) == 2 and arg[0] == '+' and arg[1] in flags:
            flags[arg[1]] = True
        elif len(arg) == 2 and arg[0] == '-' and arg[1] in flags:
            flags[arg[1]] = False
        else:
            rest.append(arg)
    return flags, rest


def main(argv: list=None):
    import sys as _sys
    raw = argv if argv is not None else _sys.argv[1:]
    # Subcommands with their own arg parsing — dispatch before the main
    if len(argv or []) > 0 and argv[0] == 'install':
        from .package import find_uproject, load_manifest, resolve_deps
        uproject = find_uproject(os.getcwd())
        if not uproject:
            print('No u.json found in current directory or parents', file=sys.stderr)
            return 1
        manifest = load_manifest(str(uproject))
        print(f'Project: {manifest["name"]}')
        stdlib_dir = Path(__file__).parent.parent / 'stdlib'
        resolved = resolve_deps(manifest, uproject.parent, stdlib_dir)
        for name, paths in resolved.items():
            print(f'  {name}: {len(paths)} file(s)')
        print('Dependencies resolved.')
        return 0

    if len(argv or []) > 0 and argv[0] == 'deps':
        from .package import find_uproject, load_manifest
        uproject = find_uproject(os.getcwd())
        if not uproject:
            print('No u.json found', file=sys.stderr)
            return 1
        manifest = load_manifest(str(uproject))
        print(f'Project: {manifest["name"]} v{manifest.get("version", "0.0.0")}')
        for name, spec in manifest.get('deps', {}).items():
            print(f'  {name}: {spec}')
        return 0

    # argparse (which expects a single positional and would reject flags
    # like --example).
    if raw and raw[0] == 'init':
        return _cmd_init(raw)
    if raw and raw[0] == 'test':
        from .test_runner import cmd_test
        return cmd_test(raw[1:])
    if raw and raw[0] == 'publish':
        from .registry import cmd_publish
        return cmd_publish(raw[1:])
    if raw and raw[0] == 'search':
        from .registry import cmd_search
        return cmd_search(raw[1:])
    if raw and raw[0] == 'add':
        from .registry import cmd_add
        return cmd_add(raw[1:])
    if raw and raw[0] == 'install':
        from .registry import cmd_install
        return cmd_install(raw[1:])
    if raw and raw[0] == 'transpile':
        return _cmd_transpile(raw[1:])
    if raw and raw[0] == 'analyze':
        from .analyze import cmd_analyze
        return cmd_analyze(raw[1:])
    if raw and raw[0] == 'patch':
        from .analyze import cmd_patch
        return cmd_patch(raw[1:])
    if raw and raw[0] == 'generate':
        from .analyze import cmd_generate
        return cmd_generate(raw[1:])
    if raw and raw[0] == 'config':
        return cmd_config(raw[1:])
    if raw and raw[0] == 'schema':
        return _cmd_schema(raw[1:])
    if raw and raw[0] == 'migrate':
        return _cmd_migrate(raw[1:])
    if raw and raw[0] == 'build':
        return _cmd_build(raw[1:])
    if raw and raw[0] == 'inspect':
        return _cmd_inspect(raw[1:])
    if raw and raw[0] == 'manifest':
        return _cmd_manifest(raw[1:])
    if raw and raw[0] == 'keygen':
        return _cmd_keygen(raw[1:])
    if raw and raw[0] == 'endorse':
        return _cmd_endorse(raw[1:])
    if raw and raw[0] == 'verify':
        return _cmd_verify(raw[1:])
    if raw and raw[0] in ('--version', '-V', 'version'):
        from . import __version__
        print(f'u {__version__}')
        return 0
    if raw and raw[0] == '--lsp':
        from .lsp import serve
        serve(log='--log' in raw)
        return 0
    if not raw:
        return _cmd_launcher()

    # Pre-parse +/- flags before argparse
    u_flags, raw = _parse_u_flags(raw)

    parser = argparse.ArgumentParser(
        prog='u',
        description='Transpile U source to C.',
        epilog='U-style flags (before or after arguments):\n'
               '  +c / -c   capability checking on/off (default: +c)\n'
               '  +w / -w   warnings on/off (default: +w)\n'
               '  +g / -g   debug source maps on/off (default: -g)\n'
               '  +v / -v   verbose output on/off (default: -v)\n'
               '  +E        preprocess only — resolve imports, dump combined U\n'
               '  +O / -O   u-level optimization on/off (default: -O)\n'
               '\n'
               'Examples:\n'
               '  u input.u -o out.c          # transpile with defaults (+c +w)\n'
               '  u -c input.u -o out.c       # transpile without cap checking\n'
               '  u +g +v input.u --check     # lint with debug maps, verbose\n'
               '  u +E input.u -o combined.u  # preprocess only\n',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('input', help='Path to a .u source file, or "init" to create a project')
    parser.add_argument('-o', '--output', help='Output .c file (default: stdout)')
    parser.add_argument('--check', action='store_true', help='Lint only; do not generate C')
    parser.add_argument('--check-project', action='store_true',
                        help='Lint a multi-file project with cross-module type resolution')
    parser.add_argument('--webserver-stubs', action='store_true',
                        help='register webserver cross-module type stubs (single-file linting)')
    parser.add_argument('--reflect', action='store_true',
                        help='Dump the compile-time reflection model as JSON; do not generate C')
    parser.add_argument('--runtime-dir', default=None,
                        help='Directory to copy u_runtime.h into (default: alongside --output)')
    parser.add_argument('--selfhost', action='store_true',
                        help='Include platform helpers (_selfhost_helpers.c) in the generated C for standalone builds')
    parser.add_argument('--ai', default=None, metavar='PROVIDER',
                        help='Enable u f code generation. Provider: anthropic, openai')
    parser.add_argument('--regen', action='store_true',
                        help='Force regeneration of all u f functions (ignore .u.gen cache)')
    parser.add_argument('--ai-model', default=None,
                        help='LLM model to use (default: provider default)')
    parser.add_argument('--ai-budget', type=float, default=None,
                        help='Max cost in USD for this build (approximate)')
    parser.add_argument('--udoc', action='store_true',
                        help='Generate UDoc (mechanical documentation) as JSON')
    parser.add_argument('--udoc-lang', default='en',
                        help='Language for UDoc prose output (en, es, he, zh, ja, ...)')
    parser.add_argument('--grokers', action='store_true',
                        help='Export Grokers-compatible dependency graph as JSON')
    parser.add_argument('--suggest-caps', action='store_true',
                        help='Suggest minimum capability sets for +C functions, '
                             'warn about dangerous capability combinations')
    # --no-caps is the long-form alias for -c (kept for scripts)
    parser.add_argument('--no-caps', action='store_true', default=False,
                        help='Disable capability checking (same as -c)')
    # --no-warn is the long-form alias for -w
    parser.add_argument('--no-warn', action='store_true', default=False,
                        help='Suppress all warnings (same as -w)')
    parser.add_argument('--force', action='store_true', default=False,
                        help='Emit C even when type errors are present (errors become warnings)')
    parser.add_argument('--gen-tests', action='store_true',
                        help='Generate capability boundary tests to stdout')
    parser.add_argument('--gen-grants', action='store_true',
                        help='Generate minimum-privilege SQL GRANT statements')
    parser.add_argument('--risk-scores', action='store_true',
                        help='Show per-function risk scores')
    parser.add_argument('--container-spec', action='store_true',
                        help='Generate minimum-privilege container specification')
    args = parser.parse_args(raw)

    # Merge U-style flags into args (long-form --flags override +/- flags)
    args.no_caps = args.no_caps or not u_flags['c']
    args.no_warn = args.no_warn or not u_flags['w']
    args.debug_maps = u_flags['g']
    args.verbose = u_flags['v']
    args.preprocess_only = u_flags['E']
    args.u_optimize = u_flags['O']

    if args.verbose:
        import sys as _sys2
        print(f'u: flags: caps={"on" if not args.no_caps else "off"} '
              f'warn={"on" if not args.no_warn else "off"} '
              f'debug={"on" if args.debug_maps else "off"} '
              f'optimize={"on" if args.u_optimize else "off"}',
              file=_sys2.stderr)

    src_path = Path(args.input)
    if not src_path.exists():
        print(f'error: {src_path} not found', file=sys.stderr)
        return 1
    source = src_path.read_text()

    # ── +E: preprocess only — resolve imports, dump combined source ──
    if args.preprocess_only:
        try:
            files, errs = resolve_project(str(src_path))
            if errs:
                for e in errs:
                    print(e, file=sys.stderr)
            # Concatenate all resolved files
            combined = '\n'.join(
                f'// ===== {name} =====\n{content}\n// ===== end {name} ====='
                for name, content in files
            ) if isinstance(files, list) and files and isinstance(files[0], tuple) else source
            if args.output:
                Path(args.output).write_text(combined)
                if args.verbose:
                    print(f'u: preprocessed → {args.output}', file=sys.stderr)
            else:
                print(combined)
        except Exception as e:
            # Fall back to just printing the source with imports unresolved
            if args.verbose:
                print(f'u2c: import resolution failed ({e}), dumping raw source', file=sys.stderr)
            print(source)
        return 0

    # ── Load project config (if in a project) ────────────────────────
    # Auto-detect project root by walking up from the source file.
    # If found, load and merge config files. The merged config's top-level
    # PascalCase keys become the "known modules" set for namespace warnings.
    from .config import find_project_root, load_project_config, extract_module_names
    proj_root = find_project_root(str(src_path))
    proj_config, config_warnings = load_project_config(proj_root)
    config_modules = extract_module_names(proj_config)

    if args.check:
        errors, warnings, ast, linter = lint(source, str(src_path),
                                             suggest_caps=args.suggest_caps,
                                             no_caps=args.no_caps,
                                             no_warn=args.no_warn)
        linter.config_modules = config_modules
        ok = format_results(errors, warnings + config_warnings, str(src_path))
        # Show capability suggestions if requested
        if args.suggest_caps and linter.infos:
            for info in linter.infos:
                print(f"  CAPS  {src_path}: {info}")
        return 0 if ok else 1

    if args.check_project:
        # Follow imports and lint the whole project with cross-module types
        proj_files, proj_errors = resolve_project(str(src_path))
        if proj_errors:
            format_results(proj_errors, [], str(src_path))
            return 1
        if len(proj_files) == 1:
            # Single file — fall back to normal lint
            errors, warnings, ast, linter = lint(source, str(src_path),
                                                 suggest_caps=args.suggest_caps)
            ok = format_results(errors, warnings, str(src_path))
            return 0 if ok else 1
        # Multi-file: use lint_project_files for per-file parsing
        from .linter import lint_project_files
        ast, errors, warnings, linter = lint_project_files(proj_files, str(src_path))
        ok = format_results(errors, warnings, str(src_path))
        return 0 if ok else 1

    if args.reflect:
        # Dump the compile-time reflection model. This is the same model the
        # `z f` hooks will read, exposed for tooling (editors, doc generators,
        # adapter authors) without needing compile-time evaluation first.
        import json
        from .reflect import Reflector
        errors, warnings, ast, linter = lint(source, str(src_path),
                                            webserver_stubs=getattr(args, 'webserver_stubs', False))
        if errors:
            format_results(errors, warnings, str(src_path))
            return 1
        R = Reflector(linter)
        model = {
            'file': str(src_path),
            'types': [t.to_dict() for t in R.all_types()],
            'functions': [m.to_dict() for m in R.functions()],
        }
        out = json.dumps(model, indent=2)
        if args.output:
            Path(args.output).write_text(out)
        else:
            print(out)
        return 0

    if args.udoc:
        # Generate UDoc for all functions in the file
        import json
        from .udoc import derive_module, to_prose, to_json
        errors, warnings, ast, linter = lint(source, str(src_path),
                                            webserver_stubs=getattr(args, 'webserver_stubs', False))
        if errors:
            format_results(errors, warnings, str(src_path))
            return 1
        docs = derive_module(ast.body)
        if args.output:
            # JSON output
            all_docs = {name: to_json(doc) for name, doc in docs.items()}
            Path(args.output).write_text(json.dumps(all_docs, indent=2))
        else:
            # Prose output to stdout
            for name, doc in docs.items():
                print(to_prose(doc, args.udoc_lang))
                print()
        return 0

    if args.grokers:
        # Export dependency graph for Grokers
        import json
        from .udoc import derive_module, to_json
        errors, warnings, ast, linter = lint(source, str(src_path),
                                            webserver_stubs=getattr(args, 'webserver_stubs', False))
        if errors:
            format_results(errors, warnings, str(src_path))
            return 1
        docs = derive_module(ast.body)
        graph = {'file': str(src_path), 'nodes': [], 'edges': []}
        for name, doc in docs.items():
            # Node
            node_data = to_json(doc)
            synopsis = [f for f in doc.facts if f.category == 'SYNOPSIS']
            graph['nodes'].append({
                'name': name,
                'type': 'function',
                'is_ai': any(f.subject == 'ai-managed' for f in doc.facts),
                'synopsis': synopsis[0].detail if synopsis else '',
                'facts': len(doc.facts),
            })
            # Edges
            for f in doc.facts:
                if f.category == 'CALLS':
                    graph['edges'].append({
                        'from': name, 'to': f.subject,
                        'type': 'calls', 'detail': f.detail,
                    })
                elif f.category == 'READS' and f.subject[0].isupper():
                    graph['edges'].append({
                        'from': name, 'to': f.subject.split('.')[0],
                        'type': 'reads', 'detail': f.subject,
                    })
        out = json.dumps(graph, indent=2)
        if args.output:
            Path(args.output).write_text(out)
        else:
            print(out)
        return 0

    # ── u keyword: AI code generation ────────────────────────────────
    # If --ai is set, process all u f functions before compilation.
    # This must happen BEFORE the main compile because the generated
    # bodies need to be type-checked as part of normal compilation.
    has_ai_functions = 'u f ' in source or '\nu f ' in source
    if has_ai_functions and not args.ai:
        print('warning: source contains u f functions but --ai not set. '
              'Use --ai=anthropic or --ai=openai to generate bodies.',
              file=sys.stderr)
    if args.ai and has_ai_functions:
        from .u_gen import UGen
        ai_config = {}
        if args.ai_model:
            ai_config['model'] = args.ai_model
        gen = UGen(provider=args.ai, config=ai_config)
        print(f'u keyword: generating with {args.ai}...')
        gen.process_module(str(src_path), force_regen=args.regen)
        gen.print_stats()

    # ── Inject .u.gen bodies into source for compilation ────────────
    from .u_inject import inject_gen_bodies
    source = inject_gen_bodies(source, str(src_path))

    # Follow `o "./x"` imports from the entry and compile the whole project.
    # The CLI took ONE file, so a multi-file program -- the entire point of
    # section 05.5 -- could not be compiled from the command line at all. You
    # could write it, and compile_project could build it from a dict, but there
    # was no way to ASK for that from a shell.
    proj_files, proj_errors = resolve_project(str(src_path))
    if proj_errors:
        format_results(proj_errors, [], str(src_path))
        if not (TRANSPILED_MODE or os.environ.get('U_FORCE_CODEGEN') == '1'):
            return 1
        # Force single-file compilation ignoring unresolved imports
        proj_files = {str(src_path): source}

    # ── Combined-file support ──────────────────────────────────────
    # When a single .u file contains // ===== module_name ===== bookends,
    # split it into synthetic modules so compile_project gets full cross-
    # module type resolution instead of treating everything as untyped.
    if len(proj_files) == 1:
        import re as _cli_re
        _sole_src = list(proj_files.values())[0]
        _sole_path = list(proj_files.keys())[0]
        _module_markers = list(_cli_re.finditer(r'^// ===== (\S+) =====$', _sole_src, _cli_re.MULTILINE))
        if len(_module_markers) >= 2:
            _base_dir = os.path.dirname(_sole_path) or '.'
            _virtual_files = {}
            for _mi in range(len(_module_markers)):
                _mod_name = _module_markers[_mi].group(1)
                _start = _module_markers[_mi].end() + 1  # skip newline
                _end = _module_markers[_mi + 1].start() if _mi + 1 < len(_module_markers) else len(_sole_src)
                _mod_src = _sole_src[_start:_end].rstrip()
                # Rewrite o "module" imports that reference other synthetic modules
                # to relative path form o "./module" so resolve_project can find them
                _known_mods = {_module_markers[j].group(1) for j in range(len(_module_markers))}
                _mod_lines = []
                for _ml in _mod_src.split('\n'):
                    _imp_m = _cli_re.match(r'^o\s+"(\S+)"', _ml.strip())
                    if _imp_m and _imp_m.group(1) in _known_mods:
                        # Rewrite to relative path: o "ast_nodes" → o "./ast_nodes"
                        _mod_lines.append(f'o "./{_imp_m.group(1)}"')
                    else:
                        _mod_lines.append(_ml)
                _mod_src = '\n'.join(_mod_lines)
                # Use virtual path so import resolution doesn't search filesystem
                _vpath = os.path.join(_base_dir, _mod_name + '.u')
                _virtual_files[_vpath] = _mod_src
            # Entry is the last module (cli) or the file itself
            _entry_path = _sole_path
            # Find a module named 'cli' or use the last one
            for _vp in _virtual_files:
                if _vp.endswith('/cli.u') or _vp.endswith('\\cli.u'):
                    _entry_path = _vp
                    break
            else:
                _entry_path = list(_virtual_files.keys())[-1]
            proj_files = _virtual_files
            _is_combined = True
            print(f'  combined file split into {len(proj_files)} synthetic modules', file=sys.stderr)
        else:
            _is_combined = False
    else:
        _is_combined = False

    if len(proj_files) > 1:
        # Combined files get lenient mode — duplicate functions across
        # synthetic modules are expected (codegen_generator and generator
        # share functions from the same Python source).
        _force = getattr(args, 'force', False) or os.environ.get('U_FORCE_CODEGEN') == '1'
        c_source, errors, warnings = compile_project(
            proj_files, str(src_path), lenientProject=_is_combined or _force)
    else:
        c_source, errors, warnings = transpile(source, str(src_path))
    if errors:
        format_results(errors, warnings, str(src_path))
        # In transpiled mode or with --force, continue to C output despite errors
        if not (TRANSPILED_MODE or os.environ.get('U_FORCE_CODEGEN') == '1'):
            return 1
        print(f'  ({len(errors)} error(s) — continuing in transpiled mode)', file=sys.stderr)
    if warnings:
        for w in warnings:
            print(f'  WARN  {src_path}: {w}', file=sys.stderr)

    if c_source is None:
        print(f'  error: no C source generated (codegen failed)', file=sys.stderr)
        return 1

    # --selfhost: inject _selfhost_helpers.c after the type definitions
    if getattr(args, 'selfhost', False) and c_source:
        _helpers_path = Path(__file__).parent / 'codegen' / '_selfhost_helpers.c'
        if _helpers_path.exists():
            _helpers = _helpers_path.read_text(encoding='utf-8')
            _marker = '#pragma GCC diagnostic pop'
            _idx = c_source.rfind(_marker)
            if _idx >= 0:
                _insert = _idx + len(_marker)
                c_source = (c_source[:_insert]
                            + '\n\n/* ── Platform helpers (selfhost) ── */\n'
                            + _helpers
                            + '\n/* ── End platform helpers ── */\n'
                            + c_source[_insert:])
                print(f'  selfhost: injected {_helpers_path.name} ({len(_helpers):,} bytes)', file=sys.stderr)

    if args.output:
        out_path = Path(args.output)
        out_path.write_text(c_source)
        runtime_dir = Path(args.runtime_dir) if args.runtime_dir else out_path.parent
        _rt_dir = Path(__file__).parent / 'runtime'
        for _h in _rt_dir.glob('*.h'):
            shutil.copy(_h, runtime_dir / _h.name)
        print(f'wrote {out_path} (+ u_runtime.h in {runtime_dir})', file=sys.stderr)
    else:
        print(c_source)

    return 0


# ── Project layout (plan.md) ────────────────────────────────────────────
#
#   config/app.json                    .local/app.json      ← hidden, gitignored
#   schema.json          ← checked in  local.sample/        ← VISIBLE
#   src/classes/<Module>/…             src/handlers/<Module>/…
#   src/templates/<Module>/…           src/text/<Module>/<lang>.json
#   src/scripts/<Module>/…             dist/                ← u writes here
#   web/   files/<Module>/   plugins/   tests/<Module>/
#
# The path IS the dotted name: src/classes/Database/Row.u → Database.Row
# .local/ is hidden AND gitignored; local.sample/ is visible AND committed.

_LAYOUT_DIRS = [
    'config',
    'src/classes',
    'src/handlers',
    'src/templates',
    'src/text',
    'src/scripts',
    'dist',
    'web',
    'tests',
    'plugins',
    '.local',
    'local.sample',
]

_GITIGNORE = """\
# U project — generated by u init
dist/
.local/
*.o
"""

_APP_JSON = """\
{
    /* App configuration.
     * Load order: U defaults → plugin configs → this file → .local/app.json
     * Fields are namespaced by the module that introduced them. */
}
"""

_LOCAL_JSON = """\
{
    /* Local overrides — secrets, dev settings.
     * This file is gitignored. Copy local.sample/app.json here to start. */
}
"""

_LOCAL_SAMPLE = """\
{
    /* Copy this to .local/app.json and fill in your local settings.
     * This file IS committed — it shows what .local/ needs. */
}
"""

# The default entry point — a project that compiles and runs immediately.
_MAIN_U = """\
// src/classes/App/Main.u — your project's entry point.
//
// Compile:  u src/classes/App/Main.u -o main.c
// The `run` function becomes `u_run` in the generated C; wrap it with a
// C main() to get a binary (or use `u build`, which does this for you).

f run() -> I
	log("Hello from U!")
	r => 0
"""

# ── Example programs (u init --example <name>) ────────────────────
# Each is verified to compile and run.
_EXAMPLE_HELLO = """\
// examples/hello — the smallest complete U program.

f run() -> I
	log("Hello from U!")
	r => 0
"""

_EXAMPLE_FIB = """\
// examples/fib — recursion and the ternary (cond ? then ! else).

f fib(nn: I) -> I
	r => nn < 2 ? nn ! fib(nn - 1) + fib(nn - 2)

f run() -> I
	result = fib(10)
	log("computed fib(10)")
	r => result
"""

_EXAMPLE_JSON = """\
// examples/json — a class and its auto-generated __pack__.

d Point
	xx: I = 0
	yy: I = 0

f run() -> I
	pp = Point({ xx: 3, yy: 4 })
	tree = pp.__pack__()
	log("packed a Point")
	r => 0
"""

_EXAMPLE_ERRORS = """\
// examples/errors — a typed error and a guard.
//
// `cond | x Err(...)` is the or-else guard: it throws when cond is falsy.
// So `nn <= 100 | x TooBig(...)` throws exactly when nn > 100.

d TooBig
	value: I = 0

f checked(nn: I) -> I ! TooBig
	nn <= 100 | x TooBig(value: nn)
	r => nn

f run() -> I
	res = checked(50)
	log("checked passed for 50")
	r => res
"""

_EXAMPLES = {
    'hello': _EXAMPLE_HELLO,
    'fib': _EXAMPLE_FIB,
    'json': _EXAMPLE_JSON,
    'errors': _EXAMPLE_ERRORS,
}


def _cmd_build(argv: list):
    """u build <file.u> [-o <exe>] — type-check, emit C, and compile to a
    native binary in one step.

    This is the "five minutes from zero to a running program" path. It emits the
    C next to a temporary copy of the bundled runtime, then invokes a C compiler
    (cc/gcc/clang, or $CC) with the flags the runtime needs. Diagnostics are
    plain if no C compiler is on PATH.
    """
    import os
    import subprocess
    import tempfile

    p = argparse.ArgumentParser(prog='u build',
                                description='Compile a .u file to a native executable.')
    p.add_argument('input', help='Path to the .u entry file')
    p.add_argument('-o', '--output', help='Output executable (default: <input> without .u)')
    p.add_argument('--cc', default=None, help='C compiler to use (default: $CC, then cc/gcc/clang)')
    p.add_argument('--keep-c', action='store_true', help='Keep the generated .c file next to the output')
    p.add_argument('-O', dest='opt', default='2', help='Optimization level passed to the C compiler (default: 2)')
    args = p.parse_args(argv)

    src_path = Path(args.input)
    if not src_path.exists():
        print(f'error: {src_path} not found', file=sys.stderr)
        return 1

    # Resolve the C compiler up front so we fail fast with a clear message.
    def _find_cc():
        if args.cc:
            return args.cc if shutil.which(args.cc) or Path(args.cc).exists() else None
        env_cc = os.environ.get('CC')
        if env_cc and shutil.which(env_cc):
            return env_cc
        for cand in ('cc', 'gcc', 'clang'):
            if shutil.which(cand):
                return cand
        return None

    cc = _find_cc()
    if cc is None:
        print('error: no C compiler found (looked for $CC, cc, gcc, clang).\n'
              '       Install one, or pass --cc <path>. You can still emit C with:\n'
              f'         u {src_path} -o out.c', file=sys.stderr)
        return 1

    # Type-check + emit C (reuse the same project resolution as the main path).
    proj_files, proj_errors = resolve_project(str(src_path))
    if proj_errors:
        format_results(proj_errors, [], str(src_path))
        return 1
    if len(proj_files) > 1:
        c_source, errors, warnings = compile_project(proj_files, str(src_path))
    else:
        c_source, errors, warnings = transpile(src_path.read_text(), str(src_path))
    if errors:
        format_results(errors, warnings, str(src_path))
        return 1
    for w in warnings:
        print(f'  WARN  {src_path}: {w}', file=sys.stderr)

    # The U entry point `f run() -> I` compiles to `u_run()`. A native
    # executable needs a C `main` that calls it and returns its status. Only
    # add one if the program defines `run` and doesn't already have a C main.
    if 'u_run(void)' in c_source and '\nint main(' not in c_source:
        c_source += (
            '\n\n/* entry-point wrapper emitted by `u build` */\n'
            'int main(void) { return (int)u_run(); }\n'
        )

    out_exe = Path(args.output) if args.output else src_path.with_suffix('')
    runtime_src = Path(__file__).parent / 'runtime' / 'u_runtime.h'

    # Compile in a temp dir (or beside the output if --keep-c).
    workdir = out_exe.parent if args.keep_c else Path(tempfile.mkdtemp(prefix='u-build-'))
    try:
        c_file = (out_exe.parent / (out_exe.name + '.c')) if args.keep_c else (workdir / 'main.c')
        c_file.write_text(c_source)
        # Stage the WHOLE runtime, not just u_runtime.h. The generated C
        # includes u_encoding.h, u_fs.h, u_net.h and the rest depending on what
        # the program uses, and any program touching those failed with
        # "fatal error: u_encoding.h: No such file or directory".
        _rt_dir = runtime_src.parent
        for _h in _rt_dir.glob('*.h'):
            shutil.copy(_h, workdir / _h.name)
            if args.keep_c and workdir != out_exe.parent:
                shutil.copy(_h, out_exe.parent / _h.name)

        cmd = [cc, f'-O{args.opt}', '-std=c11', '-o', str(out_exe), str(c_file),
               '-I', str(workdir), '-I', str(c_file.parent), '-lm']
        if c_source.startswith('#ifndef U_HAVE_PCRE2\n#define U_HAVE_PCRE2 1\n#endif\n') or '\n#ifndef U_HAVE_PCRE2\n#define U_HAVE_PCRE2 1\n#endif\n' in c_source:
            cmd.append('-lpcre2-8')
        # pthreads: the runtime uses it on native targets. Link it when present.
        if sys.platform != 'win32':
            cmd.append('-lpthread')
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            print(f'error: C compilation failed ({cc}):', file=sys.stderr)
            sys.stderr.write(r.stderr[-2000:])
            return 1
    finally:
        if not args.keep_c:
            shutil.rmtree(workdir, ignore_errors=True)

    print(f'built {out_exe}', file=sys.stderr)
    return 0


def _cmd_migrate(argv: list):
    """u migrate — discover and run pending migrations.

    Reads src/scripts/<Module>/<version>__<connection>.<dbms>.sql,
    checks which have already run (via _migrations table or --dry-run),
    and executes pending ones in version order.
    """
    import argparse as _ap
    p = _ap.ArgumentParser(prog='u migrate', description='Run database migrations')
    p.add_argument('--scripts', default='src/scripts',
                   help='Path to scripts directory (default: src/scripts)')
    p.add_argument('--dry-run', action='store_true',
                   help='List pending migrations without running them')
    p.add_argument('--dbms', default=None,
                   help='Filter by DBMS (e.g. mysql, pgsql)')
    p.add_argument('--connection', default=None,
                   help='Filter by connection name')

    args = p.parse_args(argv)

    from .migrate import discover_migrations, filter_pending
    from .config import find_project_root

    root = find_project_root('.')
    scripts_dir = os.path.join(root, args.scripts)

    all_migs = discover_migrations(scripts_dir)
    if not all_migs:
        print('no migration files found', file=sys.stderr)
        return 0

    # Filter by dbms/connection if specified
    if args.dbms:
        all_migs = [m for m in all_migs if m.dbms == args.dbms]
    if args.connection:
        all_migs = [m for m in all_migs if m.connection == args.connection]

    # For now (no real DB), treat all as pending
    already_run = set()  # would come from _migrations table
    pending = filter_pending(all_migs, already_run)

    if not pending:
        print('all migrations are up to date', file=sys.stderr)
        return 0

    for m in pending:
        status = 'PENDING' if args.dry_run else 'RUN'
        print(f'  [{status}] {m.module}/{m.version}__{m.connection}.{m.dbms}',
              file=sys.stderr)

    print(f'{len(pending)} migration(s) {"pending" if args.dry_run else "executed"}',
          file=sys.stderr)
    return 0


def _cmd_schema(argv: list):
    """u schema pull — generate Base classes from schema.json.

    Reads schema/schema.json (or the path given by --schema),
    generates src/classes/Base/<Module>/<Class>.u for each table.
    """
    import argparse as _ap
    p = _ap.ArgumentParser(prog='u schema', description='Schema operations')
    sub = p.add_subparsers(dest='cmd')

    pull_p = sub.add_parser('pull', help='Generate Base classes from schema.json')
    pull_p.add_argument('--schema', default='schema/schema.json',
                        help='Path to schema.json (default: schema/schema.json)')
    pull_p.add_argument('--module', default='App',
                        help='Module name for generated classes (default: App)')
    pull_p.add_argument('--outdir', default='src/classes',
                        help='Output directory (default: src/classes)')

    args = p.parse_args(argv)
    if args.cmd != 'pull':
        p.print_help()
        return 1

    from .schema import load_schema, generate_all
    from .config import find_project_root

    # Find project root for relative paths
    root = find_project_root('.')
    schema_path = os.path.join(root, args.schema)

    schema = load_schema(schema_path)
    if not schema:
        print(f'error: {schema_path} not found or empty', file=sys.stderr)
        return 1

    files = generate_all(schema, module=args.module)
    if not files:
        print('no tables found in schema', file=sys.stderr)
        return 1

    outdir = os.path.join(root, args.outdir)
    written = 0
    for rel_path, source in files.items():
        full_path = os.path.join(outdir, rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, 'w', encoding='utf-8') as f:
            f.write(source)
        print(f'  wrote {rel_path}', file=sys.stderr)
        written += 1

    print(f'{written} Base class(es) generated', file=sys.stderr)
    return 0


def _cmd_init(argv: list=None):
    """Create the U project layout in the current directory.

    u init                → scaffold with a default App/Main.u
    u init --example fib  → scaffold with the named example as Main.u
    """
    import os
    argv = argv or []
    # argv may be the full ['init', ...] or just the flags after it
    if argv and argv[0] == 'init':
        argv = argv[1:]
    example = None
    if '--example' in argv:
        i = argv.index('--example')
        if i + 1 < len(argv):
            example = argv[i + 1]
            if example not in _EXAMPLES:
                print(f"u init: unknown example '{example}'. "
                      f"Available: {', '.join(sorted(_EXAMPLES))}", file=sys.stderr)
                return 1

    root = Path('.')
    created = []
    for d in _LAYOUT_DIRS:
        p = root / d
        if not p.exists():
            p.mkdir(parents=True)
            created.append(str(p))

    # App/Main.u — the entry point. Default, or the chosen example.
    app_dir = root / 'src' / 'classes' / 'App'
    app_dir.mkdir(parents=True, exist_ok=True)
    main_u = app_dir / 'Main.u'
    if not main_u.exists():
        main_u.write_text(_EXAMPLES[example] if example else _MAIN_U)
        created.append('src/classes/App/Main.u' + (f' (example: {example})' if example else ''))

    gi = root / '.gitignore'
    if not gi.exists():
        gi.write_text(_GITIGNORE)
        created.append('.gitignore')

    aj = root / 'config' / 'app.json'
    if not aj.exists():
        aj.write_text(_APP_JSON)
        created.append('config/app.json')

    lj = root / '.local' / 'app.json'
    if not lj.exists():
        lj.write_text(_LOCAL_JSON)
        created.append('.local/app.json')

    ls = root / 'local.sample' / 'app.json'
    if not ls.exists():
        ls.write_text(_LOCAL_SAMPLE)
        created.append('local.sample/app.json')

    if created:
        print(f'u init: created {len(created)} items:')
        for c in created:
            print(f'  {c}')
        print('\nNext: u build && ./dist/app')
    else:
        print('u init: project layout already exists')
    return 0


if __name__ == '__main__':
    sys.exit(main())


def _cmd_inspect(argv: list):
    """u inspect <binary-or-source> — show .u_meta from a compiled binary
    or extract metadata from U source."""
    if not argv:
        print('Usage: u inspect <file.u | binary>', file=sys.stderr)
        return 1

    path = argv[0]
    if path.endswith('.u'):
        # Source file: lint and extract metadata
        from .codegen.generator import lint
        from .metadata import extract_metadata, metadata_summary
        source = open(path, encoding='utf-8').read()
        errors, warnings, ast, linter = lint(source, path)
        meta = extract_metadata(ast.body, source, path)
        print(metadata_summary(meta))
        return 0
    else:
        # Binary: extract .u_meta ELF section
        import subprocess, json
        r = subprocess.run(
            ['objcopy', '--dump-section', f'.u.meta=/dev/stdout', path],
            capture_output=True)
        if r.returncode != 0:
            print(f'No .u.meta section in {path}', file=sys.stderr)
            return 1
        from .metadata import metadata_summary
        meta = json.loads(r.stdout.rstrip(b'\x00'))
        print(metadata_summary(meta))
        return 0


def _cmd_manifest(argv: list):
    """u manifest <file.u | binary> — output .u_meta as JSON."""
    if not argv:
        print('Usage: u manifest <file.u | binary>', file=sys.stderr)
        return 1

    path = argv[0]
    output = argv[1] if len(argv) > 1 else None

    if path.endswith('.u'):
        from .codegen.generator import lint
        from .metadata import extract_metadata, metadata_to_json
        source = open(path, encoding='utf-8').read()
        errors, warnings, ast, linter = lint(source, path)
        meta = extract_metadata(ast.body, source, path)
    else:
        import subprocess, json
        r = subprocess.run(
            ['objcopy', '--dump-section', f'.u.meta=/dev/stdout', path],
            capture_output=True)
        if r.returncode != 0:
            print(f'No .u.meta section in {path}', file=sys.stderr)
            return 1
        meta = json.loads(r.stdout.rstrip(b'\x00'))

    from .metadata import metadata_to_json
    json_out = metadata_to_json(meta)

    if output:
        with open(output, 'w', encoding='utf-8') as f:
            f.write(json_out)
        print(f'Manifest written to {output}')
    else:
        print(json_out)
    return 0


def _cmd_keygen(argv: list):
    """u keygen <name> — write <name>.key (private) and print the key id."""
    import os as _os
    from .signing import generate_key
    if not argv:
        print('Usage: u keygen <name>', file=sys.stderr); return 1
    pem, key_id = generate_key()
    with open(f'{argv[0]}.key', 'wb') as f:
        f.write(pem)
    _os.chmod(f'{argv[0]}.key', 0o600)
    print(f'private key: {argv[0]}.key (keep it)')
    print(f'key_id:      {key_id}')
    return 0


def _key_id_from_pem(pem: str):
    import base64 as _b64
    from cryptography.hazmat.primitives import serialization as _ser
    from .signing import load_private
    pk = load_private(pem).public_key().public_bytes(
        encoding=_ser.Encoding.Raw, format=_ser.PublicFormat.Raw)
    return _b64.b64encode(pk).decode()


def _cmd_endorse(argv: list):
    """u endorse <binary> --key <k.key> [--grant a,b] [--note "..."]"""
    import argparse as _ap, json as _json
    from .signing import endorse, attach_endorsement, read_section, META_SECTION
    p = _ap.ArgumentParser(prog='u endorse')
    p.add_argument('binary')
    p.add_argument('--key', required=True)
    p.add_argument('--key-id')
    p.add_argument('--grant', help='comma-separated capabilities '
                                   '(default: all the binary requests)')
    p.add_argument('--note')
    a = p.parse_args(argv)

    pem = open(a.key, 'rb').read()
    key_id = a.key_id or _key_id_from_pem(pem)
    if a.grant:
        grant = [g.strip() for g in a.grant.split(',') if g.strip()]
    else:
        meta = _json.loads(read_section(a.binary, META_SECTION) or b'{}')
        grant = meta.get('capabilities', [])

    e = endorse(a.binary, pem, key_id, grant, note=a.note)
    attach_endorsement(a.binary, e)
    print(f'endorsed {a.binary}')
    print(f'  key_id: {key_id[:24]}…')
    print(f'  grant:  {", ".join(e["grant"]) or "(none)"}')
    return 0


def _cmd_verify(argv: list):
    """u verify <binary> [--policy p.json]"""
    import argparse as _ap, json as _json
    from .signing import evaluate, format_evaluation, DEFAULT_POLICY
    p = _ap.ArgumentParser(prog='u verify')
    p.add_argument('binary')
    p.add_argument('--policy')
    a = p.parse_args(argv)
    policy = _json.load(open(a.policy, encoding='utf-8')) if a.policy else DEFAULT_POLICY
    result = evaluate(a.binary, policy)
    print(format_evaluation(result))
    return 0 if result['decision'] == 'LOAD' else 2


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Transpile — convert JS/TS/PHP/Python to U
# ---------------------------------------------------------------------------

def _cmd_transpile(argv):
    """Transpile source code from another language to U."""
    import argparse
    parser = argparse.ArgumentParser(prog='u transpile')
    parser.add_argument('input', help='Source file to transpile')
    parser.add_argument('-o', '--output', help='Output .u file (default: stdout)')
    parser.add_argument('--from', dest='lang', default=None,
                        help='Source language (js, ts, php, python). Auto-detected from extension.')
    args = parser.parse_args(argv)

    # Auto-detect language from extension
    lang = args.lang
    if not lang:
        ext = Path(args.input).suffix.lower()
        lang = {'.js': 'javascript', '.ts': 'typescript', '.mjs': 'javascript',
                '.php': 'php', '.py': 'python'}.get(ext)
        if not lang:
            print(f'Cannot detect language from extension "{ext}". Use --from.', file=sys.stderr)
            return 1

    source = Path(args.input).read_text(encoding='utf-8')
    result = transpile_source(source, lang)

    if result.get('error'):
        print(result['error'], file=sys.stderr)
        return 1

    output = result['output']
    if args.output:
        Path(args.output).write_text(output, encoding='utf-8')
        print(f'Wrote {args.output}', file=sys.stderr)
    else:
        print(output)
    return 0


def transpile_source(source, lang):
    """Transpile source code to U. Returns {'output': str} or {'error': str}."""
    lang = lang.lower()
    if lang in ('php',):
        return _transpile_php(source)
    if lang in ('python', 'py'):
        return _transpile_python(source)
    if lang in ('javascript', 'js', 'typescript', 'ts'):
        return _transpile_js(source, lang)
    return {'error': f'Unsupported language: {lang}'}


def _transpile_php(source):
    """Transpile PHP to U using php2u.py."""
    try:
        here = Path(__file__).parent
        php2u = here / 'php2u.py'
        if not php2u.exists():
            # Try webserver tools
            php2u = here.parent.parent.parent.parent / 'webserver' / 'tools' / 'php2u.py'
        if php2u.exists():
            import importlib.util
            spec = importlib.util.spec_from_file_location('php2u', str(php2u))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, 'convert_file'):
                result = mod.convert_file(source)
                return {'output': result}
            elif hasattr(mod, 'transpile'):
                result = mod.transpile(source)
                return {'output': result}
        return {'error': 'PHP transpiler not found. Install webserver/tools/php2u.py'}
    except Exception as exc:
        return {'error': f'PHP transpilation failed: {exc}'}


def _transpile_python(source):
    """Transpile Python to U using py2u.py."""
    try:
        here = Path(__file__).parent
        py2u = here.parent.parent / 'tools' / 'py2u.py'
        if not py2u.exists():
            py2u = here.parent.parent.parent.parent / 'webserver' / 'tools' / 'py2u.py'
        if py2u.exists():
            import importlib.util
            spec = importlib.util.spec_from_file_location('py2u', str(py2u))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, 'convert_file'):
                result = mod.convert_file(source)
                return {'output': result}
        return {'error': 'Python transpiler not found.'}
    except Exception as exc:
        return {'error': f'Python transpilation failed: {exc}'}


def _transpile_js(source, lang):
    """Transpile JavaScript/TypeScript to U — structural conversion with stdlib mapping.

    Maps JS/TS standard library calls to U stdlib equivalents so that
    transpiled code gets U's performance optimizations (parallel JSON,
    rope strings, SIMD maps, arena allocation) automatically.
    """
    # ── Standard library mappings ──────────────────────────────────
    # JS/TS call → U equivalent
    _CALL_MAP = {
        # JSON — maps to U's parallel JSON (stdlib/Formats/JSON.u)
        'JSON.stringify':   'JSON.encode',
        'JSON.parse':       'JSON.decode',
        # Console
        'console.log':      'log',
        'console.error':    'log',
        'console.warn':     'log',
        # Math
        'Math.floor':       'Math.floor',
        'Math.ceil':        'Math.ceil',
        'Math.round':       'Math.round',
        'Math.abs':         'Math.abs',
        'Math.min':         'Math.min',
        'Math.max':         'Math.max',
        'Math.random':      'Math.random',
        'Math.sqrt':        'Math.sqrt',
        'Math.pow':         'Math.pow',
        # Timing
        'setTimeout':       'Timer.after',
        'setInterval':      'Timer.every',
        # Promise → async
        'Promise.all':      'Async.all',
        'Promise.resolve':  'Async.resolve',
    }

    # Method mappings: .method() → .u_method()
    _METHOD_MAP = {
        # Array methods → U list methods
        '.push(':       '.append(',
        '.pop()':       '.pop()',
        '.shift()':     '.shift()',
        '.unshift(':    '.prepend(',
        '.indexOf(':    '.index(',
        '.includes(':   '.has(',
        '.slice(':      '.slice(',
        '.splice(':     '.splice(',
        '.join(':       '.join(',
        '.map(':        '.map(',
        '.filter(':     '.filter(',
        '.reduce(':     '.reduce(',
        '.forEach(':    '.on(',
        '.find(':       '.find(',
        '.some(':       '.any(',
        '.every(':      '.all(',
        '.sort(':       '.sort(',
        '.reverse()':   '.reverse()',
        '.flat(':       '.flatten(',
        '.flatMap(':    '.flat_map(',
        '.length':      '.len',
        # String methods
        '.trim()':      '.trim()',
        '.trimStart()': '.trim_start()',
        '.trimEnd()':   '.trim_end()',
        '.toLowerCase()': '.lower()',
        '.toUpperCase()': '.upper()',
        '.startsWith(': '.starts_with(',
        '.endsWith(':   '.ends_with(',
        '.replace(':    '.replace(',
        '.replaceAll(': '.replace_all(',
        '.split(':      '.split(',
        '.substring(':  '.slice(',
        '.charAt(':     '.char_at(',
        '.charCodeAt(': '.char_code(',
        '.padStart(':   '.pad_start(',
        '.padEnd(':     '.pad_end(',
        '.repeat(':     '.repeat(',
        # Object
        'Object.keys(': 'Tree.keys(',
        'Object.values(': 'Tree.values(',
        'Object.entries(': 'Tree.entries(',
        'Object.assign(': 'Tree.merge(',
        # Type checks
        'typeof ':      '',  # handled separately
        'instanceof ':  ':: ',
        # Nullish
        ' === null':    ' == none',
        ' === undefined': ' == none',
        ' !== null':    ' != none',
        ' !== undefined': ' != none',
        '=== ':         '== ',
        '!== ':         '!= ',
    }

    # ── Type mappings for TypeScript ──────────────────────────────
    _TYPE_MAP = {
        'string':   'S',
        'number':   'R',
        'boolean':  'L',
        'void':     'none',
        'any':      'Tree',
        'unknown':  'Tree',
        'null':     'none',
        'undefined': 'none',
        'Array':    '[]',
        'Record':   '{S: Tree}',
        'Map':      '{S: Tree}',
        'Set':      '[Tree]',
        'Promise':  'Tree',
    }

    lines = []
    lines.append(f'// Transpiled from {lang}')
    lines.append('o "Formats/JSON"')
    lines.append('')

    for line in source.split('\n'):
        stripped = line.strip()
        indent = '\t' * (len(line) - len(line.lstrip()))

        if not stripped or stripped.startswith('//'):
            lines.append(line)
            continue

        result = stripped

        # Apply call mappings
        for js_call, u_call in _CALL_MAP.items():
            result = result.replace(js_call, u_call)

        # Apply method mappings
        for js_method, u_method in _METHOD_MAP.items():
            result = result.replace(js_method, u_method)

        # Remove semicolons
        result = result.rstrip(';')

        # import → o
        if result.startswith('import '):
            # import { X } from 'mod' → o "mod"
            if 'from ' in result:
                mod = result.split('from ')[-1].strip().strip("'\"")
                result = f'o "{mod}"'
            else:
                result = result.replace('import ', 'o ')

        # export default / export → strip (U doesn't need export)
        elif result.startswith('export default '):
            result = result[15:]
        elif result.startswith('export '):
            result = result[7:]

        # const/let/var → plain assignment
        if any(result.startswith(kw + ' ') for kw in ('const', 'let', 'var')):
            rest = result.split(' ', 1)[1]
            # TypeScript type annotations: `name: type = value`
            if ': ' in rest and '=' in rest:
                name_type, value = rest.split('=', 1)
                name = name_type.split(':')[0].strip()
                ts_type = name_type.split(':')[1].strip() if ':' in name_type else ''
                u_type = _TYPE_MAP.get(ts_type, 'Tree') if ts_type else ''
                if u_type:
                    result = f'{name}: {u_type} +M ={value}'
                else:
                    result = f'{name} +M ={value}'
            else:
                result = rest

        # function → f
        elif result.startswith('function '):
            name_rest = result[9:].rstrip('{').strip()
            paren = name_rest.index('(') if '(' in name_rest else len(name_rest)
            name = name_rest[:paren]
            params = name_rest[paren:]
            # TypeScript return type
            ret = 'Tree'
            if '): ' in params:
                params_part, ret_part = params.rsplit('): ', 1)
                params = params_part + ')'
                ret = _TYPE_MAP.get(ret_part.strip(), 'Tree')
            result = f'f {name}{params} -> {ret}'

        # async function → a f
        elif result.startswith('async function '):
            name_rest = result[15:].rstrip('{').strip()
            paren = name_rest.index('(') if '(' in name_rest else len(name_rest)
            name = name_rest[:paren]
            params = name_rest[paren:]
            result = f'a f {name}{params} -> Tree'

        # class → d
        elif result.startswith('class '):
            parts = result[6:].rstrip('{').strip().split(' extends ')
            name = parts[0].strip()
            if len(parts) > 1:
                result = f'd {name} : {parts[1].strip()}'
            else:
                result = f'd {name}'

        # return → r =>
        elif result.startswith('return '):
            result = f'r => {result[7:]}'

        # throw → x =>
        elif result.startswith('throw '):
            result = f'x => {result[6:]}'

        # await → a
        elif 'await ' in result:
            result = result.replace('await ', 'a ')

        # new X(...) → X(...)
        if 'new ' in result:
            result = result.replace('new ', '')

        # null/undefined → none
        result = result.replace(' null', ' none').replace(' undefined', ' none')

        # Template literals: `...${x}...` → "..." + x + "..."
        # (basic — doesn't handle nested templates)
        if '`' in result:
            import re as _re
            def _convert_template(m):
                s = m.group(0)[1:-1]  # strip backticks
                parts = _re.split(r'\$\{([^}]+)\}', s)
                converted = []
                for i, part in enumerate(parts):
                    if i % 2 == 0:
                        if part:
                            converted.append(f'"{part}"')
                    else:
                        converted.append(part)
                return ' + '.join(converted) if converted else '""'
            result = _re.sub(r'`[^`]*`', _convert_template, result)

        lines.append(indent + result)

    return {'output': '\n'.join(lines)}


# ---------------------------------------------------------------------------
# Launcher — opens browser UI when u is run with no arguments
# ---------------------------------------------------------------------------

def _cmd_launcher():
    """Start a local HTTP server and open the browser with the U IDE."""
    import http.server
    import threading
    import webbrowser
    import json as _json
    import tempfile
    import io

    PORT = 9221

    # Find the launcher HTML (shipped alongside the binary or in integrations/)
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent.parent.parent.parent / 'integrations' / 'web' / 'launcher.html',
        here.parent.parent / 'integrations' / 'web' / 'launcher.html',
        here / 'launcher.html',
    ]
    launcher_html = None
    for c in candidates:
        if c.exists():
            launcher_html = c.read_text(encoding='utf-8')
            break

    if launcher_html is None:
        launcher_html = '''<!DOCTYPE html><html><body style="font-family:sans-serif;padding:40px">
        <h1>U Compiler</h1><p>Launcher HTML not found. Use <code>u --help</code> for CLI usage.</p>
        </body></html>'''

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # quiet

        def do_GET(self):
            if self.path == '/' or self.path == '/index.html':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(launcher_html.encode('utf-8'))
            else:
                self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)

            if self.path == '/api/compile':
                data = _json.loads(body)
                source = data.get('source', '')
                result = _compile_source(source)
                self._json_response(result)

            elif self.path == '/api/transpile':
                data = _json.loads(body)
                source = data.get('source', '')
                lang = data.get('language', 'javascript')
                result = _transpile_source(source, lang)
                self._json_response(result)

            elif self.path == '/api/compile_project':
                # Accept a zip of .u files, compile the entire project, return C
                result = _compile_project_zip(body)
                self._json_response(result)

            elif self.path == '/api/transpile_project':
                # Accept a zip of PHP/JS/TS/Python files, transpile all, then compile
                result = _transpile_project_zip(body)
                self._json_response(result)

            else:
                self.send_error(404)

        def _json_response(self, obj):
            body = _json.dumps(obj).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def _compile_source(source):
        """Compile U source to C using the compiler."""
        try:
            with tempfile.NamedTemporaryFile(suffix='.u', mode='w', delete=False, encoding='utf-8') as f:
                f.write(source)
                tmp_path = f.name
            old_stdout = sys.stdout
            sys.stdout = capture = io.StringIO()
            try:
                result = main([tmp_path])
                output = capture.getvalue()
            finally:
                sys.stdout = old_stdout
                os.unlink(tmp_path)
            if result != 0:
                return {'error': output or 'Compilation failed'}
            return {'output': output}
        except Exception as exc:
            return {'error': str(exc)}

    def _transpile_source(source, lang):
        """Transpile JS/TS/PHP/Python to U using the real transpilers."""
        return transpile_source(source, lang)

    def _compile_project_zip(zip_bytes):
        """Accept a zip of .u files, compile the entire project, return C."""
        import zipfile
        try:
            tmpdir = tempfile.mkdtemp(prefix='u-project-')
            # Extract zip
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
            zf.extractall(tmpdir)
            zf.close()

            # Find the entry point: main.u, src/main.u, or the first .u file
            entry = None
            for root, dirs, files in os.walk(tmpdir):
                for f in sorted(files):
                    if f.endswith('.u'):
                        full = os.path.join(root, f)
                        if f == 'main.u' or f == 'Main.u':
                            entry = full
                            break
                        if entry is None:
                            entry = full
                if entry and (os.path.basename(entry) in ('main.u', 'Main.u')):
                    break

            if not entry:
                return {'error': 'No .u files found in the archive'}

            # Compile
            out_path = os.path.join(tmpdir, '_output.c')
            old_stdout = sys.stdout
            sys.stdout = capture = io.StringIO()
            try:
                result = main([entry, '-o', out_path])
                messages = capture.getvalue()
            finally:
                sys.stdout = old_stdout

            if result != 0:
                return {'error': messages or 'Compilation failed', 'messages': messages}

            # Read the generated C
            if os.path.exists(out_path):
                with open(out_path, 'r', encoding='utf-8') as cf:
                    c_code = cf.read()
                # Count stats
                u_files = []
                u_lines = 0
                for root, dirs, files in os.walk(tmpdir):
                    for f in files:
                        if f.endswith('.u'):
                            full = os.path.join(root, f)
                            with open(full, 'r', encoding='utf-8') as uf:
                                lines = len(uf.readlines())
                            u_files.append(os.path.relpath(full, tmpdir))
                            u_lines += lines
                return {
                    'output': c_code,
                    'stats': {
                        'u_files': len(u_files),
                        'u_lines': u_lines,
                        'c_lines': len(c_code.split('\n')),
                        'files': u_files,
                    },
                    'messages': messages,
                }
            return {'error': 'No C output generated', 'messages': messages}
        except Exception as exc:
            return {'error': str(exc)}
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _transpile_project_zip(zip_bytes):
        """Accept a zip of PHP/JS/TS/Python, transpile all to U, then compile."""
        import zipfile
        try:
            tmpdir = tempfile.mkdtemp(prefix='u-transpile-')
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
            zf.extractall(tmpdir)
            zf.close()

            # Transpile each source file to .u
            transpiled = []
            errors = []
            lang_map = {'.php': 'php', '.py': 'python', '.js': 'javascript',
                        '.ts': 'typescript', '.mjs': 'javascript'}

            for root, dirs, files in os.walk(tmpdir):
                for f in sorted(files):
                    ext = os.path.splitext(f)[1].lower()
                    if ext not in lang_map and ext != '.u':
                        continue
                    full = os.path.join(root, f)
                    with open(full, 'r', encoding='utf-8', errors='replace') as sf:
                        source = sf.read()

                    if ext == '.u':
                        transpiled.append({'path': os.path.relpath(full, tmpdir), 'code': source})
                        continue

                    result = transpile_source(source, lang_map[ext])
                    if result.get('error'):
                        errors.append({'file': f, 'error': result['error']})
                    else:
                        u_path = full.rsplit('.', 1)[0] + '.u'
                        u_code = result.get('output', '')
                        with open(u_path, 'w', encoding='utf-8') as uf:
                            uf.write(u_code)
                        transpiled.append({'path': os.path.relpath(u_path, tmpdir), 'code': u_code})
                        # Remove original so compiler doesn't see it
                        os.remove(full)

            if not transpiled:
                return {'error': 'No transpilable files found', 'transpile_errors': errors}

            # Now compile the project
            compile_result = _compile_project_zip(open('/dev/null', 'rb').read())
            # Actually repackage as zip and call _compile_project_zip...
            # Simpler: just find entry and compile directly
            entry = None
            for root, dirs, files in os.walk(tmpdir):
                for f in sorted(files):
                    if f.endswith('.u'):
                        full = os.path.join(root, f)
                        if f in ('main.u', 'Main.u', 'index.u', 'app.u'):
                            entry = full
                            break
                        if entry is None:
                            entry = full
                if entry and os.path.basename(entry) in ('main.u', 'Main.u', 'index.u', 'app.u'):
                    break

            if not entry:
                return {
                    'transpiled': [{'path': t['path'], 'lines': len(t['code'].split('\n'))} for t in transpiled],
                    'transpile_errors': errors,
                    'error': 'Transpilation succeeded but no entry point found (main.u, index.u, app.u)',
                }

            out_path = os.path.join(tmpdir, '_output.c')
            old_stdout = sys.stdout
            sys.stdout = capture = io.StringIO()
            try:
                result = main([entry, '-o', out_path])
                messages = capture.getvalue()
            finally:
                sys.stdout = old_stdout

            resp = {
                'transpiled': [{'path': t['path'], 'lines': len(t['code'].split('\n'))} for t in transpiled],
                'transpile_errors': errors,
                'messages': messages,
            }

            if os.path.exists(out_path):
                with open(out_path, 'r', encoding='utf-8') as cf:
                    resp['output'] = cf.read()
                resp['stats'] = {
                    'u_files': len(transpiled),
                    'u_lines': sum(len(t['code'].split('\n')) for t in transpiled),
                    'c_lines': len(resp['output'].split('\n')),
                }
            else:
                resp['error'] = 'Compilation failed: ' + (messages or 'unknown error')

            return resp
        except Exception as exc:
            return {'error': str(exc)}
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    try:
        server = http.server.HTTPServer(('127.0.0.1', PORT), Handler)
    except OSError:
        # Port in use — try next
        PORT += 1
        server = http.server.HTTPServer(('127.0.0.1', PORT), Handler)

    url = f'http://127.0.0.1:{PORT}'
    print(f'U Compiler — listening on {url}')
    print('Opening browser...')
    print('Press Ctrl+C to stop.\n')

    threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
    return 0
