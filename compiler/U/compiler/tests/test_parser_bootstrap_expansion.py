"""Pin production AST shapes needed by the native bootstrap parser."""
import pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from u2c.parser import Parser
from u2c.tokenizer import tokenize
from u2c.ast_nodes import Block, MapLiteral, Lambda, Return, ErrorFallback, Call

class BootstrapGrammar(unittest.TestCase):
    def rhs(self, text):
        parser = Parser(tokenize('answer = ' + text))
        program = parser.parse_program()
        self.assertEqual(parser.errors, [])
        return program.body[0].rhs

    def test_explicit_empty_map(self):
        value = self.rhs('{:}')
        self.assertIsInstance(value, MapLiteral)
        self.assertEqual(value.pairs, [])
        self.assertFalse(value.is_set)

    def test_lambda_return(self):
        value = self.rhs('item => r => item')
        self.assertIsInstance(value, Lambda)
        self.assertIsInstance(value.body, Return)
        self.assertEqual(value.body.expr.name, 'item')

    def test_error_fallback_return(self):
        value = self.rhs('risky() x r => 42')
        self.assertIsInstance(value, ErrorFallback)
        self.assertIsInstance(value.fallback, Return)
        self.assertEqual(value.fallback.expr.value, 42)

    def test_lambda_closing_dedent(self):
        value = self.rhs('items.on(item => (\n\titem.first()\n\titem.second()\n))')
        self.assertIsInstance(value.args[0], Lambda)
        body = value.args[0].body
        self.assertIsInstance(body, Block)
        self.assertEqual(len(body.body), 2)
        self.assertTrue(all(isinstance(x, Call) for x in body.body))

    def test_layout_suppressed_guard(self):
        value = self.rhs('items.on(item => (\n\titem.good ?\n\t\tr => 1\n\t!\n\t\tr => 2\n))')
        body = value.args[0].body
        self.assertEqual(body.kind, 'Ternary')
        self.assertIsInstance(body.then, Block)
        self.assertIsInstance(body.else_, Block)
        self.assertIsInstance(body.then.body[0], Return)
        self.assertIsInstance(body.else_.body[0], Return)

    def test_declared_map_metadata_defaults(self):
        from dataclasses import fields
        names={field.name for field in fields(MapLiteral)}
        self.assertTrue({'from_shorthand','elements'} <= names)
        first=MapLiteral()
        second=MapLiteral()
        first.elements.append(MapLiteral())
        self.assertFalse(second.from_shorthand)
        self.assertEqual(second.elements,[])
        self.assertNotEqual(MapLiteral(),MapLiteral(from_shorthand=True))

    def test_shorthand_metadata_alias_and_snapshot(self):
        value=self.rhs('{first,second}')
        self.assertTrue(value.from_shorthand)
        self.assertEqual(len(value.elements),2)
        for key,copy in value.pairs:
            self.assertIs(value.elements[value.pairs.index((key,copy))],key)
            self.assertIsNot(key,copy)
            self.assertEqual((key.line,key.col,key.name),(copy.line,copy.col,copy.name))
        value.pairs[0][0].name='changed'
        self.assertEqual(value.pairs[0][1].name,'first')

    def test_invalid_shorthand_builder_result(self):
        from u2c.ast_nodes import Identifier
        parser=Parser(tokenize(''))
        key=Identifier(name='first')
        pairs=[(key,None),(None,None)]
        self.assertIsNone(parser._make_shorthand_map(pairs,1,1))
        self.assertIs(pairs[0][0],key)
        self.assertEqual(key.name,'first')

    def test_explicit_map_and_set_have_no_shorthand_metadata(self):
        for text in ['{}','{:}','{1,2}','{key:1}','{...base,key}']:
            value=self.rhs(text)
            self.assertFalse(value.from_shorthand,text)
            self.assertEqual(value.elements,[],text)

    def test_declared_metadata_drives_set_hint(self):
        from u2c.linter import lint
        source='f go() -> I\n\taa = 20\n\tbb = 22\n\tvalues: {I} = {aa,bb}\n\tr => values.len\n'
        errors,_,program,_=lint(source)
        self.assertEqual(errors,[])
        value=program.body[0].body[2].init
        self.assertTrue(value.from_shorthand)
        self.assertTrue(value.is_set)
        self.assertTrue(all(item is None for _,item in value.pairs))
        self.assertIs(value.pairs[0][0],value.elements[0])

    def test_set_hint_replaces_warm_map_cache(self):
        from u2c.linter import Linter
        from u2c.ast_nodes import Identifier,ModType
        checker=Linter('')
        checker.declare('first',ModType('I'),Identifier())
        value=self.rhs('{first}')
        before=checker.infer_type(value)
        self.assertEqual(before.base,'{S:I}')
        checker._type_hint=ModType('{I}')
        after=checker.infer_type(value)
        self.assertEqual(after.base,'{I}')
        self.assertTrue(value.is_set)
        self.assertIsNone(value.pairs[0][1])

    def test_lambda_mixed_parameters_retain_real_type_and_names(self):
        from u2c.ast_nodes import ModType,ListDestructure
        value=self.rhs('(head: U, [left,right], tail) => head')
        self.assertIsInstance(value,Lambda)
        self.assertEqual(value.params[0][0],'head')
        self.assertIsInstance(value.params[0][1],ModType)
        self.assertEqual(value.params[0][1].base,'U32')
        self.assertIsInstance(value.params[1],ListDestructure)
        self.assertEqual(value.params[1].names,['left','right'])
        self.assertEqual(value.params[2],'tail')

    def test_incomplete_destructure_never_accepts_a_partial_lambda(self):
        for source in ('([aa) => 1','([aa,bb) => 2','(first,[aa) => 3'):
            with self.subTest(source=source):
                parser=Parser(tokenize(source));value=parser.parse_expr()
                self.assertNotIsInstance(value,Lambda)
                self.assertTrue(parser.errors)
                self.assertGreater(parser.pos,0)

    def test_bad_identifier_payload_cannot_enter_parameter_list(self):
        from u2c.tokenizer import Token,TK_IDENT
        tokens=tokenize('(name) => 1')
        for i,token in enumerate(tokens):
            if token.kind==TK_IDENT:
                tokens[i]=Token(TK_IDENT,42,token.line,token.col)
        parser=Parser(tokens);value=parser.parse_expr()
        self.assertNotIsInstance(value,Lambda)

    def test_paren_block_keeps_locations_and_all_statements(self):
        value=self.rhs('(first()\nsecond())')
        self.assertIsInstance(value,Block)
        self.assertEqual([item.func.name for item in value.body],['first','second'])
        self.assertEqual(value.line,1)
        self.assertGreater(value.col,0)

if __name__ == '__main__':
    unittest.main()
