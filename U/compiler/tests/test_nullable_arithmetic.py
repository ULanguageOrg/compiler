"""Nullable numeric arithmetic must use a proven non-null local payload."""
import pathlib
import sys
import unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from u2c.linter import lint

class NullableArithmetic(unittest.TestCase):
    def test_raw_nullable_numeric_operands_reject(self):
        for typ in ('I', 'I8', 'I64', 'U32', 'U64', 'R', 'R32', 'Q'):
            for op in ('+', '-', '*', '/', '%', '^', '<', '>', '<=', '>='):
                with self.subTest(typ=typ, op=op):
                    errors, *_ = lint(f'f run(value: {typ}+N)\n\tresult = value {op} 2')
                    self.assertTrue(any('nullable scalar arithmetic' in e for e in errors), errors)

    def test_unary_nullable_numeric_operands_reject(self):
        for expression in ('-value',):
            errors, *_ = lint('f run(value: I+N)\n\tresult = '+expression)
            self.assertTrue(any('nullable scalar arithmetic' in e for e in errors), errors)

    def test_nullable_fields_do_not_acquire_local_proof(self):
        src = 'd Item\n\tvalue: I+N = none\nf run(item: Item) -> I\n\titem.value != none ? r => item.value + 1\n\tr => 0'
        errors, *_ = lint(src)
        self.assertTrue(any('nullable scalar arithmetic' in e for e in errors), errors)

    def test_guarded_snapshot_uses_nonnullable_type(self):
        src = 'd Item\n\tvalue: I+N = none\nf run(item: Item) -> I\n\tvalue = item.value\n\tvalue != none ? r => value + 1\n\tr => 0'
        errors, *_ = lint(src)
        self.assertEqual(errors, [])

    def test_ternary_guard_and_coalesce(self):
        for expression in ('value != none ? value + 1 ! 0', '(value ?? 0) + 1'):
            with self.subTest(expression=expression):
                errors, *_ = lint('f run(value: I+N) -> I\n\tr => '+expression)
                self.assertEqual(errors, [])

if __name__ == '__main__':
    unittest.main()
