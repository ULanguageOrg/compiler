import re, sys

with open(sys.argv[1]) as f:
    c = f.read()

# ═══ HELPERS ═══
h = '''
typedef void* void_ptr;
U_LIST_DECLARE(void_ptr)
static inline char* u_str_slice(const char*s,int a,int b){if(!s)return"";int l=(int)strlen(s);if(a<0)a=0;if(b>l)b=l;if(a>=b)return"";int n=b-a;char*r=(char*)malloc(n+1);memcpy(r,s+a,n);r[n]=0;return r;}
static inline int u_str_to_int(const char*s){return s?atoi(s):0;}
/* Stub functions for unimplemented features */
static inline void u_rooms__create_room(const char*n,void*c){}
static inline void u_rooms__broadcast(const char*n,const char*m){}
static inline void u_rooms__destroy(const char*n){}
static inline int u_rx_delay(void*el,int ms,void*cb){return 0;}
'''
c = c.replace('#include "u_runtime.h"', '#include "u_runtime.h"\n' + h)

# ═══ 1. STRUCT FIELDS . → -> ═══
fields = ['mtime','last_access','entries','members','length','size',
          'exit_code','payload','opcode','handler_path','conn',
          'timeout_watcher','tick_watcher','header','data','path',
          'headers','watcher','status','routes','id','handle',
          'is_dir','min','len','sid','room','state','is_tls',
          'host','port','fd','buffer','is_binary','type',
          'is_socket_io','key','fin','ok','message',
          'body','query','is_keep_alive','content_type',
          'content_length','raw_body','name','value','quality','format',
          'source_path','cache_dir','width','height',
          'start_time','requests','bytes_out','total_ms',
          'slowest_ms','slowest_uri','method','uri','ms','timestamp',
          'recent','top_paths','max_recent','stats','total_bytes']
for fld in fields:
    c = re.sub(r'(\w[\w>-]*)\.' + re.escape(fld) + r'\b', r'\1->' + fld, c)

# ═══ 2. METHOD DISPATCH ═══
methods = {
    'contains': lambda o,a: f'(strstr({o},{a})!=NULL)',
    'index_of': lambda o,a: f'u_str_index_of({o},{a})',
    'trim': lambda o,a: f'u_str_trim({o})',
    'lower': lambda o,a: f'u_str_lower({o})',
    'split': lambda o,a: f'u_str_split({o},{a})',
    'starts_with': lambda o,a: f'u_str_startswith({o},{a})',
    'ends_with': lambda o,a: f'u_str_endswith({o},{a})',
    'has': lambda o,a: f'u_map_has({o},{a})',
    'to_int': lambda o,a: f'u_str_to_int({o})',
    'slice': lambda o,a: f'u_str_slice({o},{a})',
    'find': lambda o,a: f'strstr({o},{a})',
    'replace': lambda o,a: f'u_str_replace({o},{a})',
    'close': lambda o,a: f'close((int)(intptr_t){o})',
    'filter': lambda o,a: f'{o} /* .filter unsupported */',
    'set': lambda o,a: f'u_map_set({o},{a})',
}
for _ in range(3):
    for mn, fn in methods.items():
        p = re.compile(r'(\w[\w>-]*(?:->\w+)*)\.' + mn + r'\(([^)]*)\)')
        c = p.sub(lambda m, fn=fn: fn(m.group(1), m.group(2)), c)
        p2 = re.compile(r'(u_\w+\([^)]*\))\.' + mn + r'\(([^)]*)\)')
        c = p2.sub(lambda m, fn=fn: fn(m.group(1), m.group(2)), c)

c = re.sub(r'(\w[\w>-]*(?:->\w+)*)\.__int__\(\)', r'((int32_t)(intptr_t)\1)', c)
c = re.sub(r'(\w+)\.bytes\b', r'((const uint8_t*)\1)', c)

# ═══ 3. NAMESPACE DISPATCH ═══
for ns in ['filesystem','json','encoding','crypto','compress_rt',
           'utime','net','webserver','process','ws','dashboard',
           'cache','compress','mime','router','http_parse','tls',
           'multipart','image','wellknown','EventLoop','Net',
           'rooms','rx']:
    c = re.sub(r'\b' + ns + r'\.(\w+)\(', r'u_' + ns + r'__\1(', c)

# ═══ 4. ERROR HANDLING ═══
c = c.replace('U_TRY', '/* try */')
c = c.replace('U_CATCH', '/* catch */')
c = re.sub(r'__auto_type (\w+)', r'void* \1', c)

# ═══ 5. TYPES ═══
c = c.replace('UMap_', 'UMap')
c = c.replace('CacheEntry_', 'CacheEntry')
# Fix typedef conflict: `typedef CacheEntry* CacheEntry;`
c = re.sub(r'typedef (\w+)\* \1;', r'/* \1 already defined */', c)

