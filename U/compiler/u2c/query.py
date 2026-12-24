"""The structured query builder — the checkable half of U's Db layer.

Both surfaces lower to the SAME artifact: a statement plus its parameters.
`User.get(5)` and ``SQL`SELECT ... {{id}}` `` are peers, not layers, and neither
is less safe than the other. What differs is the INPUT representation, and
therefore what the compiler can see:

    User.find().where('userId', '=', uid)   ->  a structured predicate
    SQL`SELECT ... WHERE userId = {{uid}}`  ->  a string it must take on trust

So this builder exists for exactly one reason: to be LEGIBLE TO THE COMPILER.
That is also the rule that bounds it -- an operation belongs here only if the
compiler gains something from its being structured:

    where / orderBy / limit / select    -> column existence, index coverage
    joins                               -> derived from the FK graph, not a method
    aggregates, GROUP BY, CTEs, windows -> nothing structural, so NOT here

Everything past that line goes to the SQL template, which is already
parameterised. The builder stops where checkability stops, which is why it is
a few hundred lines rather than a few thousand: sharding, caching, chunking and
transactions are runtime concerns, not builder features.
"""
from __future__ import annotations

from .relation import sql_joins, root_store


class QueryError(Exception):
    """A query the compiler can prove wrong."""


# Placeholder syntax is a static property of the engine, so it is decided here
# rather than at runtime. MySQL/MariaDB use positional `?`; Postgres and SQLite
# accept $n (SQLite also takes ?, but $n keeps the two paths identical).
def _placeholder(dialect: str, n: int):
    return '?' if dialect in ('mysql', 'mariadb') else '$%d' % n


class Model(object):
    """What the builder needs to know about a store, taken from the generated
    class: its table, key, columns and indexes. Nothing else."""

    def __init__(self, store: str, key: str = 'id', columns: dict = None, indexes: list = None, required: list = None,
                 unique: list = None):
        self.store: str = store
        self.key: str = key
        # Which indexes are UNIQUE, as column lists. An upsert is only
        # meaningful against a unique constraint -- and Postgres REQUIRES the
        # conflict target be named, which is derived from here rather than
        # written by hand.
        self.unique: list = [list(u) for u in (unique or [])] or ([[key]] if key else [])
        self.columns: dict = dict(columns or {})      # {name: type}
        # ["id", "userId,id"] -- comma-joined, as the generated class emits
        self.indexes: list = list(indexes or [])
        self.required: list = list(required or [])    # NOT NULL, no default

    def has(self, col: int):
        return col in self.columns

    def index_lists(self):
        return [[c.strip() for c in ix.split(',') if c.strip()] for ix in self.indexes]


def covered_by_index(model: object, fields: list):
    """Leftmost-prefix rule: an index serves a predicate only if the predicate
    covers a PREFIX of the index columns. `KEY (userId, id)` helps a query
    filtering userId, and does nothing for one filtering only id -- which is the
    mistake that silently table-scans in production."""
    if not fields:
        return True                      # no predicate: a scan is intended
    want = set(fields)
    for cols in model.index_lists():
        for i in range(1, len(cols) + 1):
            if set(cols[:i]) == want or want.issubset(set(cols[:i])):
                return True
    return False


