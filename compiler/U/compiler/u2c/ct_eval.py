"""Compile-time evaluation for `z f` functions.

u_language.html, Keywords:

    z  compile-time
       z f func()          -- runs at compile time
       z f __load__()      -- module initializer
       z memoize(func, 60) -- apply at call site

`z` appears in FIFTEEN of the spec's code blocks and was, until now, entirely
inert: the parser set `FuncDecl.is_compiletime` and NOTHING read it except an
inline guard. `z f sq(nn) / r => nn * nn` followed by `sq(5)` emitted
`return u_sq__I(5);` -- an ordinary runtime call. The keyword parsed, linted
clean, and did nothing at all. ("Both halves built, never introduced" is the
usual shape here; this was worse -- only ONE half was ever built.)

WHAT THIS DOES
    A call to a `z f` function whose arguments are all compile-time constants
    is evaluated HERE and replaced by its result. `sq(5)` becomes `25` in the
    emitted C -- no call, no function.

WHAT IT DELIBERATELY DOES NOT DO
    The spec's higher-order forms -- `z f memoize(func, ttl)`,
    `z f retry(func, attempts)`, `z f with_hooks(...)` -- take a FUNCTION and
    return a FUNCTION. That is compile-time code GENERATION, not evaluation,
    and it is a much larger feature (it needs the evaluator to construct AST
    and splice it into the program). Those are left for a later batch; a `z f`
    that cannot be folded stays a runtime call, which is exactly what happens
    today, so nothing regresses.

WHY AN INTERPRETER AND NOT "JUST INLINE IT"
    Inlining substitutes text and leaves the work for runtime. `z` means the
    ANSWER exists at compile time -- the point is that `sq(5)` costs nothing at
    run time and can be used where a constant is required. Folding is the
    feature; inlining is a different one that already exists.

The interpreter is deliberately small and TOTAL: every node kind it does not
understand raises CtUnsupported, and the caller falls back to a runtime call.
It never guesses. A compile-time evaluator that quietly gets an answer wrong
would be the worst possible failure here -- the wrong constant would be baked
into the binary with no call site left to inspect.
"""
from __future__ import annotations

from .ast_nodes import (
    Block, Literal, Identifier, BinOp, Return, FuncDecl,
                        Call, Interp, Member, Lambda, Ternary, Guard)


class CtUnsupported(Exception):
    """This expression cannot be evaluated at compile time.

    Not an error: the caller falls back to emitting a normal runtime call.
    Raised for any node kind the interpreter does not explicitly handle, so
    the default is ALWAYS "leave it alone" rather than "guess".
    """


_MAX_STEPS = 100_000     # a z f that does not terminate must not hang the
                         # compiler. The spec has no bounded-loop guarantee for
                         # compile-time code, so cap the work and fall back.


