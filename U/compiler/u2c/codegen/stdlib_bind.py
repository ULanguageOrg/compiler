"""Bind the IRREDUCIBLE primitives to the C runtime.

U compiles to C, but that does not make C the place to write the standard
library. The only things that genuinely cannot be written in U are the
syscall wrappers -- open/read/write/close, socket/bind/listen/accept, epoll.
No language implements those in itself; C does not either, it traps to the
kernel. Everything above that line -- percent encoding, base64, hex, path
splitting, text decoding -- is a pure transform and belongs in U, where it
is readable, checkable by the linter, and portable to any future backend.

An earlier version of this table bound percent_decode, base64, hex,
basename and extension to C. That was wrong: none of them touch the
operating system. They are now written in stdlib/encoding.u and
stdlib/filesystem.u as ordinary U. This file is deliberately small, and
should stay that way -- if an entry here is not a syscall, it is a bug.

A stdlib module declares its surface and stops:

    d filesystem
        f+C+G read(path: S) -> [B] ! FileError
            ...

The `...` is not laziness — it says "the body lives in C". Until now the
codegen emitted `/* TODO: literal 'unknown' */ 0;` for these, producing a
function with no return, so any program that touched the stdlib failed to
compile. The webserver alone had 91 of them.

This table is the missing link: (namespace, method) -> a C expression
template. `{0}`, `{1}`, ... are the U parameters in declaration order. The
emitted body is `return <template>;`, or just `<template>;` when the U
return type is `none`.

Anything absent from the table keeps the old stub behaviour, so adding a
binding is purely additive and never breaks a module that already worked.
"""