class Query(object):
    """A refinable query. Each method returns a NEW Query -- the predicate
    accumulates as a VALUE, which is what makes it checkable at all."""

    __slots__ = ('model', 'dialect', '_select', '_where', '_order', '_limit',
                 '_offset', '_joins', '_relation', '_group', '_having', '_lock')

    def __init__(self, model: 'Model', dialect: str = 'postgres'):
        self.model: 'Model' = model
        self.dialect: str = (dialect or 'postgres').lower()
        self._select: list = None
        self._where: list = []          # [(column, op, value)]
        self._order: list = []          # [(column, 'ASC'|'DESC')]
        self._limit: int = None
        self._offset: int = None
        self._joins: list = []
        self._relation: str = None
        self._group: list = []
        self._having: list = []
        self._lock: str = None

    def _copy(self):
        q = Query(self.model, self.dialect)
        q._select = list(self._select) if self._select is not None else None
        q._where = list(self._where)
        q._order = list(self._order)
        q._limit, q._offset = self._limit, self._offset
        q._joins = list(self._joins)
        q._relation = self._relation
        q._group = list(self._group)
        q._having = list(self._having)
        q._lock = self._lock
        return q

    # ---- the checkable operations -------------------------------------
    def select(self, *cols):
        for c in cols:
            # an AGGREGATE is not a column and must not be checked as one --
            # COUNT(*) is legitimate in a grouped select
            if c == '*' or Query._is_aggregate(c):
                continue
            if not self.model.has(c):
                raise QueryError(
                    "no column %r on %s. Columns: %s"
                    % (c, self.model.store, ', '.join(sorted(self.model.columns))))
        q = self._copy()
        q._select = [c for c in cols] or None
        return q

    _OPS = ('=', '!=', '<', '<=', '>', '>=', 'LIKE', 'IN', 'IS NULL', 'IS NOT NULL')

    def where(self, column: str, op: str, value: object=None):
        if not self.model.has(column):
            raise QueryError(
                "no column %r on %s to filter by. Columns: %s"
                % (column, self.model.store, ', '.join(sorted(self.model.columns))))
        opu = str(op).upper()
        if opu not in [o.upper() for o in self._OPS]:
            raise QueryError("unsupported operator %r; use one of %s"
                             % (op, ', '.join(self._OPS)))
        q = self._copy()
        q._where.append((column, opu, value))
        return q

    def orderBy(self, column: str, direction: str='ASC'):
        if not self.model.has(column):
            raise QueryError("cannot order by %r — no such column on %s"
                             % (column, self.model.store))
        d = str(direction).upper()
        if d not in ('ASC', 'DESC'):
            raise QueryError("order direction must be ASC or DESC, got %r" % direction)
        q = self._copy()
        q._order.append((column, d))
        return q

    def limit(self, n: int, offset: int=None):
        if int(n) < 0:
            raise QueryError("limit cannot be negative")
        q = self._copy()
        q._limit = int(n)
        if offset is not None:
            q._offset = int(offset)
        return q

    def join(self, foreign_keys: list):
        """Joins are DERIVED from the foreign-key graph, not composed by hand --
        the caller supplies the edges, and the order comes from the graph."""
        q = self._copy()
        q._relation = list(foreign_keys)
        return q

    _AGGREGATES = ('COUNT', 'SUM', 'AVG', 'MIN', 'MAX', 'GROUP_CONCAT', 'STRING_AGG')

    @staticmethod
    def _is_aggregate(expr: Node):
        e = str(expr).strip().upper()
        return any(e.startswith(a + '(') for a in Query._AGGREGATES)

    def groupBy(self, *cols):
        """Grouping columns must exist -- and once you group, SQL requires every
        selected column to be grouped or aggregated. Postgres enforces that
        always and MySQL only with ONLY_FULL_GROUP_BY, so the same query can
        work on one engine and fail on the other. Checking it here makes the
        query portable by construction."""
        for c in cols:
            if not self.model.has(c):
                raise QueryError("cannot group by %r — no such column on %s"
                                 % (c, self.model.store))
        q = self._copy()
        q._group.extend(cols)
        return q

    def having(self, expr: Node, op: str=None, value: object=None):
        """HAVING filters GROUPS, so it may only reference grouped columns or
        aggregates. Putting a plain column here is the classic mistake: it is
        either an error or a silent full scan that WHERE would have done
        cheaply."""
        if not self._group:
            raise QueryError("having() without groupBy() — HAVING filters groups, "
                             "so there must be groups. Did you mean where()?")
        if not self._is_aggregate(expr) and expr not in self._group:
            raise QueryError(
                "having(%r) references neither an aggregate nor a grouped column "
                "(grouped: %s). Filter it with where() instead — that runs before "
                "grouping and can use an index."
                % (expr, ', '.join(self._group) or 'none'))
        q = self._copy()
        q._having.append((expr, (op or '').upper(), value))
        return q

    def lock(self, mode: str='UPDATE'):
        """Row locking. The spelling differs per engine and SQLite has none, so
        the structured form is what makes it portable at all."""
        m = str(mode).upper()
        if m not in ('UPDATE', 'SHARE'):
            raise QueryError("lock mode must be UPDATE or SHARE, got %r" % mode)
        if self.dialect == 'sqlite':
            raise QueryError(
                "SQLite has no row-level locking (its writes take a whole-database "
                "lock), so lock() cannot be expressed there. Guard it by dialect, "
                "or use a transaction.")
        q = self._copy()
        q._lock = m
        return q

    # ---- diagnostics ---------------------------------------------------
    def index_warning(self):
        """The check Qbix performs AFTER a query runs (signalMissingIndex).
        Here it is available before one is ever sent."""
        fields = [c for c, op, _ in self._where if op not in ('IS NULL', 'IS NOT NULL')]
        if covered_by_index(self.model, fields):
            return None
        return ("query on %s filters by (%s) but no index covers that prefix "
                "— indexes are %s. This will scan the whole table."
                % (self.model.store, ', '.join(fields),
                   self.model.indexes or ['(none)']))

    # ---- lowering ------------------------------------------------------
    def group_warning(self):
        """Every selected column must be grouped or aggregated. Postgres always
        enforces this; MySQL only with ONLY_FULL_GROUP_BY -- so a query that
        passes locally can fail in production on a different engine."""
        if not self._group or not self._select:
            return None
        bad = [c for c in self._select
               if c != '*' and c not in self._group and not self._is_aggregate(c)]
        if not bad:
            return None
        return ("select list has %s, which is neither grouped nor aggregated "
                "(grouped: %s). Postgres rejects this outright; MySQL accepts it "
                "only without ONLY_FULL_GROUP_BY and then returns an arbitrary row."
                % (', '.join(bad), ', '.join(self._group)))

    def build(self):
        """Emit (sql_text, params). The value NEVER enters the text."""
        params = []
        cols = ', '.join(self._select) if self._select else '*'
        root = self.model.store
        sql = ['SELECT %s FROM %s' % (cols, root)]
        if self._relation:
            sql.extend(sql_joins(self._relation))
        if self._where:
            parts = []
            for column, op, value in self._where:
                if op in ('IS NULL', 'IS NOT NULL'):
                    parts.append('%s.%s %s' % (root, column, op))
                    continue
                if op == 'IN':
                    vals = list(value or [])
                    if not vals:
                        # `IN ()` is a syntax error in every engine, and silently
                        # dropping the clause would widen the query instead of
                        # narrowing it. Emit a predicate that matches nothing.
                        parts.append('1 = 0')
                        continue
                    marks = []
                    for v in vals:
                        params.append(v)
                        marks.append(_placeholder(self.dialect, len(params)))
                    parts.append('%s.%s IN (%s)' % (root, column, ', '.join(marks)))
                    continue
                params.append(value)
                parts.append('%s.%s %s %s'
                             % (root, column, op, _placeholder(self.dialect, len(params))))
            sql.append('WHERE ' + ' AND '.join(parts))
        if self._group:
            sql.append('GROUP BY ' + ', '.join('%s.%s' % (root, c) for c in self._group))
        if self._having:
            hp = []
            for expr, op, value in self._having:
                if op:
                    params.append(value)
                    hp.append('%s %s %s' % (expr, op, _placeholder(self.dialect, len(params))))
                else:
                    hp.append(expr)
            sql.append('HAVING ' + ' AND '.join(hp))
        if self._order:
            sql.append('ORDER BY ' + ', '.join('%s.%s %s' % (root, c, d)
                                               for c, d in self._order))
        if self._limit is not None:
            sql.append('LIMIT %d' % self._limit)
            if self._offset:
                sql.append('OFFSET %d' % self._offset)
        if self._lock:
            # MySQL and Postgres spell shared locks differently
            if self._lock == 'UPDATE':
                sql.append('FOR UPDATE')
            elif self.dialect in ('mysql', 'mariadb'):
                sql.append('LOCK IN SHARE MODE')
            else:
                sql.append('FOR SHARE')
        return ' '.join(sql), params


