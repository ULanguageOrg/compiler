"""Compile-time reflection model for U.

Turns the linter's symbol table into the Type / Field / Method values that
stdlib/reflect.u describes. The design claim is that reflection EXPOSES what
the compiler already knows rather than computing anything new, and that is
literally what this module does: every fact here comes from class_table,
class_fields, class_field_order, class_field_defaults, functions, or type_aliases.

Two things it has to get right, because they are where naive reflection breaks:

  UNIONS    `Cat +R | Dog +R` is ONE type with two alternatives, and (per the
            language rule) modifiers written after a union bind to EVERY
            alternative. Splitting on '|' must respect nesting, so
            `Box[A|B] | C` splits into two alternatives, not three.

  GENERICS  A generic has both PARAMETERS (the `T` in `d Box[T]`) and, at a use
            site, ARGUMENTS (the `I` in `Box[I]`). Those are different facts and
            both are needed: parameters to understand the declaration, arguments
            to resolve what a field's `T` actually is here. Nesting must survive
            too — `Box[Box[I]]` is one argument that is itself generic.
"""

SCALARS = {
    'I': 'int32', 'I8': 'int8', 'I16': 'int16', 'I32': 'int32', 'I64': 'int64',
    'U8': 'uint8', 'U16': 'uint16', 'U32': 'uint32', 'U64': 'uint64',
    'R': 'double', 'R32': 'float', 'R64': 'double',
    'S': 'string', 'L': 'bool', 'B': 'byte', 'Q': 'rational',
    'none': 'none', '?': 'unknown',
}


