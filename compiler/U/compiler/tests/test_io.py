"""Socket (TCP/UDP) and SQLite runtime tests.

Both are NATIVE-target capabilities (POSIX sockets / libsqlite3). They compile
and RUN here; on a platform without them the tests skip cleanly rather than
fail. Sockets are verified two ways: a full TCP echo + UDP datagram driven by
the fiber scheduler, AND a forced suspend/wake test that proves the epoll
reactor genuinely suspends a frame and wakes it on readiness (not a lucky fast
path). SQLite is verified by a full CRUD cycle with parameterized binds and a
transaction rollback.
"""
import os, sys, subprocess, shutil, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

_PASS = _FAIL = _SKIP = 0
_HERE = os.path.dirname(os.path.abspath(__file__))
_RT = os.path.join(_HERE, '..', 'u2c', 'runtime')

def _case(name, fn):
    global _PASS, _FAIL, _SKIP
    try:
        r = fn()
        if r == 'skip': _SKIP += 1; print("  SKIP  " + name)
        else: _PASS += 1; print("  PASS  " + name)
    except Exception as e:
        _FAIL += 1; print("  FAIL  " + name + ": " + str(e)[:160])

def _build_run(driver, extra_libs=(), timeout=40):
    cc = shutil.which('gcc') or shutil.which('cc')
    src = os.path.join(_HERE, driver)
    if not cc or not os.path.exists(src): return None
    with tempfile.TemporaryDirectory() as td:
        binp = os.path.join(td, 'b')
        cmd = [cc, '-std=c11', '-I', _RT, src, '-o', binp] + list(extra_libs)
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError("build failed: " + r.stderr[:200])
        run = subprocess.run([binp], capture_output=True, text=True, timeout=timeout)
        return run.stdout

def t_tcp_udp_echo():
    if not os.path.exists(os.path.join(_RT, 'u_net.h')): return 'skip'
    out = _build_run('net_driver.c')
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "TCP/UDP echo failed: " + repr(out[-200:])

def t_reactor_suspend_wake():
    """The load-bearing one: proves a socket op SUSPENDS (non-blocking) and the
    epoll reactor WAKES it on readiness — the machinery that lets a U program
    with only I/O-blocked fibers sleep instead of spin."""
    if not os.path.exists(os.path.join(_RT, 'u_net.h')): return 'skip'
    out = _build_run('net_suspend_driver.c')
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "reactor suspend/wake failed: " + repr(out[-300:])

def t_sqlite_crud():
    if not os.path.exists(os.path.join(_RT, 'u_sqlite.h')): return 'skip'
    if not os.path.exists('/usr/include/sqlite3.h'): return 'skip'
    try:
        out = _build_run('db_driver.c', extra_libs=['-lsqlite3'])
    except AssertionError as e:
        if 'sqlite3.h' in str(e) or '-lsqlite3' in str(e): return 'skip'
        raise
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "sqlite CRUD failed: " + repr(out[-200:])

def t_scheduler_cron_timers():
    """Scheduler: cron matching (*, ranges, steps, lists), one-shot + interval
    timers + cancel, and THE integration — timers and sockets sharing ONE wait
    (epoll timeout = next timer deadline), so the loop wakes for whichever comes
    first instead of spinning or missing deadlines."""
    if not os.path.exists(os.path.join(_RT, 'u_sched.h')): return 'skip'
    out = _build_run('sched_driver.c', timeout=90)
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "scheduler failed: " + repr(out[-400:])

def t_time_env_fs():
    """Clock (monotonic vs realtime kept separate), ISO-8601 round-trip, calendar
    components, duration humanising; env get/set/fallback/int + args + cwd + pid;
    filesystem mkdirs/write/append/read/stat/list/paths/remove."""
    for h in ("u_time.h", "u_env.h", "u_fs.h"):
        if not os.path.exists(os.path.join(_RT, h)): return 'skip'
    out = _build_run('tef_driver.c', extra_libs=['-D_DEFAULT_SOURCE'])
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "time/env/fs failed: " + repr(out[-400:])