# ---- row-level operations ---------------------------------------------
def get(model: object, key_value: object, dialect: str='postgres'):
    """One record by primary key. Trivially index-covered, so no warning."""
    return Query(model, dialect).where(model.key, '=', key_value).limit(1).build()


def insert(model: object, values: dict, dialect: str='postgres'):
    """INSERT with the check a string cannot give you: every NOT NULL column
    without a default must be supplied, as a BUILD error rather than a runtime
    constraint violation."""
    for col in values:
        if not model.has(col):
            raise QueryError("no column %r on %s" % (col, model.store))
    missing = [c for c in model.required if c not in values]
    if missing:
        raise QueryError(
            "insert into %s is missing required column(s): %s. They are NOT NULL "
            "with no default, so this would fail at runtime."
            % (model.store, ', '.join(sorted(missing))))
    cols = sorted(values)
    params = [values[c] for c in cols]
    marks = ', '.join(_placeholder(dialect, i + 1) for i in range(len(cols)))
    return ('INSERT INTO %s (%s) VALUES (%s)'
            % (model.store, ', '.join(cols), marks)), params


def upsert(model: object, values: dict, update: dict=None, dialect: str='postgres'):
    """INSERT ... ON DUPLICATE KEY UPDATE, portably.

    This is the operation that most justifies a structured form. The three
    engines spell it differently AND differ in what they need:

        MySQL     INSERT ... ON DUPLICATE KEY UPDATE col = VALUES(col)
        Postgres  INSERT ... ON CONFLICT (cols) DO UPDATE SET col = EXCLUDED.col
        SQLite    INSERT ... ON CONFLICT (cols) DO UPDATE SET col = excluded.col

    Postgres and SQLite REQUIRE the conflict target to be named; MySQL forbids
    it. Writing that portably by hand is why people give up and special-case per
    engine. Here the conflict columns are DERIVED from the model's unique index,
    so one description emits the right statement everywhere.

    And it carries a check no string can: an upsert against a table with no
    unique constraint is meaningless -- nothing can ever conflict, so the UPDATE
    branch is dead code and the statement is a plain INSERT wearing a disguise.
    """
    for col in values:
        if not model.has(col):
            raise QueryError("no column %r on %s" % (col, model.store))
    missing = [c for c in model.required if c not in values]
    if missing:
        raise QueryError(
            "upsert into %s is missing required column(s): %s"
            % (model.store, ', '.join(sorted(missing))))
    if not model.unique:
        raise QueryError(
            "upsert into %s needs a UNIQUE constraint to conflict against — the "
            "table has none, so nothing can ever conflict and the update branch "
            "is unreachable. Use insert(), or add a unique index."
            % model.store)
    upd = list(update if update is not None
               else [c for c in sorted(values) if c not in model.unique[0]])
    for c in upd:
        if not model.has(c):
            raise QueryError("cannot update %r — no such column on %s" % (c, model.store))
    if not upd:
        raise QueryError(
            "upsert into %s has nothing to update: every supplied column is part "
            "of the unique key, so a conflict would change nothing. Use insert()."
            % model.store)

    cols = sorted(values)
    params = [values[c] for c in cols]
    marks = ', '.join(_placeholder(dialect, i + 1) for i in range(len(cols)))
    head = 'INSERT INTO %s (%s) VALUES (%s)' % (model.store, ', '.join(cols), marks)
    if dialect in ('mysql', 'mariadb'):
        sets = ', '.join('%s = VALUES(%s)' % (c, c) for c in upd)
        return head + ' ON DUPLICATE KEY UPDATE ' + sets, params
    target = ', '.join(model.unique[0])
    kw = 'excluded' if dialect == 'sqlite' else 'EXCLUDED'
    sets = ', '.join('%s = %s.%s' % (c, kw, c) for c in upd)
    return head + ' ON CONFLICT (%s) DO UPDATE SET %s' % (target, sets), params


def replace(model: object, values: dict, dialect: str='postgres'):
    """MySQL's REPLACE INTO -- which DELETES the old row and inserts a new one,
    firing delete triggers and resetting unsupplied columns to their defaults.
    That surprises people, and Postgres has no equivalent at all, so this
    refuses rather than silently emitting something with different semantics."""
    if dialect not in ('mysql', 'mariadb', 'sqlite'):
        raise QueryError(
            "REPLACE INTO is MySQL/SQLite only — Postgres has no equivalent. Use "
            "upsert(), which is portable; REPLACE also DELETES the existing row "
            "(firing delete triggers and clearing unsupplied columns), which is "
            "rarely what is wanted.")
    stmt, params = insert(model, values, dialect)
    return stmt.replace('INSERT INTO', 'REPLACE INTO', 1), params
