"""
u2c.schema — read a database schema and generate Base classes.

`u2c schema pull` reads a schema source (for now, a JSON fixture at
schema/schema.json; later, a live DB connection from .local/app.json)
and generates:

    src/classes/Base/<Module>/<Class>.u

Each generated class extends Database.Row with typed fields, store name,
key field, and index declarations. The generated file is the single
source of truth for the table shape — hand-editing is an error (the
three-way check in turn 10 catches it).

Schema JSON format (one entry per table):
{
    "connection": "main",
    "tables": {
        "users": {
            "columns": {
                "id":          { "type": "varchar", "length": 31, "nullable": false, "key": "PRI" },
                "name":        { "type": "varchar", "length": 255, "nullable": false },
                "readLevel":   { "type": "tinyint", "nullable": true },
                "insertedTime":{ "type": "datetime", "nullable": false }
            },
            "indexes": {
                "PRIMARY":     { "columns": ["id"], "unique": true },
                "name_idx":    { "columns": ["name"] }
            }
        }
    }
}
"""

import json
import os
import re
from typing import Dict, List, Tuple, Optional


# ── SQL type → U type mapping ───────────────────────────────────────

def sql_to_u_type(col: dict) -> str:
    """Map a SQL column definition to a U type string."""
    sql_type = col.get('type', '').lower()
    length = col.get('length')
    nullable = col.get('nullable', False)

    base = _map_base(sql_type, length)
    if nullable:
        base += ' +N'
    return base


def _map_base(sql_type: str, length: Optional[int]) -> str:
    """Map the SQL base type to a U type."""
    # Exact integer types
    if sql_type in ('tinyint', 'int1'):
        return 'I8'
    if sql_type in ('smallint', 'int2'):
        return 'I16'
    if sql_type in ('mediumint', 'int3'):
        return 'I32'
    if sql_type in ('int', 'integer', 'int4'):
        return 'I'
    if sql_type in ('bigint', 'int8'):
        return 'I64'

    # Unsigned variants
    if sql_type in ('tinyint unsigned',):
        return 'U8'
    if sql_type in ('smallint unsigned',):
        return 'U16'
    if sql_type in ('int unsigned', 'integer unsigned'):
        return 'U32'
    if sql_type in ('bigint unsigned',):
        return 'U64'

    # Floats
    if sql_type in ('float', 'real'):
        return 'R'
    if sql_type in ('double', 'double precision', 'decimal', 'numeric'):
        return 'R'

    # Strings with length
    if sql_type in ('varchar', 'char') and length:
        return f'S({length})'
    if sql_type in ('varchar', 'char'):
        return 'S'

    # Text types → S with appropriate length
    if sql_type in ('tinytext',):
        return 'S(255)'
    if sql_type in ('text',):
        return 'S(65535)'
    if sql_type in ('mediumtext',):
        return 'S(16777215)'
    if sql_type in ('longtext',):
        return 'S'  # too large for S(n)

    # Binary
    if sql_type in ('blob', 'binary', 'varbinary', 'tinyblob',
                     'mediumblob', 'longblob'):
        return 'B'

    # Date/time → S (for now; Date type comes later)
    if sql_type in ('datetime', 'timestamp', 'date', 'time'):
        return 'S'

    # Boolean
    if sql_type in ('boolean', 'bool', 'bit'):
        return 'L'

    # JSON → Tree
    if sql_type == 'json':
        return 'Tree'

    # Fallback
    return 'S'


# ── Default value for a U type ──────────────────────────────────────

def default_for(u_type: str) -> str:
    """Return the default literal for a U type."""
    base = u_type.split('+')[0].strip()
    if base.startswith('I') or base.startswith('U') or base == 'R':
        return '0'
    if base == 'L':
        return 'false'
    if base.startswith('S'):
        return '""'
    if base == 'B':
        return '""'
    if base == 'Tree':
        return 'none'
    return '""'


# ── Table name → U class name ──────────────────────────────────────

def table_to_class_name(table: str) -> str:
    """Convert a SQL table name to a PascalCase class name.
    users → User, stream_posts → StreamPost"""
    parts = table.replace('-', '_').split('_')
    result = ''
    for p in parts:
        if not p:
            continue
        # Singularize: remove trailing 's' if the word is >3 chars
        if len(p) > 3 and p.endswith('s') and not p.endswith('ss'):
            p = p[:-1]
        result += p[0].upper() + p[1:]
    return result


# ── Generate a Base class from a table definition ───────────────────

