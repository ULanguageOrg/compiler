"""U compiler entry for trusted, local foreign library manifests.

An ABI is trusted source code just like a library header or build script.
Use only at build time. Server requests never select the binding file.
"""
import json
import sys
from pathlib import Path
import u_host


def load_bindings(path):
    table = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(table, dict):
        raise ValueError('the ABI file must contain a JSON object')
    from u2c.codegen.stdlib_bind import BINDINGS
    for name, spec in table.items():
        if not name or not name.replace('_', 'a').isalnum() or name[0].isdigit():
            raise ValueError('invalid ABI name ' + repr(name))
        if name in u_host.BOOTSTRAP_ABI:
            raise ValueError('duplicate ABI declaration ' + name)
        if not isinstance(spec, list) or len(spec) not in (3, 4, 5):
            raise ValueError('expected signature, operation, operands and optional result cast for ' + name)
        sig = spec[0]
        if not isinstance(sig, str) or sig.count(':') != 1 or len(sig.split(':')[1]) != 1:
            raise ValueError('invalid ABI signature for ' + name)
        if any(ch not in 'wsanlv:' for ch in sig):
            raise ValueError('unknown ABI type for ' + name)
        if len(spec) == 5:
            # A native library may return a record by value. Select the
            # declared result field before applying the optional cast.
            field = spec[4]
            if not isinstance(field, str) or not field or field[0].isdigit() or not field.replace('_', 'a').isalnum():
                raise ValueError('invalid result field for ' + name)
            cast = '(' + spec[3] + ')' if spec[3] else ''
            expression = cast + '(' + u_host._binding(spec[:3]) + ').' + field
        else:
            expression = u_host._binding(spec)
        BINDINGS[None, 'px_' + name] = (expression, not sig.endswith(':v'))


def main():
    try:
        if sys.argv[1:2] == ['--abi']:
            if len(sys.argv) < 4:
                print('usage: u2c-platform --abi LIBRARY.json SOURCE.u [-o FILE.c]', file=sys.stderr)
                return 2
            load_bindings(sys.argv[2])
            del sys.argv[2]
            sys.argv[1] = '--bootstrap'
        return u_host.bootstrap_main()
    except (OSError, ValueError, UnicodeError, TypeError, IndexError) as exc:
        print('error: ' + u_host._error_message(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
