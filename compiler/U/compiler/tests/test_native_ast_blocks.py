"""Execute exact production AST declarations through strict closed-model lowering.

This validates a typed Node/Block/Identifier/Member subset, not the complete
compiler or the diagnostic graph ABI. No generated C is modified.
"""
import argparse
import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_py2u_transforms import ROOT, convert, run_native, transpile

module = ast.parse((ROOT / 'u2c/ast_nodes.py').read_text())
names = {'Node', 'Block', 'Identifier', 'Member'}
BASE = 'from dataclasses import dataclass, field\nfrom copy import deepcopy as py_model_deepcopy\n' + '\n'.join(
    ast.unparse(node) for node in module.body if isinstance(node, ast.ClassDef) and node.name in names
) + '\n'

CASES = {
    'fresh production Block default children': '''def run() -> int:
    first = Block()
    second = Block()
    first.body.append(Identifier(line=40, col=2, name='answer'))
    child = first.body[0]
    if child is None:
        return 0
    return child.line + child.col if len(second.body) == 0 else 0
''',
    'nullable shared cyclic AST children': '''def run() -> int:
    shared = Identifier(name='leaf')
    children: list[Node | None] = [shared, None, shared]
    root = Block(body=children)
    root.body.append(root)
    copied = py_model_deepcopy(root)
    first = copied.body[0]
    third = copied.body[2]
    last = copied.body[3]
    if first is None:
        return 0
    if third is None:
        return 0
    if last is None:
        return 0
    if copied.body[1] is not None:
        return 0
    if id(first) == id(third) and id(first) != id(shared) and id(last) == id(copied):
        return 42
    return 0
''',
    'deep typed Block clone': '''def total(node: Node) -> int:
    if isinstance(node, Block):
        amount = 0
        for child in node.body:
            if child is not None:
                amount += total(child)
        return amount
    if isinstance(node, Identifier):
        return len(node.name)
    return 0
def run() -> int:
    value: Node = Identifier(name='answer')
    count = 0
    while count < 128:
        children: list[Node | None] = [value, None]
        value = Block(body=children)
        count += 1
    copied = py_model_deepcopy(value)
    return total(copied) * 7
''',
    'shared child list preserved': '''def run() -> int:
    leaf = Identifier(name='shared')
    children: list[Node | None] = [leaf, None]
    left = Block(body=children)
    right = Block(body=children)
    siblings: list[Node | None] = [left, right]
    root = Block(body=siblings)
    copied = py_model_deepcopy(root)
    aa = copied.body[0]
    bb = copied.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    aa.body.append(Identifier(name='added'))
    return 42 if len(bb.body) == 3 and len(children) == 2 else 0
''',
    'distinct equal child lists stay distinct': '''def run() -> int:
    leaf = Identifier(name='shared')
    first: list[Node | None] = [leaf, None]
    second: list[Node | None] = [leaf, None]
    left = Block(body=first)
    right = Block(body=second)
    siblings: list[Node | None] = [left, right]
    copied = py_model_deepcopy(Block(body=siblings))
    aa = copied.body[0]
    bb = copied.body[1]
    if aa is None:
        return 0
    if bb is None:
        return 0
    aa.body.append(Identifier(name='added'))
    return 42 if len(bb.body) == 2 and len(first) == 2 and len(second) == 2 else 0
''',
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=pathlib.Path)
    parser.add_argument('--sanitize', action='store_true')
    args = parser.parse_args()
    output = args.output
    if output:
        output.mkdir(parents=True, exist_ok=True)
    results = []
    for number, (label, body) in enumerate(CASES.items()):
        source = BASE + body
        namespace = {}
        exec(source, namespace)
        expected = namespace['run']()
        assert expected == 42
        try:
            u = convert(source, label, strict=True, advanced=True, closed_model=True)
            if output:
                (output / f'case-{number}.py').write_text(source)
                (output / f'case-{number}.u').write_text(u)
            if args.sanitize:
                c, errors, _ = transpile(u, run_optimizations=False)
                assert not errors, errors
                with tempfile.TemporaryDirectory() as directory:
                    directory = pathlib.Path(directory)
                    generated = directory / 'generated.c'
                    generated.write_text(c)
                    harness = directory / 'harness.c'
                    harness.write_text('#include "generated.c"\nint main(void){printf("%d\\n",u_run());return 0;}\n')
                    executable = directory / 'test'
                    cmd = ['gcc', '-std=gnu11', '-Werror=int-conversion', '-Werror=incompatible-pointer-types',
                           '-O0', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                           '-fno-omit-frame-pointer', '-no-pie', '-I', str(ROOT/'u2c/runtime'),
                           str(harness), '-lm', '-o', str(executable)]
                    subprocess.run(cmd, capture_output=True, check=True, timeout=60)
                    result = subprocess.run([str(executable)], capture_output=True, text=True, check=True, timeout=10,
                                            env={**os.environ, 'ASAN_OPTIONS': 'detect_leaks=0', 'UBSAN_OPTIONS': 'halt_on_error=1'})
                    assert int(result.stdout) == expected
                    if output:
                        (output/f'case-{number}.c').write_text(c)
                print('PASS', label, 'ASan/UBSan', flush=True)
            else:
                run_native(label, u, expected)
            results.append({'case': label, 'status': 'PASS', 'sanitize': args.sanitize})
        except Exception as error:
            results.append({'case': label, 'status': 'FAIL', 'detail': repr(error), 'stderr': getattr(error, 'stderr', b'').decode(errors='replace')[-2000:]})
            print('FAIL', label, results[-1], flush=True)
    if output:
        (output/'summary.json').write_text(json.dumps(results, indent=2)+'\n')
    return int(any(result['status'] != 'PASS' for result in results))


if __name__ == '__main__':
    sys.exit(main())