def _split_top(text: str, sep: str):
    """Split on `sep` at bracket depth zero only.
    `Box[A|B] | C` -> ['Box[A|B]', ' C']; naive split would give three parts."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in '[{(':
            depth += 1
        elif ch in ']})':
            depth -= 1
        elif ch == sep and depth == 0:
            out.append(text[start:i])
            start = i + 1
    out.append(text[start:])
    return out


def _split_args(text: str):
    """Split a type-argument list on commas at depth zero.
    `Key, Box[Val]` -> ['Key', 'Box[Val]']"""
    return [p.strip() for p in _split_top(text, ',') if p.strip()]


class RType(object):
    """A reflected type. Mirrors `d Type` in stdlib/reflect.u."""

    __slots__ = ('name', 'kind', 'mods', 'fields', 'methods', 'parents',
                 'type_params', 'type_args', 'alternatives', 'elem',
                 'key', 'value')

    def __init__(self, name: str, kind: str = 'unknown', mods: list = None):
        self.name: str = name
        self.kind: str = kind            # scalar|class|list|map|union|param|unknown
        self.mods: list = list(mods or [])
        self.fields: list = []            # [RField]
        self.methods: list = []           # [RMethod]
        self.parents: list = []           # [str]
        self.type_params: list = []       # ['T'] from the DECLARATION
        self.type_args: list = []         # [RType] from the USE SITE
        self.alternatives: list = []      # [RType] when kind == 'union'
        self.elem: 'RType' = None            # RType when kind == 'list'
        self.key: 'RType' = None             # RType when kind == 'map'
        self.value: 'RType' = None

    # -- convenience predicates, matching reflect.u --
    @property
    def is_class(self):   return self.kind == 'class'
    @property
    def is_scalar(self):  return self.kind == 'scalar'
    @property
    def is_list(self):    return self.kind == 'list'
    @property
    def is_map(self):     return self.kind == 'map'
    @property
    def is_union(self):   return self.kind == 'union'
    @property
    def is_generic(self): return bool(self.type_params or self.type_args)
    @property
    def is_nullable(self): return '+N' in self.mods

    def to_dict(self):
        d = {'name': self.name, 'kind': self.kind, 'mods': self.mods}
        if self.type_params:  d['typeParams'] = self.type_params
        if self.type_args:    d['typeArgs'] = [t.to_dict() for t in self.type_args]
        if self.alternatives: d['alternatives'] = [t.to_dict() for t in self.alternatives]
        if self.elem:         d['elem'] = self.elem.to_dict()
        if self.key:          d['key'] = self.key.to_dict()
        if self.value:        d['value'] = self.value.to_dict()
        if self.parents:      d['parents'] = self.parents
        if self.fields:       d['fields'] = [f.to_dict() for f in self.fields]
        if self.methods:      d['methods'] = [m.to_dict() for m in self.methods]
        return d

    def copy_with(self, name: str=None, mods: list=None):
        """Shallow copy sharing field/method lists but with independent
        type_args. Instantiating `Box[I]` must NOT append onto the cached
        `Box` — that aliasing made Box[I] contain itself and recursed forever."""
        c = RType(name if name is not None else self.name, self.kind,
                  self.mods if mods is None else mods)
        c.fields = self.fields
        c.methods = self.methods
        c.parents = self.parents
        c.type_params = self.type_params
        c.alternatives = self.alternatives
        c.elem = self.elem
        c.key = self.key
        c.value = self.value
        return c

    def __repr__(self):
        return '<RType %s:%s%s>' % (self.name, self.kind,
                                    ' ' + ' '.join(self.mods) if self.mods else '')


class RField(object):
    __slots__ = ('name', 'type', 'index', 'has_default')

    def __init__(self, name: str, type_: 'RType', index: int, has_default: bool = False):
        self.name: str = name
        self.type: 'RType' = type_
        self.index: int = index
        self.has_default: bool = has_default

    def to_dict(self):
        return {'name': self.name, 'index': self.index,
                'hasDefault': self.has_default, 'type': self.type.to_dict()}

    def __repr__(self):
        return '<RField %s:%s>' % (self.name, self.type.name)


class RMethod(object):
    __slots__ = ('name', 'params', 'returns', 'is_abstract', 'throws')

    def __init__(self, name: str, params: list, returns: 'RType', is_abstract: bool = False, throws: list = None):
        self.name: str = name
        self.params: list = params
        self.returns: 'RType' = returns
        self.is_abstract: bool = is_abstract
        self.throws: list = list(throws or [])

    def to_dict(self):
        return {'name': self.name, 'isAbstract': self.is_abstract,
                'throws': self.throws,
                'params': [p.to_dict() for p in self.params],
                'returns': self.returns.to_dict() if self.returns else None}

    def __repr__(self):
        return '<RMethod %s/%d>' % (self.name, len(self.params))


class Reflector(object):
    """Builds reflected types from a linted program."""

    def __init__(self, linter: 'Linter'):
        self.lt: 'Linter' = linter
        self._cache: dict = {}
        self._building: set = set()      # cycle guard for self-referential classes

    # ---- type expressions -------------------------------------------------
    def parse_type(self, base: str, mods: list=None, depth: int=0):
        """Turn a type expression string + modifier list into an RType."""
        mods = list(mods or [])
        text = (base or '').strip()
        if not text:
            return RType('?', 'unknown', mods)
        if depth > 12:
            return RType(text, 'unknown', mods)

        # UNION first: it binds loosest. Modifiers written after the union
        # apply to every alternative (the language rule), so they are pushed
        # down as well as kept on the union itself.
        parts = _split_top(text, '|')
        if len(parts) > 1:
            u = RType(text, 'union', mods)
            for p in parts:
                p = p.strip()
                if p:
                    u.alternatives.append(self.parse_type(p, mods, depth + 1))
            return u

        # list [T]
        if text.startswith('[') and text.endswith(']'):
            inner = text[1:-1].strip()
            t = RType(text, 'list', mods)
            t.elem = self.parse_type(inner, None, depth + 1)
            return t

        # map {K:V}
        if text.startswith('{') and text.endswith('}'):
            inner = text[1:-1].strip()
            t = RType(text, 'map', mods)
            kv = _split_top(inner, ':')
            if len(kv) == 2:
                t.key = self.parse_type(kv[0].strip(), None, depth + 1)
                t.value = self.parse_type(kv[1].strip(), None, depth + 1)
            return t

        # generic instantiation Name[Arg, Arg]
        if '[' in text and text.endswith(']'):
            head = text[:text.index('[')].strip()
            args = text[text.index('[') + 1:-1]
            base_t = self._named(head, mods, depth)
            t = base_t.copy_with(name=text, mods=mods)
            for a in _split_args(args):
                t.type_args.append(self.parse_type(a, None, depth + 1))
            return t

        return self._named(text, mods, depth)

    def _named(self, name: str, mods: list, depth: int):
        """A bare name: scalar, class, type parameter, or alias."""
        alias = None
        try:
            alias = self.lt.resolve_alias(name)
        except Exception:
            alias = name
        if alias and alias != name:
            t = self.parse_type(alias, mods, depth + 1)
            return t.copy_with(name=name)   # keep the name the user wrote

        if name in SCALARS:
            return RType(name, 'scalar', mods)

        decl = self.lt.class_table.get(name)
        if decl is not None:
            return self._class_type(name, mods)

        # a type parameter of some class in scope (the T in d Box[T])
        for cname, decl2 in self.lt.class_table.items():
            if name in (getattr(decl2, 'type_params', None) or []):
                return RType(name, 'param', mods)

        return RType(name, 'unknown', mods)

    # ---- classes ----------------------------------------------------------
    def _class_type(self, name: str, mods: list):
        key = name
        if key in self._cache:
            # The cache holds the CANONICAL, modifier-free type. Always hand
            # back a copy carrying the caller's modifiers -- returning the
            # cached object directly leaked the modifiers of whoever looked it
            # up first (a later mods-free `Cat` came back still wearing +R).
            return self._cache[key].copy_with(mods=list(mods or []))

        t = RType(name, 'class', [])   # canonical entry: no modifiers
        self._cache[key] = t                 # cache BEFORE recursing
        if key in self._building:
            return t
        self._building.add(key)
        try:
            decl = self.lt.class_table.get(name)
            t.type_params = list(getattr(decl, 'type_params', None) or [])
            parent = getattr(decl, 'parent', None)
            if parent:
                t.parents = [parent] if isinstance(parent, str) else list(parent)

            fields = self.lt.class_fields.get(name, {}) or {}
            order = self.lt.class_field_order.get(name, None) or list(fields.keys())
            defaults = self.lt.class_field_defaults.get(name, {}) or {}
            idx = 0
            for fname in order:
                ft = fields.get(fname)
                if ft is None:
                    continue
                # A field appears in class_field_defaults whether or not the
                # user wrote one -- the synthesised entry is None. Only a
                # non-None node is an actual declared default.
                t.fields.append(RField(
                    fname,
                    self.parse_type(ft.base, ft.mods),
                    idx,
                    defaults.get(fname) is not None))
                idx += 1

            for mname in sorted((self.lt.class_methods.get(name, {}) or {})):
                sigs = self.lt.functions.get(mname) or []
                sig = None
                for s in sigs:
                    if getattr(s, 'owner_class', None) == name:
                        sig = s
                        break
                if sig is None:
                    continue
                t.methods.append(self._method(mname, sig, name))
        finally:
            self._building.discard(key)
        return t.copy_with(mods=list(mods or [])) if mods else t

    def _method(self, name: str, sig: object, owner: str=None):
        params = []
        for i, p in enumerate(getattr(sig, 'params', None) or []):
            pname, ptype = p[0], p[1]
            params.append(RField(pname, self.parse_type(ptype.base, ptype.mods), i))
        ret = getattr(sig, 'ret', None)
        rt = self.parse_type(ret.base, ret.mods) if ret is not None else None
        abstract = bool(getattr(getattr(sig, 'decl', None), 'is_abstract', False))
        return RMethod(name, params, rt, abstract,
                       list(getattr(sig, 'error_types', None) or []))

    # ---- entry points (mirror reflect.u) ----------------------------------
    def type_named(self, name: str):
        """`z f typeNamed(name)` — reflect a type by name, or None."""
        if name in SCALARS or self.lt.class_table.get(name) is not None:
            return self.parse_type(name)
        try:
            if self.lt.resolve_alias(name) != name:
                return self.parse_type(name)
        except Exception:
            pass
        return None

    def all_types(self):
        """`z f allTypes()` — every class declared in the program."""
        return [self.parse_type(n) for n in sorted(self.lt.class_table.keys())]

    def fields_of(self, name: str):
        t = self.type_named(name)
        return t.fields if t else []

    def functions(self):
        """Free functions (not class methods), reflected."""
        out = []
        for fname in sorted(self.lt.functions.keys()):
            for sig in self.lt.functions[fname]:
                if getattr(sig, 'owner_class', None):
                    continue
                if getattr(sig, 'decl', None) is None:
                    continue          # builtin (math etc.) — not user code
                out.append(self._method(fname, sig))
        return out