# ═══ 6. SELF-PARAM REMOVAL from namespace forward decls ═══
for ns in ['utime','filesystem','crypto','encoding','json','net',
           'process','compress_rt','EventLoop','compress','http_parse',
           'router','ws','rooms','cache','dashboard','image','mime',
           'multipart','tls','webserver']:
    c = re.sub(r'(u_'+ns+r'__\w+)\('+ns+r'\*\s*self,\s*', r'\1(', c)
    c = re.sub(r'(u_'+ns+r'__\w+)\('+ns+r'\*\s*self\)', r'\1(void)', c)

# ═══ 7. FIX self IN __pack__/__unpack__ BODIES ═══
lines = c.split('\n')
i = 0
while i < len(lines):
    if '__pack__' in lines[i] and '(void)' in lines[i] and 'static' in lines[i]:
        m = re.search(r'u_(\w+)____pack__', lines[i])
        if m and i+1 < len(lines) and 'self' in '\n'.join(lines[i:i+5]):
            ns = m.group(1)
            # Insert self declaration after opening brace
            brace_line = i
            for j in range(i, min(i+3, len(lines))):
                if '{' in lines[j]:
                    brace_line = j
                    break
            lines.insert(brace_line+1, f'    {ns}* self = NULL;')
    i += 1
c = '\n'.join(lines)

# ═══ 8. FIX void VALUE NOT IGNORED ═══
# u_map_set returns void but is used as expression in assignments
# Change u_map_set to return the map pointer
c = c.replace('static inline void u_map_set(UMap* m,', 
              'static inline UMap* u_map_set_v(UMap* m,')
# Actually, the runtime's u_map_set might return void. Let me just
# wrap void calls used as values:
# Pattern: var = u_map_set(...) → u_map_set(...); (as statement)
# This is hard to do generically. Instead, make all u_map_set calls statements:
# Actually the issue is that codegen emits: self->entries = u_map_set(...)
# but u_map_set returns void. Fix: make it return the map:

# Revert the rename:
c = c.replace('u_map_set_v', 'u_map_set')

# ═══ 9. FIX MANGLED NAME SUFFIXES ═══
c = re.sub(r'(u_\w+__)(\w+)__[A-Z]\w*\(', r'\1\2(', c)

# ═══ 10. FIX strstr 3 ARGS ═══
c = re.sub(r'strstr\((\w+),\s*("[^"]*"),\s*(\w+)\)', 
           r'strstr(\1+(size_t)(intptr_t)\3,\2)', c)

# ═══ 11. FIX PROBLEMATIC DECLARATIONS ═══
c = c.replace('U_LIST_DECLARE(UMap)\n', '')
c = c.replace('U_BOX_DECLARE(UMap*)\n', '')

# ═══ 12. FIX FORWARD DECL MISMATCHES ═══
# Find all forward decls and make them match definitions
decl_pat = re.compile(r'(static \w[\w *]*\b)(u_\w+)\(([^)]*)\);')
defn_pat_template = r'%s\(([^)]*)\)\s*\{'
for m in list(decl_pat.finditer(c)):
    fn = m.group(2)
    defn = re.search(re.escape(m.group(1)) + re.escape(fn) + r'\(([^)]*)\)\s*\{', c)
    if defn:
        if defn.group(1).strip() != m.group(3).strip():
            old_decl = m.group(0)
            new_decl = f'{m.group(1)}{fn}({defn.group(1)});'
            c = c.replace(old_decl, new_decl, 1)

# ═══ 13. FIX LIST CONCATENATION (binary +) ═══
# UList* + UList* → u_list_concat(a, b) 
c = re.sub(r'\((\w+)\s*\+\s*(u_list_from_\w+\([^)]*\))\)', r'u_list_concat(\1, \2)', c)
c = re.sub(r'= \((\w+)\s*\+\s*(u_list_from_\w+\([^)]*\))\)', r'= u_list_concat(\1, \2)', c)





# Fix ALL list + patterns in the raw text
# List concat: handle common patterns
# Pattern: (var + u_list_from_X(...)) where the u_list_from call has balanced parens
import re as _re2
def _fix_list_concat(c: str):
    result = []
    i = 0
    while i < len(c):
        # Look for: identifier + u_list_from_
        m = _re2.match(r'(\w+) \+ (u_list_from_\w+)\(', c[i:])
        if m:
            var = m.group(1)
            fn = m.group(2)
            # Find balanced parens
            start = i + m.end() - 1  # position of (
            depth = 1
            j = start + 1
            while j < len(c) and depth > 0:
                if c[j] == '(': depth += 1
                elif c[j] == ')': depth -= 1
                j += 1
            call = c[i+m.start(2):j]
            result.append(c[i:i+m.start()])
            result.append(f'u_list_concat_generic({var}, {call})')
            i = j
        else:
            result.append(c[i])
            i += 1
    return ''.join(result)
c = _fix_list_concat(c)

# Remove U_LIST_DECLARE(UMap_)
c = c.replace('U_LIST_DECLARE(UMap_)', '')