def generate_base_class(module: str, table_name: str, table_def: dict,
                        connection: str = 'main', relations: list = None) -> str:
    """Generate a .u file for a Base class from a table definition.

    Returns the U source code as a string.
    """
    class_name = table_to_class_name(table_name)
    columns = table_def.get('columns', {})
    indexes = table_def.get('indexes', {})
    relations = relations or []

    lines = []
    lines.append(f'// Auto-generated by `u2c schema pull` — DO NOT EDIT')
    lines.append(f'// Source: {connection}.{table_name}')
    lines.append(f'// Re-run `u2c schema pull` after schema changes.')
    lines.append(f'')
    lines.append(f'o => d Base.{module}.{class_name} : Database.Row')
    lines.append(f'')

    # Store and key
    lines.append(f'\tstore: S +G = "{table_name}"')

    # Find primary key
    pk_cols = []
    for idx_name, idx_def in indexes.items():
        if idx_name == 'PRIMARY' or idx_def.get('unique'):
            pk_cols = idx_def.get('columns', [])
            break
    if not pk_cols:
        # Fall back to first column
        pk_cols = [list(columns.keys())[0]] if columns else ['id']

    key_field = ','.join(pk_cols) if len(pk_cols) > 1 else pk_cols[0]
    lines.append(f'\tkey: S +G = "{key_field}"')
    lines.append(f'')

    # Fields
    for col_name, col_def in columns.items():
        u_type = sql_to_u_type(col_def)
        default = default_for(u_type)
        is_nullable = col_def.get('nullable', False)
        if is_nullable and '+N' not in u_type:
            u_type += ' +N'
        lines.append(f'\t{col_name}: {u_type} = {default}')

    lines.append(f'')

    # Indexes
    idx_strs = []
    for idx_name, idx_def in indexes.items():
        cols = idx_def.get('columns', [])
        idx_strs.append(','.join(cols))
    if idx_strs:
        idx_list = ', '.join(f'"{s}"' for s in idx_strs)
        lines.append(f'\tindexes: [S] +G = [{idx_list}]')

    # Relations (from foreign keys) — z f accessors resolved at compile time.
    # hasOne returns a single row; hasMany returns a Query.
    if relations:
        lines.append(f'')
        lines.append(f'\t// Relations (from foreign keys)')
        for rel in relations:
            if rel['kind'] == 'hasOne':
                lines.append(
                    f'\t// z f {rel["name"]}() -> {rel["target"]} +N  '
                    f'// {rel["local_key"]} → {rel["target"]}.{rel["foreign_key"]}')
            else:  # hasMany
                lines.append(
                    f'\t// z f {rel["name"]}() -> Database.Query[{rel["target"]}]  '
                    f'// {rel["target"]}.{rel["foreign_key"]} → {rel["local_key"]}')

    lines.append(f'')
    return '\n'.join(lines)


# ── Load schema.json and generate all Base classes ──────────────────

def load_schema(schema_path: str) -> dict:
    """Load schema.json."""
    if not os.path.isfile(schema_path):
        return {}
    return json.loads(open(schema_path, encoding='utf-8').read())


def generate_all(schema: dict, module: str = 'App') -> Dict[str, str]:
    """Generate Base class source files from a schema.

    Returns a dict of {filename: source_code}.
    """
    connection = schema.get('connection', 'main')
    tables = schema.get('tables', {})
    relations = extract_relations(schema)
    result = {}

    for table_name, table_def in tables.items():
        class_name = table_to_class_name(table_name)
        filename = f'Base/{module}/{class_name}.u'
        source = generate_base_class(module, table_name, table_def, connection,
                                     relations.get(class_name, []))
        result[filename] = source

    return result


# ── Three-way verification (turn 10) ───────────────────────────────
#
# At build time, check:
#   1. schema.json → expected Base class source
#   2. Actual Base class on disk → compare with expected
#   3. (Future) migration history → compare with schema.json
#
# Any disagreement is a compile error naming the discrepancy.

