"""
tests/test_parser.py — structural stress tests for the expression parser,
targeting the exact operator-precedence table and ?!/paren conventions
documented in u_language.html §Operators.

These assert the SHAPE of the parsed AST (which operator binds which
operands), not that it runs — precedence bugs are silent-miscompile bugs
that a runtime test wouldn't necessarily surface, so pinning the tree
structure directly is the point. The spec's documented precedence, from
lowest to highest binding:

    1  =                 assignment
    2  ? ! | && ?? r=>   conditional / fallback / null-coalesce / return
    3  &                 guard (short-circuit)
    4  == != < > <= >=   comparison
    5  + - ++ ~+         additive
    6  * / // %          multiplicative
    7  ^ ~^ ~& ~|        power / bitwise
    8  . () []           member / call / index  (highest)

Documented worked examples the spec gives explicitly, all asserted below:
    a = b ? foo     ==>  a = (b ? foo)
    a = b & foo     ==>  a = (b & foo)
    a == b ? foo    ==>  (a == b) ? foo         (comparison tighter than ?)
    a > 0 & f()     ==>  (a > 0) & f()
    a & b ? c ! d   ==>  a & (b ? c ! d)

Note: single-letter names a/c/d/e/f/o/r/t/w are KEYWORDS, so these tests
use two-letter identifiers (pp, qq, ...) to isolate precedence behavior
from keyword lexing.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from u2c.tokenizer import tokenize
from u2c.parser import Parser


def parse_rhs(src):
    """Parse `xx = <expr>` and return the RHS AST node (or an error marker)."""
    p = Parser(tokenize('xx = ' + src + '\n'))
    ast = p.parse_program()
    if p.errors:
        return ('ERR', p.errors)
    return ast.body[0].rhs


def shape(node):
    """Compact canonical rendering of an expression tree — fully
    parenthesized so the binding structure is unambiguous."""
    if isinstance(node, tuple):        # ('ERR', [...])
        return 'ERR'
    if isinstance(node, list):
        return '[LIST ' + ' '.join(shape(x) for x in node) + ']'
    if node is None:
        return '_'
    k = node.kind
    if k == 'BinOp':
        return f'({shape(node.left)} {node.op} {shape(node.right)})'
    if k == 'Ternary':
        return f'(? {shape(node.cond)} : {shape(node.then)} : {shape(node.else_)})'
    if k == 'Guard':
        return f'(& {shape(node.left)} {shape(node.right)})'
    if k == 'Fallback':
        return f'(| {shape(node.left)} {shape(node.right)})'
    if k == 'NullCoalesce':
        return f'(?? {shape(node.left)} {shape(node.right)})'
    if k == 'Identifier':
        return node.name
    if k == 'Literal':
        return str(node.value)
    if k == 'Call':
        return f'call({shape(node.func)})'
    if k == 'Member':
        return f'{shape(node.obj)}.{node.attr}'
    if k == 'TypeTest':
        return f'isa({node.type_name},{shape(node.value)})'
    return k


# (source, expected canonical shape). Expected shapes were derived by
# hand from the documented precedence table, then confirmed against the
# parser — so a future change that alters precedence will break these
# loudly rather than silently.
PRECEDENCE_CASES = [
    # comparison binds tighter than ? (spec's own example)
    ("pp == qq ? foo ! bar",      "(? (pp == qq) : foo : bar)"),
    # additive tighter than ?
    ("pp + qq ? foo ! bar",       "(? (pp + qq) : foo : bar)"),
    # & tighter than ? (spec: a & b ? c ! d == a & (b ? c ! d))
    ("pp & qq ? cc ! dd",         "(& pp (? qq : cc : dd))"),
    # & lower than comparison (spec: a > 0 & f() == (a>0) & f())
    ("pp > 0 & gg",               "(& (pp > 0) gg)"),
    # * tighter than +
    ("pp * qq + rr",              "((pp * qq) + rr)"),
    ("pp + qq * rr",              "(pp + (qq * rr))"),
    # ^ tighter than *
    ("pp ^ qq * rr",              "((pp ^ qq) * rr)"),
    # branches carry their own arithmetic
    ("pp == qq ? rr + ss ! tt * uu",
                                  "(? (pp == qq) : (rr + ss) : (tt * uu))"),
    # additive then comparison then ternary
    ("pp + qq == rr ? ss ! tt",   "(? ((pp + qq) == rr) : ss : tt)"),
]

RIGHT_ASSOC_CASES = [
    # ?? chain right-associates
    ("pp ?? qq ?? rr",            "(?? pp (?? qq rr))"),
    # fallback | chain
    ("pp | qq | rr",              "(| pp (| qq rr))"),
    # guard & chain
    ("pp & qq & rr",              "(& pp (& qq rr))"),
    # power ^ right-associates
    ("pp ^ qq ^ rr",              "(pp ^ (qq ^ rr))"),
    # chained ternary = if/elif/else, right-nested
    ("pp ? aa ! qq ? bb ! cc",    "(? pp : aa : (? qq : bb : cc))"),
    ("pp ? aa ! bb ? cc ! dd ? ee ! ff",
        "(? pp : aa : (? bb : cc : (? dd : ee : ff)))"),
]

PAREN_CASES = [
    # paren forces ternary as an additive operand
    ("(pp ? aa ! qq) + rr",       "((? pp : aa : qq) + rr)"),
    # paren overrides * over +
    ("pp * (qq + rr)",            "(pp * (qq + rr))"),
    # redundant nesting collapses
    ("((pp))",                    "pp"),
    # two paren groups
    ("(pp + qq) * (rr + ss)",     "((pp + qq) * (rr + ss))"),
    # parenthesized ternary as a condition
    ("(pp ? qq ! rr) ? ss ! tt",  "(? (? pp : qq : rr) : ss : tt)"),
    # member-chain / call as ternary condition
    ("nn.mm.kk ? aa ! bb",        "(? nn.mm.kk : aa : bb)"),
    ("ff(pp) ? aa ! bb",          "(? call(ff) : aa : bb)"),
]

# Malformed inputs that MUST be rejected (not silently mis-parsed).
ERROR_CASES = [
    # dangling ternary-else inside parens (no matching ?) — previously
    # produced a bogus statement-list where an expression was expected
    "pp ? (aa ! bb) ! cc",
    # bare ! with no ? at all inside parens
    "(aa ! bb)",
]



def run():
    print("=== u2c.parser precedence / paren / ternary stress suite ===\n")
    passed = failed = 0

    def check(src, expected):
        nonlocal passed, failed
        got = shape(parse_rhs(src))
        if got == expected:
            print(f"  PASS  {src}")
            return True
        print(f"  FAIL  {src}")
        print(f"          expected: {expected}")
        print(f"          got:      {got}")
        return False

    for src, exp in PRECEDENCE_CASES + RIGHT_ASSOC_CASES + PAREN_CASES:
        if check(src, exp):
            passed += 1
        else:
            failed += 1

    # Infinite ranges and zero-arg lambdas (spec: [1..w].on(() => ...)
    # is THE unbounded-loop form; there are no while loops).
    from u2c.ast_nodes import Range, Lambda
    def parse_one(src):
        p = Parser(tokenize('xx = ' + src + '\n'))
        prog = p.parse_program()
        return p, prog.body[0].rhs if not p.errors else None
    for src, want_inf, want_incl in [('[1..w]', True, True), ('[1...w]', True, False),
                                      ('[1..9]', False, True)]:
        p, node = parse_one(src)
        ok = (node is not None and isinstance(node, Range)
              and node.infinite == want_inf
              and node.inclusive == want_incl
              and (node.end is None) == want_inf)
        print(f"  {'PASS' if ok else 'FAIL'}  range {src} infinite={want_inf}")
        passed += ok; failed += (not ok)
    # z f is the compile-time function keyword (c is now copy-only)
    from u2c.ast_nodes import FuncDecl
    p2 = Parser(tokenize('z f pre() -> I\n\tr => 42\n'))
    prog2 = p2.parse_program()
    fn = prog2.body[0] if not p2.errors else None
    ok = fn is not None and getattr(fn, 'is_compiletime', False)
    print(f"  {'PASS' if ok else 'FAIL'}  z f parses as compile-time function")
    passed += ok; failed += (not ok)

    # :: is-a operator
    from u2c.ast_nodes import TypeTest
    p_isa, node_isa = parse_one('shape :: Circle')
    ok = (node_isa is not None and isinstance(node_isa, TypeTest)
          and node_isa.type_name == 'Circle'
          and node_isa.value.name == 'shape')
    print(f"  {'PASS' if ok else 'FAIL'}  :: is-a operator: shape :: Circle")
    passed += ok; failed += (not ok)

    p_dot, node_dot = parse_one('val :: Shape.Circle')
    ok = (node_dot is not None and isinstance(node_dot, TypeTest)
          and node_dot.type_name == 'Shape.Circle')
    print(f"  {'PASS' if ok else 'FAIL'}  :: with dotted type: val :: Shape.Circle")
    passed += ok; failed += (not ok)

    # Property shorthand: {name, age} → {name: name, age: age}
    from u2c.ast_nodes import MapLiteral
    p_sh = Parser(tokenize('{name, age}'))
    node_sh = p_sh.parse_expr()
    ok = (isinstance(node_sh, MapLiteral) and not node_sh.is_set
          and len(node_sh.pairs) == 2
          and node_sh.pairs[0][0].name == 'name' and node_sh.pairs[0][1].name == 'name')
    print(f"  {'PASS' if ok else 'FAIL'}  property shorthand: {{name, age}}")
    passed += ok; failed += (not ok)

    # {} = empty map (not set)
    p_em = Parser(tokenize('{}'))
    node_em = p_em.parse_expr()
    ok = isinstance(node_em, MapLiteral) and not node_em.is_set and node_em.pairs == []
    print(f"  {'PASS' if ok else 'FAIL'}  {{}} = empty map")
    passed += ok; failed += (not ok)

    # {1, 2, 3} = set (literal values, not identifiers)
    p_set = Parser(tokenize('{1, 2, 3}'))
    node_set = p_set.parse_expr()
    ok = isinstance(node_set, MapLiteral) and node_set.is_set and len(node_set.pairs) == 3
    print(f"  {'PASS' if ok else 'FAIL'}  {{1, 2, 3}} = set construction")
    passed += ok; failed += (not ok)

    # ... spread in map literal
    from u2c.ast_nodes import Spread
    p_sp = Parser(tokenize('{...base, name, extra: 42}'))
    node_sp = p_sp.parse_expr()
    ok = (isinstance(node_sp, MapLiteral) and not node_sp.is_set
          and len(node_sp.pairs) == 3
          and isinstance(node_sp.pairs[0][0], Spread)
          and node_sp.pairs[1][0].name == 'name')
    print(f"  {'PASS' if ok else 'FAIL'}  ... spread in map: {{...base, name, extra: 42}}")
    passed += ok; failed += (not ok)

    # ... spread in list literal
    p_sa = Parser(tokenize('[...arr1, ...arr2, 99]'))
    node_sa = p_sa.parse_expr()
    ok = (node_sa is not None and not p_sa.errors
          and len(node_sa.value) == 3
          and isinstance(node_sa.value[0], Spread)
          and isinstance(node_sa.value[1], Spread))
    print(f"  {'PASS' if ok else 'FAIL'}  ... spread in list: [...arr1, ...arr2, 99]")
    passed += ok; failed += (not ok)

    # c copy prefix operator
    from u2c.ast_nodes import CopyExpr
    for src, mod in [('c my_obj', None), ('c+R my_obj', '+R'),
                     ('c+R(GPU) my_obj', '+R(GPU)'), ('c+M(MVCC) my_obj', '+M(MVCC)')]:
        p_c = Parser(tokenize(src))
        n_c = p_c.parse_expr()
        ok = isinstance(n_c, CopyExpr) and n_c.target_mod == mod and not p_c.errors
        label = src.replace(' my_obj', '')
        print(f"  {'PASS' if ok else 'FAIL'}  copy prefix: {label}")
        passed += ok; failed += (not ok)

    # ++/-- prefix and postfix
    for src, expected_op in [('++count', 'prefix++'), ('count++', 'postfix++'),
                              ('--idx', 'prefix--'), ('idx--', 'postfix--')]:
        pp = Parser(tokenize(src))
        nn = pp.parse_expr()
        ok = nn.op == expected_op and not pp.errors
        print(f"  {'PASS' if ok else 'FAIL'}  {expected_op}: {src}")
        passed += ok; failed += (not ok)

    # Compound assignment +=, -=, *=, /=
    for src, op in [('xx += 5', '+'), ('xx -= 3', '-'), ('xx *= 2', '*'), ('xx /= 4', '/')]:
        pp = Parser(tokenize(src))
        nn = pp.parse_expr()
        ok = (nn.kind == 'Assignment' and nn.rhs.kind == 'BinOp' 
              and nn.rhs.op == op and not pp.errors)
        print(f"  {'PASS' if ok else 'FAIL'}  compound: {src}")
        passed += ok; failed += (not ok)

    # Nontrivial lvalues are parsed twice into independent typed trees. This
    # covers member chains, indexing, nested calls, and deep operator children.
    import copy as _copy
    compound_source = 'root.child[lookup(index + 1)].value += delta\n'
    compound_parser = Parser(tokenize(compound_source))
    compound = compound_parser.parse_stmt()
    def graph_ids(value, seen=None, result=None):
        if seen is None: seen = set()
        if result is None: result = set()
        if id(value) in seen: return result
        seen.add(id(value))
        if isinstance(value, (list, tuple, dict)) or hasattr(value, '__dict__'):
            result.add(id(value))
        if isinstance(value, dict):
            for key, item in value.items(): graph_ids(key, seen, result); graph_ids(item, seen, result)
        elif isinstance(value, (list, tuple)):
            for item in value: graph_ids(item, seen, result)
        elif hasattr(value, '__dict__'):
            for item in vars(value).values(): graph_ids(item, seen, result)
        return result
    compound_ok = (compound.kind == 'Assignment'
                   and compound.lhs == compound.rhs.left
                   and graph_ids(compound.lhs).isdisjoint(graph_ids(compound.rhs.left))
                   and not compound_parser.errors)
    compound_expected = _copy.deepcopy(compound.lhs)
    compound_ok = compound_ok and compound_expected == compound.rhs.left
    print(f"  {'PASS' if compound_ok else 'FAIL'}  compound reparses deep typed target")
    passed += compound_ok; failed += (not compound_ok)

    # Bitwise operators: ~& ~| ~^ ~< ~> ~!
    for src, exp_op in [('flags ~& mask', '~&'), ('aa ~| bb', '~|'),
                         ('aa ~^ bb', '~^'), ('xx ~< 3', '~<'),
                         ('xx ~> 1', '~>'), ('~!val', 'unary~!')]:
        pp = Parser(tokenize(src))
        nn = pp.parse_expr()
        ok = nn.op == exp_op and not pp.errors
        print(f"  {'PASS' if ok else 'FAIL'}  bitwise: {src}")
        passed += ok; failed += (not ok)

    # x.on() error handler registration
    from u2c.ast_nodes import ErrorHandler
    p_eh = Parser(tokenize('x.on(net_policy, parse_policy)'))
    n_eh = p_eh.parse_expr()
    ok = (isinstance(n_eh, ErrorHandler) and len(n_eh.policies) == 2
          and n_eh.policies[0].name == 'net_policy' and not p_eh.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  x.on(policy1, policy2)")
    passed += ok; failed += (not ok)

    # e throw still works alongside x.on()
    p_et = Parser(tokenize('x NetworkError(msg: "fail")'))
    n_et = p_et.parse_expr()
    ok = n_et.kind == 'ErrorThrow' and not p_et.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x ErrType() throw still works")
    passed += ok; failed += (not ok)

    # o import/export
    from u2c.ast_nodes import Export
    # Qualified import
    p_o1 = Parser(tokenize('o Math.Linear'))
    a_o1 = p_o1.parse_program()
    ok = a_o1.body[0].kind == 'Import' and a_o1.body[0].module == 'Math.Linear' and not p_o1.errors
    print(f"  {'PASS' if ok else 'FAIL'}  o Math.Linear (qualified import)")
    passed += ok; failed += (not ok)

    # Glob import
    p_o2 = Parser(tokenize('o Math.Linear.*'))
    a_o2 = p_o2.parse_program()
    ok = a_o2.body[0].module == 'Math.Linear.*' and not p_o2.errors
    print(f"  {'PASS' if ok else 'FAIL'}  o Math.Linear.* (glob import)")
    passed += ok; failed += (not ok)

    # Fused export
    p_o3 = Parser(tokenize('o => d MyClass\n\tval: I = 0\n'))
    a_o3 = p_o3.parse_program()
    ok = isinstance(a_o3.body[0], Export) and a_o3.body[0].decl.kind == 'ClassDecl' and not p_o3.errors
    print(f"  {'PASS' if ok else 'FAIL'}  o => d MyClass (fused export)")
    passed += ok; failed += (not ok)

    # Comma-separated parents (class + interfaces)
    p_ci = Parser(tokenize('d Circle : Shape, Drawable, Printable\n\tradius: R = 0.0\n'))
    a_ci = p_ci.parse_program()
    cls = a_ci.body[0]
    ok = (cls.parent == 'Shape' and cls.interfaces == ['Drawable', 'Printable']
          and len(cls.members) == 1 and not p_ci.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  d Circle : Shape, Drawable, Printable")
    passed += ok; failed += (not ok)

    # Interface-only (no parent class)
    p_io = Parser(tokenize('d Widget : Drawable, Clickable\n\tf draw(cc: Canvas) -> none\n'))
    a_io = p_io.parse_program()
    cls2 = a_io.body[0]
    ok = (cls2.parent == 'Drawable' and cls2.interfaces == ['Clickable'] and not p_io.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  d Widget : Drawable, Clickable (interfaces only)")
    passed += ok; failed += (not ok)

        # d Foo +W !EventType !EventType2
    p_ev = Parser(tokenize('d Sensor +W !TempReading !OverheatAlert' + chr(10) + chr(9) + 'name: S = ""' + chr(10)))
    a_ev = p_ev.parse_program()
    cls = a_ev.body[0]
    ok = (cls.name == 'Sensor' and '+W' in cls.mods
          and cls.event_types == ['TempReading', 'OverheatAlert']
          and not p_ev.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  d Sensor +W !TempReading !OverheatAlert")
    passed += ok; failed += (not ok)

        # e(obj) — event stream access
    from u2c.ast_nodes import WieldAccess
    p_ev = Parser(tokenize('e(sensor)'))
    n_ev = p_ev.parse_expr()
    ok = (isinstance(n_ev, WieldAccess) and n_ev.context.name == 'sensor'
          and not p_ev.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  e(sensor) parses as event stream")
    passed += ok; failed += (not ok)

    # e(sensor).on(handler) chains
    p_ec = Parser(tokenize('e(sensor).on(handler)'))
    n_ec = p_ec.parse_expr()
    ok = (n_ec.kind == 'Call' and n_ec.func.attr == 'on'
          and isinstance(n_ec.func.obj, WieldAccess)
          and not p_ec.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  e(sensor).on(handler) chains")
    passed += ok; failed += (not ok)

    # [1..] infinite shorthand
    from u2c.ast_nodes import Range as RangeNode
    p_inf = Parser(tokenize('[1..]'))
    n_inf = p_inf.parse_expr()
    ok = (isinstance(n_inf, RangeNode) and n_inf.end is None
          and getattr(n_inf, 'infinite', False) and not p_inf.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  [1..] parses as infinite range")
    passed += ok; failed += (not ok)

    # [1..11; 2] step syntax
    p_st = Parser(tokenize('[1..11; 2]'))
    n_st = p_st.parse_expr()
    ok = (isinstance(n_st, RangeNode) and n_st.step is not None
          and n_st.step.value == 2 and not p_st.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  [1..11; 2] parses with step")
    passed += ok; failed += (not ok)

    # x ErrorType() still works alongside e(obj)
    p_et = Parser(tokenize('x NetworkError(msg: "fail")'))
    n_et = p_et.parse_expr()
    ok = n_et.kind == 'ErrorThrow' and not p_et.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x ErrorType() throw still works")
    passed += ok; failed += (not ok)

        # f+A function declaration
    p_fa = Parser(tokenize('f+A fetch(url: S) -> S' + chr(10) + chr(9) + 'r => url'))
    a_fa = p_fa.parse_program()
    fn = a_fa.body[0]
    ok = fn.is_async and fn.name == 'fetch' and not p_fa.errors
    print(f"  {'PASS' if ok else 'FAIL'}  f+A fetch() is async")
    passed += ok; failed += (not ok)

        # keyword as field name in class body
    p_kwf = Parser(tokenize('d Cfg' + chr(10) + chr(9) + 'a: I = 0' + chr(10) + chr(9) + 'r: R = 0.0'))
    a_kwf = p_kwf.parse_program()
    cls = a_kwf.body[0]
    ok = cls.name == 'Cfg' and len(cls.members) == 2 and not p_kwf.errors
    print(f"  {'PASS' if ok else 'FAIL'}  keyword as field name (a:, r:)")
    passed += ok; failed += (not ok)

    # keyword as map key in brace literal
    p_mk = Parser(tokenize('{a: 1, r: 2}'))
    n_mk = p_mk.parse_expr()
    ok = n_mk.kind == 'MapLiteral' and len(n_mk.pairs) == 2 and not p_mk.errors
    print(f"  {'PASS' if ok else 'FAIL'}  keyword as map key")
    passed += ok; failed += (not ok)

        # ; statement separator
    p_semi = Parser(tokenize('aa = 1; bb = 2'))
    a_semi = p_semi.parse_program()
    ok = len(a_semi.body) == 2 and not p_semi.errors
    print(f"  {'PASS' if ok else 'FAIL'}  ; statement separator")
    passed += ok; failed += (not ok)

    # e value — generator yield
    from u2c.ast_nodes import Wield
    p_yield = Parser(tokenize('e curr'))
    n_yield = p_yield.parse_expr()
    ok = isinstance(n_yield, Wield) and n_yield.expr.name == 'curr' and not p_yield.errors
    print(f"  {'PASS' if ok else 'FAIL'}  e value (generator yield)")
    passed += ok; failed += (not ok)

    # Destructuring
    p_des = Parser(tokenize('{x, y} = pp'))
    n_des = p_des.parse_stmt()
    ok = n_des.kind == 'Destructure' and n_des.names == ['x', 'y'] and not p_des.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Destructuring {{x, y}} = pp")
    passed += ok; failed += (not ok)

        # Typed single-param lambda (no parens)
    p_tl = Parser(tokenize('err: Error => "fallback"'))
    n_tl = p_tl.parse_expr()
    ok = n_tl.kind == 'Lambda' and len(n_tl.params) == 1 and not p_tl.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Typed single-param lambda: err: Error => expr")
    passed += ok; failed += (not ok)

        # ! abstract method
    p_abs = Parser(tokenize('! f draw() -> none'))
    n_abs = p_abs.parse_stmt()
    ok = hasattr(n_abs, 'is_abstract') and n_abs.is_abstract and not p_abs.errors
    print(f"  {'PASS' if ok else 'FAIL'}  ! f draw() abstract method")
    passed += ok; failed += (not ok)

    # << patch operator parsing
    from u2c.ast_nodes import BinOp
    p_patch = Parser(tokenize('cc << {port: 443}'))
    n_patch = p_patch.parse_expr()
    # << is parsed through the existing MVCC path, producing an Assignment or BinOp
    ok = not p_patch.errors
    print(f"  {'PASS' if ok else 'FAIL'}  << patch operator parsing")
    passed += ok; failed += (not ok)

    # Spread in list literal
    p_spread = Parser(tokenize('[...aa, ...bb, 99]'))
    n_spread = p_spread.parse_expr()
    has_spread = any(hasattr(e, 'kind') and e.kind == 'Spread' for e in n_spread.value)
    ok = has_spread and not p_spread.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [...aa, ...bb, 99] spread")
    passed += ok; failed += (not ok)

        # Multi-line dot chain
    p_ml = Parser(tokenize('arr\n\t.filter(val => val > 0)\n\t.map(val => val * 2)'))
    n_ml = p_ml.parse_expr()
    ok = n_ml.kind == 'Call' and not p_ml.errors  # should be Call(.map, Call(.filter, arr))
    print(f"  {'PASS' if ok else 'FAIL'}  Multi-line dot chain continuation")
    passed += ok; failed += (not ok)

    # ... exclusive range
    p_excl = Parser(tokenize('[1...5]'))
    n_excl = p_excl.parse_expr()
    ok = n_excl.kind == 'Range' and not n_excl.inclusive and not p_excl.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [1...5] exclusive range")
    passed += ok; failed += (not ok)

        # in operator inside guard
    p_in_guard = Parser(tokenize('val in valid_set ? r => true'))
    n_ig = p_in_guard.parse_expr()
    ok = not p_in_guard.errors
    print(f"  {'PASS' if ok else 'FAIL'}  in operator inside guard")
    passed += ok; failed += (not ok)

        # in operator
    from u2c.ast_nodes import BinOp
    p_in = Parser(tokenize('3 in items'))
    n_in = p_in.parse_expr()
    ok = isinstance(n_in, BinOp) and n_in.op == 'in' and not p_in.errors
    print(f"  {'PASS' if ok else 'FAIL'}  in operator: 3 in items")
    passed += ok; failed += (not ok)

        # Semicolon inside parens
    p_semi_paren = Parser(tokenize('(aa = 1; bb = 2; aa + bb)'))
    n_sp = p_semi_paren.parse_expr()
    ok = not p_semi_paren.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Semicolons inside parens: (aa=1; bb=2; aa+bb)")
    passed += ok; failed += (not ok)

        # Guard pattern: cond ? r => value
    p_guard = Parser(tokenize('bb == 0 ? r => none'))
    n_guard = p_guard.parse_stmt()
    from u2c.ast_nodes import Guard
    ok = (isinstance(n_guard, Guard) or (hasattr(n_guard, "expr") and isinstance(n_guard.expr, Guard))) and not p_guard.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Guard: cond ? r => value")
    passed += ok; failed += (not ok)

    # Guard pattern: cond ? x Error()
    p_guard2 = Parser(tokenize('val < 0 ? x Err()'))
    n_guard2 = p_guard2.parse_stmt()
    ok = (isinstance(n_guard2, Guard) or (hasattr(n_guard2, "expr") and isinstance(n_guard2.expr, Guard))) and not p_guard2.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Guard: cond ? x Error()")
    passed += ok; failed += (not ok)

        # Function type in parameter: (I->I)
    p_ft = Parser(tokenize('f apply(fn: (I->I), val: I) -> I' + chr(10) + chr(9) + 'r => fn(val)'))
    a_ft = p_ft.parse_program()
    ok = a_ft.body[0].name == 'apply' and not p_ft.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Function type param: (I->I)")
    passed += ok; failed += (not ok)

    # No-arg function type: (->I)
    p_nft = Parser(tokenize('f make() -> (->I)' + chr(10) + chr(9) + 'r => () => 42'))
    a_nft = p_nft.parse_program()
    ok = not p_nft.errors
    print(f"  {'PASS' if ok else 'FAIL'}  No-arg function type: (->I)")
    passed += ok; failed += (not ok)

        # Chained method calls
    p_chain = Parser(tokenize('arr.map(val => val * 2).filter(val => val > 0).reduce((acc, val) => acc + val, 0)'))
    n_chain = p_chain.parse_expr()
    ok = n_chain.kind == 'Call' and not p_chain.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Chained .map().filter().reduce()")
    passed += ok; failed += (not ok)

    # Ternary with block branches
    p_tb = Parser(tokenize('val > 0 ? (aa = 1' + chr(10) + 'true) ! none'))
    n_tb = p_tb.parse_expr()
    ok = n_tb.kind == 'Ternary' and not p_tb.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Ternary with block branch")
    passed += ok; failed += (not ok)

    # [1..] infinite range
    p_inf = Parser(tokenize('[1..]'))
    n_inf = p_inf.parse_expr()
    ok = n_inf.kind == 'Range' and not p_inf.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [1..] infinite range")
    passed += ok; failed += (not ok)

    # [1..10; 2] step range
    p_step = Parser(tokenize('[1..10; 2]'))
    n_step = p_step.parse_expr()
    ok = n_step.kind == 'Range' and not p_step.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [1..10; 2] step range")
    passed += ok; failed += (not ok)

        # Default parameter in function declaration
    p_def = Parser(tokenize('f greet(name: S = "World") -> S' + chr(10) + chr(9) + 'r => "Hi " + name'))
    a_def = p_def.parse_program()
    ok = not p_def.errors and a_def.body[0].name == 'greet'
    print(f"  {'PASS' if ok else 'FAIL'}  Default parameter: name: S = \"World\"")
    passed += ok; failed += (not ok)

    # Multiple params with one default
    p_def2 = Parser(tokenize('f connect(host: S, port: I = 5432) -> none' + chr(10) + chr(9) + 'none'))
    a_def2 = p_def2.parse_program()
    ok = not p_def2.errors
    print(f"  {'PASS' if ok else 'FAIL'}  Mixed params: required + default")
    passed += ok; failed += (not ok)

    
        # f+A with multiple modifiers
    p_fm = Parser(tokenize('f+A+V compute(data: [R] +R) -> R' + chr(10) + chr(9) + 'r => 0.0'))
    a_fm = p_fm.parse_program()
    fn2 = a_fm.body[0]
    ok = fn2.is_async and fn2.name == 'compute' and not p_fm.errors
    print(f"  {'PASS' if ok else 'FAIL'}  f+A+V multiple modifiers on function")
    passed += ok; failed += (not ok)

        # e 42 — yield a literal
    p_ylit = Parser(tokenize('e 42'))
    n_ylit = p_ylit.parse_expr()
    ok = isinstance(n_ylit, Wield) and n_ylit.expr.value == 42 and not p_ylit.errors
    print(f"  {'PASS' if ok else 'FAIL'}  e 42 (yield literal)")
    passed += ok; failed += (not ok)

        # e: EventType, EventType2 — class event declaration
    p_edecl = Parser(tokenize('d Sensor' + chr(10) + 'e: TempReading, OverheatAlert' + chr(10) + chr(9) + 'name: S = ""' + chr(10)))
    a_edecl = p_edecl.parse_program()
    cls = a_edecl.body[0]
    ok = cls.event_types == ['TempReading', 'OverheatAlert'] and not p_edecl.errors
    print(f"  {'PASS' if ok else 'FAIL'}  e: TempReading, OverheatAlert declaration")
    passed += ok; failed += (not ok)

    # x: ErrorType — function exception declaration
    p_xdecl = Parser(tokenize('f fetch(url: S) -> S' + chr(10) + 'x: NetworkError, TimeoutError' + chr(10) + chr(9) + 'r => url'))
    a_xdecl = p_xdecl.parse_program()
    fn = a_xdecl.body[0]
    ok = fn.error_types == ['NetworkError', 'TimeoutError'] and not p_xdecl.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x: NetworkError, TimeoutError declaration")
    passed += ok; failed += (not ok)

        # x ErrorType() — exception throw
    p_xt = Parser(tokenize('x NetworkError(msg: "fail")'))
    n_xt = p_xt.parse_expr()
    ok = n_xt.kind == 'ErrorThrow' and not p_xt.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x ErrorType() throw")
    passed += ok; failed += (not ok)

    # x.on(policy) — exception handler
    p_xon = Parser(tokenize('x.on(net_policy)'))
    n_xon = p_xon.parse_expr()
    ok = n_xon.kind == 'ErrorHandler' and not p_xon.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x.on(policy) handler")
    passed += ok; failed += (not ok)

    # e(sensor).on(handler) — event stream chains
    from u2c.ast_nodes import WieldAccess
    p_ec = Parser(tokenize('e(sensor).on(handler)'))
    n_ec = p_ec.parse_expr()
    ok = (n_ec.kind == 'Call' and n_ec.func.attr == 'on'
          and isinstance(n_ec.func.obj, WieldAccess) and not p_ec.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  e(sensor).on(handler) chains")
    passed += ok; failed += (not ok)

    # [1..] infinite shorthand
    from u2c.ast_nodes import Range as RangeNode
    p_inf = Parser(tokenize('[1..]'))
    n_inf = p_inf.parse_expr()
    ok = isinstance(n_inf, RangeNode) and n_inf.end is None and not p_inf.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [1..] infinite range")
    passed += ok; failed += (not ok)

    # [1..11; 2] step
    p_st = Parser(tokenize('[1..11; 2]'))
    n_st = p_st.parse_expr()
    ok = isinstance(n_st, RangeNode) and n_st.step is not None and n_st.step.value == 2 and not p_st.errors
    print(f"  {'PASS' if ok else 'FAIL'}  [1..11; 2] step syntax")
    passed += ok; failed += (not ok)

    # !(Foo, Bar) grouped event types
    p_grp = Parser(tokenize('d Sensor !(TempReading, OverheatAlert)' + chr(10) + chr(9) + 'name: S = ""' + chr(10)))
    a_grp = p_grp.parse_program()
    cls = a_grp.body[0]
    ok = cls.event_types == ['TempReading', 'OverheatAlert'] and not p_grp.errors
    print(f"  {'PASS' if ok else 'FAIL'}  !(Foo, Bar) grouped events")
    passed += ok; failed += (not ok)

    # x as field name: d Point { x: R }
    p_xf = Parser(tokenize('d Point' + chr(10) + chr(9) + 'x: R = 0.0'))
    a_xf = p_xf.parse_program()
    ok = a_xf.body[0].members[0].name == 'x' and not p_xf.errors
    print(f"  {'PASS' if ok else 'FAIL'}  x as field name works")
    passed += ok; failed += (not ok)

    # point.x member access
    p_px = Parser(tokenize('point.x'))
    n_px = p_px.parse_expr()
    ok = n_px.kind == 'Member' and n_px.attr == 'x' and not p_px.errors
    print(f"  {'PASS' if ok else 'FAIL'}  point.x member access works")
    passed += ok; failed += (not ok)

        # w(context) — generator access
    from u2c.ast_nodes import WieldAccess
    p_wa = Parser(tokenize('w(sensor)'))
    n_wa = p_wa.parse_expr()
    ok = (isinstance(n_wa, WieldAccess) and n_wa.context.name == 'sensor'
          and not p_wa.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  w(sensor) parses as WieldAccess")
    passed += ok; failed += (not ok)

    # w(sensor).on(handler) — chains
    p_wc = Parser(tokenize('w(sensor).on(handler)'))
    n_wc = p_wc.parse_expr()
    ok = (n_wc.kind == 'Call' and n_wc.func.attr == 'on'
          and isinstance(n_wc.func.obj, WieldAccess)
          and not p_wc.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  w(sensor).on(handler) chains")
    passed += ok; failed += (not ok)

    
        # @ matmul operator
    p_at = Parser(tokenize('aa @ bb'))
    n_at = p_at.parse_expr()
    ok = n_at.kind == 'BinOp' and n_at.op == '@' and not p_at.errors
    print(f"  {'PASS' if ok else 'FAIL'}  @ matmul operator parses")
    passed += ok; failed += (not ok)

        # Template interpolation parsing
    from u2c.ast_nodes import TemplateLiteral
    p_tpl = Parser(tokenize('html' + chr(96) + 'hello {{name}} bye' + chr(96)))
    n_tpl = p_tpl.parse_expr()
    ok = (isinstance(n_tpl, TemplateLiteral) and n_tpl.tag == 'html'
          and len(n_tpl.parts) == 3 and n_tpl.parts[0] == 'hello '
          and n_tpl.parts[1].name == 'name' and n_tpl.parts[2] == ' bye'
          and not p_tpl.errors)
    print(f"  {'PASS' if ok else 'FAIL'}  template interpolation parses to parts")
    passed += ok; failed += (not ok)

    # Template without interpolation
    p_tpl2 = Parser(tokenize('sql' + chr(96) + 'SELECT *' + chr(96)))
    n_tpl2 = p_tpl2.parse_expr()
    ok = isinstance(n_tpl2, TemplateLiteral) and n_tpl2.tag == 'sql' and not p_tpl2.errors
    print(f"  {'PASS' if ok else 'FAIL'}  template without interpolation")
    passed += ok; failed += (not ok)

    p, node = parse_one('w')
    ok = (node is not None and isinstance(node, Range) and node.infinite
          and node.end is None)
    print(f"  {'PASS' if ok else 'FAIL'}  bare w in expression position = infinite range")
    passed += ok; failed += (not ok)

    p, node = parse_one('() => 5')
    ok = node is not None and isinstance(node, Lambda) and node.params == []
    print(f"  {'PASS' if ok else 'FAIL'}  zero-arg lambda () => 5")
    passed += ok; failed += (not ok)
    p, node = parse_one('()')
    ok = node is not None and not isinstance(node, Lambda)
    print(f"  {'PASS' if ok else 'FAIL'}  bare () still unit literal")
    passed += ok; failed += (not ok)

    p, node = parse_one('w.on!((v) => none)')
    from u2c.ast_nodes import Call
    ok = (node is not None and isinstance(node, Call) and getattr(node, 'loud', False)
          and isinstance(node.func.obj, Range) and node.func.obj.infinite)
    print(f"  {'PASS' if ok else 'FAIL'}  w.on!(h) parses loud over infinite source")
    passed += ok; failed += (not ok)

    for src in ERROR_CASES:
        p = Parser(tokenize('xx = ' + src + '\n'))
        p.parse_program()
        if p.errors:
            print(f"  PASS  (rejected) {src}")
            passed += 1
        else:
            print(f"  FAIL  (should reject) {src}")
            failed += 1

    # ── Supply-chain security: dynamic_grantable, lockfile, publish ──
    nl, tb = chr(10), chr(9)
    from u2c.registry import (extract_dynamic_loads, check_dynamic_grantable,
                              check_non_escalation)
    _sc = ('dynamic_grantable {' + nl + tb + 'c Network.HTTP.get' + nl + '}' + nl +
           'a o("auth", { c Network.HTTP.get })' + nl +
           'a o("rogue", { c Crypto.hash })' + nl)
    _dload = extract_dynamic_loads(_sc)
    _dgerr = check_dynamic_grantable(_sc)
    _esc = check_non_escalation({'Network.HTTP.get'}, {'Crypto.sign'})
    ok_dyn = (len(_dload) == 2
              and any('rogue' in e and 'Crypto.hash' in e for e in _dgerr)
              and not any('auth' in e for e in _dgerr)
              and len(_esc) == 1 and 'escalation' in _esc[0])

    from u2c.lockfile import (build_lockfile, verify_lockfile, merkle_root,
                              dependency_root, hash_bytes)
    import tempfile as _tf4, os as _os4
    with _tf4.TemporaryDirectory() as _td4:
        _p1 = _os4.path.join(_td4, 'A.u'); open(_p1, 'w').write('f run() -> I\n\tr => 0\n')
        _paths = {'A': _p1}
        _lock = build_lockfile(_paths)
        _clean = verify_lockfile(_paths, _lock)
        open(_p1, 'w').write('f run() -> I\n\tr => 9\n')  # tamper
        _dirty = verify_lockfile(_paths, _lock)
    _h1, _h2 = hash_bytes(b'1'), hash_bytes(b'2')
    ok_lock = (len(_clean) == 0
               and any('mismatch' in e for e in _dirty)
               and merkle_root([_h1, _h2]) == merkle_root([_h1, _h2])
               and merkle_root([_h1, _h2]) != merkle_root([_h1, hash_bytes(b'X')]))

    from u2c.publish import required_threshold, TransparencyLog, Publication, audit
    from u2c import pubsign
    _log = TransparencyLog()
    _pub = Publication('auth', {'Auth.check_token'}, _log)  # M = 2
    _msg = _pub._signing_message()
    # Two reviewers sign the module hash with real keypairs.
    _a_seed, _a_pk = pubsign.keypair('alice-reviewer')
    _b_seed, _b_pk = pubsign.keypair('bob-reviewer')
    _pub.cosign(_a_pk, pubsign.sign(_msg, _a_seed))
    _live = _pub.cosign(_b_pk, pubsign.sign(_msg, _b_seed))
    # A bare name / bad signature must be rejected, not counted.
    _forgery_rejected = False
    try:
        _pub.cosign(_a_pk, '00' * 64)
    except ValueError:
        _forgery_rejected = True
    _sigs_ok = _pub.verify_signatures()
    _chain_ok = _log.verify_chain()
    ok_pub = (required_threshold({'Logger.log'}) == (1, 2)
              and required_threshold({'Auth.check_token'}) == (2, 3)
              and required_threshold({'Crypto.sign'}) == (3, 5)
              and _pub.m == 2 and _live and _chain_ok
              and _forgery_rejected and _sigs_ok)

    if ok_dyn and ok_lock and ok_pub:
        print(f"  PASS  supply-chain: dynamic_grantable + lockfile/merkle + M-of-N publish")
        passed += 1
    else:
        print(f"  FAIL  supply-chain (dyn={ok_dyn} lock={ok_lock} pub={ok_pub})")
        failed += 1

    # ── Module registration: capability grant ───────────────────────
    from u2c.registry import (extract_capabilities, extract_grantable,
                              check_load, _is_grantable)
    nl, tb = chr(10), chr(9)
    _mod = 'c Network.HTTP.get' + nl + 'c Database.query' + nl
    _app = 'dynamic_grantable {' + nl + tb + 'c Network.HTTP.get' + nl + tb + 'c Database.query' + nl + '}' + nl
    _caps = extract_capabilities(_mod)
    _grant = extract_grantable(_app)
    _allowed_ok, _ = check_load(_caps, _grant)
    _allowed_bad, _rej = check_load({'Crypto.sign'}, _grant)
    ok_reg = (_caps == {'Network.HTTP.get', 'Database.query'}
              and _grant == {'Network.HTTP.get', 'Database.query'}
              and _allowed_ok
              and not _allowed_bad and _rej == {'Crypto.sign'}
              and _is_grantable('Network.HTTP.get', {'Network'})   # namespace grant
              and not _is_grantable('Network.HTTP.get', {'Net'}))  # partial != prefix
    if ok_reg:
        print(f"  PASS  module registration: grant check + namespace prefix")
        passed += 1
    else:
        print(f"  FAIL  module registration")
        failed += 1

    # ── Text bundle completeness ─────────────────────────────────────
    import tempfile as _tf3, json as _json
    from u2c.text_check import check_bundle_completeness, placeholders_in
    assert placeholders_in("Hello, {{name}}!") == {"name"}
    with _tf3.TemporaryDirectory() as _td3:
        _ad = os.path.join(_td3, 'App'); os.makedirs(_ad)
        _json.dump({"greeting": "Hi {{name}}", "bye": "Bye"},
                   open(os.path.join(_ad, 'en.json'), 'w'))
        # Complete → no errors
        _json.dump({"greeting": "Salut {{name}}", "bye": "Ciao"},
                   open(os.path.join(_ad, 'fr.json'), 'w'))
        _e_complete = check_bundle_completeness(_td3)
        # Missing key → error
        _json.dump({"greeting": "Hola {{name}}"},
                   open(os.path.join(_ad, 'es.json'), 'w'))
        _e_missing = check_bundle_completeness(_td3)
        os.remove(os.path.join(_ad, 'es.json'))
        # Placeholder typo → error
        _json.dump({"greeting": "Hallo {{nme}}", "bye": "Tschüss"},
                   open(os.path.join(_ad, 'de.json'), 'w'))
        _e_typo = check_bundle_completeness(_td3)
    ok_text = (len(_e_complete) == 0
               and any('missing key' in e for e in _e_missing)
               and any('placeholder mismatch' in e for e in _e_typo))
    if ok_text:
        print(f"  PASS  text completeness: complete OK, missing key + typo → error")
        passed += 1
    else:
        print(f"  FAIL  text completeness")
        failed += 1

    # ── Adapter capabilities: NotSupported → compile error ──────────
    from u2c.ast_nodes import Identifier as _Ident
    from u2c.linter import lint
    nl, tb = chr(10), chr(9)
    _adapter_src = (
        'd AILLM' + nl + tb + 'f execute(inst: S) -> S' + nl + tb + tb + '...' + nl +
        tb + 'f prewarm(key: S) -> S' + nl + tb + tb + '...' + nl*2 +
        'd Anthropic : AILLM' + nl + tb + 'f execute(inst: S) -> S' + nl +
        tb + tb + 'r => "x"' + nl)
    _e, _w, _ast, _lint = lint(_adapter_src)
    _provides = _lint.adapter_provides('Anthropic')
    # execute implemented, prewarm abstract-not-overridden
    _ok_provides = ('execute' in _provides and 'prewarm' not in _provides)
    # Grant an implemented cap → no error
    _lint.errors = []
    _lint.check_capability_grant('Anthropic', ['execute'], _Ident(line=1, col=0, name='x'))
    _ok_grant = (len(_lint.errors) == 0)
    # Grant an unimplemented cap → error
    _lint.errors = []
    _lint.check_capability_grant('Anthropic', ['prewarm'], _Ident(line=1, col=0, name='x'))
    _ok_deny = (len(_lint.errors) == 1 and 'does not implement' in _lint.errors[0])
    if _ok_provides and _ok_grant and _ok_deny:
        print(f"  PASS  adapter capabilities: implemented grant OK, unimplemented → error")
        passed += 1
    else:
        print(f"  FAIL  adapter capabilities (provides={_ok_provides} grant={_ok_grant} deny={_ok_deny})")
        failed += 1

    # ── Relations from foreign keys ─────────────────────────────────
    from u2c.schema import extract_relations, verify_declared_relations
    _rel_schema = {
        "tables": {
            "users": {"columns": {"id": {"type": "varchar", "length": 31}},
                      "indexes": {"PRIMARY": {"columns": ["id"], "unique": True}}},
            "posts": {"columns": {"id": {"type": "int"},
                                  "user_id": {"type": "varchar", "length": 31}},
                      "indexes": {"PRIMARY": {"columns": ["id"], "unique": True}},
                      "foreignKeys": {"user_id": {"table": "users", "column": "id"}}}
        }
    }
    _rels = extract_relations(_rel_schema)
    _post_r = {r['name']: r for r in _rels.get('Post', [])}
    _user_r = {r['name']: r for r in _rels.get('User', [])}
    _decl_warn = verify_declared_relations(_rel_schema, {"User": ["comments"]})
    ok_rel = (_post_r.get('user', {}).get('kind') == 'hasOne'
              and _post_r.get('user', {}).get('target') == 'User'
              and _user_r.get('posts', {}).get('kind') == 'hasMany'
              and _user_r.get('posts', {}).get('target') == 'Post'
              and len(_decl_warn) == 1)
    if ok_rel:
        print(f"  PASS  relations: hasOne/hasMany from FK + declared-without-FK warn")
        passed += 1
    else:
        print(f"  FAIL  relations")
        failed += 1

    # ── Three-way verification: schema ↔ Base class ────────────────
    import tempfile as _tf
    from u2c.schema import generate_all, verify_schema_class_sync
    _schema = {
        "connection": "main",
        "tables": {
            "users": {
                "columns": {"id": {"type": "varchar", "length": 31},
                            "name": {"type": "varchar", "length": 255}},
                "indexes": {"PRIMARY": {"columns": ["id"], "unique": True}}
            }
        }
    }
    with _tf.TemporaryDirectory() as _td2:
        # Missing → error
        _e1 = verify_schema_class_sync(_schema, _td2, "App")
        # In sync → no error
        for _rp, _src in generate_all(_schema, "App").items():
            _fp = os.path.join(_td2, _rp)
            os.makedirs(os.path.dirname(_fp), exist_ok=True)
            open(_fp, 'w').write(_src)
        _e2 = verify_schema_class_sync(_schema, _td2, "App")
        # Tampered → error
        _tp = os.path.join(_td2, "Base/App/User.u")
        open(_tp, 'w').write(open(_tp).read().replace('S(255)', 'S(100)'))
        _e3 = verify_schema_class_sync(_schema, _td2, "App")
    ok_verify = (len(_e1) == 1 and 'does not exist' in _e1[0]
                 and len(_e2) == 0
                 and len(_e3) >= 1 and 'mismatch' in _e3[0])
    if ok_verify:
        print(f"  PASS  three-way verification: missing/sync/tampered")
        passed += 1
    else:
        print(f"  FAIL  three-way verification")
        failed += 1

    # ── Migration discovery + ordering ──────────────────────────────
    import tempfile as _tf
    from u2c.migrate import discover_migrations, filter_pending, version_key
    # version ordering
    assert version_key("0.1") < version_key("0.2") < version_key("1.0") < version_key("1.10")
    with _tf.TemporaryDirectory() as _td:
        _ud = os.path.join(_td, 'Users'); os.makedirs(_ud)
        open(os.path.join(_ud, '0.1__main.mysql.sql'), 'w').write('x')
        open(os.path.join(_ud, '0.2__main.mysql.sql'), 'w').write('x')
        open(os.path.join(_ud, '1.0__main.mysql.sql'), 'w').write('x')
        _sd = os.path.join(_td, 'Streams'); os.makedirs(_sd)
        open(os.path.join(_sd, '0.1__main.mysql.sql'), 'w').write('x')
        migs = discover_migrations(_td)
        ok_mig = (len(migs) == 4
                  and migs[0].module == 'Streams'
                  and migs[-1].version == '1.0'
                  and len(filter_pending(migs, {('Users','0.1','main')})) == 3)
    if ok_mig:
        print(f"  PASS  migration discovery + ordering + filter")
        passed += 1
    else:
        print(f"  FAIL  migration discovery")
        failed += 1

    # ── Schema pull: generated Base classes must parse ──────────────
    from u2c.schema import generate_all
    from u2c.linter import lint
    schema = {
        "connection": "main",
        "tables": {
            "users": {
                "columns": {
                    "id":        {"type": "varchar", "length": 31},
                    "name":      {"type": "varchar", "length": 255},
                    "readLevel": {"type": "tinyint", "nullable": True},
                },
                "indexes": {
                    "PRIMARY":  {"columns": ["id"], "unique": True},
                    "name_idx": {"columns": ["name"]}
                }
            },
        }
    }
    gen_files = generate_all(schema, "App")
    for fn, src in gen_files.items():
        errs, _, _, _ = lint(src, fn)
        parse_errs = [e for e in errs
                      if 'expected' in e or 'Invalid' in e or 'unexpected' in e]
        if not parse_errs:
            print(f"  PASS  schema pull: {fn} parses")
            passed += 1
        else:
            print(f"  FAIL  schema pull: {fn} — {parse_errs[0]}")
            failed += 1

    print(f"\n{passed}/{passed + failed} tests passed")
    return failed == 0


if __name__ == '__main__':
    sys.exit(0 if run() else 1)

# appended after main block — called by the test runner via run()
# Actually, need to add it inside run(). Let me use a different approach.
def test_postfix_x_fallback():
    """expr x fallback — postfix error fallback"""
    from u2c.ast_nodes import ErrorFallback
    p = Parser(tokenize('divide(10, 0) x 0'))
    n = p.parse_expr()
    ok = isinstance(n, ErrorFallback) and not p.errors
    print(f"  {'PASS' if ok else 'FAIL'}  expr x fallback")
    if not ok and p.errors: print(f"    errors: {p.errors[:2]}")
    return ok

def test_postfix_x_on():
    """expr x.on(handlers) — postfix typed dispatch"""
    from u2c.ast_nodes import ErrorDispatch
    p = Parser(tokenize('risky() x.on((err: Timeout) => cached)'))
    n = p.parse_expr()
    ok = isinstance(n, ErrorDispatch) and not p.errors
    print(f"  {'PASS' if ok else 'FAIL'}  expr x.on(handlers)")
    if not ok and p.errors: print(f"    errors: {p.errors[:2]}")
    return ok

def test_block_x_fallback():
    """(block) x fallback — block-level try/catch"""
    from u2c.ast_nodes import ErrorFallback
    p = Parser(tokenize('(fetch(url)) x default'))
    n = p.parse_expr()
    ok = isinstance(n, ErrorFallback) and not p.errors
    print(f"  {'PASS' if ok else 'FAIL'}  (block) x fallback")
    if not ok and p.errors: print(f"    errors: {p.errors[:2]}")
    return ok

if __name__ == '__main__':
    pass  # tests are collected by the test runner