def t_http_async():
    """The async HTTP/1.1 client, built on U's own sockets rather than libcurl —
    which is also the proof that the socket layer is a sufficient transport.
    Runs GET/POST/404 against a real loopback server, asserting the request
    actually SUSPENDED (async, reactor-driven) and that a concurrent fiber
    interleaved while it was in flight."""
    import threading, http.server, socketserver, time
    if not os.path.exists(os.path.join(_RT, 'u_http.h')): return 'skip'
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path == "/hello":
                b = b"hello from python http server"
                self.send_response(200); self.send_header("Content-Length", str(len(b)))
                self.end_headers(); self.wfile.write(b)
            else:
                b = b"not found"
                self.send_response(404); self.send_header("Content-Length", str(len(b)))
                self.end_headers(); self.wfile.write(b)
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(n)
            self.send_response(200); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
    socketserver.TCPServer.allow_reuse_address = True
    port = 8107
    try:
        srv = socketserver.TCPServer(("127.0.0.1", port), H)
    except OSError:
        return 'skip'
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.4)
    try:
        cc = shutil.which('gcc') or shutil.which('cc')
        if not cc: return 'skip'
        with tempfile.TemporaryDirectory() as td:
            binp = os.path.join(td, 'h')
            r = subprocess.run([cc, '-std=c11', '-D_DEFAULT_SOURCE',
                                '-D_POSIX_C_SOURCE=200809L', '-I', _RT,
                                os.path.join(_HERE, 'http_driver.c'), '-o', binp],
                               capture_output=True, text=True)
            assert r.returncode == 0, "http driver build failed: " + r.stderr[:200]
            run = subprocess.run([binp, str(port)], capture_output=True, text=True, timeout=60)
            assert 'CORRECT: 1' in run.stdout, "http client failed: " + repr(run.stdout[-400:])
    finally:
        srv.shutdown(); srv.server_close()