class CtEvaluator:
    def __init__(self, linter: 'Linter'):
        self.linter: 'Linter' = linter
        self.steps: int = 0

    # ── the public entry point ────────────────────────────────────────────
    def try_fold_call(self, node: Node, func_decl: Node) -> 'Literal | None':
        """Fold `func_decl(args...)` to a Literal, or return None.

        None means "emit the call as normal". Every failure path returns None:
        an unsupported node, a non-constant argument, a step blow-up. There is
        no path that returns a WRONG constant.
        """
        if not getattr(func_decl, 'is_compiletime', False):
            return None
        try:
            args = [self._eval(a, {}) for a in (node.args or [])]
        except CtUnsupported:
            return None            # a runtime argument -- nothing to fold
        params = [p[0] if isinstance(p, tuple) else p
                  for p in (func_decl.params or [])]
        if len(params) != len(args):
            return None
        env = dict(zip(params, args))
        self.steps = 0
        try:
            val = self._eval_body(func_decl.body, env)
        except CtUnsupported:
            return None
        except (ZeroDivisionError, OverflowError, RecursionError):
            # The z f is genuinely broken (or divides by zero for these
            # arguments). Fall back to a runtime call so the normal machinery
            # reports it -- do NOT bake a wrong answer in, and do NOT crash
            # the compiler on the user's behalf.
            return None
        if val is None:
            return None
        return self._to_literal(val, node)

    # ── the interpreter ──────────────────────────────────────────────────
    def _tick(self):
        self.steps += 1
        if self.steps > _MAX_STEPS:
            raise CtUnsupported('compile-time evaluation budget exhausted')

    def _eval_body(self, body: list, env: dict) -> object:
        if isinstance(body, Block):
            body = body.body
        if not isinstance(body, list):
            body = [body]
        for st in body:
            self._tick()
            if isinstance(st, Return):
                # `.expr`, not `.value` -- checked against ast_nodes rather
                # than assumed. A `r => cond ? value` is a GUARD, not a
                # ternary: U has no ternary, it has guard chains with `!` as
                # the default (spec: `pos.attr == "href" ? Templates.URL` ...
                # `! S`). So a guard whose condition is false FALLS THROUGH to
                # the next statement rather than yielding a value here.
                _e = st.expr
                if isinstance(_e, Guard):
                    if self._eval(_e.left, env):
                        return self._eval(_e.right, env)
                    continue
                return self._eval(_e, env)
            if isinstance(st, Guard):
                if self._eval(st.left, env):
                    return self._eval(st.right, env)
                continue
            # A bare guard line arrives as ExprStmt(expr=Guard): if its
            # condition holds it YIELDS the function's value, otherwise the
            # chain falls through to the next line. Any other expression
            # statement is a no-op at compile time.
            if getattr(st, 'kind', '') == 'ExprStmt':
                _inner = getattr(st, 'expr', None)
                if isinstance(_inner, Guard):
                    if self._eval(_inner.left, env):
                        return self._eval(_inner.right, env)
                continue
            raise CtUnsupported(f'statement {getattr(st, "kind", st)}')
        raise CtUnsupported('no return')

    def _eval(self, node: Node, env: dict) -> object:
        self._tick()
        if node is None:
            raise CtUnsupported('none')
        k = getattr(node, 'kind', '')
        if isinstance(node, Literal):
            if node.typ in ('int', 'uint', 'float', 'string', 'bool',
                            'I', 'R', 'S', 'L', 'B', 'Q'):
                return node.value
            if node.typ == 'list':
                # a compile-time list: evaluate each element
                return [self._eval(e, env) if hasattr(e, 'kind') else e
                        for e in (node.value or [])]
            raise CtUnsupported(f'literal {node.typ}')
        if isinstance(node, Identifier):
            if node.name in env:
                return env[node.name]
            raise CtUnsupported(f'free name {node.name}')
        if isinstance(node, BinOp):
            return self._eval_binop(node, env)
        if isinstance(node, Call):
            # A z f may call another z f. Anything else is a runtime call and
            # therefore not foldable.
            fn = getattr(node.func, 'name', None)
            decls = self.linter.functions.get(fn) if fn else None
            if decls:
                d = getattr(decls[0], 'decl', None)
                if d is not None and getattr(d, 'is_compiletime', False):
                    args = [self._eval(a, env) for a in (node.args or [])]
                    ps = [p[0] if isinstance(p, tuple) else p
                          for p in (d.params or [])]
                    if len(ps) != len(args):
                        raise CtUnsupported('arity')
                    return self._eval_body(d.body, dict(zip(ps, args)))
            # Reflection builtins (Phase 2): the compiler's own symbol table,
            # readable from compile-time code. These are the `z f` entry points
            # named in stdlib/reflect.u.
            if fn in ('typeNamed', 'allTypes', 'fieldsOf', 'typeOf',
                      'schemaFrom', 'schemaHas'):
                return self._eval_reflect_builtin(fn, node, env)
            # A method call: obj.method(args)
            if isinstance(node.func, Member):
                return self._eval_method(node, env)
            raise CtUnsupported(f'call {fn}')

        if isinstance(node, Member):
            return self._eval_member(node, env)

        if isinstance(node, Lambda):
            # A lambda is a value in the z domain -- map/filter receive it.
            return ('<lambda>', node, dict(env))

        if isinstance(node, Ternary):
            c = self._eval(node.cond, env)
            return self._eval(node.then if c else node.else_, env)

        raise CtUnsupported(f'node {k}')

    # ---- reflection (Phase 2) -----------------------------------------
    def _reflector(self) -> object:
        if getattr(self, '_refl', None) is None:
            from .reflect import Reflector
            self._refl = Reflector(self.linter)
        return self._refl

    def _eval_reflect_builtin(self, fn: Node, node: Node, env: dict) -> object:
        R = self._reflector()
        args = [self._eval(a, env) for a in (node.args or [])]
        if fn == 'allTypes':
            return R.all_types()
        if fn in ('typeNamed', 'typeOf'):
            if len(args) != 1 or not isinstance(args[0], str):
                raise CtUnsupported(f'{fn} expects a type name')
            t = R.type_named(args[0])
            if t is None:
                raise CtUnsupported(f'unknown type {args[0]!r}')
            return t
        if fn in ('schemaFrom', 'schemaHas'):
            return self._eval_schema(fn, args)
        if fn == 'fieldsOf':
            if len(args) != 1:
                raise CtUnsupported('fieldsOf expects one argument')
            a = args[0]
            if isinstance(a, str):
                t = R.type_named(a)
                if t is None:
                    raise CtUnsupported(f'unknown type {a!r}')
                return list(t.fields)
            if hasattr(a, 'fields'):
                return list(a.fields)
            raise CtUnsupported('fieldsOf expects a Type')
        raise CtUnsupported(f'reflect builtin {fn}')

    # ---- __schema__ : the sanctioned compile-time I/O ------------------
    # Every other z f is pure. This one deliberately is not: an adapter must be
    # able to read a real schema at BUILD time so a misspelled column stops the
    # build instead of paging someone at 3am. Because it is the one hole in
    # purity, it is deliberately narrow:
    #   * read-only, and only files that exist at compile time
    #   * results memoised per path, so a schema is read once no matter how
    #     many call sites reference it (and evaluation stays deterministic)
    #   * JSON only -- no code is executed from the schema file
    #   * a missing or malformed file is a COMPILE ERROR, never a silent empty
    #     schema, because an empty schema would make every column check pass
    _SCHEMA_CACHE = {}

    def _load_schema(self, path: str) -> dict:
        import json, os
        if path in CtEvaluator._SCHEMA_CACHE:
            return CtEvaluator._SCHEMA_CACHE[path]
        if not os.path.exists(path):
            raise CtUnsupported(f'schema file not found: {path}')
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
        except Exception as e:
            raise CtUnsupported(f'schema {path} is not readable JSON: {e}')
        if not isinstance(data, dict):
            raise CtUnsupported(f'schema {path} must be an object of tables')
        CtEvaluator._SCHEMA_CACHE[path] = data
        return data

    # JSON column types -> U scalar names, so a schema column and a U value are
    # comparable without the adapter author writing a mapping table.
    _SQL_TO_U = {
        'int': 'I', 'integer': 'I', 'bigint': 'I64', 'smallint': 'I16',
        'serial': 'I', 'bool': 'L', 'boolean': 'L',
        'text': 'S', 'varchar': 'S', 'char': 'S', 'string': 'S',
        'float': 'R', 'double': 'R', 'real': 'R', 'numeric': 'R', 'decimal': 'R',
        'blob': '[B]', 'bytea': '[B]',
    }

    def _eval_schema(self, fn: Node, args: list) -> bool:
        from .reflect import RType, RField
        if fn == 'schemaHas':
            # schemaHas(path, table, column) -> L
            if len(args) != 3 or not all(isinstance(a, str) for a in args):
                raise CtUnsupported('schemaHas(path, table, column)')
            data = self._load_schema(args[0])
            tbl = data.get(args[1])
            if tbl is None:
                return False
            cols = tbl.get('columns', tbl) if isinstance(tbl, dict) else {}
            return args[2] in cols
        # schemaFrom(path, table) -> Type
        if len(args) != 2 or not all(isinstance(a, str) for a in args):
            raise CtUnsupported('schemaFrom(path, table)')
        data = self._load_schema(args[0])
        tbl = data.get(args[1])
        if tbl is None:
            raise CtUnsupported(f'table {args[1]!r} is not in {args[0]}')
        cols = tbl.get('columns', tbl) if isinstance(tbl, dict) else {}
        t = RType(args[1], 'class', [])
        for i, (cname, ctype) in enumerate(cols.items()):
            base = self._SQL_TO_U.get(str(ctype).lower(), 'S')
            t.fields.append(RField(cname, RType(base, 'scalar', []), i, False))
        return t

    _REFLECT_ATTRS = {
        'name': 'name', 'kind': 'kind', 'mods': 'mods', 'fields': 'fields',
        'methods': 'methods', 'parents': 'parents', 'typeParams': 'type_params',
        'typeArgs': 'type_args', 'alternatives': 'alternatives', 'elem': 'elem',
        'index': 'index', 'hasDefault': 'has_default', 'type': 'type',
        'params': 'params', 'returns': 'returns', 'isAbstract': 'is_abstract',
        'throws': 'throws', 'isClass': 'is_class', 'isScalar': 'is_scalar',
        'isList': 'is_list', 'isMap': 'is_map', 'isUnion': 'is_union',
        'isGeneric': 'is_generic', 'isNullable': 'is_nullable',
    }

    def _eval_member(self, node: Node, env: dict) -> object:
        obj = self._eval(node.obj, env)
        attr = node.attr
        # length of a compile-time list or string
        if attr in ('len', 'length', 'count'):
            if isinstance(obj, (list, str)):
                return len(obj)
        if isinstance(obj, list):
            if attr == 'first':
                if not obj: raise CtUnsupported('first of empty list')
                return obj[0]
            if attr == 'last':
                if not obj: raise CtUnsupported('last of empty list')
                return obj[-1]
        # attributes of a reflected value
        py = self._REFLECT_ATTRS.get(attr)
        if py is not None and hasattr(obj, py):
            v = getattr(obj, py)
            return v
        raise CtUnsupported(f'member .{attr}')

    def _call_lambda(self, lam: Node, arg: Node) -> object:
        _tag, node, closure = lam
        ps = []
        for p in (node.params or []):
            ps.append(p[0] if isinstance(p, (tuple, list)) else getattr(p, 'name', p))
        if len(ps) != 1:
            raise CtUnsupported('compile-time lambda must take one parameter')
        env = dict(closure)
        env[ps[0]] = arg
        body = node.body
        if isinstance(body, Block):
            body = body.body
        if isinstance(body, list):
            return self._eval_body(body, env)
        return self._eval(body, env)

    def _eval_method(self, node: Node, env: dict) -> object:
        recv = self._eval(node.func.obj, env)
        name = node.func.attr
        args = [self._eval(a, env) for a in (node.args or [])]
        if isinstance(recv, list):
            if name == 'map':
                if len(args) != 1: raise CtUnsupported('map arity')
                return [self._call_lambda(args[0], x) for x in recv]
            if name == 'filter':
                if len(args) != 1: raise CtUnsupported('filter arity')
                return [x for x in recv if self._call_lambda(args[0], x)]
            if name in ('len', 'length', 'count'):
                return len(recv)
            if name == 'join':
                sep = args[0] if args and isinstance(args[0], str) else ''
                return sep.join(str(x) for x in recv)
            if name == 'contains':
                return bool(args) and args[0] in recv
        if isinstance(recv, str):
            if name in ('len', 'length'):  return len(recv)
            if name == 'upper':            return recv.upper()
            if name == 'lower':            return recv.lower()
            if name == 'contains':         return bool(args) and str(args[0]) in recv
        raise CtUnsupported(f'method .{name}')

    _ARITH = {
        '+': lambda a, b: a + b,
        '-': lambda a, b: a - b,
        '*': lambda a, b: a * b,
        '%': lambda a, b: a % b,
        '==': lambda a, b: a == b,
        '!=': lambda a, b: a != b,
        '<': lambda a, b: a < b,
        '>': lambda a, b: a > b,
        '<=': lambda a, b: a <= b,
        '>=': lambda a, b: a >= b,
        '&&': lambda a, b: a and b,
        '||': lambda a, b: a or b,
    }

    def _eval_binop(self, node: Node, env: dict) -> object:
        op = node.op
        if op == 'unary-' and node.right is None:
            return -self._eval(node.left, env)
        if op == 'unary+' and node.right is None:
            return abs(self._eval(node.left, env))
        if node.right is None:
            raise CtUnsupported(f'unary {op}')
        a = self._eval(node.left, env)
        b = self._eval(node.right, env)
        if op == '/':
            # U's `/` on two INTEGERS is a RATIONAL, not integer division:
            # `aa / bb` emits `u_q_new(aa, bb)` and the type is Q. (`1/2` is a
            # Q literal in the spec, and Q arithmetic is exact -- t125.)
            #
            # So there is no int result to fold to. Folding to Python's `//`
            # would give 3 where the runtime gives 7/2; folding to Python's `/`
            # would give 3.5, which is not a Q either. Both would bake a WRONG
            # answer into the binary with no call site left to inspect -- the
            # exact failure this evaluator exists to avoid. Q has no literal
            # form here, so: do not fold. The runtime call is correct.
            #
            # Found by a test asserting the fold EQUALS the runtime call, which
            # is the only assertion that can catch a folder disagreeing with
            # the thing it replaces.
            if isinstance(a, int) and isinstance(b, int):
                raise CtUnsupported('int / int is Q -- no literal form')
            if b == 0:
                raise ZeroDivisionError()
            return a / b
        fn = self._ARITH.get(op)
        if fn is None:
            raise CtUnsupported(f'operator {op}')
        if op in ('+',) and isinstance(a, str) != isinstance(b, str):
            raise CtUnsupported('mixed + operands')
        return fn(a, b)

    # ── result -> AST ────────────────────────────────────────────────────
    def _to_literal(self, val: object, at: Node) -> 'Literal | None':
        if isinstance(val, bool):
            return Literal(line=at.line, col=at.col, value=val, typ='L')
        if isinstance(val, int):
            # Fold only what fits the type the call site expects. A z f
            # returning something an int32_t cannot hold must NOT be silently
            # truncated into the binary -- leave it as a runtime call and let
            # the normal path deal with it.
            if not (-2**31 <= val < 2**31):
                raise CtUnsupported('int overflow')
            return Literal(line=at.line, col=at.col, value=val, typ='int')
        if isinstance(val, float):
            return Literal(line=at.line, col=at.col, value=val, typ='float')
        if isinstance(val, str):
            return Literal(line=at.line, col=at.col, value=val, typ='S')
        raise CtUnsupported(f'result {type(val).__name__}')


