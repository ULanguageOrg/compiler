"""Compile-time relation graphs — the U counterpart of Db_Relation.

Qbix's Db_Relation::compile() does something worth stealing: it does not ask for
a join ORDER. It takes foreign-key edges and DERIVES the order, by finding the
root store and levelling outward. Two structural mistakes fall out as errors:

    * more than one root  -- "There can only be one root table in a relation"
    * no root at all      -- a cycle

Every input is static, so U does this at COMPILE time and emits a fixed join
sequence. Qbix recomputes it per query and raises at runtime; here a bad graph
fails the build and a good one costs nothing at run time.

An edge is a dict: {'fromStore','fromField','toStore','toField'} and reads
"fromStore.fromField REFERENCES toStore.toField". Direction matters -- the root
is the store nothing points out of.
"""


class RelationError(Exception):
    """A structurally impossible relation graph."""


def _stores(edges: list):
    froms = set(e['fromStore'] for e in edges)
    tos = set(e['toStore'] for e in edges)
    return froms, tos


def root_store(edges: list):
    """The unique store that is referenced but never references anything."""
    if not edges:
        raise RelationError('a relation needs at least one foreign key')
    froms, tos = _stores(edges)
    roots = tos - froms
    if len(roots) > 1:
        raise RelationError(
            'a relation must have exactly one root store, but %d are referenced '
            'without referencing anything: %s. Joining them would produce a '
            'cross product rather than one result shape.'
            % (len(roots), ', '.join(sorted(roots))))
    if not roots:
        raise RelationError(
            'a relation must have exactly one root store, but every store has a '
            'foreign key leaving it — the relation is circular (%s). There is '
            'nothing to start the joins from.'
            % ' -> '.join(sorted(froms | tos)))
    return next(iter(roots))


def levels(edges: list):
    """Edges grouped breadth-first from the root. THE LEVELS ARE THE JOIN ORDER:
    emitting them in sequence guarantees every JOIN references a store already
    in scope, which is what hand-written joins get wrong."""
    root = root_store(edges)
    placed = {root}
    frozen = set(placed)
    out, remaining = [], list(edges)
    while remaining:
        level = [e for e in remaining
                 if e['toStore'] in frozen and e['fromStore'] not in placed]
        if not level:
            break
        for e in level:
            placed.add(e['fromStore'])
        out.append(level)
        remaining = [e for e in remaining if e not in level]
        frozen = set(placed)
    if remaining:
        stranded = sorted(set(e['fromStore'] for e in remaining))
        raise RelationError(
            'these stores are not reachable from the root %r: %s. A relation '
            'must be one connected graph.' % (root, ', '.join(stranded)))
    return out


def join_order(edges: list):
    """The flat, ordered edge list — what codegen writes out."""
    out = []
    for level in levels(edges):
        out.extend(sorted(level, key=lambda e: e['fromStore']))
    return out


def sql_joins(edges: list, join_type: str='LEFT'):
    """The emitted JOIN clauses, in dependency order."""
    return ['%s JOIN %s ON %s.%s = %s.%s'
            % (join_type, e['fromStore'], e['fromStore'], e['fromField'],
               e['toStore'], e['toField'])
            for e in join_order(edges)]


def validate(edges: list):
    """Non-fatal problems worth reporting as diagnostics rather than errors."""
    msgs = []
    pairs = {}
    for e in edges:
        pairs.setdefault((e['fromStore'], e['toStore']), []).append(e)
    for (f, t), group in sorted(pairs.items()):
        keys = set((g['fromField'], g['toField']) for g in group)
        if len(keys) > 1:
            msgs.append(
                "%s and %s are joined by two different keys (%s) — the join is "
                "ambiguous; give the relation an explicit alias per path"
                % (f, t, ', '.join('%s=%s' % k for k in sorted(keys))))
    for e in edges:
        if e['fromStore'] == e['toStore']:
            msgs.append("%s references itself; a self-join needs an explicit "
                        "alias to be unambiguous" % e['fromStore'])
    return msgs