def verify_schema_class_sync(schema: dict, classes_dir: str,
                             module: str = 'App') -> list:
    """Check that the generated Base classes match schema.json.

    Returns a list of error strings (empty = all in sync).
    """
    errors = []
    expected_files = generate_all(schema, module)

    for rel_path, expected_src in expected_files.items():
        full_path = os.path.join(classes_dir, rel_path)
        if not os.path.isfile(full_path):
            errors.append(f'schema/class mismatch: {rel_path} does not exist '
                          f'(run `u2c schema pull` to generate it)')
            continue

        actual_src = open(full_path, encoding='utf-8').read()
        # Normalize whitespace for comparison
        exp_lines = [l.rstrip() for l in expected_src.strip().splitlines()]
        act_lines = [l.rstrip() for l in actual_src.strip().splitlines()]

        # Skip the first 3 lines (auto-generated comment with timestamps)
        exp_body = exp_lines[3:]
        act_body = act_lines[3:]

        if exp_body != act_body:
            # Find the first difference
            for i, (e, a) in enumerate(zip(exp_body, act_body)):
                if e != a:
                    errors.append(
                        f'schema/class mismatch in {rel_path} at line {i+4}: '
                        f'expected "{e.strip()}" but found "{a.strip()}" '
                        f'(run `u2c schema pull` to regenerate)')
                    break
            else:
                if len(exp_body) != len(act_body):
                    errors.append(
                        f'schema/class mismatch in {rel_path}: '
                        f'expected {len(exp_body)} lines but found {len(act_body)} '
                        f'(run `u2c schema pull` to regenerate)')

    # Check for orphaned Base classes (in schema dir but not in schema.json)
    base_dir = os.path.join(classes_dir, 'Base', module)
    if os.path.isdir(base_dir):
        for fn in os.listdir(base_dir):
            if fn.endswith('.u'):
                rel = f'Base/{module}/{fn}'
                if rel not in expected_files:
                    errors.append(
                        f'orphaned Base class: {rel} has no corresponding '
                        f'table in schema.json (remove it or add the table)')

    return errors


# ── Relations from foreign keys (turn 14) ──────────────────────────
#
# A foreign key `posts.user_id → users.id` generates two relations:
#   - Post.user     (hasOne):  a Post has one User
#   - User.posts    (hasMany): a User has many Posts
#
# Relations are z f — resolved at compile time from the schema, not
# stored on the instance. The accessor generates the right Query.

def extract_relations(schema: dict) -> dict:
    """Extract hasOne/hasMany relations from foreign keys in the schema.

    Returns a dict:
      { "User": [ {"name": "posts", "kind": "hasMany", "target": "Post",
                    "local_key": "id", "foreign_key": "user_id"} ],
        "Post": [ {"name": "user", "kind": "hasOne", "target": "User",
                    "local_key": "user_id", "foreign_key": "id"} ] }
    """
    tables = schema.get('tables', {})
    relations = {}

    for table_name, table_def in tables.items():
        fks = table_def.get('foreignKeys', {})
        this_class = table_to_class_name(table_name)

        for fk_col, fk_ref in fks.items():
            # fk_ref: { "table": "users", "column": "id" }
            ref_table = fk_ref.get('table')
            ref_col = fk_ref.get('column', 'id')
            if not ref_table:
                continue
            ref_class = table_to_class_name(ref_table)

            # hasOne on this side: Post.user → User
            # Name: strip trailing _id from the fk column, else use ref class lower
            rel_name = fk_col
            if rel_name.endswith('_id'):
                rel_name = rel_name[:-3]
            elif rel_name.endswith('Id'):
                rel_name = rel_name[:-2]
            relations.setdefault(this_class, []).append({
                'name': rel_name,
                'kind': 'hasOne',
                'target': ref_class,
                'local_key': fk_col,
                'foreign_key': ref_col,
            })

            # hasMany on the other side: User.posts → [Post]
            # Name: pluralize the table name
            many_name = table_name  # already plural in most schemas
            relations.setdefault(ref_class, []).append({
                'name': many_name,
                'kind': 'hasMany',
                'target': this_class,
                'local_key': ref_col,
                'foreign_key': fk_col,
            })

    return relations


def verify_declared_relations(schema: dict, declared: dict) -> list:
    """Check that declared relations correspond to actual foreign keys.

    declared: { "User": ["posts"], "Post": ["user"] }
    Returns a list of warnings for relations declared but not backed by an FK.
    """
    warnings = []
    fk_relations = extract_relations(schema)
    for class_name, rel_names in declared.items():
        actual = {r['name'] for r in fk_relations.get(class_name, [])}
        for rel_name in rel_names:
            if rel_name not in actual:
                warnings.append(
                    f'relation {class_name}.{rel_name} is declared but has no '
                    f'corresponding foreign key in the schema')
    return warnings