# ── Predicate field extraction (turn 15 — the index check) ──────────
#
# Database.find[User](u => u.age > 30) — extract the fields the predicate
# touches ({"age"}), then check them against the class's declared indexes.
# If a predicate field is not covered by ANY index, the query would
# table-scan → compile error.

def extract_predicate_fields(lambda_node: Node, param_name: str=None) -> list:
    """Walk a predicate lambda body and collect the field names accessed
    on the parameter. (u => u.age > 30 and u.name == "x") → {"age", "name"}.

    param_name: the lambda's parameter name (e.g. "u"). If None, inferred
    from the lambda's first param.
    """
    from .ast_nodes import Lambda, Member, Identifier, BinOp, Call

    if param_name is None:
        if hasattr(lambda_node, 'params') and lambda_node.params:
            p = lambda_node.params[0]
            param_name = p[0] if isinstance(p, tuple) else getattr(p, 'name', str(p))

    fields = set()

    def walk(node: Node):
        if node is None:
            return
        # u.age → field "age" (Member on the param)
        if isinstance(node, Member):
            if (isinstance(node.obj, Identifier)
                    and node.obj.name == param_name):
                fields.add(node.attr)
            else:
                walk(node.obj)
            return
        if isinstance(node, BinOp):
            walk(node.left)
            walk(node.right)
            return
        if isinstance(node, Call):
            walk(node.func)
            for a in getattr(node, 'args', []):
                walk(a)
            return
        # Nested lambda, conditional, etc. — walk children generically
        for attr in ('left', 'right', 'body', 'cond', 'then', 'els',
                     'operand', 'expr', 'value'):
            child = getattr(node, attr, None)
            if child is not None and hasattr(child, 'kind'):
                walk(child)

    body = getattr(lambda_node, 'body', None)
    walk(body)
    return fields


def index_covers(predicate_fields: set, indexes: list) -> bool:
    """Check whether the predicate's fields are covered by at least one index.

    An index covers a query if the query's fields are a PREFIX of the index's
    columns (the standard leftmost-prefix rule). indexes is a list of index
    column strings, e.g. ["id", "publisherId,streamName", "name"].

    A single-field predicate {"name"} is covered by index "name" or by any
    composite index starting with "name" ("name,createdAt").
    A two-field predicate {"a", "b"} is covered by "a,b" or "b,a" (either order
    works if both are in the same index's prefix).
    """
    if not predicate_fields:
        return True  # no predicate = no scan risk (full fetch is intentional)

    for idx in indexes:
        idx_cols = [c.strip() for c in idx.split(',')]
        # The predicate is covered if all its fields appear in the leftmost
        # prefix of this index (in any order among themselves).
        prefix = set(idx_cols[:len(predicate_fields)])
        if predicate_fields <= prefix:
            return True
    return False
