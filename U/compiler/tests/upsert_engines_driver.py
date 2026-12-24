import sys, sqlite3, subprocess, socket, time, os
sys.path.insert(0, '/tmp/urel/u2c')
from u2c.query import Model, upsert
m = Model('prefs', key='', columns={'userId':'int','k':'varchar','v':'varchar'},
          required=['userId','k'], unique=[['userId','k']])
DDL = ("CREATE TABLE prefs (userId int NOT NULL, k varchar(32) NOT NULL, "
       "v varchar(64), UNIQUE (userId, k))")
def up(port):
    s=socket.socket(); s.settimeout(0.6)
    try: s.connect(('127.0.0.1',port)); s.close(); return True
    except Exception: s.close(); return False
res={}
# sqlite
try:
    db=sqlite3.connect(':memory:'); db.execute(DDL)
    for v in ('dark','light'):
        sql,p = upsert(m, {'userId':1,'k':'theme','v':v}, dialect='sqlite')
        db.execute(sql.replace('$1','?').replace('$2','?').replace('$3','?'), p)
    res['sqlite']=[tuple(r) for r in db.execute("SELECT userId,k,v FROM prefs").fetchall()]
    db.close()
except Exception as e: res['sqlite']='ERROR: %s'%str(e)[:70]
# postgres
try:
    if not up(5432):
        subprocess.run(['pg_ctlcluster','16','main','start'],capture_output=True,timeout=90)
        for _ in range(15):
            if up(5432): break
            time.sleep(1)
    def psql(q,t=False):
        f='-tAF"|"' if t else '-q'
        return subprocess.run(['su','postgres','-c','psql %s -c "%s"'%(f,q.replace('"','\\"'))],
                              capture_output=True,text=True,timeout=60).stdout
    psql("DROP TABLE IF EXISTS prefs CASCADE; "+DDL+";")
    for v in ('dark','light'):
        sql,p = upsert(m, {'userId':1,'k':'theme','v':v}, dialect='postgres')
        for i,x in enumerate(p,1):
            sql = sql.replace('$%d'%i, ("'%s'"%x) if isinstance(x,str) else str(x))
        psql(sql+";")
    res['postgres']=[tuple(x.split('|')) for x in psql("SELECT userId,k,v FROM prefs",True).strip().split('\n') if x]
except Exception as e: res['postgres']='ERROR: %s'%str(e)[:70]
# mysql
try:
    if not up(3306):
        os.makedirs('/run/mysqld',exist_ok=True)
        subprocess.Popen(['mariadbd','--user=mysql','--datadir=/var/lib/mysql',
                          '--socket=/run/mysqld/mysqld.sock','--port=3306','--bind-address=127.0.0.1'],
                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for _ in range(25):
            if up(3306): break
            time.sleep(1)
    S=['mariadb','-u','root','--protocol=socket','--socket=/run/mysqld/mysqld.sock']
    subprocess.run(S+['-e','DROP DATABASE IF EXISTS uptest; CREATE DATABASE uptest;'],capture_output=True,timeout=60)
    def my(q,t=False):
        a=S+(['-N','-B'] if t else [])+['uptest','-e',q]
        return subprocess.run(a,capture_output=True,text=True,timeout=60).stdout
    my(DDL+";")
    for v in ('dark','light'):
        sql,p = upsert(m, {'userId':1,'k':'theme','v':v}, dialect='mysql')
        for x in p: sql = sql.replace('?', ("'%s'"%x) if isinstance(x,str) else str(x), 1)
        my(sql+";")
    res['mysql']=[tuple(x.split('\t')) for x in my("SELECT userId,k,v FROM prefs",True).strip().split('\n') if x]
except Exception as e: res['mysql']='ERROR: %s'%str(e)[:70]

EXPECT=[('1','theme','light')]
print("=== upsert: insert then conflict-update, one description, three engines ===")
ok=True
for e in ('sqlite','postgres','mysql'):
    g=res[e]
    if isinstance(g,str): print("  %-9s %s"%(e,g)); ok=False; continue
    g=[tuple(str(x) for x in row) for row in g]
    same = g==EXPECT
    print("  %-9s %s  %s"%(e,'MATCH' if same else 'DIFFERS',g))
    if not same: ok=False
print("\nEXPECTED (one row, updated):",EXPECT)
print("ALL THREE AGREE:",ok)