# ── Reading a model from SQL DDL ─────────────────────────────────────
# A schema can be pulled from a live database, or parsed from CREATE TABLE
# statements checked into the repo. The DDL form is usually the better build
# input:
#   * it is versioned, so the generated classes move with the code
#   * it needs no database running, so CI can generate without credentials
#   * it is the SAME artifact a migration applies, so the generated classes
#     and the migration cannot drift apart
#   * and FOREIGN KEY declarations give the relation graph for free -- the
#     join order a query needs is already written in the DDL, so nobody has
#     to restate it as hasOne/hasMany
#
#     u2c schema pull --from-sql schema/schema.sql

import re as _re

def _sql_prefix_at(text: str, start: int, prefix: str) -> bool:
    if start + len(prefix) > len(text):
        return False
    i = 0
    while i < len(prefix):
        c = ord(text[start + i])
        if 65 <= c and c <= 90:
            c += 32
        if c != ord(prefix[i]):
            return False
        i += 1
    return True


def _sql_type_to_kind(sql_type: str) -> str:
    # The old anchored alternatives matched prefixes, not whole SQL words.
    # Preserve that ordering (including e.g. "integer" and "jsonb").
    if not sql_type:
        return 'text'
    # Python strip() recognizes these Unicode whitespace scalars. Only the
    # leading run matters for an anchored nonempty prefix. The accepted SQL
    # prefixes contain ASCII letters only; non-ASCII lower mappings cannot
    # complete one of them (the sole ASCII-only mapping, Kelvin sign -> k,
    # does not occur in these prefixes).
    start = 0
    while start < len(sql_type):
        c = ord(sql_type[start])
        if not ((9 <= c and c <= 13) or (28 <= c and c <= 32) or c == 133 or c == 160 or c == 5760 or (8192 <= c and c <= 8202) or c == 8232 or c == 8233 or c == 8239 or c == 8287 or c == 12288):
            break
        start += 1
    if _sql_prefix_at(sql_type, start, 'int') or _sql_prefix_at(sql_type, start, 'tinyint') or _sql_prefix_at(sql_type, start, 'smallint') or _sql_prefix_at(sql_type, start, 'mediumint') or _sql_prefix_at(sql_type, start, 'bigint'):
        return 'int'
    if _sql_prefix_at(sql_type, start, 'bool'):
        return 'bool'
    if _sql_prefix_at(sql_type, start, 'char') or _sql_prefix_at(sql_type, start, 'varchar'):
        return 'varchar'
    if _sql_prefix_at(sql_type, start, 'text') or _sql_prefix_at(sql_type, start, 'tinytext') or _sql_prefix_at(sql_type, start, 'mediumtext') or _sql_prefix_at(sql_type, start, 'longtext'):
        return 'text'
    if _sql_prefix_at(sql_type, start, 'decimal') or _sql_prefix_at(sql_type, start, 'numeric') or _sql_prefix_at(sql_type, start, 'float') or _sql_prefix_at(sql_type, start, 'double') or _sql_prefix_at(sql_type, start, 'real'):
        return 'float'
    if _sql_prefix_at(sql_type, start, 'datetime') or _sql_prefix_at(sql_type, start, 'timestamp') or _sql_prefix_at(sql_type, start, 'date') or _sql_prefix_at(sql_type, start, 'time'):
        return 'datetime'
    if _sql_prefix_at(sql_type, start, 'blob') or _sql_prefix_at(sql_type, start, 'binary') or _sql_prefix_at(sql_type, start, 'varbinary') or _sql_prefix_at(sql_type, start, 'bytea'):
        return 'blob'
    if _sql_prefix_at(sql_type, start, 'json'):
        return 'text'
    if _sql_prefix_at(sql_type, start, 'serial'):
        return 'int'
    if _sql_prefix_at(sql_type, start, 'uuid'):
        return 'varchar'
    return 'text'


def _split_top_level(body: list):
    """Split a CREATE TABLE body on commas that are not inside parentheses --
    `decimal(10,2)` and `KEY x (a,b)` must not be split on their inner commas."""
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(''.join(cur)); cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append(''.join(cur))
    return [p.strip() for p in parts if p.strip()]


