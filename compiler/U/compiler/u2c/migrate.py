"""
u2c.migrate — migration file discovery, ordering, and execution.

Convention (matching Qbix's Db plugin pattern):

    src/scripts/<Module>/<version>__<connection>.<dbms>

Examples:
    src/scripts/Users/0.1__main.mysql.sql
    src/scripts/Users/0.2__main.mysql.sql
    src/scripts/Streams/1.0__main.pgsql.sql
    src/scripts/Streams/1.1__main.mysql.sql

The `__` separator splits version from connection.dbms.
Versions are sorted with version_key() — "1.0" < "1.1" < "1.10" < "2.0".

Tracking: a `_migrations` table records which migrations have run:
    CREATE TABLE IF NOT EXISTS _migrations (
        module     VARCHAR(255),
        version    VARCHAR(255),
        connection VARCHAR(255),
        run_at     DATETIME DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (module, version, connection)
    );

`u2c migrate` discovers all migration files, checks which are already in
_migrations, and runs pending ones in version order.

For now (no real DB), this module provides:
    - discover_migrations(scripts_dir) → sorted list of MigrationFile
    - filter_pending(all_migrations, already_run) → pending list
    - version_key(version_str) → sortable tuple
"""

import os
import re
from typing import List, Tuple, Optional, Set


class MigrationFile:
    """A discovered migration file."""
    __slots__ = ('module', 'version', 'connection', 'dbms', 'path')

    def __init__(self, module: str, version: str, connection: str,
                 dbms: str, path: str):
        self.module: str = module
        self.version: str = version
        self.connection: str = connection
        self.dbms: str = dbms
        self.path: str = path

    def __repr__(self):
        return f'Migration({self.module}/{self.version}__{self.connection}.{self.dbms})'

    def key(self) -> Tuple[str, Tuple, str]:
        """Sort key: (module, version_tuple, connection)."""
        return (self.module, version_key(self.version), self.connection)

    def identity(self) -> Tuple[str, str, str]:
        """Uniquely identifies this migration in the tracking table."""
        return (self.module, self.version, self.connection)


def version_key(v: str) -> Tuple[int, ...]:
    """Convert a version string to a sortable tuple.
    "1.0" → (1, 0), "0.10" → (0, 10), "2" → (2,)."""
    parts = v.split('.')
    result = []
    for p in parts:
        # Extract leading digits
        m = re.match(r'^(\d+)', p)
        result.append(int(m.group(1)) if m else 0)
    return tuple(result)


# ── Migration file pattern ──────────────────────────────────────────
# <version>__<connection>.<dbms>.sql
# e.g. "0.1__main.mysql.sql", "1.0__streams.pgsql.sql"
_MIGRATION_RE = re.compile(
    r'^(.+?)__([a-zA-Z_][a-zA-Z0-9_]*)\.([a-zA-Z]+)\.sql$'
)


def discover_migrations(scripts_dir: str) -> List[MigrationFile]:
    """Discover all migration files under scripts_dir.

    Expected layout: scripts_dir/<Module>/<version>__<connection>.<dbms>.sql

    Returns a sorted list of MigrationFile objects.
    """
    result = []
    if not os.path.isdir(scripts_dir):
        return result

    for module_name in sorted(os.listdir(scripts_dir)):
        module_dir = os.path.join(scripts_dir, module_name)
        if not os.path.isdir(module_dir):
            continue
        # Must be PascalCase (a module name)
        if not module_name[0].isupper():
            continue

        for filename in os.listdir(module_dir):
            m = _MIGRATION_RE.match(filename)
            if not m:
                continue
            version, connection, dbms = m.groups()
            full_path = os.path.join(module_dir, filename)
            result.append(MigrationFile(
                module=module_name,
                version=version,
                connection=connection,
                dbms=dbms,
                path=full_path
            ))

    result.sort(key=lambda mf: mf.key())
    return result


def filter_pending(all_migrations: List[MigrationFile],
                   already_run: Set[Tuple[str, str, str]]) -> List[MigrationFile]:
    """Filter out migrations that have already been run.

    already_run is a set of (module, version, connection) tuples,
    typically read from the _migrations table.
    """
    return [m for m in all_migrations if m.identity() not in already_run]


def generate_tracking_ddl() -> str:
    """Return the CREATE TABLE statement for the _migrations table."""
    return (
        'CREATE TABLE IF NOT EXISTS _migrations (\n'
        '    module     VARCHAR(255) NOT NULL,\n'
        '    version    VARCHAR(255) NOT NULL,\n'
        '    connection VARCHAR(255) NOT NULL,\n'
        '    run_at     DATETIME DEFAULT CURRENT_TIMESTAMP,\n'
        '    PRIMARY KEY (module, version, connection)\n'
        ');\n'
    )