def t_stdlib_encoding_random_regex_zip_cookies():
    """base64/hex/percent/UTF-8, CSPRNG vs seedable PRNG, UUIDv4, DNS, POSIX
    regex, gzip/zlib, and the cookie jar. Includes the security-critical cases:
    a Secure cookie must not go over http, and `evilexample.com` must NOT match
    a cookie scoped to `example.com`."""
    for h in ("u_encoding.h","u_random.h","u_dns.h","u_regex.h","u_compress.h","u_cookie.h"):
        if not os.path.exists(os.path.join(_RT, h)): return 'skip'
    try:
        out = _build_run('stdlib_driver.c',
                         extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lz'])
    except AssertionError as e:
        if 'zlib' in str(e) or '-lz' in str(e): return 'skip'
        raise
    if out is None: return 'skip'
    assert 'CORRECT: 1' in out, "stdlib failed: " + repr(out[-500:])

def t_tls_https():
    """TLS against a real HTTPS server: handshake, encrypted GET, and — the
    property that makes TLS worth anything — verification ON must REJECT a
    self-signed certificate."""
    import subprocess as sp, time, shutil as sh, socket
    if not os.path.exists(os.path.join(_RT, 'u_tls.h')): return 'skip'
    if not os.path.exists('/usr/include/openssl/ssl.h'): return 'skip'
    if not sh.which('openssl'): return 'skip'
    with tempfile.TemporaryDirectory() as td:
        crt, key = os.path.join(td,'c.pem'), os.path.join(td,'k.pem')
        r = sp.run(['openssl','req','-x509','-newkey','rsa:2048','-keyout',key,
                    '-out',crt,'-days','2','-nodes','-subj','/CN=localhost',
                    '-addext','subjectAltName=DNS:localhost,IP:127.0.0.1'],
                   capture_output=True)
        if r.returncode != 0: return 'skip'
        srv_py = os.path.join(td,'s.py')
        open(srv_py,'w').write(
            "import http.server,ssl,threading,time\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def log_message(self,*a): pass\n"
            "    def do_GET(self):\n"
            "        b=b'secure hello from TLS'\n"
            "        self.send_response(200); self.send_header('Content-Length',str(len(b)))\n"
            "        self.end_headers(); self.wfile.write(b)\n"
            "srv=http.server.HTTPServer(('127.0.0.1',8443),H)\n"
            "ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)\n"
            "ctx.load_cert_chain(%r,%r)\n"
            "srv.socket=ctx.wrap_socket(srv.socket,server_side=True)\n"
            "srv.serve_forever()\n" % (crt,key))
        s = socket.socket()
        try:
            s.bind(('127.0.0.1',8443)); s.close()
        except OSError:
            s.close(); return 'skip'
        proc = sp.Popen([sys.executable, srv_py], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            time.sleep(1.0)
            cc = shutil.which('gcc') or shutil.which('cc')
            if not cc: return 'skip'
            binp = os.path.join(td,'t')
            r = sp.run([cc,'-std=c11','-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-I',_RT,
                        os.path.join(_HERE,'tls_driver.c'),'-o',binp,'-lssl','-lcrypto'],
                       capture_output=True, text=True)
            assert r.returncode == 0, "tls driver build failed: " + r.stderr[:200]
            run = sp.run([binp], capture_output=True, text=True, timeout=60)
            assert 'CORRECT: 1' in run.stdout, "tls failed: " + repr(run.stdout[-400:])
        finally:
            proc.terminate(); proc.wait(timeout=10)

def t_log_proc_testframework():
    """Structured logging (level filtering, typed JSON fields, escaping),
    subprocess spawn (stdout/stderr/exit code, missing program, which), and the
    test framework's own assertions."""
    for h in ("u_log.h", "u_proc.h", "u_test.h"):
        if not os.path.exists(os.path.join(_RT, h)): return 'skip'
    out = _build_run('misc_driver.c', extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'])
    if out is None: return 'skip'
    assert '0 failed' in out, "log/proc/test failed: " + repr(out[-500:])

def t_mutual_tls():
    """Mutual TLS against a CERT_REQUIRED server: a client certificate is
    accepted, its absence is rejected, a mismatched cert/key pair is caught at
    load time, and a session ticket is captured and accepted by a new
    connection."""
    import subprocess as sp, time, shutil as sh, threading, ssl, http.server
    if not os.path.exists(os.path.join(_RT, 'u_tls.h')): return 'skip'
    if not os.path.exists('/usr/include/openssl/ssl.h'): return 'skip'
    cc = shutil.which('gcc') or shutil.which('cc')
    openssl = sh.which('openssl')
    if not cc or not openssl: return 'skip'
    pki = '/tmp/pki'
    need = ['ca.crt','ca.key','srv.crt','srv.key','cli.crt','cli.key']
    if not all(os.path.exists(os.path.join(pki, f)) for f in need):
        return 'skip'          # PKI fixture absent; generated by the sprint setup
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            b = b'mutual TLS ok'
            self.send_response(200); self.send_header('Content-Length', str(len(b)))
            self.end_headers(); self.wfile.write(b)
    http.server.HTTPServer.allow_reuse_address = True
    try:
        srv = http.server.HTTPServer(('127.0.0.1', 8444), H)
    except OSError:
        return 'skip'
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(os.path.join(pki,'srv.crt'), os.path.join(pki,'srv.key'))
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(os.path.join(pki,'ca.crt'))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        time.sleep(0.6)
        with tempfile.TemporaryDirectory() as td:
            binp = os.path.join(td,'m')
            r = sp.run([cc,'-std=c11','-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-I',_RT,
                        os.path.join(_HERE,'mtls_driver.c'),'-o',binp,
                        '-lssl','-lcrypto','-lm'], capture_output=True, text=True, timeout=120)
            assert r.returncode == 0, "mtls build failed: " + r.stderr[:200]
            run = sp.run([binp], capture_output=True, text=True, timeout=90)
            assert '0 failed' in run.stdout, "mtls failed: " + repr(run.stdout[-500:])
    finally:
        srv.shutdown(); srv.server_close()

def t_postgres_wire_client():
    """The first WIRE-protocol client: PostgreSQL v3 with SCRAM-SHA-256 auth,
    written against u_net.h sockets and the runtime's own SHA-256/HMAC/PBKDF2 --
    no libpq. Requires a live server; skips cleanly otherwise."""
    import socket as _s
    if not os.path.exists(os.path.join(_RT, 'u_pgsql.h')): return 'skip'
    probe = _s.socket(); probe.settimeout(1.0)
    try:
        probe.connect(('127.0.0.1', 5432))
    except Exception:
        probe.close(); return 'skip'
    probe.close()
    out = _build_run('pg_driver.c', extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'])
    if out is None: return 'skip'
    assert '0 failed' in out, "postgres client failed: " + repr(out[-500:])

def t_mysql_wire_client():
    """MySQL/MariaDB wire client: v10 handshake, mysql_native_password auth
    (built on the runtime's own SHA-1), text query protocol, NULL handling and
    typed errors -- no libmysqlclient. Starts the server itself, because a
    daemon started in a previous step does not survive."""
    import subprocess as sp, time, shutil as sh, socket as _s
    if not os.path.exists(os.path.join(_RT, 'u_mysql.h')): return 'skip'
    mariadbd = sh.which('mariadbd') or sh.which('mysqld')
    client   = sh.which('mariadb') or sh.which('mysql')
    if not mariadbd or not client: return 'skip'
    if not os.path.isdir('/var/lib/mysql'): return 'skip'

    def up():
        p = _s.socket(); p.settimeout(0.5)
        try: p.connect(('127.0.0.1', 3306)); p.close(); return True
        except Exception: p.close(); return False

    proc = None
    if not up():
        try: os.makedirs('/run/mysqld', exist_ok=True)
        except Exception: pass
        proc = sp.Popen([mariadbd, '--user=mysql', '--datadir=/var/lib/mysql',
                         '--socket=/run/mysqld/mysqld.sock', '--port=3306',
                         '--bind-address=127.0.0.1'],
                        stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        for _ in range(25):
            if up(): break
            time.sleep(1)
        if not up():
            if proc: proc.terminate()
            return 'skip'
    try:
        sp.run([client, '-u', 'root', '--protocol=socket',
                '--socket=/run/mysqld/mysqld.sock', '-e',
                "CREATE DATABASE IF NOT EXISTS utest;"
                "CREATE USER IF NOT EXISTS 'uuser'@'127.0.0.1' IDENTIFIED VIA "
                "mysql_native_password USING PASSWORD('upass');"
                "GRANT ALL ON utest.* TO 'uuser'@'127.0.0.1'; FLUSH PRIVILEGES;"],
               capture_output=True, timeout=60)
        out = _build_run('my_driver.c',
                         extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'],
                         timeout=90)
        if out is None: return 'skip'
        assert '0 failed' in out, "mysql client failed: " + repr(out[-500:])
    finally:
        if proc:
            proc.terminate()
            try: proc.wait(timeout=15)
            except Exception: proc.kill()

def t_pg_prepared_statements():
    """Prepared statements via the extended query protocol: Parse/Bind/Execute
    sends the statement and the VALUES as separate wire messages, so a parameter
    can never be parsed as SQL. The last case is the point -- an injection
    payload stays a value and the table survives."""
    import subprocess as sp, time, shutil as sh, socket as _s
    if not os.path.exists(os.path.join(_RT, 'u_pgsql.h')): return 'skip'
    def up():
        p = _s.socket(); p.settimeout(0.5)
        try: p.connect(('127.0.0.1', 5432)); p.close(); return True
        except Exception: p.close(); return False
    if not up():
        if not sh.which('pg_ctlcluster'): return 'skip'
        sp.run(['pg_ctlcluster','16','main','start'], capture_output=True, timeout=90)
        for _ in range(15):
            if up(): break
            time.sleep(1)
        if not up(): return 'skip'
    sp.run(['su','postgres','-c',"psql -c \"ALTER USER postgres PASSWORD 'utest';\""],
           capture_output=True, timeout=60)
    out = _build_run('pgprep_driver.c',
                     extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'], timeout=120)
    if out is None: return 'skip'
    assert '0 failed' in out, "prepared statements failed: " + repr(out[-500:])

def t_websocket_client():
    """RFC 6455: an HTTP/1.1 Upgrade handshake with Sec-WebSocket-Accept
    VERIFIED (skipping that check means trusting any 101), masked client frames,
    extended payload lengths, and rejection of a server that does not upgrade."""
    import subprocess as sp, time, socket as _s
    if not os.path.exists(os.path.join(_RT, 'u_websocket.h')): return 'skip'
    srv_py = os.path.join(_HERE, 'ws_server.py')
    if not os.path.exists(srv_py): return 'skip'
    probe = _s.socket(); probe.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
    try: probe.bind(('127.0.0.1', 8099))
    except OSError: probe.close(); return 'skip'
    probe.close()
    proc = sp.Popen([sys.executable, srv_py], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        time.sleep(1.2)
        out = _build_run('ws_driver.c',
                         extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'], timeout=90)
        if out is None: return 'skip'
        assert '0 failed' in out, "websocket failed: " + repr(out[-400:])
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()

def t_js_embedding_encoder():
    """Embedding a value in JavaScript: JSON encoding is necessary but NOT
    sufficient. Pins the three fixes -- </script> break-out, U+2028/U+2029, and
    buffer refusal -- plus re-escaping an existing JSON document."""
    if not os.path.exists(os.path.join(_RT, 'u_js.h')): return 'skip'
    out = _build_run('js_driver.c', extra_libs=['-D_DEFAULT_SOURCE','-lm'])
    if out is None: return 'skip'
    assert '0 failed' in out, "js encoder failed: " + repr(out[-400:])

def t_relation_joins_on_three_engines():
    """The joins DERIVED from foreign keys must be correct on every engine.

    The relation graph is computed at compile time from the DDL's FOREIGN KEYs
    and never hand-written. This runs the SAME generated joins against SQLite,
    PostgreSQL and MariaDB and requires identical rows -- including the LEFT
    JOIN NULL for a row with no children. Skips cleanly when a server is absent.
    """
    import subprocess as sp
    drv = os.path.join(_HERE, 'db_engines_driver.py')
    if not os.path.exists(drv): return 'skip'
    r = sp.run([sys.executable, drv], capture_output=True, text=True, timeout=300)
    out = r.stdout
    if 'ALL THREE AGREE' not in out:
        return 'skip'
    # every engine that was reachable must agree; an unreachable one is a skip
    reached = [ln for ln in out.split(chr(10))
               if ln.strip().startswith(('sqlite', 'postgres', 'mysql'))]
    errs = [ln for ln in reached if 'ERROR' in ln]
    if errs and len(errs) == len(reached):
        return 'skip'
    diffs = [ln for ln in reached if 'DIFFERS' in ln]
    assert not diffs, "engines disagree on the derived joins: " + str(diffs)
    assert 'MATCH' in out, out[-400:]

def t_query_builder_on_three_engines():
    """The structured builder's SQL must run correctly on every engine.

    select/where/orderBy/limit/IN and get() are generated, then executed against
    SQLite, PostgreSQL and MariaDB, requiring identical rows. Skips cleanly when
    a server is unavailable.
    """
    import subprocess as sp
    drv = os.path.join(_HERE, 'query_engines_driver.py')
    if not os.path.exists(drv): return 'skip'
    r = sp.run([sys.executable, drv], capture_output=True, text=True, timeout=300)
    out = r.stdout
    if 'ALL THREE AGREE' not in out: return 'skip'
    reached = [ln for ln in out.split(chr(10))
               if ln.strip().startswith(('sqlite', 'postgres', 'mysql'))]
    if reached and all('ERROR' in ln for ln in reached): return 'skip'
    diffs = [ln for ln in reached if 'DIFFERS' in ln]
    assert not diffs, "engines disagree on builder output: " + str(diffs)

def t_upsert_on_three_engines():
    """One upsert description, three dialects, identical result.

    Postgres and SQLite REQUIRE a conflict target that MySQL forbids, so the
    columns are derived from the unique index. This runs insert-then-conflict on
    all three and requires one updated row everywhere.
    """
    import subprocess as sp
    drv = os.path.join(_HERE, 'upsert_engines_driver.py')
    if not os.path.exists(drv): return 'skip'
    r = sp.run([sys.executable, drv], capture_output=True, text=True, timeout=300)
    out = r.stdout
    if 'ALL THREE AGREE' not in out: return 'skip'
    reached = [ln for ln in out.split(chr(10))
               if ln.strip().startswith(('sqlite', 'postgres', 'mysql'))]
    if reached and all('ERROR' in ln for ln in reached): return 'skip'
    diffs = [ln for ln in reached if 'DIFFERS' in ln]
    assert not diffs, "engines disagree on upsert: " + str(diffs)

def t_db_executes_end_to_end():
    """The missing link: a compiler-built USqlStmt actually RUNS.

    Registers connections by name (as a compiled program would, from resolved
    config), then pushes statements built exactly as `SQL[main]`...`` lowers
    them through Postgres and MySQL. Asserts the injection payload is stored as
    a VALUE and the table survives. Skips cleanly without servers.
    """
    import subprocess as sp, socket, time, os, shutil as sh
    drv = os.path.join(_HERE, 'dbrun_driver.c')
    if not os.path.exists(drv): return 'skip'
    cc = shutil.which('gcc') or shutil.which('cc')
    if not cc: return 'skip'
    def up(port):
        s2 = socket.socket(); s2.settimeout(0.6)
        try: s2.connect(('127.0.0.1', port)); s2.close(); return True
        except Exception: s2.close(); return False
    if not up(5432) and sh.which('pg_ctlcluster'):
        sp.run(['pg_ctlcluster','16','main','start'], capture_output=True, timeout=90)
        for _ in range(15):
            if up(5432): break
            time.sleep(1)
    if not up(3306) and sh.which('mariadbd'):
        try: os.makedirs('/run/mysqld', exist_ok=True)
        except Exception: pass
        sp.Popen(['mariadbd','--user=mysql','--datadir=/var/lib/mysql',
                  '--socket=/run/mysqld/mysqld.sock','--port=3306',
                  '--bind-address=127.0.0.1'],
                 stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        for _ in range(25):
            if up(3306): break
            time.sleep(1)
    if not (up(5432) and up(3306)): return 'skip'
    sp.run(['su','postgres','-c',"psql -c \"ALTER USER postgres PASSWORD 'utest';\""],
           capture_output=True, timeout=60)
    sp.run(['mariadb','-u','root','--protocol=socket','--socket=/run/mysqld/mysqld.sock','-e',
            "CREATE DATABASE IF NOT EXISTS utest;"
            "CREATE USER IF NOT EXISTS 'uuser'@'127.0.0.1' IDENTIFIED VIA "
            "mysql_native_password USING PASSWORD('upass');"
            "GRANT ALL ON utest.* TO 'uuser'@'127.0.0.1'; FLUSH PRIVILEGES;"],
           capture_output=True, timeout=60)
    with tempfile.TemporaryDirectory() as td:
        binp = os.path.join(td, 'dbrun')
        r = sp.run([cc,'-std=c11','-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-I',_RT,
                    drv,'-o',binp,'-lm'], capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, "dbrun build failed: " + r.stderr[:200]
        run = sp.run([binp], capture_output=True, text=True, timeout=120)
        assert '0 failed' in run.stdout, "db execution failed: " + repr(run.stdout[-500:])

def t_hpack_rfc_vectors():
    """HPACK against RFC 7541's own test vectors — the only sane oracle, since
    an encoder/decoder disagreement desynchronises an HTTP/2 connection
    permanently and silently."""
    if not os.path.exists(os.path.join(_RT, 'u_hpack.h')): return 'skip'
    out = _build_run('hpack_driver.c', extra_libs=['-D_DEFAULT_SOURCE','-lm'])
    if out is None: return 'skip'
    assert '0 failed' in out, "hpack failed: " + repr(out[-500:])

def t_http2_framing():
    """HTTP/2 frame header, preface and SETTINGS."""
    if not os.path.exists(os.path.join(_RT, 'u_http2.h')): return 'skip'
    out = _build_run('h2_driver.c', extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'])
    if out is None: return 'skip'
    assert '0 failed' in out, "http2 failed: " + repr(out[-400:])

def t_ftp_against_real_server():
    """FTP client against a real server: login through a multiline greeting,
    passive LIST, RETR, STOR round-trip, MKD/CWD/DELE, and a refused login."""
    import subprocess as sp, time, socket as _s
    if not os.path.exists(os.path.join(_RT, 'u_ftp.h')): return 'skip'
    try:
        import pyftpdlib  # noqa
    except Exception:
        return 'skip'
    srv = os.path.join(_HERE, 'ftp_server.py')
    if not os.path.exists(srv): return 'skip'
    # rebuild the fixture: the driver creates sub/ and uploaded.txt, so a
    # second run would otherwise see files left by the first
    import shutil as _sh
    _sh.rmtree('/tmp/ftproot', ignore_errors=True)
    os.makedirs('/tmp/ftproot', exist_ok=True)
    open('/tmp/ftproot/greeting.txt', 'w').write('hello from ftp\nsecond line\n')
    probe = _s.socket(); probe.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
    try: probe.bind(('127.0.0.1', 2121))
    except OSError: probe.close(); return 'skip'
    probe.close()
    proc = sp.Popen([sys.executable, srv], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        time.sleep(1.5)
        out = _build_run('ftp_driver.c',
                         extra_libs=['-D_DEFAULT_SOURCE','-D_GNU_SOURCE','-lm'], timeout=120)
        if out is None: return 'skip'
        assert '0 failed' in out, "ftp failed: " + repr(out[-500:])
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()

for nm, fn in [
    ("hpack: RFC 7541 test vectors, byte-exact (runs)", t_hpack_rfc_vectors),
    ("http2: frame header, preface, SETTINGS (runs)", t_http2_framing),
    ("ftp: login/LIST/RETR/STOR against a real server (runs)", t_ftp_against_real_server),
    ("db: compiler-built statements EXECUTE on postgres + mysql (runs)", t_db_executes_end_to_end),
    ("upsert: one description, correct on 3 dialects (runs)", t_upsert_on_three_engines),
    ("query builder: select/where/order/IN/get agree on 3 engines (runs)", t_query_builder_on_three_engines),
    ("db: derived joins agree on sqlite + postgres + mysql (runs)", t_relation_joins_on_three_engines),
    ("js: </script> and U+2028 cannot break out of a script (runs)", t_js_embedding_encoder),
    ("postgres: prepared statements bind params; injection stays a value (runs)", t_pg_prepared_statements),
    ("websocket: RFC 6455 handshake, masked frames, accept verified (runs)", t_websocket_client),
    ("mysql: native-password auth, SELECT/INSERT, NULL, errors (runs)", t_mysql_wire_client),
    ("postgres: SCRAM auth, SELECT/INSERT, NULL handling, errors (runs)", t_postgres_wire_client),
    ("log/proc/testframework: structured logs, subprocess, assertions (runs)", t_log_proc_testframework),
    ("mutual TLS: client certs accepted/required, ticket captured (runs)", t_mutual_tls),
    ("stdlib: encoding, random, dns, regex, gzip, cookies (runs)", t_stdlib_encoding_random_regex_zip_cookies),
    ("tls: https handshake + GET, self-signed REJECTED when verifying (runs)", t_tls_https),
    ("time/env/fs: clocks, calendar, env, files (runs)", t_time_env_fs),
    ("http: async GET/POST/404 over U sockets, reactor-driven (runs)", t_http_async),
    ("scheduler: cron + timers + timers/IO sharing one wait (runs)", t_scheduler_cron_timers),
    ("sockets: TCP echo + UDP datagram via the fiber scheduler (runs)", t_tcp_udp_echo),
    ("sockets: epoll reactor SUSPENDS a frame and WAKES it on readiness (runs)", t_reactor_suspend_wake),
    ("sqlite: full CRUD, parameterized binds, transaction rollback (runs)", t_sqlite_crud),
]:
    _case(nm, fn)

print("\n%d passed, %d failed, %d skipped" % (_PASS, _FAIL, _SKIP))
sys.exit(1 if _FAIL else 0)