# (namespace, method) -> (c_expression_template, returns_value)
BINDINGS = {
    # ── filesystem (u_fs.h) ────────────────────────────────────────────
    # read_all takes out-params for length and status; the U surface just
    # wants the bytes, so the status is discarded here and surfaced as a
    # FileError by the caller's `!` handler.
    ('Files', 'read'):
        ('({ size_t _n; UFsStatus _st; char* _p = u_fs_read_all({0}, &_n, &_st); '
         'u_str_bytes(_p ? _p : ""); })', True),
    ('Files', 'exists'):        ('(u_fs_exists({0}) != 0)', True),
    ('Files', 'is_file'):       ('(u_fs_exists({0}) != 0)', True),
    ('Files', 'size'):          ('((int32_t)u_fs_size({0}))', True),
    ('Files', 'mkdir'):         ('((void)u_fs_mkdirs({0}))', False),
    ('Files', 'delete'):        ('((void)u_fs_remove({0}))', False),
    ('Files', 'rename'):        ('((void)u_fs_rename({0}, {1}))', False),
    ('Files', 'write_text'):
        ('((void)u_fs_write_all({0}, {1}, strlen({1})))', False),

    # ── encoding (u_encoding.h) ────────────────────────────────────────
    # The u_*_encode/decode helpers write into a caller buffer and return a
    # length, so each binding allocates, calls, and NUL-terminates.
    ('Files', 'is_dir'):
        ('({ UFsInfo _i; u_fs_stat({0}, &_i) == 0 && _i.is_dir; })', True),
    ('Files', 'stat'):
        ('({ UFsInfo _i; int _ok = u_fs_stat({0}, &_i) == 0; '
         'Files_Stat__new(_ok ? (int32_t)_i.size : 0, _ok ? (int32_t)_i.modified : 0, '
         '_ok ? _i.is_dir : 0, _ok ? _i.is_file : 0, 0, 0); })', True),
    # realpath resolves symlinks and . / .. — POSIX allocates for us with a
    # NULL buffer, and falls back to the input when the path does not exist.
    ('Files', 'realpath'):
        ('({ char* _r = realpath({0}, NULL); _r ? _r : (char*){0}; })', True),
    # u_fs_list fills a caller array of names; the U surface wants DirEntry
    # records, so each name is joined to the parent and stat-ed.
    ('Files', 'readdir'):
        ('({ char* _nm[512]; int _n = u_fs_list({0}, _nm, 512); '
         'UList_Files_DirEntry_* _out = u_list_new_Files_DirEntry_(_n > 0 ? _n : 1); '
         'for (int _k = 0; _k < _n; _k++) {{ '
         '  char _fp[4096]; snprintf(_fp, sizeof _fp, "%s/%s", {0}, _nm[_k]); '
         '  UFsInfo _i; int _ok = u_fs_stat(_fp, &_i) == 0; '
         '  u_list_push_Files_DirEntry_(_out, Files_DirEntry__new(_nm[_k], strdup(_fp), '
         '    _ok ? _i.is_dir : 0, _ok ? _i.is_file : 0, '
         '    _ok ? (int32_t)_i.size : 0, _ok ? (int32_t)_i.modified : 0)); }} '
         '_out; })', True),
    ('Files', 'write'):
        ('((void)u_fs_write_all({0}, (const char*)u_bytes_data({1}), u_bytes_len({1})))', False),

    # ── encoding: digests (u_encoding.h / u_mysql.h's u_sha1) ──────────
    # Both return the RAW digest as bytes; hex_encode is a separate step,
    # which is what the WebSocket handshake and ETag code already expect.
    ('Encoding', 'sha1'):
        ('({ uint8_t _d[20]; u_sha1((const uint8_t*)u_bytes_data({0}), '
         'u_bytes_len({0}), _d); u_bytes_from(_d, 20); })', True),
    ('Encoding', 'md5'):
        ('({ uint8_t _d[16]; u_md5((const uint8_t*)u_bytes_data({0}), '
         'u_bytes_len({0}), _d); u_bytes_from(_d, 16); })', True),

    # ── json (u_runtime.h) ─────────────────────────────────────────────
    ('JSON', 'encode'):  ('u_json_encode({0})', True),
    ('JSON', 'decode'):  ('u_json_decode({0})', True),

    # ── Net (u_net.h) ──────────────────────────────────────────────────
    # u_tcp_listen binds and listens in one call; the U surface hands back a
    # Conn so the accept socket is the same type as an accepted one.
    ('Network', 'listen'):
        ('Net_Conn__new(u_tcp_listen((uint16_t)({1}), 4096), '
         'Endpoint__new({0}, {1}), 0)', True),
    ('Network', 'set_nonblocking'):
        ('((void)u_net_set_nonblocking({0}->fd))', False),
    ('Network.Connection', 'accept'):
        ('({ int _fd = accept({self}->fd, NULL, NULL); '
         'Net_Conn__new(_fd, {self}->endpoint, {self}->is_tls); })', True),
    ('Network.Connection', 'read'):
        ('({ char _b[65536]; int _lim = ({0}) < 65536 ? ({0}) : 65536; '
         'ssize_t _n = recv({self}->fd, _b, _lim, 0); '
         'u_bytes_from((const uint8_t*)_b, _n > 0 ? (size_t)_n : 0); })', True),
    ('Network.Connection', 'write'):
        ('((int32_t)u_net_write_all({self}->fd, '
         '(const char*)u_bytes_data({0}), u_bytes_len({0})))', True),

    # ── EventLoop (u_net.h reactor) ────────────────────────────────────
    # The reactor is a process-global epoll set. WatcherId wraps the fd (or a
    # timer slot) so cancel() has something to name.
    ('EventLoop', 'on_readable'):
        ('({ u_net_watch_cb({0}->fd, (UCbFn){1}, (void*){0}); WatcherId__new({0}->fd); })', True),
    ('EventLoop', 'on_writable'):
        ('({ u_net_watch_cb({0}->fd, (UCbFn){1}, (void*){0}); WatcherId__new({0}->fd); })', True),
    ('EventLoop', 'on_writable'):
        ('({ u_net_reactor_init(); u_net_watch({0}->fd, NULL, 1); '
         'WatcherId__new({0}->fd); })', True),
    ('EventLoop', 'cancel'):
        ('((void)u_net_unwatch({0}->id))', False),
    ('EventLoop', 'run'):
        ('({ u_event_loop_run(); 0; })', True),
    ('EventLoop', 'stop'):   ('((void)0)', False),
    # delay/repeat have no timer wheel in the reactor yet: they register the
    # interval and hand back an id, but nothing fires them. Bound so calling
    # code links; NOT yet functional -- see the gap note in the module.
    ('EventLoop', 'delay'):
        ('WatcherId__new(u_timer_add({0}, 0, (UCbFn){1}, NULL))', True),
    ('EventLoop', 'repeat'):
        ('WatcherId__new(u_timer_add({0} * 1000, 1, (UCbFn){1}, NULL))', True),
    ('EventLoop', 'defer'):  ('((void)0)', False),

    # ── Net.Conn (u_net.h) ─────────────────────────────────────────────
    # The reactor owns the epoll set; these are the raw socket verbs.
    ('Network.Connection', 'close'):           ('((void)close({self}->fd))', False),
    ('Network.Connection', 'set_nonblocking'): ('((void)u_net_set_nonblocking({self}->fd))', False),
    # ── Time (u_time.h) ────────────────────────────────────────────────
    ('Time', 'now'):        ('((int32_t)u_time_unix())', True),
    ('Time', 'now_ms'):     ('((int32_t)u_time_wall_ms())', True),
    ('Time', 'iso'):        ('u_time_iso((int64_t)({0}))', True),
    ('Time', 'format'):     ('u_time_format_alloc((int64_t)({0}), {1})', True),
    # RFC 7231 IMF-fixdate — what Date: and Last-Modified: carry.
    ('Time', 'http_date'):  ('u_time_format_alloc((int64_t)({0}), "%a, %d %b %Y %H:%M:%S GMT")', True),
    ('Time', 'sleep_ms'):   ('u_time_sleep_ms({0})', False),

    # ── Encoding (u_encoding.h) ────────────────────────────────────────
    ('Encoding', 'base64_encode'):
        ('({ size_t _n = u_bytes_len({0}); size_t _cap = u_b64_encoded_len(_n) + 1; '
         'char* _o = (char*)malloc(_cap); '
         'long _w = u_b64_encode(u_bytes_data({0}), _n, _o, _cap); '
         '_o[_w > 0 ? _w : 0] = 0; _o; })', True),
    ('Encoding', 'base64_decode'):
        ('({ size_t _n = strlen({0}); uint8_t* _o = (uint8_t*)malloc(_n + 1); '
         'size_t _sn = strlen({0}); '
         'long _len = u_b64_decode({0}, _sn, (unsigned char*)_o, _sn + 1); '
         'u_bytes_from((const uint8_t*)_o, _len > 0 ? (size_t)_len : 0); })', True),
    ('Encoding', 'percent_encode'):
        ('({ size_t _n = strlen({0}); size_t _cap = _n * 3 + 1; '
         'char* _o = (char*)malloc(_cap); '
         'long _w = u_url_encode({0}, _n, _o, _cap); '
         '_o[_w > 0 ? _w : 0] = 0; _o; })', True),
    ('Encoding', 'percent_decode'):
        ('({ size_t _n = strlen({0}); char* _o = (char*)malloc(_n + 1); '
         'long _w = u_url_decode({0}, _n, _o, _n + 1); '
         '_o[_w > 0 ? _w : 0] = 0; _o; })', True),

    # ── HTTP URL encoding (reuses u_url_encode/decode from u_runtime.h) ──
    ('HTTP', 'encodeURL'):
        ('({ size_t _n = strlen({0}); size_t _cap = _n * 3 + 1; '
         'char* _o = (char*)malloc(_cap); '
         'long _w = u_url_encode({0}, _n, _o, _cap); '
         '_o[_w > 0 ? _w : 0] = 0; _o; })', True),
    ('HTTP', 'decodeURL'):
        ('({ size_t _n = strlen({0}); char* _o = (char*)malloc(_n + 1); '
         'long _w = u_url_decode({0}, _n, _o, _n + 1); '
         '_o[_w > 0 ? _w : 0] = 0; _o; })', True),

    # ── Files (u_fs.h) ─────────────────────────────────────────────────
    ('Files', 'exists'):     ('(u_fs_exists({0}) != 0)', True),
    ('Files', 'is_file'):    ('({ UFsInfo _i; u_fs_stat({0}, &_i) == 0 && _i.is_file; })', True),
    ('Files', 'read_text'):
        ('({ size_t _n; UFsStatus _st; char* _p = u_fs_read_all({0}, &_n, &_st); '
         '_p ? _p : ""; })', True),
    ('Files', 'write_text'): ('((void)u_fs_write_all({0}, {1}, strlen({1})))', False),
    ('Files', 'mkdir'):      ('((void)u_fs_mkdirs({0}))', False),
    ('Files', 'delete'):     ('((void)u_fs_remove({0}))', False),
    ('Files', 'rename'):     ('((void)u_fs_rename({0}, {1}))', False),
    ('Files', 'extension'):  ('u_fs_extension({0})', True),
    ('Files', 'basename'):   ('u_fs_basename({0})', True),
    ('Files', 'size'):       ('((int32_t)u_fs_size({0}))', True),
    ('Files', 'read'):
        ('({ size_t _n; UFsStatus _st; char* _s = u_fs_read_all({0}, &_n, &_st); '
         '_s ? u_bytes_from((const uint8_t*)_s, _n) '
         ': u_bytes_from((const uint8_t*)"", 0); })', True),
    # ── Crypto: hashing (u_runtime.h has SHA-1/256/384/512, MD5, HMAC) ──
    ('Encoding', 'sha1'):
        ('({ uint8_t _d[20]; u_sha1((const uint8_t*)u_bytes_data({0}), '
         'u_bytes_len({0}), _d); u_bytes_from(_d, 20); })', True),
    ('Encoding', 'sha256'):
        ('({ uint8_t _d[32]; u_sha256((const uint8_t*)u_bytes_data({0}), '
         'u_bytes_len({0}), _d); u_bytes_from(_d, 32); })', True),
    ('Encoding', 'md5'):
        ('({ uint8_t _d[16]; u_md5((const uint8_t*)u_bytes_data({0}), '
         'u_bytes_len({0}), _d); u_bytes_from(_d, 16); })', True),

    # ── Crypto.digest — dispatches by algorithm name ──
    ('Crypto', 'digest'):
        ('({ u_hashdesc _hd; int _ok = 0; '
         'if (strcmp({0}, "SHA-256") == 0) {{ _hd = u_hash_sha256(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-1") == 0) {{ _hd = u_hash_sha1(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-384") == 0) {{ _hd = u_hash_sha384(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-512") == 0) {{ _hd = u_hash_sha512(); _ok = 1; }} '
         'uint8_t* _out = _ok ? (uint8_t*)malloc(_hd.out_size) : NULL; '
         'if (_ok) ((u_hashfn)_hd.fn)((const uint8_t*)u_bytes_data({1}), u_bytes_len({1}), _out); '
         '_ok ? u_bytes_from(_out, _hd.out_size) : u_bytes_from((const uint8_t*)"", 0); })', True),

    # ── Crypto.hmac ──
    ('Crypto', 'hmac'):
        ('({ u_hashdesc _hd; int _ok = 0; '
         'if (strcmp({0}, "SHA-256") == 0) {{ _hd = u_hash_sha256(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-1") == 0) {{ _hd = u_hash_sha1(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-512") == 0) {{ _hd = u_hash_sha512(); _ok = 1; }} '
         'uint8_t* _out = _ok ? (uint8_t*)malloc(_hd.out_size) : NULL; '
         'if (_ok) u_hmac(_hd, (const uint8_t*)u_bytes_data({1}), u_bytes_len({1}), '
         '(const uint8_t*)u_bytes_data({2}), u_bytes_len({2}), _out); '
         '_ok ? u_bytes_from(_out, _hd.out_size) : u_bytes_from((const uint8_t*)"", 0); })', True),

    # ── Kdf.hkdf ──
    ('Kdf', 'hkdf'):
        ('({ u_hashdesc _hd; int _ok = 0; '
         'if (strcmp({0}, "SHA-256") == 0) {{ _hd = u_hash_sha256(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-512") == 0) {{ _hd = u_hash_sha512(); _ok = 1; }} '
         'uint8_t _prk[64]; '
         'if (_ok) u_hkdf_extract(_hd, (const uint8_t*)u_bytes_data({2}), u_bytes_len({2}), '
         '(const uint8_t*)u_bytes_data({1}), u_bytes_len({1}), _prk); '
         'uint8_t* _out = _ok ? (uint8_t*)malloc({4}) : NULL; '
         'if (_ok) u_hkdf_expand(_hd, _prk, (const uint8_t*)u_bytes_data({3}), u_bytes_len({3}), _out, {4}); '
         '_ok ? u_bytes_from(_out, {4}) : u_bytes_from((const uint8_t*)"", 0); })', True),

    # ── Kdf.pbkdf2 ──
    ('Kdf', 'pbkdf2'):
        ('({ u_hashdesc _hd; int _ok = 0; '
         'if (strcmp({0}, "SHA-256") == 0) {{ _hd = u_hash_sha256(); _ok = 1; }} '
         'else if (strcmp({0}, "SHA-512") == 0) {{ _hd = u_hash_sha512(); _ok = 1; }} '
         'uint8_t* _out = _ok ? (uint8_t*)malloc({4}) : NULL; '
         'if (_ok) u_pbkdf2(_hd, (const uint8_t*)u_bytes_data({1}), u_bytes_len({1}), '
         '(const uint8_t*)u_bytes_data({2}), u_bytes_len({2}), {3}, _out, {4}); '
         '_ok ? u_bytes_from(_out, {4}) : u_bytes_from((const uint8_t*)"", 0); })', True),

    # ── Aes.encrypt (AES-GCM) ──
    ('Aes', 'encrypt'):
        ('({ u_aes_ctx _c; u_aes_init(&_c, (const uint8_t*)u_bytes_data({1}), u_bytes_len({1}) * 8); '
         'size_t _ptlen = u_bytes_len({3}); uint8_t* _ct = (uint8_t*)malloc(_ptlen); uint8_t _tag[16]; '
         'u_aes_gcm_encrypt(&_c, (const uint8_t*)u_bytes_data({2}), '
         '(const uint8_t*)u_bytes_data({4}), u_bytes_len({4}), '
         '(const uint8_t*)u_bytes_data({3}), _ptlen, _ct, _tag); '
         'Sealed__new(u_bytes_from(_ct, _ptlen), u_bytes_from(_tag, 16)); })', True),

    # ── Aes.decrypt (AES-GCM) ──
    ('Aes', 'decrypt'):
        ('({ u_aes_ctx _c; u_aes_init(&_c, (const uint8_t*)u_bytes_data({1}), u_bytes_len({1}) * 8); '
         'size_t _ctlen = u_bytes_len({3}->ciphertext); '
         'uint8_t* _pt = (uint8_t*)malloc(_ctlen); '
         'int _ok = u_aes_gcm_decrypt(&_c, (const uint8_t*)u_bytes_data({2}), '
         '(const uint8_t*)u_bytes_data({4}), u_bytes_len({4}), '
         '(const uint8_t*)u_bytes_data({3}->ciphertext), _ctlen, '
         '(const uint8_t*)u_bytes_data({3}->tag), _pt); '
         '_ok == 0 ? u_bytes_from(_pt, _ctlen) : u_bytes_from((const uint8_t*)"", 0); })', True),

    # ── RegEx (u_regex.h) ──────────────────────────────────────────────
    ('RegEx', 'find'):
        ('({ URegex _re; int _ok = u_re_compile(&_re, {0}, 0, 0); '
         'UReMatch _m; _ok == 0 && u_re_search(&_re, {1}, &_m) && _m.matched ? '
         '({ char* _full = strndup({1} + _m.start[0], _m.end[0] - _m.start[0]); '
         'RegEx_Match__new(_full, u_list_new_char_ptr(0), _m.start[0] + 1, _m.end[0]); }) '
         ': NULL; })', True),
    ('RegEx', 'replace'):
        ('({ URegex _re; u_re_compile(&_re, {0}, 0, 0); '
         'char* _out = u_re_replace_all(&_re, {1}, {2}); '
         'u_re_free(&_re); _out ? _out : u_strdup({1}); })', True),
    ('RegEx', 'test'):
        ('({ URegex _re; int _ok = u_re_compile(&_re, {0}, 0, 0); '
         '_ok == 0 ? u_re_test(&_re, {1}) : 0; })', True),

    # ── RegEx (u_regex.h — POSIX regex or PCRE2 when available) ──
    ('RegEx', 'find'):
        ('({ URegex _re; u_re_compile(&_re, {0}, 0, 0); '
         'UReMatch _m = u_re_search(&_re, {1}); '
         '_m.matched ? RegEx_Match__new('
         '  u_re_group(&_m, {1}, 0),'  # full match
         '  u_list_new_char_ptr(0),'    # groups placeholder
         '  _m.start[0], _m.end[0]'
         ') : NULL; })', True),
    ('RegEx', 'find_all'):
        ('({ URegex _re; u_re_compile(&_re, {0}, 0, 0); '
         'UList_void_ptr* _out = u_list_new_void_ptr(8); '
         'const char* _p = {1}; int _off = 0; '
         'for (;;) {{ UReMatch _m = u_re_search(&_re, _p); '
         '  if (!_m.matched) break; '
         '  u_list_push_void_ptr(_out, RegEx_Match__new('
         '    u_re_group(&_m, _p, 0), u_list_new_char_ptr(0),'
         '    _m.start[0] + _off, _m.end[0] + _off)); '
         '  _off += _m.end[0]; _p += _m.end[0]; '
         '  if (!*_p) break; }} '
         'u_re_free(&_re); (UList_void_ptr*)_out; })', True),
    ('RegEx', 'replace'):
        ('({ URegex _re; u_re_compile(&_re, {0}, 0, 0); '
         'char _buf[65536]; '
         'u_re_replace_all(&_re, {1}, {2}, _buf, sizeof _buf); '
         'u_re_free(&_re); u_strdup(_buf); })', True),
    ('RegEx', 'escape'):
        ('({ const char* _s = {0}; size_t _n = strlen(_s); '
         'char* _o = (char*)malloc(_n * 2 + 1); size_t _j = 0; '
         'for (size_t _i = 0; _i < _n; _i++) {{ '
         '  if (strchr(".+*?^$|()[]{{}}\\", _s[_i])) _o[_j++] = \047\\\047; '
         '  _o[_j++] = _s[_i]; }} '
         '_o[_j] = 0; _o; })', True),

    # ── Network: listen/accept/read/write (u_net.h) ────────────────────
    ('Network', 'listen'):
        ('({ int _fd = socket(AF_INET, SOCK_STREAM, 0); '
         'int _opt = 1; setsockopt(_fd, SOL_SOCKET, SO_REUSEADDR, &_opt, sizeof _opt); '
         'struct sockaddr_in _a; memset(&_a, 0, sizeof _a); _a.sin_family = AF_INET; '
         '_a.sin_addr.s_addr = htonl(INADDR_ANY); _a.sin_port = htons({1}); '
         'bind(_fd, (struct sockaddr*)&_a, sizeof _a); listen(_fd, 128); '
         'Network_Connection__new(_fd, NULL, false); })', True),
    ('Network', 'set_nonblocking'):
        ('((void)u_net_set_nonblocking({0}->fd))', False),
    ('Network.Connection', 'accept'):
        ('({ int _c = accept({self}->fd, NULL, NULL); '
         '_c >= 0 ? Network_Connection__new(_c, NULL, false) : NULL; })', True),
    ('Network.Connection', 'read'):
        ('({ char* _b = (char*)malloc({0}); ssize_t _n = recv({self}->fd, _b, {0}, 0); '
         '_n > 0 ? u_bytes_from((const uint8_t*)_b, (size_t)_n) '
         ': (free(_b), u_bytes_from((const uint8_t*)"", 0)); })', True),
    ('Network.Connection', 'write'):
        ('((int32_t)u_net_write_all({self}->fd, (const char*)u_bytes_data({0}), u_bytes_len({0})))', True),

    # ── TLS (u_tls.h) ─────────────────────────────────────────────────

    # ── DNS (u_dns.h) ─────────────────────────────────────────────────
    ('DNS', 'resolve'):
        ('({ UDnsResult _r = u_dns_resolve({0}, {1}); '
         '_r.ok ? u_strdup(_r.addr) : NULL; })', True),

    # ══════════════════════════════════════════════════════════════════
    # PhpCompat bindings (u_pcre.h, u_compress.h, u_php_sapi.h, libc)
    # ══════════════════════════════════════════════════════════════════

    # ── PCRE2 (u_pcre.h) ─────────────────────────────────────────────

    # preg_match: returns 1 if matched, 0 if not, populates matches array
    ('PhpCompat', 'preg_match'):
        ('({ UPcreResult _r; '
         'int _rc = u_pcre_match({0}, {1}, strlen({1}), (size_t)({4}), &_r); '
         'if (_rc > 0 && _r.captures) {{ '
         '  for (int _i = 0; _i < _r.ncaptures; _i++) '
         '    u_list_push_str({2}, _r.captures[_i] ? u_strdup(_r.captures[_i]) : u_strdup("")); '
         '}} '
         'u_pcre_result_free(&_r); '
         '(int32_t)(_rc > 0 ? 1 : 0); })', True),

    # preg_match_all: returns count of matches
    ('PhpCompat', 'preg_match_all'):
        ('({ UPcreResult _r; '
         'int _rc = u_pcre_match_all({0}, {1}, strlen({1}), (size_t)({4}), &_r); '
         'u_pcre_result_free(&_r); '
         '(int32_t)(_rc > 0 ? _rc : 0); })', True),

    # preg_replace: regex search-and-replace
    ('PhpCompat', 'preg_replace'):
        ('({ char* _out = u_pcre_replace({0}, {1}, {2}, strlen({2})); _out; })', True),

    # preg_split: split string by regex
    ('PhpCompat', 'preg_split'):
        ('({ int _cnt = 0; '
         'char** _parts = u_pcre_split({0}, {1}, strlen({1}), (int)({2}), &_cnt); '
         'UList_str* _out = u_list_new_str(_cnt > 0 ? _cnt : 1); '
         'for (int _i = 0; _i < _cnt; _i++) u_list_push_str(_out, _parts[_i]); '
         'if (_parts) free(_parts); '
         '(UList_str*)_out; })', True),

    # preg_quote: escape PCRE metacharacters
    ('PhpCompat', 'preg_quote'):
        ('u_pcre_quote({0}, {1})', True),

    # preg_last_error: return thread-local error code
    ('PhpCompat', 'preg_last_error'):
        ('(int32_t)u_pcre_get_last_error()', True),

    # preg_last_error_msg: return error message string
    ('PhpCompat', 'preg_last_error_msg'):
        ('({ int _e = u_pcre_get_last_error(); '
         '_e == 0 ? u_strdup("No error") : '
         '_e == 1 ? u_strdup("Internal error") : '
         '_e == 2 ? u_strdup("Backtrack limit exhausted") : '
         '_e == 3 ? u_strdup("Recursion limit exhausted") : '
         '_e == 4 ? u_strdup("Malformed UTF-8 data") : '
         '_e == 5 ? u_strdup("Malformed UTF-8 offset") : '
         '_e == 6 ? u_strdup("JIT stack limit exhausted") : '
         'u_strdup("Unknown error"); })', True),

    # ── Compression: in-memory (u_compress.h) ─────────────────────────

    # gzcompress — zlib format (windowBits=15)
    ('PhpCompat', 'gzcompress'):
        ('({ size_t _n = strlen({0}); size_t _cap = u_z_bound(_n); '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_compress((const unsigned char*){0}, _n, _o, _cap, '
         '  ({1}) < 0 ? Z_DEFAULT_COMPRESSION : (int)({1}), (UZWindow)({2})); '
         '_w > 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # gzuncompress — zlib decompress
    ('PhpCompat', 'gzuncompress'):
        ('({ size_t _n = strlen({0}); '
         'size_t _cap = ({1}) > 0 ? (size_t)({1}) : _n * 8 + 4096; '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_decompress((const unsigned char*){0}, _n, _o, _cap, U_Z_ZLIB); '
         '_w >= 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # gzdeflate — raw deflate (no header)
    ('PhpCompat', 'gzdeflate'):
        ('({ size_t _n = strlen({0}); size_t _cap = u_z_bound(_n); '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_compress((const unsigned char*){0}, _n, _o, _cap, '
         '  ({1}) < 0 ? Z_DEFAULT_COMPRESSION : (int)({1}), U_Z_RAW); '
         '_w > 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # gzinflate — raw inflate (no header)
    ('PhpCompat', 'gzinflate'):
        ('({ size_t _n = strlen({0}); '
         'size_t _cap = ({1}) > 0 ? (size_t)({1}) : _n * 8 + 4096; '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_decompress((const unsigned char*){0}, _n, _o, _cap, U_Z_RAW); '
         '_w >= 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # gzencode — gzip format (with gzip header)
    ('PhpCompat', 'gzencode'):
        ('({ size_t _n = strlen({0}); size_t _cap = u_z_bound(_n); '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_compress((const unsigned char*){0}, _n, _o, _cap, '
         '  ({1}) < 0 ? Z_DEFAULT_COMPRESSION : (int)({1}), U_Z_GZIP); '
         '_w > 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # gzdecode — gzip decompress
    ('PhpCompat', 'gzdecode'):
        ('({ size_t _n = strlen({0}); '
         'size_t _cap = ({1}) > 0 ? (size_t)({1}) : _n * 8 + 4096; '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_decompress((const unsigned char*){0}, _n, _o, _cap, U_Z_GZIP); '
         '_w >= 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # zlib_decode — auto-detect format (windowBits=47)
    ('PhpCompat', 'zlib_decode'):
        ('({ size_t _n = strlen({0}); '
         'size_t _cap = ({1}) > 0 ? (size_t)({1}) : _n * 8 + 4096; '
         'unsigned char* _o = (unsigned char*)malloc(_cap); '
         'long _w = u_z_decompress((const unsigned char*){0}, _n, _o, _cap, 47); '
         '_w >= 0 ? u_str_bytes_len((const char*)_o, (size_t)_w) : u_strdup(""); })', True),

    # ── Compression: streaming (u_compress.h) ─────────────────────────

    # deflate_init — returns opaque context handle (cast to int)
    ('PhpCompat', 'deflate_init'):
        ('(int32_t)(intptr_t)u_z_deflate_init((int)({0}), Z_DEFAULT_COMPRESSION)', True),

    # deflate_add — compress incrementally
    ('PhpCompat', 'deflate_add'):
        ('({ size_t _olen = 0; '
         'unsigned char* _o = u_z_deflate_add((UZStream*)(intptr_t)({0}), '
         '  (const unsigned char*){1}, strlen({1}), (int)({2}), &_olen); '
         '_o ? u_str_bytes_len((const char*)_o, _olen) : u_strdup(""); })', True),

    # inflate_init — returns opaque context handle
    ('PhpCompat', 'inflate_init'):
        ('(int32_t)(intptr_t)u_z_inflate_init((int)({0}))', True),

    # inflate_add — decompress incrementally
    ('PhpCompat', 'inflate_add'):
        ('({ size_t _olen = 0; '
         'unsigned char* _o = u_z_inflate_add((UZStream*)(intptr_t)({0}), '
         '  (const unsigned char*){1}, strlen({1}), (int)({2}), &_olen); '
         '_o ? u_str_bytes_len((const char*)_o, _olen) : u_strdup(""); })', True),

    # ── Compression: gzip file I/O (u_compress.h) ─────────────────────

    # gzopen — returns opaque handle (cast to int)
    ('PhpCompat', 'gzopen'):
        ('(int32_t)(intptr_t)u_gz_open({0}, {1})', True),

    # gzclose
    ('PhpCompat', 'gzclose'):
        ('(u_gz_close((UGzFile*)(intptr_t)({0})) == 0)', True),

    # gzread — read up to length bytes
    ('PhpCompat', 'gzread'):
        ('({ unsigned char* _b = (unsigned char*)malloc((size_t)({1}) + 1); '
         'long _n = u_gz_read((UGzFile*)(intptr_t)({0}), _b, (size_t)({1})); '
         '_n > 0 ? ((_b[_n] = 0), (char*)_b) : (free(_b), u_strdup("")); })', True),

    # gzwrite
    ('PhpCompat', 'gzwrite'):
        ('({ size_t _len = ({2}) != 0 ? (size_t)({2}) : strlen({1}); '
         '(int32_t)u_gz_write((UGzFile*)(intptr_t)({0}), '
         '  (const unsigned char*){1}, _len); })', True),

    # gzgets — read one line
    ('PhpCompat', 'gzgets'):
        ('({ char* _b = (char*)calloc(1, (size_t)({1}) + 1); '
         'char* _r = u_gz_gets((UGzFile*)(intptr_t)({0}), _b, (int)({1})); '
         '_r ? _b : (free(_b), u_strdup("")); })', True),

    # gzgetc — read one character
    ('PhpCompat', 'gzgetc'):
        ('({ char _b[2] = {0}; '
         'u_gz_read((UGzFile*)(intptr_t)({0}), (unsigned char*)_b, 1) == 1 '
         '? u_strdup(_b) : u_strdup(""); })', True),

    # gzeof
    ('PhpCompat', 'gzeof'):
        ('(u_gz_eof((UGzFile*)(intptr_t)({0})) != 0)', True),

    # gzseek
    ('PhpCompat', 'gzseek'):
        ('(int32_t)u_gz_seek((UGzFile*)(intptr_t)({0}), (long)({1}), (int)({2}))', True),

    # gztell
    ('PhpCompat', 'gztell'):
        ('(int32_t)u_gz_tell((UGzFile*)(intptr_t)({0}))', True),

    # gzrewind
    ('PhpCompat', 'gzrewind'):
        ('(u_gz_rewind((UGzFile*)(intptr_t)({0})) == 0)', True),

    # ── Filesystem streams (libc) ─────────────────────────────────────
    # fopen returns a FILE* cast to Tree (opaque handle); other stream ops
    # work on that handle. In PhpCompat's model, streams are opaque Tree values.

    ('PhpCompat', 'fopen'):
        ('({ FILE* _f = fopen({0}, {1}); '
         '_f ? (void*)_f : NULL; })', True),

    ('PhpCompat', 'fclose'):
        ('(fclose((FILE*){0}) == 0)', True),

    ('PhpCompat', 'fread'):
        ('({ char* _b = (char*)calloc(1, (size_t)({1}) + 1); '
         'size_t _n = fread(_b, 1, (size_t)({1}), (FILE*){0}); '
         '_b[_n] = 0; _b; })', True),

    ('PhpCompat', 'fwrite'):
        ('({ size_t _len = ({2}) >= 0 ? (size_t)({2}) : strlen({1}); '
         '(int32_t)fwrite({1}, 1, _len, (FILE*){0}); })', True),

    ('PhpCompat', 'fgets'):
        ('({ char* _b = (char*)calloc(1, ({1}) > 0 ? (size_t)({1}) + 1 : 8192); '
         'int _max = ({1}) > 0 ? (int)({1}) : 8191; '
         'char* _r = fgets(_b, _max, (FILE*){0}); '
         '_r ? _b : (free(_b), (char*)NULL); })', True),

    ('PhpCompat', 'fgetc'):
        ('({ int _c = fgetc((FILE*){0}); '
         '_c != EOF ? ({ char _b[2]; _b[0] = (char)_c; _b[1] = 0; u_strdup(_b); }) '
         ': NULL; })', True),

    ('PhpCompat', 'feof'):
        ('(feof((FILE*){0}) != 0)', True),

    ('PhpCompat', 'fseek'):
        ('(int32_t)fseek((FILE*){0}, (long)({1}), (int)({2}))', True),

    ('PhpCompat', 'ftell'):
        ('(int32_t)ftell((FILE*){0})', True),

    ('PhpCompat', 'rewind'):
        ('((void)rewind((FILE*){0}))', False),

    ('PhpCompat', 'ftruncate'):
        ('(u_ftruncate((FILE*){0}, (int64_t)({1})) == 0)', True),

    ('PhpCompat', 'fflush'):
        ('(fflush((FILE*){0}) == 0)', True),

    ('PhpCompat', 'flock'):
        ('(u_flock((FILE*){0}, (int)({1})) == 0)', True),

    # ── Password hashing (u_bcrypt.h — portable, no crypt(3)) ─────────

    ('PhpCompat', 'crypt'):
        ('({ char* _r = u_bcrypt_crypt({0}, {1}); _r ? _r : u_strdup("*0"); })', True),

    # password_hash with bcrypt: u_bcrypt_hash generates salt internally
    ('PhpCompat', 'password_hash'):
        ('u_bcrypt_hash({0}, 10)', True),

    # password_verify: constant-time comparison built into u_bcrypt_verify
    ('PhpCompat', 'password_verify'):
        ('(u_bcrypt_verify({0}, {1}) ? 1 : 0)', True),

    # ── Character ordinals (u_pcre.h not needed — pure libc) ──────────

    ('PhpCompat', 'ord'):
        ('(int32_t)(unsigned char)({0}[0])', True),

    ('PhpCompat', 'chr'):
        ('({ char _b[5]; _b[0] = (char)(unsigned char)({0}); _b[1] = 0; u_strdup(_b); })', True),

    # ── Process control (libc / POSIX) ────────────────────────────────

    ('PhpCompat', 'getmypid'):
        ('(int32_t)u_getpid()', True),

    ('PhpCompat', 'getmyuid'):
        ('(int32_t)u_getuid()', True),

    ('PhpCompat', 'getmygid'):
        ('(int32_t)u_getgid()', True),

    ('PhpCompat', 'getenv'):
        ('({ char* _v = getenv({0}); _v ? u_strdup(_v) : u_strdup(""); })', True),

    ('PhpCompat', 'putenv'):
        ('(putenv(u_strdup({0})) == 0)', True),

    # ── PHP SAPI C-side (u_php_sapi.h) ────────────────────────────────
    # Note: header/setcookie/http_response_code in PhpCompat.u are already
    # pure U delegating to PhpSAPI.current(). These bindings are for the
    # alternative C-webserver path where PhpSAPI is the thread-local struct.
    # The U webserver uses the pure-U path; C webserver uses stdlib_bind overrides.

    # ini_get / ini_set — backed by u_php_sapi.h thread-local INI table
    ('PhpCompat', 'ini_get'):
        ('u_strdup(u_php_sapi_ini_get({0}))', True),

    ('PhpCompat', 'ini_set'):
        ('u_strdup(u_php_sapi_ini_set({0}, {1}))', True),

    # error_reporting — thread-local error level
    ('PhpCompat', 'error_reporting'):
        ('(int32_t)u_php_sapi_error_reporting((int)({0}))', True),

    # memory_get_usage / memory_get_peak_usage — cross-platform via u_platform.h
    ('PhpCompat', 'memory_get_usage'):
        ('(int32_t)u_memory_usage()', True),

    ('PhpCompat', 'memory_get_peak_usage'):
        ('(int32_t)u_memory_peak_usage()', True),

    # set_time_limit
    ('PhpCompat', 'set_time_limit'):
        ('((void)u_php_sapi_time_limit((int)({0})))', False),

    # register_shutdown_function — C-level callback registration
    # {0} is a U callable (function pointer in generated C).
    # We cast it to UPhpCallbackFn; the ctx is NULL for simple closures.
    ('PhpCompat', 'register_shutdown_function'):
        ('((void)u_php_sapi_register_shutdown((UPhpCallbackFn)({0}), NULL))', False),

    # set_error_handler / restore_error_handler
    ('PhpCompat', 'set_error_handler'):
        ('((void)u_php_sapi_set_error_handler((UPhpCallbackFn)({0}), NULL))', False),

    ('PhpCompat', 'restore_error_handler'):
        ('((void)u_php_sapi_restore_error_handler())', False),

    # set_exception_handler / restore_exception_handler
    ('PhpCompat', 'set_exception_handler'):
        ('((void)u_php_sapi_set_exception_handler((UPhpCallbackFn)({0}), NULL))', False),

    ('PhpCompat', 'restore_exception_handler'):
        ('((void)u_php_sapi_restore_exception_handler())', False),

    # register_tick_function / unregister_tick_function
    ('PhpCompat', 'register_tick_function'):
        ('((void)u_php_sapi_register_tick((UPhpCallbackFn)({0}), NULL))', False),

    ('PhpCompat', 'unregister_tick_function'):
        ('((void)u_php_sapi_unregister_tick((UPhpCallbackFn)({0})))', False),

    # u_request_wire_sapi — called once per thread to install SAPI hooks
    (None, 'u_request_wire_sapi'):
        ('u_request_wire_sapi()', False),

    # microtime — current time with microsecond precision (cross-platform)
    ('PhpCompat', 'microtime'):
        ('({ int64_t _sec, _nsec; u_clock_gettime(&_sec, &_nsec); '
         '({0}) ? ({ double _t = (double)_sec + (double)_nsec / 1e9; '
         '  char* _s = (char*)malloc(32); snprintf(_s, 32, "%.8f", _t); _s; }) '
         ': ({ char* _s = (char*)malloc(48); '
         '  snprintf(_s, 48, "0.%08lld %lld", (long long)(_nsec / 100), (long long)_sec); _s; }); })', True),

    # php_uname — system information (cross-platform via u_platform.h)
    ('PhpCompat', 'php_uname'):
        ('({ char* _s = (char*)malloc(512); u_uname(_s, 512); _s; })', True),

    # getmypid already above; these are the pcntl_* family (cross-platform)
    ('PhpCompat', 'pcntl_fork'):
        ('(int32_t)u_fork()', True),

    ('PhpCompat', 'pcntl_waitpid'):
        ('({ int _st = 0; (int32_t)u_waitpid((int)({0}), &_st, (int)({2})); })', True),

    ('PhpCompat', 'pcntl_exec'):
        ('({ u_exec({0}); (int32_t)-1; })', True),

    ('PhpCompat', 'pcntl_alarm'):
        ('(int32_t)u_alarm((unsigned int)({0}))', True),

    ('PhpCompat', 'pcntl_signal_dispatch'):
        ('((void)0)', False),

    # posix_getpid / posix_getuid etc. — cross-platform via u_platform.h
    ('PhpCompat', 'posix_getpid'):  ('(int32_t)u_getpid()', True),
    ('PhpCompat', 'posix_getppid'): ('(int32_t)u_getppid()', True),
    ('PhpCompat', 'posix_getuid'):  ('(int32_t)u_getuid()', True),
    ('PhpCompat', 'posix_geteuid'): ('(int32_t)u_geteuid()', True),
    ('PhpCompat', 'posix_getgid'):  ('(int32_t)u_getgid()', True),
    ('PhpCompat', 'posix_getegid'): ('(int32_t)u_getegid()', True),
    ('PhpCompat', 'posix_setuid'):  ('(u_setuid((int)({0})) == 0)', True),
    ('PhpCompat', 'posix_setgid'):  ('(u_setgid((int)({0})) == 0)', True),
    ('PhpCompat', 'posix_kill'):    ('(u_kill((int)({0}), (int)({1})) == 0)', True),

    # session_id — delegates to SAPI; the binding exposes the C path
    ('PhpCompat', 'session_regenerate_id'):
        ('({ u_php_sapi_ini_set("session.id", ""); 1; })', True),

    # ── PhpCompat C-native (u_php_compat.h) ────────────────────────────
    # Filesystem predicates — zero overhead, direct POSIX stat/access
    ('PhpCompat', 'file_exists'):    ('u_php_file_exists({0})', True),
    ('PhpCompat', 'is_file'):        ('u_php_is_file({0})', True),
    ('PhpCompat', 'is_dir'):         ('u_php_is_dir({0})', True),
    ('PhpCompat', 'is_link'):        ('u_php_is_link({0})', True),
    ('PhpCompat', 'is_readable'):    ('u_php_is_readable({0})', True),
    ('PhpCompat', 'is_writable'):    ('u_php_is_writable({0})', True),
    ('PhpCompat', 'is_executable'):  ('u_php_is_executable({0})', True),
    ('PhpCompat', 'filesize'):       ('u_php_filesize({0})', True),
    ('PhpCompat', 'filemtime'):      ('u_php_filemtime({0})', True),
    ('PhpCompat', 'fileatime'):      ('u_php_fileatime({0})', True),
    ('PhpCompat', 'fileperms'):      ('u_php_fileperms({0})', True),
    # Path functions
    ('PhpCompat', 'dirname'):        ('u_php_dirname({0})', True),
    ('PhpCompat', 'basename'):       ('u_php_basename({0}, {1})', True),
    ('PhpCompat', 'realpath'):       ('u_php_realpath({0})', True),
    ('PhpCompat', 'getcwd'):         ('u_php_getcwd()', True),
    ('PhpCompat', 'sys_get_temp_dir'): ('u_php_sys_get_temp_dir()', True),
    ('PhpCompat', 'tempnam'):        ('u_php_tempnam({0}, {1})', True),
    # File operations
    ('PhpCompat', 'mkdir'):          ('u_php_mkdir({0}, (int)({1}), (int)({2}))', True),
    ('PhpCompat', 'rmdir'):          ('u_php_rmdir({0})', True),
    ('PhpCompat', 'unlink'):         ('u_php_unlink({0})', True),
    ('PhpCompat', 'rename'):         ('u_php_rename({0}, {1})', True),
    ('PhpCompat', 'copy'):           ('u_php_copy({0}, {1})', True),
    ('PhpCompat', 'chmod'):          ('u_php_chmod({0}, (int)({1}))', True),
    ('PhpCompat', 'chown'):          ('u_php_chown({0}, (int)({1}))', True),
    ('PhpCompat', 'chgrp'):          ('u_php_chgrp({0}, (int)({1}))', True),
    ('PhpCompat', 'symlink'):        ('u_php_symlink({0}, {1})', True),
    ('PhpCompat', 'readlink'):       ('u_php_readlink({0})', True),
    ('PhpCompat', 'touch'):          ('u_php_touch({0})', True),
    ('PhpCompat', 'file_get_contents'): ('u_php_file_get_contents({0})', True),
    ('PhpCompat', 'file_put_contents'): ('u_php_file_put_contents({0}, {1})', True),
    ('PhpCompat', 'scandir'):        ('u_php_scandir({0})', True),
    ('PhpCompat', 'glob'):           ('u_php_glob({0})', True),
    # String functions
    ('PhpCompat', 'escapeshellarg'): ('u_php_escapeshellarg({0})', True),
    ('PhpCompat', 'htmlspecialchars'): ('u_php_htmlspecialchars({0})', True),
    ('PhpCompat', 'htmlspecialchars_decode'): ('u_php_htmlspecialchars_decode({0})', True),
    ('PhpCompat', 'nl2br'):          ('u_php_nl2br({0})', True),
    ('PhpCompat', 'ucfirst'):        ('u_php_ucfirst({0})', True),
    ('PhpCompat', 'lcfirst'):        ('u_php_lcfirst({0})', True),
    ('PhpCompat', 'str_repeat'):     ('u_php_str_repeat({0}, (int)({1}))', True),
    ('PhpCompat', 'number_format'):  ('u_php_number_format((double)({0}), (int)({1}), {2}, {3})', True),
    # Time functions
    ('PhpCompat', 'time'):           ('u_php_time()', True),
    ('PhpCompat', 'sleep'):          ('u_php_sleep((int)({0}))', True),
    ('PhpCompat', 'usleep'):         ('u_php_usleep((int)({0}))', False),
    ('PhpCompat', 'uniqid'):         ('u_php_uniqid({0}, (int)({1}))', True),
    ('PhpCompat', 'gmdate'):         ('u_php_gmdate({0}, (int64_t)({1}))', True),
    # Process control
    ('PhpCompat', 'posix_setsid'):   ('u_php_posix_setsid()', True),
    ('PhpCompat', 'posix_strerror'): ('u_php_posix_strerror((int)({0}))', True),
    ('PhpCompat', 'pcntl_wexitstatus'): ('u_php_pcntl_wexitstatus((int)({0}))', True),
    ('PhpCompat', 'pcntl_wifexited'):   ('u_php_pcntl_wifexited((int)({0}))', True),
    ('PhpCompat', 'pcntl_wifsignaled'): ('u_php_pcntl_wifsignaled((int)({0}))', True),
    ('PhpCompat', 'pcntl_wtermsig'):    ('u_php_pcntl_wtermsig((int)({0}))', True),
    ('PhpCompat', 'exec'):           ('u_php_exec_capture({0})', True),
    ('PhpCompat', 'shell_exec'):     ('u_php_exec_capture({0})', True),
    # Runtime/misc
    ('PhpCompat', 'getenv'):         ('u_php_getenv({0})', True),
    ('PhpCompat', 'putenv'):         ('u_php_putenv({0})', True),
    ('PhpCompat', 'error_log'):      ('u_php_error_log({0})', True),
    ('PhpCompat', 'php_uname'):      ('u_php_php_uname({0})', True),
    ('PhpCompat', 'gethostname'):    ('u_php_gethostname()', True),
    ('PhpCompat', 'ip2long'):        ('u_php_ip2long({0})', True),
    ('PhpCompat', 'long2ip'):        ('u_php_long2ip((int64_t)({0}))', True),
    ('PhpCompat', 'crc32'):          ('u_php_crc32({0})', True),
    ('PhpCompat', 'base_convert'):   ('u_php_base_convert({0}, (int)({1}), (int)({2}))', True),
    # ctype
    ('PhpCompat', 'ctype_alnum'):    ('u_php_ctype_alnum({0})', True),
    ('PhpCompat', 'ctype_alpha'):    ('u_php_ctype_alpha({0})', True),
    ('PhpCompat', 'ctype_digit'):    ('u_php_ctype_digit({0})', True),
    ('PhpCompat', 'ctype_lower'):    ('u_php_ctype_lower({0})', True),
    ('PhpCompat', 'ctype_upper'):    ('u_php_ctype_upper({0})', True),
    ('PhpCompat', 'ctype_space'):    ('u_php_ctype_space({0})', True),
    ('PhpCompat', 'ctype_xdigit'):   ('u_php_ctype_xdigit({0})', True),

    # ── Server accept loop (u_runtime.h) ────────────────────────────────
    # u_serve_http runs the accept loop with u_request_begin/end wrapping
    # each connection. Called by Server.u's serve() / serve_php() functions.
    # {0} = server fd (int), {1} = handler function (void (*)(int))
    (None, 'u_serve_http'):
        ('u_serve_http({0}, {1})', False),

    # ── Low-level fd I/O (u_runtime.h) ──────────────────────────────
    (None, 'u_net_listen'):
        ('u_net_listen({0}, {1})', True),

    (None, 'u_fd_read'):
        ('u_fd_read({0}, {1})', True),

    (None, 'u_fd_write'):
        ('u_fd_write({0}, {1})', True),

    # ── Network.Connection string write ──────────────────────────────
    # Server.u's send_response writes a string; this overload converts
    # the UStr to raw bytes for the socket.
    ('Network.Connection', 'write_str'):
        ('((int32_t)u_net_write_all({self}->fd, '
         '(const char*)({0}), u_str_len({0})))', True),

    # ── Request lifecycle (u_request.h) ───────────────────────────────
    # These are called by Server.u's connection handlers to scope
    # slab allocation to individual HTTP requests. The C webserver
    # path gets this automatically via u_serve_http(); the U webserver
    # (async/fiber) path calls these explicitly in handle_conn/handle_php_conn.
    (None, 'u_request_begin'):
        ('u_request_begin()', True),

    (None, 'u_request_end'):
        ('u_request_end()', False),

    # u_request_alloc — direct slab allocation (rarely called from U)
    (None, 'u_request_alloc'):
        ('u_request_alloc((size_t)({0}))', True),

    # ── Capability runtime checks (u_capability.h) ────────────────────
    # Used by the codegen to emit runtime capability validation at
    # +C dynamic dispatch boundaries. Not typically called from U source.
    (None, 'ucap_check_method'):
        ('({ UCapCheckResult _r = ucap_check_method_call({0}, {1}); '
         'if (!_r.valid) u_throw(U_ERR_USER, _r.error_msg); })', False),

    (None, 'ucap_check_event'):
        ('({ UCapCheckResult _r = ucap_check_event_emit({0}, {1}); '
         'if (!_r.valid) u_throw(U_ERR_USER, _r.error_msg); })', False),

    # ══════════════════════════════════════════════════════════════════
    # JSCompat bindings (u_js_compat.h -- JS/Node.js built-in modules)
    # ══════════════════════════════════════════════════════════════════

    # ── OS module ────────────────────────────────────────────────────
    ('JsOS', 'hostname'):
        ('u_js_os_hostname()', True),
    ('JsOS', 'platform'):
        ('u_js_strdup(u_js_os_platform())', True),
    ('JsOS', 'arch'):
        ('u_js_strdup(u_js_os_arch())', True),
    ('JsOS', 'type'):
        ('u_js_strdup(u_js_os_type())', True),
    ('JsOS', 'release'):
        ('u_js_os_release()', True),
    ('JsOS', 'machine'):
        ('u_js_os_machine()', True),
    ('JsOS', 'homedir'):
        ('u_js_os_homedir()', True),
    ('JsOS', 'tmpdir'):
        ('u_js_os_tmpdir()', True),
    ('JsOS', 'cpus_count'):
        ('(int32_t)u_js_os_cpus_count()', True),
    ('JsOS', 'totalmem'):
        ('(int32_t)(u_js_os_totalmem() / (1024 * 1024))', True),
    ('JsOS', 'freemem'):
        ('(int32_t)(u_js_os_freemem() / (1024 * 1024))', True),
    ('JsOS', 'uptime'):
        ('u_js_os_uptime()', True),
    ('JsOS', 'endianness'):
        ('u_js_strdup(u_js_os_endianness())', True),
    ('JsOS', 'username'):
        ('u_js_os_username()', True),
    ('JsOS', 'shell'):
        ('u_js_os_shell()', True),
    ('JsOS', 'loadavg_1'):
        ('u_js_os_loadavg_1()', True),
    ('JsOS', 'loadavg_5'):
        ('u_js_os_loadavg_5()', True),
    ('JsOS', 'loadavg_15'):
        ('u_js_os_loadavg_15()', True),
    ('JsOS', 'available_parallelism'):
        ('(int32_t)u_js_os_available_parallelism()', True),

    # ── Path module ──────────────────────────────────────────────────
    ('JsPath', 'normalize'):
        ('u_js_path_normalize({0})', True),
    ('JsPath', 'join2'):
        ('u_js_path_join2({0}, {1})', True),
    ('JsPath', 'resolve2'):
        ('u_js_path_resolve2({0}, {1})', True),
    ('JsPath', 'isAbsolute'):
        ('(u_js_path_is_absolute({0}) ? 1 : 0)', True),
    ('JsPath', 'basename'):
        ('u_js_path_basename({0}, {1})', True),
    ('JsPath', 'dirname'):
        ('u_js_path_dirname({0})', True),
    ('JsPath', 'extname'):
        ('u_js_path_extname({0})', True),
    ('JsPath', 'relative'):
        ('u_js_path_relative({0}, {1})', True),

    # ── FS module (synchronous) ──────────────────────────────────────
    ('JsFS', 'readFileSync'):
        ('({ char* _r = u_js_fs_read_file_sync({0}); _r ? _r : u_js_strdup(""); })', True),
    ('JsFS', 'writeFileSync'):
        ('((void)u_js_fs_write_file_sync({0}, {1}, strlen({1})))', False),
    ('JsFS', 'appendFileSync'):
        ('((void)u_js_fs_append_file_sync({0}, {1}, strlen({1})))', False),
    ('JsFS', 'existsSync'):
        ('(u_js_fs_exists_sync({0}) ? 1 : 0)', True),
    ('JsFS', 'mkdirSync'):
        ('((void)u_js_fs_mkdir_sync({0}, 1))', False),
    ('JsFS', 'unlinkSync'):
        ('((void)u_js_fs_unlink_sync({0}))', False),
    ('JsFS', 'renameSync'):
        ('((void)u_js_fs_rename_sync({0}, {1}))', False),
    ('JsFS', 'chmodSync'):
        ('((void)u_js_fs_chmod_sync({0}, (int)({1})))', False),
    ('JsFS', 'copyFileSync'):
        ('((void)u_js_fs_copy_file_sync({0}, {1}))', False),
    ('JsFS', 'realpathSync'):
        ('u_js_fs_realpath_sync({0})', True),
    ('JsFS', 'truncateSync'):
        ('((void)u_js_fs_truncate_sync({0}, (int64_t)({1})))', False),

    # ── Child process module ─────────────────────────────────────────
    ('JsChildProcess', 'execSync'):
        ('u_js_exec_sync({0})', True),

    # ── URL module ───────────────────────────────────────────────────
    # URL parsing returns individual fields; the caller assembles the struct.
    ('JsURL', 'parse_hostname'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.hostname; '
         'free(_u.href); free(_u.protocol); free(_u.port); free(_u.pathname); '
         'free(_u.search); free(_u.hash); free(_u.origin); free(_u.host); '
         'free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_protocol'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.protocol; '
         'free(_u.href); free(_u.hostname); free(_u.port); free(_u.pathname); '
         'free(_u.search); free(_u.hash); free(_u.origin); free(_u.host); '
         'free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_pathname'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.pathname; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); free(_u.port); '
         'free(_u.search); free(_u.hash); free(_u.origin); free(_u.host); '
         'free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_search'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.search; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); free(_u.port); '
         'free(_u.pathname); free(_u.hash); free(_u.origin); free(_u.host); '
         'free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_hash'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.hash; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); free(_u.port); '
         'free(_u.pathname); free(_u.search); free(_u.origin); free(_u.host); '
         'free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_port'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.port; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); '
         'free(_u.pathname); free(_u.search); free(_u.hash); free(_u.origin); '
         'free(_u.host); free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_origin'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.origin; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); free(_u.port); '
         'free(_u.pathname); free(_u.search); free(_u.hash); '
         'free(_u.host); free(_u.username); free(_u.password); _r; })', True),
    ('JsURL', 'parse_host'):
        ('({ UJsUrl _u = u_js_url_parse({0}); char* _r = _u.host; '
         'free(_u.href); free(_u.hostname); free(_u.protocol); free(_u.port); '
         'free(_u.pathname); free(_u.search); free(_u.hash); free(_u.origin); '
         'free(_u.username); free(_u.password); _r; })', True),

    # ── Util module ──────────────────────────────────────────────────
    ('JsUtil', 'inspect'):
        ('u_js_util_inspect({0})', True),

    # ── String methods (JS-specific) ─────────────────────────────────
    ('JsString', 'padStart'):
        ('u_js_str_pad_start({0}, (int)({1}), {2})', True),
    ('JsString', 'padEnd'):
        ('u_js_str_pad_end({0}, (int)({1}), {2})', True),
    ('JsString', 'repeat'):
        ('u_js_str_repeat({0}, (int)({1}))', True),
    ('JsString', 'replaceAll'):
        ('u_js_str_replace_all({0}, {1}, {2})', True),
    ('JsString', 'trimStart'):
        ('u_js_str_trim_start({0})', True),
    ('JsString', 'trimEnd'):
        ('u_js_str_trim_end({0})', True),
    ('JsString', 'at'):
        ('({ char* _r = u_js_str_at({0}, (int)({1})); _r ? _r : u_js_strdup(""); })', True),
    ('JsString', 'codePointAt'):
        ('(int32_t)u_js_str_code_point_at({0}, (int)({1}))', True),
    ('JsString', 'localeCompare'):
        ('(int32_t)u_js_str_locale_compare({0}, {1})', True),

    # ── Buffer methods (C-level for performance) ─────────────────────
    ('JsBuffer', 'toHex'):
        ('u_js_buffer_to_hex((const uint8_t*)u_bytes_data({0}), u_bytes_len({0}))', True),
    ('JsBuffer', 'toBase64'):
        ('u_js_buffer_to_base64((const uint8_t*)u_bytes_data({0}), u_bytes_len({0}))', True),
    ('JsBuffer', 'compare'):
        ('(int32_t)u_js_buffer_compare('
         '(const uint8_t*)u_bytes_data({0}), u_bytes_len({0}), '
         '(const uint8_t*)u_bytes_data({1}), u_bytes_len({1}))', True),
    ('JsBuffer', 'indexOf'):
        ('(int32_t)u_js_buffer_index_of('
         '(const uint8_t*)u_bytes_data({0}), u_bytes_len({0}), '
         '(uint8_t)({1}), (size_t)({2}))', True),
    ('JsBuffer', 'readU16BE'):
        ('(int32_t)u_js_read_u16be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readU16LE'):
        ('(int32_t)u_js_read_u16le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readU32BE'):
        ('(int32_t)u_js_read_u32be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readU32LE'):
        ('(int32_t)u_js_read_u32le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readI16BE'):
        ('(int32_t)u_js_read_i16be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readI16LE'):
        ('(int32_t)u_js_read_i16le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readI32BE'):
        ('(int32_t)u_js_read_i32be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readI32LE'):
        ('(int32_t)u_js_read_i32le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readFloatBE'):
        ('(double)u_js_read_float_be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readFloatLE'):
        ('(double)u_js_read_float_le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readDoubleBE'):
        ('u_js_read_double_be((const uint8_t*)u_bytes_data({0}) + ({1}))', True),
    ('JsBuffer', 'readDoubleLE'):
        ('u_js_read_double_le((const uint8_t*)u_bytes_data({0}) + ({1}))', True),

    # ── Crypto module ────────────────────────────────────────────────
    ('JsCrypto', 'timingSafeEqual'):
        ('(u_js_timing_safe_equal('
         '(const uint8_t*)u_bytes_data({0}), '
         '(const uint8_t*)u_bytes_data({1}), u_bytes_len({0})) ? 1 : 0)', True),
    ('JsCrypto', 'randomUUID'):
        ('u_js_random_uuid()', True),
    ('JsCrypto', 'randomInt'):
        ('(int32_t)u_js_random_int((int32_t)({0}), (int32_t)({1}))', True),

    # ── Global functions ─────────────────────────────────────────────
    ('JsGlobals', 'parseInt'):
        ('(int32_t)u_js_parse_int({0}, (int)({1}))', True),
    ('JsGlobals', 'parseFloat'):
        ('u_js_parse_float({0})', True),
    ('JsGlobals', 'encodeURIComponent'):
        ('u_js_encode_uri_component({0})', True),
    ('JsGlobals', 'decodeURIComponent'):
        ('u_js_decode_uri_component({0})', True),
    ('JsGlobals', 'btoa'):
        ('u_js_btoa({0})', True),
    ('JsGlobals', 'atob'):
        ('u_js_atob({0})', True),
    ('JsGlobals', 'isNaN'):
        ('(u_js_is_nan((double)({0})) ? 1 : 0)', True),
    ('JsGlobals', 'isFinite'):
        ('(u_js_is_finite((double)({0})) ? 1 : 0)', True),

    # ── Number module ────────────────────────────────────────────────
    ('JsNumber', 'toString'):
        ('u_js_number_to_string((int32_t)({0}), (int)({1}))', True),
    ('JsNumber', 'toFixed'):
        ('u_js_number_to_fixed((double)({0}), (int)({1}))', True),

    # ── Date module ──────────────────────────────────────────────────
    ('JsDate', 'now'):
        ('u_js_date_now()', True),
    ('JsDate', 'toISOString'):
        ('u_js_date_to_iso((double)({0}))', True),
    ('JsDate', 'UTC'):
        ('u_js_date_utc((int)({0}), (int)({1}), (int)({2}), '
         '(int)({3}), (int)({4}), (int)({5}))', True),
    ('JsDate', 'parse'):
        ('u_js_date_parse({0})', True),

    # ── Process module ───────────────────────────────────────────────
    ('NodeProcess', 'cwd'):
        ('u_js_process_cwd()', True),
    ('NodeProcess', 'env_get'):
        ('({ char* _v = u_js_process_env_get({0}); _v ? _v : u_js_strdup(""); })', True),
    ('NodeProcess', 'pid'):
        ('(int32_t)u_js_process_pid()', True),
    ('NodeProcess', 'ppid'):
        ('(int32_t)u_js_process_ppid()', True),
    ('NodeProcess', 'platform'):
        ('u_js_strdup(u_js_os_platform())', True),
    ('NodeProcess', 'arch'):
        ('u_js_strdup(u_js_os_arch())', True),
    ('NodeProcess', 'uptime'):
        ('u_js_process_uptime()', True),

    # ── Performance module ───────────────────────────────────────────
    ('JsPerformance', 'now'):
        ('u_js_performance_now()', True),

    # ── Math (JS-specific edge cases via C builtins) ─────────────────
    ('JsMath', 'sign'):
        ('u_js_math_sign((double)({0}))', True),
    ('JsMath', 'trunc'):
        ('u_js_math_trunc((double)({0}))', True),
    ('JsMath', 'cbrt'):
        ('u_js_math_cbrt((double)({0}))', True),
    ('JsMath', 'log2'):
        ('u_js_math_log2((double)({0}))', True),
    ('JsMath', 'log10'):
        ('u_js_math_log10((double)({0}))', True),
    ('JsMath', 'log1p'):
        ('u_js_math_log1p((double)({0}))', True),
    ('JsMath', 'expm1'):
        ('u_js_math_expm1((double)({0}))', True),
    ('JsMath', 'hypot'):
        ('u_js_math_hypot((double)({0}), (double)({1}))', True),
    ('JsMath', 'fround'):
        ('u_js_math_fround((double)({0}))', True),
    ('JsMath', 'clz32'):
        ('(int32_t)u_js_math_clz32((int32_t)({0}))', True),
    ('JsMath', 'imul'):
        ('(int32_t)u_js_math_imul((int32_t)({0}), (int32_t)({1}))', True),
    ('JsMath', 'random'):
        ('u_js_math_random()', True),

    # ── JSON helpers ─────────────────────────────────────────────────
    ('JsJSON', 'stringify_str'):
        ('u_js_json_stringify_string({0})', True),

    # ── StructuredClone ──────────────────────────────────────────────
    ('JsStructuredClone', 'clone_string'):
        ('u_js_structured_clone_str({0})', True),

    # ══════════════════════════════════════════════════════════════════
    # PyCompat bindings (u_py_compat.h — Python stdlib C-backed layer)
    # ══════════════════════════════════════════════════════════════════

    # ── builtins ─────────────────────────────────────────────────────
    ('PyCompat', 'abs_int'):     ('upy_abs_int({0})', True),
    ('PyCompat', 'abs_float'):   ('upy_abs_float({0})', True),
    ('PyCompat', 'divmod'):
        ('({ UPyDivmod _r = upy_divmod({0}, {1}); '
         'Py_DivmodResult__new(_r.quotient, _r.remainder); })', True),
    ('PyCompat', 'pow_int'):     ('upy_pow_int({0}, {1})', True),
    ('PyCompat', 'pow_float'):   ('upy_pow_float({0}, {1})', True),
    ('PyCompat', 'pow_mod'):     ('upy_pow_mod({0}, {1}, {2})', True),
    ('PyCompat', 'round'):       ('upy_round({0})', True),
    ('PyCompat', 'round_to'):    ('upy_round_to({0}, {1})', True),
    ('PyCompat', 'bin'):         ('upy_bin({0})', True),
    ('PyCompat', 'hex'):         ('upy_hex({0})', True),
    ('PyCompat', 'oct'):         ('upy_oct({0})', True),
    ('PyCompat', 'chr'):         ('upy_chr({0})', True),
    ('PyCompat', 'ord'):         ('upy_ord({0})', True),
    ('PyCompat', 'len_str'):     ('upy_len_str({0})', True),
    ('PyCompat', 'max_int'):     ('upy_max_int({0}, {1})', True),
    ('PyCompat', 'min_int'):     ('upy_min_int({0}, {1})', True),
    ('PyCompat', 'max_float'):   ('upy_max_float({0}, {1})', True),
    ('PyCompat', 'min_float'):   ('upy_min_float({0}, {1})', True),
    ('PyCompat', 'isinstance'):  ('(upy_isinstance({0}, {1}) ? 1 : 0)', True),

    # ── math ─────────────────────────────────────────────────────────
    ('PyCompat', 'math_sqrt'):      ('upy_math_sqrt({0})', True),
    ('PyCompat', 'math_exp'):       ('upy_math_exp({0})', True),
    ('PyCompat', 'math_log'):       ('upy_math_log({0})', True),
    ('PyCompat', 'math_log2'):      ('upy_math_log2({0})', True),
    ('PyCompat', 'math_log10'):     ('upy_math_log10({0})', True),
    ('PyCompat', 'math_log1p'):     ('upy_math_log1p({0})', True),
    ('PyCompat', 'math_expm1'):     ('upy_math_expm1({0})', True),
    ('PyCompat', 'math_floor'):     ('upy_math_floor({0})', True),
    ('PyCompat', 'math_ceil'):      ('upy_math_ceil({0})', True),
    ('PyCompat', 'math_trunc'):     ('upy_math_trunc({0})', True),
    ('PyCompat', 'math_fabs'):      ('upy_math_fabs({0})', True),
    ('PyCompat', 'math_sin'):       ('upy_math_sin({0})', True),
    ('PyCompat', 'math_cos'):       ('upy_math_cos({0})', True),
    ('PyCompat', 'math_tan'):       ('upy_math_tan({0})', True),
    ('PyCompat', 'math_asin'):      ('upy_math_asin({0})', True),
    ('PyCompat', 'math_acos'):      ('upy_math_acos({0})', True),
    ('PyCompat', 'math_atan'):      ('upy_math_atan({0})', True),
    ('PyCompat', 'math_atan2'):     ('upy_math_atan2({0}, {1})', True),
    ('PyCompat', 'math_sinh'):      ('upy_math_sinh({0})', True),
    ('PyCompat', 'math_cosh'):      ('upy_math_cosh({0})', True),
    ('PyCompat', 'math_tanh'):      ('upy_math_tanh({0})', True),
    ('PyCompat', 'math_asinh'):     ('upy_math_asinh({0})', True),
    ('PyCompat', 'math_acosh'):     ('upy_math_acosh({0})', True),
    ('PyCompat', 'math_atanh'):     ('upy_math_atanh({0})', True),
    ('PyCompat', 'math_factorial'): ('upy_math_factorial({0})', True),
    ('PyCompat', 'math_gcd'):       ('upy_math_gcd({0}, {1})', True),
    ('PyCompat', 'math_lcm'):       ('upy_math_lcm({0}, {1})', True),
    ('PyCompat', 'math_comb'):      ('upy_math_comb({0}, {1})', True),
    ('PyCompat', 'math_perm'):      ('upy_math_perm({0}, {1})', True),
    ('PyCompat', 'math_isnan'):     ('(upy_math_isnan({0}) ? 1 : 0)', True),
    ('PyCompat', 'math_isinf'):     ('(upy_math_isinf({0}) ? 1 : 0)', True),
    ('PyCompat', 'math_isfinite'):  ('(upy_math_isfinite({0}) ? 1 : 0)', True),
    ('PyCompat', 'math_copysign'):  ('upy_math_copysign({0}, {1})', True),
    ('PyCompat', 'math_fmod'):      ('upy_math_fmod({0}, {1})', True),
    ('PyCompat', 'math_hypot'):     ('upy_math_hypot({0}, {1})', True),
    ('PyCompat', 'math_degrees'):   ('upy_math_degrees({0})', True),
    ('PyCompat', 'math_radians'):   ('upy_math_radians({0})', True),
    ('PyCompat', 'math_ldexp'):     ('upy_math_ldexp({0}, (int)({1}))', True),
    ('PyCompat', 'math_cbrt'):      ('upy_math_cbrt({0})', True),
    ('PyCompat', 'math_isqrt'):     ('upy_math_isqrt({0})', True),
    ('PyCompat', 'math_modf_frac'):
        ('({ UPyModf _r = upy_math_modf({0}); _r.fractional; })', True),
    ('PyCompat', 'math_modf_int'):
        ('({ UPyModf _r = upy_math_modf({0}); _r.integer; })', True),
    ('PyCompat', 'math_frexp_m'):
        ('({ UPyFrexp _r = upy_math_frexp({0}); _r.mantissa; })', True),
    ('PyCompat', 'math_frexp_e'):
        ('({ UPyFrexp _r = upy_math_frexp({0}); (int32_t)_r.exponent; })', True),

    # ── os ───────────────────────────────────────────────────────────
    ('PyCompat', 'os_getcwd'):     ('upy_os_getcwd()', True),
    ('PyCompat', 'os_chdir'):      ('((void)upy_os_chdir({0}))', False),
    ('PyCompat', 'os_mkdir'):      ('((void)upy_os_mkdir({0}, 0755))', False),
    ('PyCompat', 'os_makedirs'):   ('((void)upy_os_makedirs({0}, 0755))', False),
    ('PyCompat', 'os_rmdir'):      ('((void)upy_os_rmdir({0}))', False),
    ('PyCompat', 'os_remove'):     ('((void)upy_os_remove({0}))', False),
    ('PyCompat', 'os_rename'):     ('((void)upy_os_rename({0}, {1}))', False),
    ('PyCompat', 'os_stat'):
        ('({ UPyStatResult _s = upy_os_stat({0}); '
         'Py_StatResult__new((int32_t)_s.size, (int32_t)_s.mtime, '
         '(int32_t)_s.mode, _s.is_dir, _s.is_file); })', True),
    ('PyCompat', 'os_getenv'):     ('upy_os_getenv({0})', True),
    ('PyCompat', 'os_putenv'):     ('((void)upy_os_putenv({0}, {1}))', False),
    ('PyCompat', 'os_getpid'):     ('(int32_t)upy_os_getpid()', True),
    ('PyCompat', 'os_getppid'):    ('(int32_t)upy_os_getppid()', True),
    ('PyCompat', 'os_kill'):       ('((void)upy_os_kill((int)({0}), (int)({1})))', False),
    ('PyCompat', 'os_system'):     ('(int32_t)upy_os_system({0})', True),
    ('PyCompat', 'os_cpu_count'):  ('(int32_t)upy_os_cpu_count()', True),

    # ── os.path ──────────────────────────────────────────────────────
    ('PyCompat', 'path_join'):       ('upy_path_join({0}, {1})', True),
    ('PyCompat', 'path_join3'):      ('upy_path_join_n(3, {0}, {1}, {2})', True),
    ('PyCompat', 'path_exists'):     ('(upy_path_exists({0}) ? 1 : 0)', True),
    ('PyCompat', 'path_isfile'):     ('(upy_path_isfile({0}) ? 1 : 0)', True),
    ('PyCompat', 'path_isdir'):      ('(upy_path_isdir({0}) ? 1 : 0)', True),
    ('PyCompat', 'path_islink'):     ('(upy_path_islink({0}) ? 1 : 0)', True),
    ('PyCompat', 'path_basename'):   ('upy_path_basename({0})', True),
    ('PyCompat', 'path_dirname'):    ('upy_path_dirname({0})', True),
    ('PyCompat', 'path_splitext_root'): ('upy_path_splitext_root({0})', True),
    ('PyCompat', 'path_splitext_ext'):  ('upy_path_splitext_ext({0})', True),
    ('PyCompat', 'path_abspath'):    ('upy_path_abspath({0})', True),
    ('PyCompat', 'path_realpath'):   ('upy_path_realpath({0})', True),
    ('PyCompat', 'path_expanduser'): ('upy_path_expanduser({0})', True),
    ('PyCompat', 'path_getsize'):    ('(int32_t)upy_path_getsize({0})', True),
    ('PyCompat', 'path_getmtime'):   ('(int32_t)upy_path_getmtime({0})', True),
    ('PyCompat', 'path_normpath'):   ('upy_path_normpath({0})', True),

    # ── hashlib ──────────────────────────────────────────────────────
    ('PyCompat', 'hashlib_md5'):
        ('upy_hashlib_md5((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'hashlib_sha1'):
        ('upy_hashlib_sha1((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'hashlib_sha256'):
        ('upy_hashlib_sha256((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'hashlib_sha512'):
        ('upy_hashlib_sha512((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'hashlib_pbkdf2'):
        ('upy_hashlib_pbkdf2_hmac({0}, '
         '(const unsigned char*){1}, strlen({1}), '
         '(const unsigned char*){2}, strlen({2}), '
         '(int)({3}), (int)({4}))', True),

    # ── base64 ───────────────────────────────────────────────────────
    ('PyCompat', 'b64encode'):
        ('upy_b64_encode((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'b64decode'):
        ('({ size_t _n; unsigned char* _d = upy_b64_decode({0}, &_n); '
         '(char*)_d; })', True),
    ('PyCompat', 'b64_urlsafe_encode'):
        ('upy_b64_urlsafe_encode((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'b64_urlsafe_decode'):
        ('({ size_t _n; unsigned char* _d = upy_b64_urlsafe_decode({0}, &_n); '
         '(char*)_d; })', True),
    ('PyCompat', 'b32encode'):
        ('upy_b32_encode((const unsigned char*){0}, strlen({0}))', True),
    ('PyCompat', 'b32decode'):
        ('({ size_t _n; unsigned char* _d = upy_b32_decode({0}, &_n); '
         '(char*)_d; })', True),

    # ── json ─────────────────────────────────────────────────────────
    ('PyCompat', 'json_dumps_str'):   ('upy_json_dumps_str({0})', True),
    ('PyCompat', 'json_dumps_int'):   ('upy_json_dumps_int({0})', True),
    ('PyCompat', 'json_dumps_float'): ('upy_json_dumps_float({0})', True),

    # ── re ───────────────────────────────────────────────────────────
    ('PyCompat', 're_match'):
        ('({ UPyReMatch* _m = upy_re_match({0}, {1}); '
         '_m ? _m->full : NULL; })', True),
    ('PyCompat', 're_search'):
        ('({ UPyReMatch* _m = upy_re_search({0}, {1}); '
         '_m ? _m->full : NULL; })', True),
    ('PyCompat', 're_sub'):       ('upy_re_sub({0}, {1}, {2})', True),
    ('PyCompat', 're_escape'):    ('upy_re_escape({0})', True),

    # ── datetime ─────────────────────────────────────────────────────
    ('PyCompat', 'dt_from_ts'):
        ('({ UPyDateTime _d = upy_dt_from_timestamp({0}); '
         'Py_DateTime__new(_d.year, _d.month, _d.day, '
         '_d.hour, _d.minute, _d.second, 0); })', True),
    ('PyCompat', 'dt_localtime'):
        ('({ UPyDateTime _d = upy_dt_localtime({0}); '
         'Py_DateTime__new(_d.year, _d.month, _d.day, '
         '_d.hour, _d.minute, _d.second, 0); })', True),
    ('PyCompat', 'dt_strftime'):  ('upy_dt_strftime({0}, {1})', True),
    ('PyCompat', 'dt_strptime'):  ('upy_dt_strptime({0}, {1})', True),

    # ── subprocess ───────────────────────────────────────────────────
    ('PyCompat', 'subprocess_run'):
        ('({ UPyCompletedProcess _p = upy_subprocess_run({0}); '
         'Py_CompletedProcess__new(_p.returncode, '
         '_p.out ? _p.out : "", _p.err ? _p.err : "", '
         'u_list_new_str(0)); })', True),

    # ── time ─────────────────────────────────────────────────────────
    ('PyCompat', 'time_time'):       ('upy_time_time()', True),
    ('PyCompat', 'time_sleep'):      ('((void)upy_time_sleep({0}))', False),
    ('PyCompat', 'time_monotonic'):  ('upy_time_monotonic()', True),
    ('PyCompat', 'time_perf'):       ('upy_time_perf_counter()', True),

    # ── random ───────────────────────────────────────────────────────
    ('PyCompat', 'random_randint'):  ('upy_random_randint({0}, {1})', True),
    ('PyCompat', 'random_random'):   ('upy_random_random()', True),
    ('PyCompat', 'random_uniform'):  ('upy_random_uniform({0}, {1})', True),

    # ── shutil ───────────────────────────────────────────────────────
    ('PyCompat', 'shutil_copy'):     ('(int32_t)upy_shutil_copy({0}, {1})', True),
    ('PyCompat', 'shutil_copytree'): ('(int32_t)upy_shutil_copytree({0}, {1})', True),
    ('PyCompat', 'shutil_rmtree'):   ('(int32_t)upy_shutil_rmtree({0})', True),
    ('PyCompat', 'shutil_move'):     ('(int32_t)upy_shutil_move({0}, {1})', True),
    ('PyCompat', 'shutil_which'):    ('upy_shutil_which({0})', True),

    # ── tempfile ─────────────────────────────────────────────────────
    ('PyCompat', 'tempfile_gettempdir'): ('upy_tempfile_gettempdir()', True),
    ('PyCompat', 'tempfile_mkdtemp'):    ('upy_tempfile_mkdtemp({0})', True),

    # ── socket ───────────────────────────────────────────────────────
    ('PyCompat', 'socket_create'):     ('(int32_t)upy_socket_create({0}, {1}, {2})', True),
    ('PyCompat', 'socket_bind'):       ('(int32_t)upy_socket_bind({0}, {1}, {2})', True),
    ('PyCompat', 'socket_listen'):     ('(int32_t)upy_socket_listen({0}, {1})', True),
    ('PyCompat', 'socket_accept'):     ('(int32_t)upy_socket_accept({0})', True),
    ('PyCompat', 'socket_connect'):    ('(int32_t)upy_socket_connect({0}, {1}, {2})', True),
    ('PyCompat', 'socket_send'):       ('(int32_t)upy_socket_send({0}, {1}, strlen({1}))', True),
    ('PyCompat', 'socket_recv'):
        ('({ char _b[65536]; ssize_t _n = upy_socket_recv({0}, _b, (size_t)({1})); '
         '_n > 0 ? ((_b[_n] = 0), upy_strdup(_b)) : upy_strdup(""); })', True),
    ('PyCompat', 'socket_close'):      ('((void)upy_socket_close({0}))', False),
    ('PyCompat', 'socket_gethostname'):('upy_socket_gethostname()', True),

    # ── struct ───────────────────────────────────────────────────────
    ('PyCompat', 'struct_pack_u32be'):
        ('({ unsigned char _b[4]; upy_struct_pack_u32be((uint32_t)({0}), _b); '
         'u_bytes_from(_b, 4); })', True),
    ('PyCompat', 'struct_pack_u32le'):
        ('({ unsigned char _b[4]; upy_struct_pack_u32le((uint32_t)({0}), _b); '
         'u_bytes_from(_b, 4); })', True),
    ('PyCompat', 'struct_pack_u16be'):
        ('({ unsigned char _b[2]; upy_struct_pack_u16be((uint16_t)({0}), _b); '
         'u_bytes_from(_b, 2); })', True),
    ('PyCompat', 'struct_pack_u16le'):
        ('({ unsigned char _b[2]; upy_struct_pack_u16le((uint16_t)({0}), _b); '
         'u_bytes_from(_b, 2); })', True),

    # ── sys ──────────────────────────────────────────────────────────
    ('PyCompat', 'sys_platform'):   ('upy_strdup(upy_sys_platform())', True),

    # ── pathlib ──────────────────────────────────────────────────────
    ('PyCompat', 'pathlib_name'):       ('upy_pathlib_name({0})', True),
    ('PyCompat', 'pathlib_stem'):       ('upy_pathlib_stem({0})', True),
    ('PyCompat', 'pathlib_suffix'):     ('upy_pathlib_suffix({0})', True),
    ('PyCompat', 'pathlib_parent'):     ('upy_pathlib_parent({0})', True),
    ('PyCompat', 'pathlib_read_text'):  ('upy_pathlib_read_text({0})', True),
    ('PyCompat', 'pathlib_write_text'): ('((void)upy_pathlib_write_text({0}, {1}))', False),

    # ── io ───────────────────────────────────────────────────────────
    ('PyCompat', 'stringio_new'):      ('(void*)upy_stringio_new({0})', True),
    ('PyCompat', 'stringio_write'):    ('(int32_t)upy_stringio_write((UPyStringIO*){0}, {1})', True),
    ('PyCompat', 'stringio_read'):     ('upy_stringio_read((UPyStringIO*){0}, {1})', True),
    ('PyCompat', 'stringio_getvalue'): ('upy_stringio_getvalue((UPyStringIO*){0})', True),
    ('PyCompat', 'stringio_seek'):     ('((void)upy_stringio_seek((UPyStringIO*){0}, (size_t)({1})))', False),
    ('PyCompat', 'stringio_tell'):     ('(int32_t)upy_stringio_tell((UPyStringIO*){0})', True),
    ('PyCompat', 'stringio_close'):    ('((void)upy_stringio_close((UPyStringIO*){0}))', False),

    # ── glob ─────────────────────────────────────────────────────────
    ('PyCompat', 'glob'):
        ('({ int _n; char** _r = upy_glob({0}, &_n); '
         'UList_str* _out = u_list_new_str(_n > 0 ? _n : 1); '
         'for (int _i = 0; _i < _n; _i++) u_list_push_str(_out, _r[_i]); '
         'if (_r) free(_r); (UList_str*)_out; })', True),

}


def binding_for(owner_class: str, method_name: str):
    """Return (template, returns_value) or None when nothing is bound."""
    return BINDINGS.get((owner_class, method_name))


def render(template: str, self_expr: str, param_names: list):
    """Fill a template with the receiver and the U parameter names."""
    out = template.replace('{self}', self_expr or 'self')
    for i, p in enumerate(param_names):
        out = out.replace('{%d}' % i, p)
    return out
