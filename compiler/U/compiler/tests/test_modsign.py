"""Signed module manifests (u2c.modsign) and binary endorsements (u2c.signing),
end to end through the CLI. Needs the `cryptography` package for keys, like
`u2c keygen`; skips cleanly without it. Run as a script.
"""
import base64, json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
COMPILER = os.path.dirname(HERE)
FIX = os.path.join(HERE, 'fixtures', 'project_geo')
sys.path.insert(0, COMPILER)

PASS = FAIL = 0


def check(cond, label, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f'  PASS  {label}')
    else:
        FAIL += 1; print(f'  FAIL  {label}' + (f' -- {detail}' if detail else ''))


def u2c(*args, cwd=COMPILER):
    r = subprocess.run([sys.executable, '-m', 'u2c', *args], cwd=cwd, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def main():
    try:
        from u2c.signing import generate_key, endorse, attach_endorsement, write_section, \
            evaluate, DEFAULT_POLICY, META_SECTION
    except ImportError:
        print('  SKIP  cryptography not installed'); print('\n0/0 tests passed'); return 0
    from u2c import modsign

    tmp = tempfile.mkdtemp(prefix='u_modsign_')
    proj = os.path.join(tmp, 'p')
    shutil.copytree(FIX, proj)
    os.makedirs(os.path.join(proj, 'config'))
    lib = os.path.join(proj, 'lib')
    main_u = os.path.join(proj, 'main.u')
    exe = os.path.join(tmp, 'a.out')
    keys = {}
    for who in ('alice', 'bob', 'mallory'):
        pem, kid = generate_key()
        open(os.path.join(tmp, who + '.key'), 'wb').write(pem)
        keys[who] = kid

    def config(**trust):
        open(os.path.join(proj, 'config', 'app.json'), 'w').write(json.dumps({'trust': trust}))

    def build():
        if os.path.exists(exe):
            os.remove(exe)
        rc, out = u2c('build', main_u, '-o', exe)
        return os.path.exists(exe), out

    def manifest():
        return json.load(open(os.path.join(lib, 'manifest.json')))

    def save(m):
        json.dump(m, open(os.path.join(lib, 'manifest.json'), 'w'))

    try:
        print('[1] without a manifest')
        config(keys=[keys['alice'], keys['bob']], require=2)
        ok, out = build()
        check(ok, 'unsigned import builds by default (requireSignedImports is off)', out[-200:])
        config(keys=[keys['alice'], keys['bob']], require=2, requireSignedImports=True)
        ok, out = build()
        check(not ok and 'has no manifest.json' in out, 'requireSignedImports refuses it')

        print('[2] seal and cosign through the CLI')
        config(keys=[keys['alice'], keys['bob']], require=2)
        rc, out = u2c('seal', lib)
        check(rc == 0 and sorted(manifest()['files']) == ['geo.u', 'shapes.u'], 'seal lists geo.u and shapes.u', out)
        u2c('cosign', lib, '--key', os.path.join(tmp, 'alice.key'))
        ok, out = build()
        check(not ok and '1 valid signature(s) from trusted keys, 2 required' in out, '1 of 2 required: refused')
        u2c('cosign', lib, '--key', os.path.join(tmp, 'bob.key'))
        ok, out = build()
        check(ok, '2 of 2: builds', out[-300:])
        check(ok and subprocess.run([exe]).returncode == 0, 'and runs correctly')
        u2c('cosign', lib, '--key', os.path.join(tmp, 'bob.key'))
        check(len(manifest()['signatures']) == 2, 're-signing with the same key replaces, not duplicates')

        print('[3] content changes are caught')
        geo = os.path.join(lib, 'geo.u')
        orig = open(geo).read()
        open(geo, 'w').write(orig.replace('r => ax + ay', 'r => ax + ay + 1'))
        ok, out = build()
        check(not ok and 'geo.u: content does not match manifest.json' in out, 'edited file refused')
        open(geo, 'w').write(orig)
        open(os.path.join(lib, 'extra.u'), 'w').write('f extra() -> I\n\tr => 7\n')
        ok, out = build()
        check(not ok and 'extra.u: not listed in manifest.json' in out, 'added file refused')
        os.remove(os.path.join(lib, 'extra.u'))
        ok, _ = build()
        check(ok, 'restored module builds again')

        print('[4] the importer decides trust, not the manifest')
        good = manifest()
        m = json.loads(json.dumps(good))
        m['signatures'] = [s for s in m['signatures'] if s['keyId'] == keys['alice']]
        m['policy']['require'] = 1
        save(m)
        ok, out = build()
        check(not ok and '2 required' in out, "manifest lowering require to 1 does not lower the importer's 2")
        save(good)
        m = json.loads(json.dumps(good)); m['policy']['require'] = 3; save(m)
        ok, out = build()
        check(not ok and '3 required' in out, 'manifest raising require to 3 does raise it')
        save(good)
        m = json.loads(json.dumps(good))
        m['signatures'] = [s for s in m['signatures'] if s['keyId'] == keys['alice']]
        save(m)
        modsign_m = modsign.cosign(manifest(), open(os.path.join(tmp, 'mallory.key'), 'rb').read())
        save(modsign_m)
        ok, out = build()
        check(not ok and '1 valid signature(s)' in out, "an untrusted key's valid signature does not count")
        m = json.loads(json.dumps(good))
        m['signatures'].append(dict(m['signatures'][0]))
        m['signatures'] = [s for s in m['signatures'] if s['keyId'] == keys['alice']]
        save(m)
        ok, out = build()
        check(not ok, 'the same key listed twice counts once')
        m = json.loads(json.dumps(good)); m['version'] = '2.0.0'; save(m)
        ok, out = build()
        check(not ok and '0 valid signature(s)' in out, 'signatures do not carry over to another version (no replay)')
        save(good)
        config(keys=[], require=1)
        ok, out = build()
        check(not ok and 'no keys are trusted' in out, 'an empty trusted-key list trusts nobody')
        config(keys=[keys['alice'], keys['bob']], require=2)
        ok, _ = build()
        check(ok, 'good manifest + right config builds')

        print('[5] binary endorsements: an empty authorized list authorizes nobody')
        write_section(exe, META_SECTION, json.dumps({'capabilities': ['Network.HTTP']}).encode())
        for who in ('mallory', 'alice', 'bob'):
            pem = open(os.path.join(tmp, who + '.key'), 'rb').read()
            attach_endorsement(exe, endorse(exe, pem, keys[who], ['Network.HTTP']))
        r = evaluate(exe, DEFAULT_POLICY)
        check(r['decision'] == 'REFUSE' and r['valid_endorsements'] == 0,
              'DEFAULT_POLICY: self-made endorsements are refused (was LOAD before 2026-10-05)', str(r['decision']))
        pol = dict(DEFAULT_POLICY, authorized_keys=[keys['alice'], keys['bob']])
        r = evaluate(exe, pol)
        check(r['decision'] == 'LOAD' and r['valid_endorsements'] == 2, 'authorized alice + bob meet Network.HTTP = 2')
        pol = dict(DEFAULT_POLICY, authorized_keys=[keys['alice']])
        check(evaluate(exe, pol)['decision'] == 'REFUSE', 'alice alone does not')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f'\n{PASS}/{PASS + FAIL} tests passed')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