def parse_sql_ddl(sql_text: str):
    """CREATE TABLE statements -> the same schema dict `schema pull` consumes.

    Returns {table: {columns: {...}, indexes: {...}, foreignKeys: [...]}}.
    Deliberately tolerant: an unrecognised clause is skipped rather than
    failing the whole file, because a real dump contains engine options,
    comments and collations that carry no model information.
    """
    out = {}
    # The table body must be matched by BALANCING parentheses, not by a regex:
    # a non-greedy `\(.*?\)` stops at the first `)` it meets, which is the one
    # inside `varchar(64)` -- silently truncating the column list.
    for m in _re.finditer(
            r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?([A-Za-z0-9_.]+)[`"\]]?\s*\(',
            sql_text, _re.I):
        table = m.group(1).split('.')[-1]
        start = m.end()
        depth, i = 1, start
        while i < len(sql_text) and depth:
            if sql_text[i] == '(':
                depth += 1
            elif sql_text[i] == ')':
                depth -= 1
            i += 1
        body = sql_text[start:i-1]
        cols, indexes, fks = {}, {}, []
        for part in _split_top_level(body):
            low = part.lower()
            if low.startswith(('primary key',)):
                names = _re.findall(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?', part[len('primary key'):])
                if names:
                    indexes['PRIMARY'] = {'columns': names, 'unique': True}
                continue
            if low.startswith(('unique key', 'unique index', 'unique')):
                nm = _re.search(r'(?:unique\s+(?:key|index)?)\s*[`"\[]?([A-Za-z0-9_]*)', part, _re.I)
                inner = _re.search(r'\((.*)\)', part, _re.S)
                if inner:
                    names = _re.findall(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?', inner.group(1))
                    indexes[(nm.group(1) if nm and nm.group(1) else 'unique_%d' % len(indexes))] = \
                        {'columns': names, 'unique': True}
                continue
            if low.startswith(('key ', 'index ')):
                nm = _re.search(r'(?:key|index)\s+[`"\[]?([A-Za-z0-9_]+)', part, _re.I)
                inner = _re.search(r'\((.*)\)', part, _re.S)
                if inner:
                    names = _re.findall(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?', inner.group(1))
                    indexes[(nm.group(1) if nm else 'idx_%d' % len(indexes))] = \
                        {'columns': names, 'unique': False}
                continue
            if 'foreign key' in low:
                # FOREIGN KEY (a) REFERENCES other(b) -- an EDGE of the relation
                # graph, which is why DDL is the better model source: the join
                # order falls out of the keys instead of being restated.
                loc = _re.search(r'foreign\s+key\s*\((.*?)\)', part, _re.I | _re.S)
                ref = _re.search(r'references\s+[`"\[]?([A-Za-z0-9_.]+)[`"\]]?\s*\((.*?)\)',
                                 part, _re.I | _re.S)
                if loc and ref:
                    lf = _re.findall(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?', loc.group(1))
                    rf = _re.findall(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?', ref.group(2))
                    for a, b in zip(lf, rf):
                        fks.append({'fromStore': table, 'fromField': a,
                                    'toStore': ref.group(1).split('.')[-1], 'toField': b,
                                    'joinType': 'LEFT'})
                continue
            if low.startswith(('constraint', 'check', 'fulltext', 'spatial')):
                continue
            cm = _re.match(r'[`"\[]?([A-Za-z0-9_]+)[`"\]]?\s+([A-Za-z]+)(\s*\(([^)]*)\))?(.*)$',
                           part, _re.S)
            if not cm:
                continue
            name, sql_type, _, arg, rest = cm.groups()
            rest_low = (rest or '').lower()
            col = {'type': _sql_type_to_kind(sql_type),
                   'nullable': 'not null' not in rest_low}
            if arg and arg.split(',')[0].strip().isdigit():
                col['length'] = int(arg.split(',')[0].strip())
            if 'auto_increment' in rest_low or sql_type.lower() == 'serial':
                col['auto'] = True
            cols[name] = col
        out[table] = {'columns': cols, 'indexes': indexes, 'foreignKeys': fks}
    return out


# ── Schema from checked-in DDL ────────────────────────────────────────
# A model can come from versioned DDL rather than a live database: it needs no
# server, it is the same artifact a migration applies, and its FOREIGN KEYs give
# the relation graph for free -- so join order comes from the schema instead of
# being written by hand.

_DDL_TYPE_MAP = {
    'int': 'int', 'integer': 'int', 'tinyint': 'int', 'smallint': 'int',
    'mediumint': 'int', 'bigint': 'int', 'serial': 'int',
    'float': 'float', 'double': 'float', 'decimal': 'float', 'numeric': 'float',
    'real': 'float',
    'varchar': 'varchar', 'char': 'varchar', 'text': 'text',
    'mediumtext': 'text', 'longtext': 'text', 'tinytext': 'text',
    'datetime': 'datetime', 'timestamp': 'datetime', 'date': 'datetime',
    'time': 'datetime',
    'bool': 'bool', 'boolean': 'bool',
    'blob': 'blob', 'varbinary': 'blob', 'binary': 'blob',
}


def _ddl_split_body(body: list):
    """Split a CREATE TABLE body on commas at PAREN DEPTH ZERO.

    A naive split (or a non-greedy regex) breaks on `decimal(10,2)` and on
    `KEY x (a,b)`, silently truncating the column list -- which is why the
    parser walks characters instead of pattern-matching lines.
    """
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(''.join(cur)); cur = []
            continue
        cur.append(ch)
    if ''.join(cur).strip():
        parts.append(''.join(cur))
    return [p.strip() for p in parts if p.strip()]


def _ddl_cols(text: str):
    """`(`a`,`b`)` -> ['a','b'], order preserved -- leftmost-prefix needs it."""
    inner = text[text.find('(') + 1:text.rfind(')')] if '(' in text else text
    out = []
    for piece in inner.split(','):
        piece = piece.strip().strip('`"[]').strip()
        if piece:
            out.append(piece.split('(')[0].strip().strip('`"'))
    return out


def parse_sql_ddl(ddl: str) -> dict:
    """Parse CREATE TABLE statements into the same shape as schema.json."""
    import re as _re
    schema = {}
    for m in _re.finditer(
            r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?([\w.]+)[`"\]]?\s*\(',
            ddl, _re.I):
        name = m.group(1).split('.')[-1]
        # find the matching close paren for THIS table
        i, depth = m.end() - 1, 0
        while i < len(ddl):
            if ddl[i] == '(':
                depth += 1
            elif ddl[i] == ')':
                depth -= 1
                if depth == 0:
                    break
            i += 1
        body = ddl[m.end():i]
        cols, idx, fks = {}, {}, []
        for line in _ddl_split_body(body):
            low = line.lower()
            if low.startswith('primary key'):
                idx['PRIMARY'] = {'columns': _ddl_cols(line), 'unique': True}
                continue
            if low.startswith(('unique key', 'unique index', 'unique')):
                km = _re.match(r'unique\s+(?:key|index)?\s*[`"]?(\w+)?[`"]?\s*\(',
                               line, _re.I)
                kn = (km.group(1) if km and km.group(1) else 'unique_%d' % len(idx))
                idx[kn] = {'columns': _ddl_cols(line), 'unique': True}
                continue
            if low.startswith(('key ', 'index ')):
                km = _re.match(r'(?:key|index)\s+[`"]?(\w+)[`"]?\s*\(', line, _re.I)
                kn = km.group(1) if km else 'idx_%d' % len(idx)
                idx[kn] = {'columns': _ddl_cols(line), 'unique': False}
                continue
            if 'foreign key' in low:
                fm = _re.search(
                    r'foreign\s+key\s*\(([^)]*)\)\s*references\s*[`"]?([\w.]+)[`"]?\s*\(([^)]*)\)',
                    line, _re.I)
                if fm:
                    local = _ddl_cols('(' + fm.group(1) + ')')
                    target = fm.group(2).split('.')[-1]
                    remote = _ddl_cols('(' + fm.group(3) + ')')
                    for a, b in zip(local, remote):
                        fks.append({'fromStore': name, 'fromField': a,
                                    'toStore': target, 'toField': b})
                continue
            if low.startswith(('constraint', 'check ')):
                continue
            cm = _re.match(r'[`"\[]?(\w+)[`"\]]?\s+(\w+)\s*(?:\(([^)]*)\))?(.*)$',
                           line, _re.S)
            if not cm:
                continue
            cname, ctype, cargs, rest = (cm.group(1), cm.group(2).lower(),
                                         cm.group(3) or '', cm.group(4) or '')
            col = {'type': _DDL_TYPE_MAP.get(ctype, 'text')}
            if cargs and ctype in ('varchar', 'char', 'varbinary', 'binary'):
                first = cargs.split(',')[0].strip()
                if first.isdigit():
                    col['length'] = int(first)
            # NOT NULL wins; a bare column is nullable in SQL
            col['nullable'] = 'not null' not in rest.lower()
            if 'auto_increment' in rest.lower():
                col['auto'] = True
            cols[cname] = col
        schema[name] = {'columns': cols, 'indexes': idx, 'foreignKeys': fks}
    return schema
