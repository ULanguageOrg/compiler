"""
u2c.codegen.emit — a small indentation-tracking string buffer for emitting C.

Kept deliberately dumb: no AST awareness, just `line()`, `raw()`, and a
`block()` context manager that increases indent and emits braces. Every
other codegen module writes through an Emitter instance rather than
building strings by hand, so indentation is always consistent.
"""

from contextlib import contextmanager


class Emitter:
    def __init__(self, indent_str: str = '    '):
        self._lines: list[str] = []
        self._depth: int = 0
        self._indent_str: str = indent_str

    def line(self, text: str = '') -> None:
        if text == '':
            self._lines.append('')
        else:
            self._lines.append(self._indent_str * self._depth + text)

    def raw(self, text: str) -> None:
        """Emit text with no indentation applied (e.g. a multi-line comment block)."""
        self._lines.append(text)

    def blank(self) -> None:
        self._lines.append('')

    @contextmanager
    def block(self, header: str = '', open_brace: str='{', close_brace: str='}'):
        """Emit `header {`, indent, then `}` on exit."""
        if header:
            self.line(f'{header} {open_brace}')
        else:
            self.line(open_brace)
        self._depth = self._depth + 1
        try:
            yield self
        finally:
            self._depth = self._depth - 1
            self.line(close_brace)

    @contextmanager
    def indent(self):
        self._depth = self._depth + 1
        try:
            yield self
        finally:
            self._depth = self._depth - 1

    def getvalue(self) -> str:
        return '\n'.join(self._lines)
