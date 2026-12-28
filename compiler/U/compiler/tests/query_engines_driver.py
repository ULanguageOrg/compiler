import sys, sqlite3, subprocess, socket, time, os
sys.path.insert(0, '/tmp/urel/u2c')
from u2c.query import Model, Query, get, insert

posts = Model('posts', key='id',
              columns={'id':'int','userId':'int','title':'varchar'},
              indexes=['id','userId,id'], required=['id','userId','title'])

def up(port):
    s=socket.socket(); s.settimeout(0.6)
    try: s.connect(('127.0.0.1',port)); s.close(); return True
    except Exception: s.close(); return False

DDL = "CREATE TABLE posts (id int NOT NULL, userId int NOT NULL, title varchar(64) NOT NULL, PRIMARY KEY (id))"
SEED = [(1,10,'alpha'), (2,10,'beta'), (3,20,'gamma')]

def run_sqlite():
    db = sqlite3.connect(':memory:'); db.execute(DDL)
    for r in SEED: db.execute("INSERT INTO posts VALUES (?,?,?)", r)
    out = {}
    q = Query(posts,'sqlite').select('id','title').where('userId','=',10).orderBy('id','DESC')
    sql, params = q.build()
    out['find'] = [tuple(r) for r in db.execute(sql.replace('$1','?'), params).fetchall()]
    sql, params = get(posts, 2, 'sqlite')
    out['get'] = [tuple(r) for r in db.execute(sql.replace('$1','?'), params).fetchall()]
    sql, params = Query(posts,'sqlite').where('id','IN',[1,3]).orderBy('id').build()
    out['in'] = [tuple(r) for r in db.execute(
        sql.replace('$1','?').replace('$2','?'), params).fetchall()]
    db.close(); return out

def run_pg():
    if not up(5432):
        subprocess.run(['pg_ctlcluster','16','main','start'],capture_output=True,timeout=90)
        for _ in range(15):
            if up(5432): break
            time.sleep(1)
    def psql(sql, tuples=False):
        flag = '-tAF"|"' if tuples else '-q'
        r = subprocess.run(['su','postgres','-c',
                            'psql %s -c "%s"' % (flag, sql.replace('"','\\"'))],
                           capture_output=True, text=True, timeout=60)
        return r.stdout
    psql("DROP TABLE IF EXISTS posts CASCADE; " + DDL + ";")
    for r in SEED: psql("INSERT INTO posts VALUES (%d,%d,'%s');" % r)
    out = {}
    def sub(sql, params):
        for i, p in enumerate(params, 1):
            v = ("'%s'" % p) if isinstance(p, str) else str(p)
            sql = sql.replace('$%d' % i, v)
        return sql
    q = Query(posts,'postgres').select('id','title').where('userId','=',10).orderBy('id','DESC')
    s,p = q.build(); out['find'] = [tuple(x.split('|')) for x in psql(sub(s,p),True).strip().split('\n') if x]
    s,p = get(posts,2,'postgres'); out['get'] = [tuple(x.split('|')) for x in psql(sub(s,p),True).strip().split('\n') if x]
    s,p = Query(posts,'postgres').where('id','IN',[1,3]).orderBy('id').build()
    out['in'] = [tuple(x.split('|')) for x in psql(sub(s,p),True).strip().split('\n') if x]
    return out

def run_my():
    if not up(3306):
        os.makedirs('/run/mysqld', exist_ok=True)
        subprocess.Popen(['mariadbd','--user=mysql','--datadir=/var/lib/mysql',
                          '--socket=/run/mysqld/mysqld.sock','--port=3306',
                          '--bind-address=127.0.0.1'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(25):
            if up(3306): break
            time.sleep(1)
    def my(sql, tuples=False):
        args = ['mariadb','-u','root','--protocol=socket','--socket=/run/mysqld/mysqld.sock']
        if tuples: args += ['-N','-B']
        args += ['qbtest','-e',sql]
        return subprocess.run(args, capture_output=True, text=True, timeout=60).stdout
    subprocess.run(['mariadb','-u','root','--protocol=socket','--socket=/run/mysqld/mysqld.sock',
                    '-e','DROP DATABASE IF EXISTS qbtest; CREATE DATABASE qbtest;'],
                   capture_output=True, timeout=60)
    my(DDL + ";")
    for r in SEED: my("INSERT INTO posts VALUES (%d,%d,'%s');" % r)
    def sub(sql, params):
        for p in params:
            v = ("'%s'" % p) if isinstance(p, str) else str(p)
            sql = sql.replace('?', v, 1)
        return sql
    out = {}
    q = Query(posts,'mysql').select('id','title').where('userId','=',10).orderBy('id','DESC')
    s,p = q.build(); out['find'] = [tuple(x.split('\t')) for x in my(sub(s,p),True).strip().split('\n') if x]
    s,p = get(posts,2,'mysql'); out['get'] = [tuple(x.split('\t')) for x in my(sub(s,p),True).strip().split('\n') if x]
    s,p = Query(posts,'mysql').where('id','IN',[1,3]).orderBy('id').build()
    out['in'] = [tuple(x.split('\t')) for x in my(sub(s,p),True).strip().split('\n') if x]
    return out

EXPECT = {'find': [('2','beta'),('1','alpha')],
          'get':  [('2','10','beta')],
          'in':   [('1','10','alpha'),('3','20','gamma')]}
res = {}
for name, fn in (('sqlite',run_sqlite), ('postgres',run_pg), ('mysql',run_my)):
    try:
        r = fn()
        res[name] = {k: [tuple(str(x) for x in row) for row in v] for k,v in r.items()}
    except Exception as e:
        res[name] = 'ERROR: %s' % str(e)[:80]

print("=== builder output run on three engines ===")
ok = True
for eng in ('sqlite','postgres','mysql'):
    got = res[eng]
    if isinstance(got,str): print("  %-9s %s" % (eng,got)); ok=False; continue
    same = all(got.get(k)==EXPECT[k] for k in EXPECT)
    print("  %-9s %s" % (eng, 'MATCH' if same else 'DIFFERS %s' % got))
    if not same: ok=False
print("\nEXPECTED:", EXPECT)
print("ALL THREE AGREE:", ok)