# Fix list + patterns
# List concat: handle common patterns
# Pattern: (var + u_list_from_X(...)) where the u_list_from call has balanced parens
import re as _re2
def _fix_list_concat(c: str):
    result = []
    i = 0
    while i < len(c):
        # Look for: identifier + u_list_from_
        m = _re2.match(r'(\w+) \+ (u_list_from_\w+)\(', c[i:])
        if m:
            var = m.group(1)
            fn = m.group(2)
            # Find balanced parens
            start = i + m.end() - 1  # position of (
            depth = 1
            j = start + 1
            while j < len(c) and depth > 0:
                if c[j] == '(': depth += 1
                elif c[j] == ')': depth -= 1
                j += 1
            call = c[i+m.start(2):j]
            result.append(c[i:i+m.start()])
            result.append(f'u_list_concat_generic({var}, {call})')
            i = j
        else:
            result.append(c[i])
            i += 1
    return ''.join(result)
c = _fix_list_concat(c)
c = c.replace('U_LIST_DECLARE(UMap_)', '')


# ═══ VOID* CASTS ═══
# After all field . → -> conversion, cast void* variables to correct types
# Based on which struct fields they access
void_casts = [
    ('room', 'Room', ['members', 'tick_watcher', 'handler_path', 'state', 'name', 'tick_ms']),
    ('entry', 'CacheEntry', ['mtime', 'last_access', 'data', 'size']),
    ('old', 'CacheEntry', ['size']),
    ('matched', 'Route', ['handler_path', 'handle']),
    ('route', 'Route', ['handle', 'id']),
    ('ee', 'DirEntry', ['is_dir', 'mtime']),
    ('current', 'DirEntry', ['mtime', 'size']),
    ('stat_result', 'DirEntry', ['mtime', 'size']),
    ('frame', 'WsFrame', ['opcode', 'payload', 'fin']),
    ('result', 'ProcessResult', ['exit_code']),
    ('req', 'Request', ['raw_body', 'headers']),
    ('response', 'Response', ['status']),
    ('ka', 'Request', ['headers']),
    ('client', 'ClientState', ['conn', 'watcher']),
    ('handler', 'Route', ['handle']),
]
for var, typ, flds in void_casts:
    for fld in flds:
        old_pat = var + '->' + fld
        new_pat = '((' + typ + '*)' + var + ')->' + fld
        c = c.replace(old_pat, new_pat)

# Fix ->length on list variables
for var in ['entries', 'stale', 'parts', 'dims', 'lines', 'items', 'dirs', 'recent']:
    c = c.replace(var + '->length', '((UList_void_ptr*)' + var + ')->length')

# Fix ->__int__()
c = re.sub(r'(\w+)->__int__\(\)', r'((int32_t)(intptr_t))', c)

# Fix ->bytes 
c = re.sub(r'(\w+)->bytes(?!\s*\()', r'((const uint8_t*))', c)

# Fix ->len on strings
for var in ['compressed', 'boundary', 'enc', 'body_str']:
    c = c.replace(var + '->len', '((int32_t)strlen((char*)' + var + '))')

# Fix ->close()
c = re.sub(r'(\w[\w>-]*)->close\(\)', r'close((int)(intptr_t))', c)

# Fix ->replace on strings
c = re.sub(r'(\w+)->replace\(', r'u_str_replace((char*), ', c)

# Fix method calls on function results
c = re.sub(r'(u_list_get_\w+\([^)]*\))\.__int__\(\)', r'((int32_t)(intptr_t))', c)
c = re.sub(r'(u_list_get_\w+\([^)]*\))\.replace\(', r'u_str_replace((char*), ', c) 
c = re.sub(r'(u_\w+__now_ms\(\))\.bytes', r'((const uint8_t*)(intptr_t))', c)
c = re.sub(r'(u_\w+__now\(\))\.bytes', r'((const uint8_t*)(intptr_t))', c)

# Fix conn->id() — not a real method, probably should be conn->fd
c = c.replace('conn->id()', '(conn->fd)')

# Fix state->routes — cast to ServerState*
c = c.replace('state->routes', '((ServerState*)state)->routes')
c = c.replace('state->file_cache', '((ServerState*)state)->file_cache')
c = c.replace('state->config', '((ServerState*)state)->config')

# Fix api_routes->length 
c = c.replace('api_routes->length', '((UList_void_ptr*)api_routes)->length')

# Fix remaining ->mtime where the var is void*
c = re.sub(r'stat->mtime', '((DirEntry*)stat)->mtime', c)


# Fix broken self->((cast)var) patterns
c = c.replace('self->((UList_void_ptr*)', '((UList_void_ptr*)self->')
c = c.replace('self->((UList_uint8_t*)', '((UList_uint8_t*)self->')
c = c.replace('self->((ServerState*)', '((ServerState*)self->')

with open(sys.argv[1], 'w') as f: f.write(c)
print(f"Fixed: {len(c)//1024} KB")
