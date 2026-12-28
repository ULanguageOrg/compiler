"""
u analyze — wave-based cross-language analysis using the U compiler as oracle.

Each wave: transpile → compile → collect errors → refine annotations → repeat.
Converges when error set stabilizes. Remaining errors are real issues.
"""

import os
import sys
import re
import json
import tempfile
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional
from enum import Enum


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Category(Enum):
    TYPE_ERROR = "type-error"
    NULL_SAFETY = "null-safety"
    CAPABILITY = "capability"
    POLYMORPHISM = "polymorphism"
    UNDEFINED = "undefined"
    SYNTAX = "syntax"
    MUTATION = "mutation"
    DEAD_CODE = "dead-code"
    COMPLEXITY = "complexity"
    SECURITY = "security"
    TYPE_NARROWING = "type-narrowing"


@dataclass
class SourceLoc:
    file: str
    line: int
    col: int = 0

    def __str__(self):
        return f"{self.file}:{self.line}"


@dataclass
class Annotation:
    """A type or capability annotation refined by a wave."""
    target: str         # function or parameter name (e.g. "process.data", "process.__return__")
    old_type: str       # what it was (e.g. "Tree")
    new_type: str       # what we inferred (e.g. "S")
    confidence: str     # "high", "medium", "low"
    reason: str         # why we inferred this
    wave: int           # which wave discovered this
    source: SourceLoc   # location in original source


@dataclass
class Diagnostic:
    """A real issue found in the source code."""
    severity: Severity
    category: Category
    message: str
    source: SourceLoc
    suggestion: Optional[str] = None
    wave: int = 0
    confidence: str = "high"


@dataclass
class PatchHunk:
    """A suggested fix as a unified diff hunk."""
    file: str
    old_start: int
    old_lines: list
    new_lines: list
    wave: int
    reason: str
    confidence: str


@dataclass
class WaveResult:
    """Result of a single wave."""
    wave_num: int
    errors: list            # raw compiler errors
    annotations: list       # new annotations discovered
    diagnostics: list       # real issues found
    refined_count: int      # how many types were refined
    remaining_errors: int   # errors left after this wave


