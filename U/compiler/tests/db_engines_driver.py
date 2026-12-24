import sys, subprocess, sqlite3, os, time, socket
sys.path.insert(0, '/tmp/urel/u2c')
from u2c.schema import parse_sql_ddl
from u2c.relation import sql_joins, root_store, join_order, validate

DDL = """
CREATE TABLE users (
  id int NOT NULL,
  username varchar(64) NOT NULL,
  PRIMARY KEY (id)
);
CREATE TABLE posts (
  id int NOT NULL,
  userId int NOT NULL,
  title varchar(128) NOT NULL,
  PRIMARY KEY (id),
  KEY idx_user (userId,id),
  FOREIGN KEY (userId) REFERENCES users(id)
);
CREATE TABLE comments (
  id int NOT NULL,
  postId int NOT NULL,
  body varchar(255) NOT NULL,
  PRIMARY KEY (id),
  FOREIGN KEY (postId) REFERENCES posts(id)
);
"""
schema = parse_sql_ddl(DDL)
fks = [f for t in schema for f in schema[t]['foreignKeys']]
root = root_store(fks)
joins = sql_joins(fks)
print("=== derived from DDL, at compile time ===")
print("  tables :", sorted(schema))
print("  root   :", root)
print("  order  :", [e['fromStore'] for e in join_order(fks)])
for j in joins: print("   ", j)
print("  idx_user columns (order matters):", schema['posts']['indexes']['idx_user']['columns'])
print("  validate():", validate(fks) or "no ambiguity")

# the query our relation graph produces
QUERY = ("SELECT users.username, posts.title, comments.body FROM " + root
         + " " + " ".join(joins)
         + " ORDER BY users.id, posts.id, comments.id")
print("\n=== generated query ===\n " + QUERY)

SEED = [
  "INSERT INTO users (id,username) VALUES (1,'greg'),(2,'ada')",
  "INSERT INTO posts (id,userId,title) VALUES (10,1,'hello'),(11,2,'world')",
  "INSERT INTO comments (id,postId,body) VALUES (100,10,'nice'),(101,10,'ok')",
]
EXPECT = [('greg','hello','nice'), ('greg','hello','ok'), ('ada','world',None)]

results = {}

# ---------- SQLite ----------
try:
    db = sqlite3.connect(':memory:')
    # SQLite has no inline `KEY name (cols)` -- that is MySQL DDL. The relation
    # graph does not care: it is derived from the FOREIGN KEYs, which all three
    # engines spell the same way.
    import re as _re
    lite = _re.sub(r'\n\s*KEY[^\n]*\n', '\n', DDL)
    for stmt in lite.split(';'):
        if stmt.strip(): db.execute(stmt)
    for s in SEED: db.execute(s)
    rows = [tuple(r) for r in db.execute(QUERY).fetchall()]
    results['sqlite'] = rows
    db.close()
except Exception as e:
    results['sqlite'] = 'ERROR: %s' % str(e)[:90]

# ---------- helpers ----------
def up(port):
    s = socket.socket(); s.settimeout(0.6)
    try: s.connect(('127.0.0.1', port)); s.close(); return True
    except Exception: s.close(); return False

# ---------- Postgres ----------
try:
    if not up(5432):
        subprocess.run(['pg_ctlcluster','16','main','start'], capture_output=True, timeout=90)
        for _ in range(15):
            if up(5432): break
            time.sleep(1)
    pg_ddl = DDL.replace('int NOT NULL','int NOT NULL').replace('KEY idx_user (userId,id),','')
    sql = "DROP TABLE IF EXISTS comments,posts,users CASCADE;" + pg_ddl + ";".join(SEED) + ";"
    r = subprocess.run(['su','postgres','-c','psql -q -c "%s"' % sql.replace('"','\\"').replace('\n',' ')],
                       capture_output=True, text=True, timeout=60)
    q = subprocess.run(['su','postgres','-c','psql -tAF"|" -c "%s"' % QUERY],
                       capture_output=True, text=True, timeout=60)
    rows = [tuple(x if x else None for x in ln.split('|'))
            for ln in q.stdout.strip().split('\n') if ln.strip()]
    results['postgres'] = rows if rows else ('ERROR: ' + (r.stderr or q.stderr)[:90])
except Exception as e:
    results['postgres'] = 'ERROR: %s' % str(e)[:90]

# ---------- MySQL / MariaDB ----------
try:
    if not up(3306):
        os.makedirs('/run/mysqld', exist_ok=True)
        subprocess.Popen(['mariadbd','--user=mysql','--datadir=/var/lib/mysql',
                          '--socket=/run/mysqld/mysqld.sock','--port=3306',
                          '--bind-address=127.0.0.1'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(25):
            if up(3306): break
            time.sleep(1)
    sql = ("DROP DATABASE IF EXISTS reltest; CREATE DATABASE reltest; USE reltest;"
           + DDL + ";".join(SEED) + ";")
    subprocess.run(['mariadb','-u','root','--protocol=socket',
                    '--socket=/run/mysqld/mysqld.sock','-e', sql],
                   capture_output=True, text=True, timeout=60)
    q = subprocess.run(['mariadb','-u','root','--protocol=socket','--socket=/run/mysqld/mysqld.sock',
                        '-N','-B','reltest','-e', QUERY], capture_output=True, text=True, timeout=60)
    rows = [tuple(None if x == 'NULL' else x for x in ln.split('\t'))
            for ln in q.stdout.strip().split('\n') if ln.strip()]
    results['mysql'] = rows if rows else ('ERROR: ' + q.stderr[:90])
except Exception as e:
    results['mysql'] = 'ERROR: %s' % str(e)[:90]

print("\n=== the SAME generated joins, run on three real engines ===")
ok = True
for eng in ('sqlite','postgres','mysql'):
    got = results.get(eng)
    if isinstance(got, str):
        print("  %-9s %s" % (eng, got)); ok = False; continue
    match = got == EXPECT
    print("  %-9s %s  %s" % (eng, 'MATCH' if match else 'DIFFERS', got))
    if not match: ok = False
print("\nEXPECTED:", EXPECT)
print("ALL THREE AGREE:", ok)
