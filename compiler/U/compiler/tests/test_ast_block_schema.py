"""Production AST fields conform to their typed block/collection schema."""
import dataclasses
import pathlib
import sys
import types
import typing
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'compiler'), str(ROOT/'tools')]
from u2c import ast_nodes
from u2c.ast_nodes import Node, Block
from u2c.parser import Parser
from u2c.tokenizer import tokenize


from audit_ast_schema import validate


class TypedBlocks(unittest.TestCase):
    def test_no_bare_list_annotations(self):
        for cls in vars(ast_nodes).values():
            if isinstance(cls, type) and dataclasses.is_dataclass(cls):
                for annotation in typing.get_type_hints(cls).values():
                    stack = [annotation]
                    while stack:
                        current = stack.pop()
                        self.assertIsNot(current, list)
                        stack.extend(typing.get_args(current))

    def test_expression_block_is_not_a_list_value(self):
        parser = Parser(tokenize('answer = (first = 20; second = 22; first + second)'))
        program = parser.parse_program()
        self.assertEqual(parser.errors, [])
        self.assertIsInstance(program.body[0].rhs, Block)
        validate(program)
        parser = Parser(tokenize('answer = [20,22]'))
        program = parser.parse_program()
        self.assertIsInstance(program.body[0].rhs, ast_nodes.Literal)
        self.assertIsInstance(program.body[0].rhs.value, list)
        validate(program)

    def test_reference_fixture_schema(self):
        from audit_native_expression import fixtures
        count = 0
        for row in fixtures():
            if row['expected'][0] != 'result':
                continue
            parser = Parser(tokenize(row['source']))
            value = parser.parse_program() if row.get('program') else parser.parse_expr()
            with self.subTest(source=row['source'][:100]):
                validate(value)
            count += 1
        self.assertGreaterEqual(count, 659)

    def test_nullable_object_list_rejects_wrong_element(self):
        from u2c.linter import lint
        errors, *_ = lint('d Element\nf run() -> I\n\titems: [Element+N] = ["wrong"]\n\tr => 42')
        self.assertTrue(errors)
        self.assertTrue(any('Element' in error and 'S' in error for error in errors))

    def test_nullable_object_list_does_not_retype_an_alias(self):
        from u2c.linter import lint
        errors, *_ = lint('d Element\nf run() -> I\n\titems: [Element] = []\n\tother: [Element+N] = items\n\tr => 42')
        self.assertTrue(any('expects' in error and 'Element' in error for error in errors))


if __name__ == '__main__':
    unittest.main()