class WaveAnalyzer:
    """The wave engine: transpile → compile → annotate → repeat."""

    def __init__(self, source_file, lang=None, verbose=False, max_waves=8):
        self.source_file = os.path.abspath(source_file)
        self.lang = lang or self._detect_lang(source_file)
        self.verbose = verbose
        self.max_waves = max_waves

        self.source_lines = []
        self.annotations = {}       # target → Annotation
        self.all_diagnostics = []
        self._seen_diagnostics = set()  # (source_line, category_key) for cross-wave dedup
        self.all_patches = []
        self.wave_results = []

        # Type refinement state
        self.func_params = {}       # func_name → {param_name: type}
        self.func_returns = {}      # func_name → type
        self.call_sites = {}        # func_name → [{arg_types: [...], line: N}]

        with open(self.source_file) as fh:
            self.source_lines = fh.readlines()
            self.source_text = ''.join(self.source_lines)

    def _detect_lang(self, path):
        ext = os.path.splitext(path)[1].lower()
        return {
            '.py': 'python', '.php': 'php',
            '.js': 'javascript', '.ts': 'typescript',
            '.jsx': 'javascript', '.tsx': 'typescript',
        }.get(ext, 'python')

    def run(self):
        """Run wave analysis until convergence."""
        prev_error_set = set()

        for wave_num in range(1, self.max_waves + 1):
            if self.verbose:
                print(f"\n{'='*60}")
                print(f"  Wave {wave_num}")
                print(f"{'='*60}")

            result = self._run_wave(wave_num)
            self.wave_results.append(result)

            if self.verbose:
                print(f"  Errors: {len(result.errors)}, "
                      f"Refined: {result.refined_count}, "
                      f"Remaining: {result.remaining_errors}")

            # Check convergence: same errors as last wave
            curr_error_set = {(e.get('line', 0), e.get('msg', '')) for e in result.errors}
            if curr_error_set == prev_error_set:
                if self.verbose:
                    print(f"\n  Converged after {wave_num} waves.")
                break

            # No errors left
            if result.remaining_errors == 0:
                if self.verbose:
                    print(f"\n  Clean compile after {wave_num} waves.")
                break

            prev_error_set = curr_error_set

        # Run structural analysis on the final transpiled U code
        self._run_structural_analysis()

        # Generate source-mapped patches from accumulated annotations + structural findings
        self._generate_patches()

        return AnalysisReport(
            source_file=self.source_file,
            lang=self.lang,
            waves=len(self.wave_results),
            diagnostics=self.all_diagnostics,
            patches=self.all_patches,
            annotations=list(self.annotations.values()),
            wave_results=self.wave_results,
        )

    def _run_structural_analysis(self):
        """Run all structural analysis passes on the final transpiled U code."""
        from .u_ast_analyzer import UCodeParser, AnalysisPasses

        # Get the final transpiled code
        u_code = self._transpile(len(self.wave_results) + 1)

        if self.verbose:
            print(f"\n  Running structural analysis (7 passes)...")

        parser = UCodeParser(u_code, self.source_file, self.source_lines)
        parser.parse()

        passes = AnalysisPasses(parser)
        struct_diags, struct_patches = passes.run_all()

        if self.verbose:
            print(f"  Functions parsed: {len(parser.functions)}")
            print(f"  Call graph edges: {sum(len(v) for v in parser.call_graph.values())}")
            print(f"  Structural diagnostics: {len(struct_diags)}")

        # Merge structural diagnostics (dedup against existing)
        for diag in struct_diags:
            key = (diag.get('source_line', 0), diag.get('category', ''), diag.get('message', '')[:60])
            if key not in self._seen_diagnostics:
                self._seen_diagnostics.add(key)
                from .analyze import Diagnostic, Severity, Category
                sev_map = {'error': Severity.ERROR, 'warning': Severity.WARNING, 'info': Severity.INFO}
                cat_map = {
                    'capability': Category.CAPABILITY, 'null-safety': Category.NULL_SAFETY,
                    'type-narrowing': Category.TYPE_NARROWING, 'polymorphism': Category.POLYMORPHISM,
                    'mutation': Category.MUTATION, 'dead-code': Category.DEAD_CODE,
                    'complexity': Category.COMPLEXITY, 'security': Category.SECURITY,
                    'type-error': Category.TYPE_ERROR,
                }
                self.all_diagnostics.append(Diagnostic(
                    severity=sev_map.get(diag.get('severity', 'info'), Severity.INFO),
                    category=cat_map.get(diag.get('category', ''), Category.SYNTAX),
                    message=diag['message'],
                    source=SourceLoc(self.source_file, diag.get('source_line', 0)),
                    suggestion=diag.get('suggestion'),
                    confidence=diag.get('confidence', 'medium'),
                ))

        # Merge structural patches
        for sp in struct_patches:
            self.all_patches.append(sp)

    def _run_wave(self, wave_num):
        """Execute one wave: transpile → compile → analyze errors → refine."""
        tmpdir = tempfile.mkdtemp(prefix=f'u-wave-{wave_num}-')
        try:
            # Step 1: Transpile with current annotations
            u_code = self._transpile(wave_num)
            u_path = os.path.join(tmpdir, 'analyzed.u')
            c_path = os.path.join(tmpdir, 'analyzed.c')

            with open(u_path, 'w') as fh:
                fh.write(u_code)

            if self.verbose:
                lines = u_code.count('\n') + 1
                print(f"  Transpiled: {lines} lines U")

            # Step 2: Compile — capture errors
            errors = self._compile(u_path, c_path)

            if self.verbose:
                print(f"  Compiler: {len(errors)} error(s)")

            # Step 3: Analyze errors → refine annotations
            new_annotations = self._analyze_errors(errors, u_code, wave_num)

            # Step 4: Classify remaining errors as diagnostics (dedup across waves)
            diagnostics = self._classify_remaining(errors, u_code, wave_num)
            for diag in diagnostics:
                key = (diag.source.line, diag.category.value, diag.message[:60])
                if key not in self._seen_diagnostics:
                    self._seen_diagnostics.add(key)
                    self.all_diagnostics.append(diag)

            remaining = len(errors) - len(new_annotations)

            return WaveResult(
                wave_num=wave_num,
                errors=errors,
                annotations=new_annotations,
                diagnostics=diagnostics,
                refined_count=len(new_annotations),
                remaining_errors=max(0, remaining),
            )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _transpile(self, wave_num):
        """Transpile source to U, applying accumulated annotations."""
        if self.lang == 'python':
            return self._transpile_python(wave_num)
        elif self.lang == 'php':
            return self._transpile_php(wave_num)
        elif self.lang in ('javascript', 'typescript'):
            return self._transpile_js(wave_num)
        else:
            raise ValueError(f"Unsupported language: {self.lang}")

    def _transpile_python(self, wave_num):
        """Transpile Python using our JS-based transpiler via Node, then apply annotations."""
        result = subprocess.run(
            ['node', '-e', f'''
            const {{ convertPython }} = require('/tmp/overlay6/site/assets/transpilers/py-to-u.js');
            const fs = require('fs');
            const src = fs.readFileSync({json.dumps(self.source_file)}, 'utf8');
            const result = convertPython(src);
            const output = {{ code: result.code, messages: result.messages }};
            process.stdout.write(JSON.stringify(output));
            '''],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise RuntimeError(f"Transpiler failed: {result.stderr}")

        data = json.loads(result.stdout)
        u_code = data['code']

        # Strip stdlib imports — the standalone compiler can't resolve them.
        # Tree is a built-in at the C level (u_tree.h). JSON etc. are stubs.
        u_code = self._strip_stdlib_imports(u_code)

        # Apply accumulated annotations (replace Tree with refined types)
        for target, ann in self.annotations.items():
            u_code = self._apply_annotation(u_code, ann)

        # Add source-map comments
        u_code = self._add_source_map(u_code)

        return u_code

    def _transpile_php(self, wave_num):
        """Transpile PHP using our JS-based transpiler."""
        result = subprocess.run(
            ['node', '-e', f'''
            const {{ convertPHP }} = require('/tmp/overlay6/site/assets/transpilers/php-to-u.js');
            const fs = require('fs');
            const src = fs.readFileSync({json.dumps(self.source_file)}, 'utf8');
            const result = convertPHP(src);
            process.stdout.write(JSON.stringify({{ code: result.code, messages: result.messages }}));
            '''],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise RuntimeError(f"PHP transpiler failed: {result.stderr}")
        data = json.loads(result.stdout)
        u_code = self._strip_stdlib_imports(data['code'])
        for target, ann in self.annotations.items():
            u_code = self._apply_annotation(u_code, ann)
        u_code = self._add_source_map(u_code)
        return u_code

    def _transpile_js(self, wave_num):
        """Transpile JS/TS using our JS-based transpiler."""
        lang_func = 'convertJS' if self.lang == 'javascript' else 'convertTS'
        result = subprocess.run(
            ['node', '-e', f'''
            const {{ {lang_func} }} = require('/tmp/overlay6/site/assets/transpilers/js-to-u.js');
            const fs = require('fs');
            const src = fs.readFileSync({json.dumps(self.source_file)}, 'utf8');
            const result = {lang_func}(src);
            process.stdout.write(JSON.stringify({{ code: result.code, messages: result.messages }}));
            '''],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise RuntimeError(f"JS transpiler failed: {result.stderr}")
        data = json.loads(result.stdout)
        u_code = self._strip_stdlib_imports(data['code'])
        for target, ann in self.annotations.items():
            u_code = self._apply_annotation(u_code, ann)
        u_code = self._add_source_map(u_code)
        return u_code

    def _strip_stdlib_imports(self, u_code):
        """Remove o \"...\" import lines — standalone compiler can't resolve stdlib packages."""
        lines = u_code.split('\n')
        result = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('o "') or stripped.startswith("o '"):
                # Keep as comment so source map isn't disrupted
                result.append('// ' + stripped)
            else:
                result.append(line)
        return '\n'.join(result)

    def _apply_annotation(self, u_code, ann):
        """Replace a Tree type with a refined type in U code."""
        lines = u_code.split('\n')
        new_lines = []
        for line in lines:
            if ann.target.endswith('.__return__'):
                # Refine return type: f func(...) -> Tree  →  f func(...) -> S
                func_name = ann.target.rsplit('.', 1)[0]
                pattern = rf'(f\S*\s+{re.escape(func_name)}\(.*\)\s*->\s*){re.escape(ann.old_type)}'
                line = re.sub(pattern, rf'\g<1>{ann.new_type}', line)
            else:
                # Refine parameter type: param: Tree  →  param: S
                parts = ann.target.rsplit('.', 1)
                if len(parts) == 2:
                    param_name = parts[1]
                    pattern = rf'({re.escape(param_name)}:\s*){re.escape(ann.old_type)}'
                    line = re.sub(pattern, rf'\g<1>{ann.new_type}', line)
            new_lines.append(line)
        return '\n'.join(new_lines)

    def _add_source_map(self, u_code):
        """Add source-map comments linking U lines to original source lines."""
        # Simple heuristic: match function names
        lines = u_code.split('\n')
        result = []
        for line in lines:
            match = re.match(r'^f\S*\s+(\w+)\s*\(', line)
            if match:
                func_name = match.group(1)
                src_line = self._find_func_in_source(func_name)
                if src_line:
                    result.append(f'// @source: {os.path.basename(self.source_file)}:{src_line}')
            result.append(line)
        return '\n'.join(result)

    def _find_func_in_source(self, func_name):
        """Find which line a function is defined in the original source."""
        for idx, line in enumerate(self.source_lines, 1):
            if self.lang == 'python' and re.search(rf'def\s+{re.escape(func_name)}\s*\(', line):
                return idx
            elif self.lang == 'php' and re.search(rf'function\s+{re.escape(func_name)}\s*\(', line):
                return idx
            elif self.lang in ('javascript', 'typescript') and re.search(
                    rf'(?:function|const|let|var)\s+{re.escape(func_name)}\s*[\(=]', line):
                return idx
        return None

    def _compile(self, u_path, c_path):
        """Compile U → C and collect errors."""
        try:
            compiler_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            result = subprocess.run(
                [sys.executable, '-I', '-c', f'''
import sys, os, io
sys.path.insert(0, {repr(compiler_dir)})
os.environ["U_SOURCE_DIR"] = {repr(os.path.dirname(os.path.dirname(compiler_dir)))}
from u2c.cli import main
sys.argv = ["u", {repr(u_path)}, "-o", {repr(c_path)}]
old_stdout = sys.stdout
sys.stdout = capture = io.StringIO()
try:
    rc = main()
finally:
    sys.stdout = old_stdout
    output = capture.getvalue()
print(output)
sys.exit(rc)
'''],
                capture_output=True, text=True, timeout=60
            )

            errors = []
            for line in (result.stdout + result.stderr).split('\n'):
                line = line.strip()
                if not line:
                    continue
                # Parse: FAIL  file.u: Line N: message
                fail_match = re.match(r'FAIL\s+\S+:\s*Line\s+(\d+):\s*(.*)', line)
                if fail_match:
                    errors.append({
                        'line': int(fail_match.group(1)),
                        'msg': fail_match.group(2),
                        'type': 'error',
                    })
                    continue
                # Parse: WARN  file.u: Line N: message
                warn_match = re.match(r'WARN\s+\S+:\s*Line\s+(\d+):\s*(.*)', line)
                if warn_match:
                    errors.append({
                        'line': int(warn_match.group(1)),
                        'msg': warn_match.group(2),
                        'type': 'warning',
                    })
            return errors

        except subprocess.TimeoutExpired:
            return [{'line': 0, 'msg': 'Compiler timed out', 'type': 'error'}]
        except Exception as ex:
            return [{'line': 0, 'msg': str(ex), 'type': 'error'}]

    def _analyze_errors(self, errors, u_code, wave_num):
        """Analyze compiler errors and produce type annotations."""
        new_annotations = []
        u_lines = u_code.split('\n')

        for err in errors:
            line_num = err.get('line', 0)
            msg = err.get('msg', '')

            # Pattern: "binary + not defined for ..." → type refinement
            if 'not defined' in msg or 'invalid operands' in msg:
                ann = self._infer_from_operator_error(u_lines, line_num, msg, wave_num)
                if ann:
                    new_annotations.append(ann)

            # Pattern: single-letter identifier
            if 'single letter' in msg:
                # This is a U language rule, not a type error — skip
                continue

            # Pattern: ".method() not defined on Tree"
            if 'not defined' in msg and 'Tree' in msg:
                ann = self._infer_from_method_error(u_lines, line_num, msg, wave_num)
                if ann:
                    new_annotations.append(ann)

            # Pattern: "'param' expects T, got U" at call site (type mismatch)
            type_mismatch = re.match(r"'(\w+)'\s+expects\s+(\w+),\s+got\s+(\w+)", msg)
            if type_mismatch:
                param, expected_type, actual_type = type_mismatch.groups()
                # Only treat as refinable if the types are real U types
                valid_types = {'I', 'S', 'R', 'L', 'B', 'Tree', 'none'}
                if expected_type in valid_types and actual_type in valid_types:
                    ann = self._infer_from_mismatch(u_lines, line_num, msg, wave_num)
                    if ann:
                        new_annotations.append(ann)
                # Otherwise it's reported as a diagnostic in _classify_remaining
                continue
            # Pattern: "expected T, got Tree" (generic form)
            if 'expected' in msg and 'got' in msg and 'OP(' not in msg and 'KW(' not in msg:
                ann = self._infer_from_mismatch(u_lines, line_num, msg, wave_num)
                if ann:
                    new_annotations.append(ann)

        return new_annotations

    def _infer_from_operator_error(self, u_lines, line_num, msg, wave_num):
        """Infer type from an operator error (e.g. binary + on Tree)."""
        if line_num <= 0 or line_num > len(u_lines):
            return None

        line = u_lines[line_num - 1]
        # Find enclosing function
        func_name, param_names = self._find_enclosing_func(u_lines, line_num)
        if not func_name:
            return None

        # Look at the operation: string concat vs arithmetic
        if '+' in line:
            # Check if any part looks like a string
            if '"' in line or "'" in line or '.upper' in line or '.lower' in line:
                for param in param_names:
                    if param in line:
                        target = f"{func_name}.{param}"
                        if target not in self.annotations:
                            ann = Annotation(
                                target=target, old_type='Tree', new_type='S',
                                confidence='medium',
                                reason=f'used in string concatenation on line {line_num}',
                                wave=wave_num,
                                source=SourceLoc(self.source_file, self._map_to_source(func_name, param) or 0),
                            )
                            self.annotations[target] = ann
                            return ann

        # Arithmetic operators
        if any(op in line for op in ['*', '/', '%', '//', '-']):
            for param in param_names:
                if param in line:
                    target = f"{func_name}.{param}"
                    if target not in self.annotations:
                        ann = Annotation(
                            target=target, old_type='Tree', new_type='I',
                            confidence='medium',
                            reason=f'used in arithmetic on line {line_num}',
                            wave=wave_num,
                            source=SourceLoc(self.source_file, self._map_to_source(func_name, param) or 0),
                        )
                        self.annotations[target] = ann
                        return ann

        return None

    def _infer_from_method_error(self, u_lines, line_num, msg, wave_num):
        """Infer type from a method call error (e.g. .upper() on Tree → must be S)."""
        if line_num <= 0 or line_num > len(u_lines):
            return None

        line = u_lines[line_num - 1]
        func_name, param_names = self._find_enclosing_func(u_lines, line_num)
        if not func_name:
            return None

        # String methods
        str_methods = ['.upper', '.lower', '.strip', '.trim', '.split', '.replace',
                       '.startswith', '.endswith', '.find', '.index', '.join']
        for method in str_methods:
            if method in line:
                for param in param_names:
                    if param + method in line or param + '.' in line:
                        target = f"{func_name}.{param}"
                        if target not in self.annotations:
                            ann = Annotation(
                                target=target, old_type='Tree', new_type='S',
                                confidence='high',
                                reason=f'calls {method}() — string method',
                                wave=wave_num,
                                source=SourceLoc(self.source_file, self._map_to_source(func_name, param) or 0),
                            )
                            self.annotations[target] = ann
                            return ann

        # List methods
        list_methods = ['.append', '.extend', '.pop', '.sort', '.reverse', '.len']
        for method in list_methods:
            if method in line:
                for param in param_names:
                    if param in line:
                        target = f"{func_name}.{param}"
                        if target not in self.annotations:
                            ann = Annotation(
                                target=target, old_type='Tree', new_type='[Tree]',
                                confidence='medium',
                                reason=f'calls {method}() — list method',
                                wave=wave_num,
                                source=SourceLoc(self.source_file, self._map_to_source(func_name, param) or 0),
                            )
                            self.annotations[target] = ann
                            return ann

        return None

    def _infer_from_mismatch(self, u_lines, line_num, msg, wave_num):
        """Infer type from a type mismatch error at a call site."""
        # Extract expected type from error message
        match = re.search(r'expected\s+(\w+)', msg)
        if not match:
            return None
        expected_type = match.group(1)

        if line_num <= 0 or line_num > len(u_lines):
            return None

        line = u_lines[line_num - 1]
        func_name, param_names = self._find_enclosing_func(u_lines, line_num)

        # This error is at a call site — the callee wants a specific type
        # Try to find which param in the caller is being passed
        if func_name and param_names:
            for param in param_names:
                if param in line:
                    target = f"{func_name}.{param}"
                    if target not in self.annotations:
                        ann = Annotation(
                            target=target, old_type='Tree', new_type=expected_type,
                            confidence='medium',
                            reason=f'callee expects {expected_type}',
                            wave=wave_num,
                            source=SourceLoc(self.source_file, self._map_to_source(func_name, param) or 0),
                        )
                        self.annotations[target] = ann
                        return ann

        return None

    def _find_enclosing_func(self, u_lines, line_num):
        """Find the function containing a given line, return (name, [param_names])."""
        for idx in range(line_num - 1, -1, -1):
            line = u_lines[idx]
            match = re.match(r'f\S*\s+(\w+)\s*\(([^)]*)\)', line)
            if match:
                func_name = match.group(1)
                params_str = match.group(2)
                param_names = []
                for param in params_str.split(','):
                    param = param.strip()
                    if ':' in param:
                        param_names.append(param.split(':')[0].strip())
                    elif param:
                        param_names.append(param.strip())
                return func_name, param_names
        return None, []

    def _map_to_source(self, func_name, param_name=None):
        """Map a U function/param back to source line number."""
        if not func_name or func_name == '?':
            return None
        # Try direct match first, then strip class prefix (Config__load → load)
        src_line = self._find_func_in_source(func_name)
        if not src_line and '__' in func_name:
            src_line = self._find_func_in_source(func_name.rsplit('__', 1)[-1])
        if not src_line and '_' in func_name:
            src_line = self._find_func_in_source(func_name.lstrip('_'))
        if src_line:
            # If we have a param_name, try to find it within the function body
            if param_name and src_line < len(self.source_lines):
                for idx in range(src_line, min(src_line + 50, len(self.source_lines))):
                    if re.search(rf'\b{re.escape(param_name)}\b', self.source_lines[idx]):
                        return idx + 1
            return src_line
        # Fallback: search for the name anywhere as a class or assignment
        for idx, line in enumerate(self.source_lines, 1):
            if re.search(rf'class\s+{re.escape(func_name)}\b', line):
                return idx
        return None

    def _classify_remaining(self, errors, u_code, wave_num):
        """Classify remaining errors as diagnostics for the user."""
        diagnostics = []
        u_lines = u_code.split('\n')
        seen = set()  # deduplicate by (source_line, category)

        for err in errors:
            msg = err.get('msg', '')
            line_num = err.get('line', 0)

            # Skip transpiler-internal noise
            if 'single letter' in msg:
                continue  # U naming rule, not a source bug
            if 'parser could not place' in msg:
                continue  # Transpiler output issue, not a source bug
            if 'Return outside function' in msg:
                continue  # Transpiler output issue
            if 'illegal character' in msg:
                continue  # Transpiler naming issue

            # Map to source
            source_line = self._map_u_line_to_source(u_lines, line_num)

            # --- Type mismatch: "'param' expects T, got U" ---
            mismatch = re.match(r"'(\w+)'\s+expects\s+(\w+),\s+got\s+(\w+)", msg)
            if mismatch:
                param, expected, actual = mismatch.groups()
                # Find which function is being called at this line
                u_line = u_lines[line_num - 1] if 0 < line_num <= len(u_lines) else ''
                func_called = self._find_called_func(u_line, param)
                key = (source_line, 'type-mismatch', param)
                if key not in seen:
                    seen.add(key)
                    u_to_py = {'I': 'int', 'S': 'str', 'R': 'float', 'L': 'bool'}
                    py_expected = u_to_py.get(expected, expected)
                    py_actual = u_to_py.get(actual, actual)
                    diagnostics.append(Diagnostic(
                        severity=Severity.ERROR,
                        category=Category.TYPE_ERROR,
                        message=f"Type mismatch: '{param}' expects {py_expected}, got {py_actual}",
                        source=SourceLoc(self.source_file, source_line),
                        suggestion=f"Check whether this call should pass a {py_expected} value",
                        wave=wave_num,
                        confidence='high',
                    ))
                continue

            # --- Null safety: "cannot assign none to non-nullable" ---
            if 'cannot assign none' in msg and 'non-nullable' in msg:
                key = (source_line, 'null-safety')
                if key not in seen:
                    seen.add(key)
                    func_name, _ = self._find_enclosing_func(u_lines, line_num)
                    diagnostics.append(Diagnostic(
                        severity=Severity.WARNING,
                        category=Category.NULL_SAFETY,
                        message=f"Function '{func_name or '?'}' returns None on some paths but return type is non-nullable",
                        source=SourceLoc(self.source_file, source_line),
                        suggestion="Mark return type as Optional, or handle the None case differently",
                        wave=wave_num,
                        confidence='high',
                    ))
                continue

            # --- Non-null return path: "not every path returns a value" ---
            if 'not every path returns' in msg:
                key = (source_line, 'missing-return')
                if key not in seen:
                    seen.add(key)
                    func_name, _ = self._find_enclosing_func(u_lines, line_num)
                    diagnostics.append(Diagnostic(
                        severity=Severity.WARNING,
                        category=Category.TYPE_ERROR,
                        message=f"Function '{func_name or '?'}' doesn't return a value on every path",
                        source=SourceLoc(self.source_file, source_line),
                        suggestion="Add a return statement on the missing path, or return None explicitly",
                        wave=wave_num,
                    ))
                continue

            # --- Undefined variable/function ---
            if 'is not defined' in msg:
                name_match = re.match(r"'(\w+)'\s+is not defined", msg)
                if name_match:
                    name = name_match.group(1)
                    # Skip transpiler artifacts
                    if len(name) <= 1:
                        continue
                    key = (source_line, 'undefined', name)
                    if key not in seen:
                        seen.add(key)
                        diagnostics.append(Diagnostic(
                            severity=Severity.ERROR,
                            category=Category.UNDEFINED,
                            message=f"'{name}' is not defined",
                            source=SourceLoc(self.source_file, source_line),
                            wave=wave_num,
                        ))
                continue

            # --- Immutable reassignment ---
            if 'immutable' in msg and 'reassign' in msg:
                key = (source_line, 'immutable')
                if key not in seen:
                    seen.add(key)
                    diagnostics.append(Diagnostic(
                        severity=Severity.WARNING,
                        category=Category.TYPE_ERROR,
                        message="Variable is immutable but is reassigned — needs +M modifier",
                        source=SourceLoc(self.source_file, source_line),
                        suggestion="Mark the variable as mutable with +M, or use a new binding",
                        wave=wave_num,
                    ))
                continue

            # --- Capability violations ---
            if 'capability' in msg.lower() or '+C(' in msg:
                key = (source_line, 'capability')
                if key not in seen:
                    seen.add(key)
                    diagnostics.append(Diagnostic(
                        severity=Severity.WARNING,
                        category=Category.CAPABILITY,
                        message=f"Capability violation: {msg}",
                        source=SourceLoc(self.source_file, source_line),
                        suggestion="Mark this function with the appropriate capability",
                        wave=wave_num,
                    ))

        return diagnostics

    def _find_called_func(self, u_line, param_name):
        """Find which function is being called on a U line (for type mismatch context)."""
        match = re.search(r'(\w+)\s*\(', u_line)
        return match.group(1) if match else None

    def _map_u_line_to_source(self, u_lines, u_line_num):
        """Map a U line number back to source using @source comments."""
        for idx in range(u_line_num - 1, -1, -1):
            if idx < len(u_lines):
                match = re.match(r'//\s*@source:\s*\S+:(\d+)', u_lines[idx])
                if match:
                    return int(match.group(1))
        return 0

    def _generate_patches(self):
        """Generate unified diff patches from annotations."""
        if not self.annotations:
            return

        for target, ann in self.annotations.items():
            if ann.source.line <= 0:
                continue

            line_idx = ann.source.line - 1
            if line_idx >= len(self.source_lines):
                continue

            old_line = self.source_lines[line_idx]

            if self.lang == 'python':
                new_line = self._patch_python_line(old_line, ann)
            elif self.lang == 'php':
                new_line = self._patch_php_line(old_line, ann)
            elif self.lang in ('javascript', 'typescript'):
                new_line = self._patch_js_line(old_line, ann)
            else:
                continue

            if new_line and new_line != old_line:
                self.all_patches.append(PatchHunk(
                    file=self.source_file,
                    old_start=ann.source.line,
                    old_lines=[old_line.rstrip('\n')],
                    new_lines=[new_line.rstrip('\n')],
                    wave=ann.wave,
                    reason=ann.reason,
                    confidence=ann.confidence,
                ))

    def _patch_python_line(self, line, ann):
        """Generate a patched Python line with type annotation."""
        parts = ann.target.rsplit('.', 1)
        if len(parts) != 2:
            return None

        param_name = parts[1]
        u_to_py = {'S': 'str', 'I': 'int', 'R': 'float', 'L': 'bool',
                    '[Tree]': 'list', '{S: Tree}': 'dict', 'Tree': 'Any'}

        py_type = u_to_py.get(ann.new_type, ann.new_type)

        if param_name == '__return__':
            # Add return type annotation
            if ') ->' not in line and '):\n' in line:
                return line.replace('):', f') -> {py_type}:')
            elif ') ->' in line:
                return re.sub(r'\)\s*->\s*\S+:', f') -> {py_type}:', line)
        else:
            # Add parameter type annotation
            # Match param without annotation: (param, or (param) or , param,
            pattern = rf'(\b{re.escape(param_name)})(\s*[,\)=])'
            if re.search(pattern, line) and f'{param_name}:' not in line:
                return re.sub(pattern, rf'\1: {py_type}\2', line)
            elif f'{param_name}:' in line:
                # Already has annotation — replace it
                return re.sub(rf'{re.escape(param_name)}:\s*\S+', f'{param_name}: {py_type}', line)

        return None

    def _patch_php_line(self, line, ann):
        """Generate a patched PHP line with type hint."""
        parts = ann.target.rsplit('.', 1)
        if len(parts) != 2:
            return None
        param_name = parts[1]
        u_to_php = {'S': 'string', 'I': 'int', 'R': 'float', 'L': 'bool',
                     '[Tree]': 'array', '{S: Tree}': 'array'}
        php_type = u_to_php.get(ann.new_type, 'mixed')

        if param_name == '__return__':
            if '): ' not in line and ') {' in line:
                return line.replace(') {', f'): {php_type} {{')
        else:
            pattern = rf'(\${re.escape(param_name)})(\s*[,\)=])'
            if re.search(pattern, line):
                return re.sub(pattern, rf'{php_type} \1\2', line)
        return None

    def _patch_js_line(self, line, ann):
        """Generate a patched JS/TS line with type annotation."""
        parts = ann.target.rsplit('.', 1)
        if len(parts) != 2:
            return None
        param_name = parts[1]
        u_to_ts = {'S': 'string', 'I': 'number', 'R': 'number', 'L': 'boolean',
                    '[Tree]': 'any[]', '{S: Tree}': 'Record<string, any>'}
        ts_type = u_to_ts.get(ann.new_type, 'any')

        if param_name == '__return__':
            if '): ' not in line and ') {' in line:
                return line.replace(') {', f'): {ts_type} {{')
        else:
            pattern = rf'(\b{re.escape(param_name)})(\s*[,\)=:])'
            if f'{param_name}:' not in line and re.search(pattern, line):
                return re.sub(pattern, rf'\1: {ts_type}\2', line)
        return None


@dataclass
class AnalysisReport:
    source_file: str
    lang: str
    waves: int
    diagnostics: list
    patches: list
    annotations: list
    wave_results: list

    def to_text(self):
        """Format report as human-readable text."""
        lines = []
        lines.append(f"u analyze: {os.path.basename(self.source_file)} ({self.lang})")
        lines.append(f"Waves: {self.waves}")
        lines.append(f"Annotations refined: {len(self.annotations)}")
        lines.append(f"Diagnostics: {len(self.diagnostics)}")
        lines.append(f"Patches: {len(self.patches)}")
        lines.append("")

        # Wave summary
        for wr in self.wave_results:
            lines.append(f"  Wave {wr.wave_num}: {len(wr.errors)} errors → "
                         f"{wr.refined_count} refined, {wr.remaining_errors} remaining")

        if self.annotations:
            lines.append("")
            lines.append("Type Refinements:")
            for ann in self.annotations:
                lines.append(f"  {ann.target}: {ann.old_type} → {ann.new_type} "
                             f"[{ann.confidence}, wave {ann.wave}] — {ann.reason}")

        if self.diagnostics:
            lines.append("")
            lines.append("Diagnostics:")
            for diag in self.diagnostics:
                lines.append(f"  {diag.source}: [{diag.severity.value}] {diag.message}")
                if diag.suggestion:
                    lines.append(f"    → {diag.suggestion}")

        if self.patches:
            lines.append("")
            lines.append(f"Suggested fixes: {len(self.patches)} (run `u patch` to apply)")

        return '\n'.join(lines)

    def _filter_diagnostics(self, filters):
        """Filter diagnostics by severity/category."""
        if not filters or 'all' in filters or 'comments' in filters:
            return self.diagnostics

        result = []
        for diag in self.diagnostics:
            # Severity filters
            if 'errors' in filters and diag.severity == Severity.ERROR:
                result.append(diag)
                continue
            if 'warnings' in filters and diag.severity in (Severity.ERROR, Severity.WARNING):
                result.append(diag)
                continue
            # Category filters
            cat = diag.category.value
            if cat in filters:
                result.append(diag)
                continue
            # Shorthand: "type" matches type-error, type-narrowing
            if 'type' in filters and cat.startswith('type'):
                result.append(diag)
                continue

        return result

    def to_patch(self, filters=None):
        """Generate unified diff patch file, optionally filtered."""
        filtered_diags = self._filter_diagnostics(filters)

        # Build PatchHunk objects from filtered diagnostics + existing patches
        hunks = list(self.patches)  # start with annotation-based patches

        # Add diagnostic-driven patches (source-mapped to original code)
        for diag in filtered_diags:
            if diag.suggestion and diag.source.line > 0:
                # Create a comment-based patch hunk
                with open(self.source_file) as fh:
                    src_lines = fh.readlines()
                line_idx = diag.source.line - 1
                if 0 <= line_idx < len(src_lines):
                    old_line = src_lines[line_idx].rstrip('\n')
                    comment_char = '#' if self.lang == 'python' else '//'
                    comment = f"{comment_char} u-analyze [{diag.severity.value}]: {diag.message}"
                    if diag.suggestion:
                        comment += f" — {diag.suggestion}"
                    hunks.append(PatchHunk(
                        file=self.source_file,
                        old_start=diag.source.line,
                        old_lines=[old_line],
                        new_lines=[comment, old_line],
                        wave=getattr(diag, 'wave', 0),
                        reason=diag.message,
                        confidence=getattr(diag, 'confidence', 'medium'),
                    ))

        if not hunks:
            return "# No patches to apply\n"

        lines = []
        lines.append(f"# u analyze patch — {len(hunks)} fix(es)")
        lines.append(f"# Source: {self.source_file}")
        lines.append(f"# Waves: {self.waves}")
        if filters and filters != ['all']:
            lines.append(f"# Filters: {', '.join(filters)}")
        lines.append("")

        rel_path = os.path.basename(self.source_file)
        lines.append(f"--- a/{rel_path}")
        lines.append(f"+++ b/{rel_path}")

        # Deduplicate by line and sort
        seen_lines = set()
        for hunk in sorted(hunks, key=lambda h: h.old_start if isinstance(h, PatchHunk) else h.get('check_line', 0)):
            if isinstance(hunk, PatchHunk):
                if hunk.old_start in seen_lines:
                    continue
                seen_lines.add(hunk.old_start)
                lines.append(f"# u-wave: {hunk.wave}")
                lines.append(f"# u-reason: {hunk.reason}")
                lines.append(f"# u-confidence: {hunk.confidence}")
                old_count = len(hunk.old_lines)
                new_count = len(hunk.new_lines)
                lines.append(f"@@ -{hunk.old_start},{old_count} +{hunk.old_start},{new_count} @@")
                for old in hunk.old_lines:
                    lines.append(f"-{old}")
                for new in hunk.new_lines:
                    lines.append(f"+{new}")
                lines.append("")

        return '\n'.join(lines)

    def to_comments(self, filters=None):
        """Generate source file annotated with diagnostic comments."""
        filtered_diags = self._filter_diagnostics(filters)

        with open(self.source_file) as fh:
            src_lines = fh.readlines()

        # Group diagnostics by line
        diags_by_line = {}
        for diag in filtered_diags:
            ln = diag.source.line
            if ln > 0:
                if ln not in diags_by_line:
                    diags_by_line[ln] = []
                diags_by_line[ln].append(diag)

        # Build annotated output
        comment_char = '#' if self.lang == 'python' else '//'
        result = []

        # Header
        result.append(f"{comment_char} u analyze: {len(filtered_diags)} diagnostic(s), "
                      f"{self.waves} wave(s)\n")

        for idx, line in enumerate(src_lines):
            line_num = idx + 1
            if line_num in diags_by_line:
                for diag in diags_by_line[line_num]:
                    sev_icon = {'error': 'ERROR', 'warning': 'WARN', 'info': 'INFO'}
                    icon = sev_icon.get(diag.severity.value, 'NOTE')
                    indent = ''
                    for ch in line:
                        if ch in (' ', '\t'):
                            indent += ch
                        else:
                            break
                    comment_line = f"{indent}{comment_char} u-analyze [{icon}] [{diag.category.value}]: {diag.message}\n"
                    result.append(comment_line)
                    if diag.suggestion:
                        result.append(f"{indent}{comment_char}   fix: {diag.suggestion}\n")
            result.append(line)

        return ''.join(result)


def cmd_analyze(args):
    """Entry point for `u analyze`.

    --fix modes (tree-shaking):
      --fix             all fixes
      --fix=errors      only error-level
      --fix=warnings    errors + warnings
      --fix=security    only security category
      --fix=comments    annotate source with diagnostic comments (no code changes)
      --fix=errors,security   combine multiple filters
    """
    import argparse
    parser = argparse.ArgumentParser(prog='u analyze', description='Wave-based cross-language analysis')
    parser.add_argument('source', nargs='+', help='Source file(s) to analyze')
    parser.add_argument('--lang', choices=['python', 'php', 'javascript', 'typescript'],
                        help='Source language (auto-detected from extension)')
    parser.add_argument('--fix', nargs='?', const='all', default=None,
                        help='Generate patch file. Filters: all, errors, warnings, security, '
                             'capability, null-safety, type, comments. Comma-separate to combine.')
    parser.add_argument('--patch-out', help='Write patch to this file (default: <source>.patch)')
    parser.add_argument('--max-waves', type=int, default=8, help='Maximum wave iterations')
    parser.add_argument('--verbose', '-v', action='store_true', help='Show wave-by-wave progress')
    parser.add_argument('--json', action='store_true', help='Output as JSON')

    opts = parser.parse_args(args)

    all_reports = []

    for source in opts.source:
        if not os.path.isfile(source):
            print(f"Error: {source} not found", file=sys.stderr)
            continue

        analyzer = WaveAnalyzer(
            source_file=source,
            lang=opts.lang,
            verbose=opts.verbose,
            max_waves=opts.max_waves,
        )

        report = analyzer.run()
        all_reports.append(report)

        if opts.json:
            print(json.dumps({
                'file': report.source_file,
                'lang': report.lang,
                'waves': report.waves,
                'annotations': [{'target': a.target, 'old': a.old_type, 'new': a.new_type,
                                  'confidence': a.confidence, 'reason': a.reason, 'wave': a.wave}
                                 for a in report.annotations],
                'diagnostics': [{'severity': d.severity.value, 'category': d.category.value,
                                  'message': d.message, 'line': d.source.line,
                                  'suggestion': d.suggestion}
                                 for d in report.diagnostics],
                'patches': len(report.patches),
            }, indent=2))
        else:
            print(report.to_text())

        if opts.fix is not None:
            fix_filters = [f.strip() for f in opts.fix.split(',')]
            is_comments = 'comments' in fix_filters

            if is_comments:
                # Generate comment-annotated version of source
                commented = report.to_comments(fix_filters)
                out_file = opts.patch_out or (source + '.annotated' + os.path.splitext(source)[1])
                with open(out_file, 'w') as fh:
                    fh.write(commented)
                print(f"\nAnnotated source written to: {out_file}")
            else:
                # Generate unified diff patch
                patch_text = report.to_patch(fix_filters)
                patch_file = opts.patch_out or (source + '.patch')
                with open(patch_file, 'w') as fh:
                    fh.write(patch_text)
                print(f"\nPatch written to: {patch_file}")

    # Cross-file analysis if multiple sources
    if len(all_reports) > 1:
        _run_cross_file(all_reports, opts)

    has_errors = any(d.severity == Severity.ERROR for r in all_reports for d in r.diagnostics)
    return 1 if has_errors else 0


def _run_cross_file(reports, opts):
    """Run cross-file analysis across multiple source files."""
    from .u_ast_analyzer import UCodeParser, CrossFileAnalyzer

    if opts.verbose:
        print(f"\n{'='*60}")
        print(f"  Cross-file analysis ({len(reports)} files)")
        print(f"{'='*60}")

    # We'd need the transpiled U for each file — for now, report what we have
    # from individual analyses that spans files
    print(f"\nCross-file analysis: {len(reports)} files analyzed")
    all_diags = []
    for report in reports:
        all_diags.extend(report.diagnostics)

    # Find shared function names (potential cross-file conflicts)
    all_funcs = {}
    for report in reports:
        for ann in report.annotations:
            func = ann.target.split('.')[0]
            if func not in all_funcs:
                all_funcs[func] = []
            all_funcs[func].append(report.source_file)

    for func, files in all_funcs.items():
        if len(files) > 1:
            print(f"  Warning: '{func}' defined/referenced in multiple files: {', '.join(files)}")


def cmd_patch(args):
    """Entry point for `u patch`."""
    import argparse
    parser = argparse.ArgumentParser(prog='u patch', description='Apply u analyze patches')
    parser.add_argument('patch_file', help='Patch file to apply')
    parser.add_argument('--dry-run', action='store_true', help='Preview without applying')
    parser.add_argument('--min-confidence', choices=['low', 'medium', 'high'], default='low',
                        help='Only apply patches at or above this confidence')
    parser.add_argument('--wave', type=int, help='Only apply patches from this wave')

    opts = parser.parse_args(args)

    if not os.path.isfile(opts.patch_file):
        print(f"Error: {opts.patch_file} not found", file=sys.stderr)
        return 1

    confidence_order = {'low': 0, 'medium': 1, 'high': 2}
    min_conf = confidence_order.get(opts.min_confidence, 0)

    with open(opts.patch_file) as fh:
        patch_text = fh.read()

    # Parse the patch
    hunks = []
    current_meta = {}
    source_file = None

    for line in patch_text.split('\n'):
        if line.startswith('# Source: '):
            source_file = line[len('# Source: '):]
        elif line.startswith('# u-wave: '):
            current_meta['wave'] = int(line.split(': ', 1)[1])
        elif line.startswith('# u-reason: '):
            current_meta['reason'] = line.split(': ', 1)[1]
        elif line.startswith('# u-confidence: '):
            current_meta['confidence'] = line.split(': ', 1)[1]
        elif line.startswith('@@'):
            match = re.match(r'@@ -(\d+),\d+ \+\d+,\d+ @@', line)
            if match:
                current_meta['line'] = int(match.group(1))
        elif line.startswith('-') and not line.startswith('---'):
            current_meta['old'] = line[1:]
        elif line.startswith('+') and not line.startswith('+++'):
            current_meta['new'] = line[1:]
            # Complete hunk
            if 'old' in current_meta and 'new' in current_meta:
                hunks.append(dict(current_meta))
            current_meta = {}

    # Filter
    filtered = []
    for hunk in hunks:
        conf = confidence_order.get(hunk.get('confidence', 'low'), 0)
        if conf < min_conf:
            continue
        if opts.wave is not None and hunk.get('wave') != opts.wave:
            continue
        filtered.append(hunk)

    if not filtered:
        print("No patches match the filter criteria.")
        return 0

    # Find source file
    if not source_file:
        # Try to infer from patch header
        for line in patch_text.split('\n'):
            if line.startswith('--- a/'):
                source_file = line[6:]
                break

    if not source_file or not os.path.isfile(source_file):
        print(f"Source file not found: {source_file}")
        print("Specify the source file or run from the correct directory.")
        return 1

    with open(source_file) as fh:
        lines = fh.readlines()

    # Apply hunks (in reverse order to preserve line numbers)
    applied = 0
    skipped = 0
    for hunk in sorted(filtered, key=lambda h: h.get('line', 0), reverse=True):
        line_idx = hunk['line'] - 1
        if line_idx < 0 or line_idx >= len(lines):
            skipped += 1
            continue

        old_content = lines[line_idx].rstrip('\n')
        if old_content != hunk['old']:
            if opts.dry_run:
                print(f"  SKIP line {hunk['line']}: content mismatch")
            skipped += 1
            continue

        if opts.dry_run:
            print(f"  line {hunk['line']}: [{hunk.get('confidence', '?')}] {hunk.get('reason', '')}")
            print(f"    - {hunk['old']}")
            print(f"    + {hunk['new']}")
        else:
            lines[line_idx] = hunk['new'] + '\n'
            applied += 1

    if not opts.dry_run and applied > 0:
        with open(source_file, 'w') as fh:
            fh.writelines(lines)

    print(f"\n{'Would apply' if opts.dry_run else 'Applied'}: {applied if not opts.dry_run else len(filtered)} patch(es), skipped: {skipped}")
    return 0


def cmd_generate(args):
    """Entry point for `u generate` — fill in u f function bodies.

    Scans .u files for `u f` stubs, extracts their doc tags (intent,
    constraints, examples, security, perf), and produces a generation
    spec for each one. In a full implementation this calls an LLM;
    here it produces a report of what needs generating.
    """
    import argparse
    parser = argparse.ArgumentParser(prog='u generate',
                                     description='Generate bodies for u f (AI-managed) functions')
    parser.add_argument('source', nargs='+', help='.u file(s) containing u f stubs')
    parser.add_argument('--dry-run', action='store_true', help='Show what would be generated')
    parser.add_argument('--json', action='store_true', help='Output specs as JSON')
    parser.add_argument('--verify', action='store_true',
                        help='After generating, compile and verify against @example tags')

    opts = parser.parse_args(args)

    from .u_ast_analyzer import UCodeParser

    all_specs = []

    for source in opts.source:
        if not os.path.isfile(source):
            print(f"Error: {source} not found", file=sys.stderr)
            continue

        with open(source) as fh:
            u_code = fh.read()

        parser_obj = UCodeParser(u_code, source)
        parser_obj.parse()

        # Find u f stubs
        for fname, func in parser_obj.functions.items():
            if not func.is_ai_managed:
                continue

            body_text = '\n'.join(l.strip() for l in func.body_lines).strip()
            is_stub = (body_text in ('...', 'pass', ''))

            spec = {
                'file': source,
                'function': fname,
                'line': func.line,
                'is_stub': is_stub,
                'signature': {
                    'params': [{'name': p.name, 'type': p.u_type, 'nullable': p.nullable,
                                'mutable': p.mutable} for p in func.params],
                    'return_type': func.return_type,
                    'return_nullable': func.return_nullable,
                    'capabilities': func.capabilities,
                    'async': 'a' in func.modifiers,
                },
                'doc': {
                    'intent': func.doc_intent,
                    'constraints': func.doc_constraints,
                    'examples': func.doc_examples,
                    'security': func.doc_security,
                    'perf': func.doc_perf,
                },
                'context': {
                    'calls_available': list({c.callee for c in parser_obj.all_calls
                                             if c.callee in parser_obj.functions}),
                    'types_available': list(parser_obj.classes.keys()),
                },
            }

            # Check spec completeness
            completeness = []
            if spec['doc']['intent']:
                completeness.append('intent')
            if spec['doc']['constraints']:
                completeness.append('constraints')
            if spec['doc']['examples']:
                completeness.append('examples')
            if all(p['type'] != 'Tree' for p in spec['signature']['params']):
                completeness.append('typed-params')
            if spec['signature']['return_type'] != 'Tree':
                completeness.append('typed-return')

            spec['completeness'] = completeness
            spec['completeness_pct'] = int(100 * len(completeness) / 5)

            all_specs.append(spec)

    if not all_specs:
        print("No u f functions found in the given files.")
        return 0

    if opts.json:
        print(json.dumps(all_specs, indent=2))
    else:
        print(f"u generate: {len(all_specs)} AI-managed function(s) found\n")
        for spec in all_specs:
            status = 'STUB' if spec['is_stub'] else 'HAS BODY'
            pct = spec['completeness_pct']
            print(f"  [{status}] {spec['function']}() — spec {pct}% complete")
            print(f"    File: {spec['file']}:{spec['line']}")
            sig = spec['signature']
            params_str = ', '.join(f"{p['name']}: {p['type']}" for p in sig['params'])
            print(f"    Sig:  u f {spec['function']}({params_str}) -> {sig['return_type']}")
            if spec['doc']['intent']:
                intent = spec['doc']['intent'][:80]
                print(f"    Intent: {intent}")
            if spec['doc']['constraints']:
                for con in spec['doc']['constraints'][:3]:
                    print(f"    Constraint: {con[:60]}")
            if spec['doc']['examples']:
                for ex in spec['doc']['examples'][:3]:
                    print(f"    Example: {ex[:60]}")
            missing = {'intent', 'constraints', 'examples', 'typed-params', 'typed-return'} - set(spec['completeness'])
            if missing:
                print(f"    Missing: {', '.join(sorted(missing))}")
            print()

    if opts.dry_run:
        print("Dry run — no bodies generated. Use without --dry-run to generate.")

    return 0
