
#include <dirent.h>
#include <sys/wait.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdarg.h>
/* Forward declarations for functions used before they're defined */
static inline UTree* u_tree_none(void);
static char* u_tree_to_str(UTree* t);
static inline void _utree_set_raw(UTree* o, const char* k, UTree* v);
static inline UTree* _utree_get_raw(UTree* o, const char* k);
static UTree* _typed_attrs;  /* forward decl — defined below */

/* Polymorphic map_get — handles UTree (string/list/node) where UMapRc is expected */
static inline UTree* _u_poly_tree_get(void* o, const char* k); /* forward decl */
static inline void* _u_poly_map_get(void* m, const char* key) {
    if (!m) return NULL;
    /* Empty string check — first byte 0 means empty string, can't read 4 bytes */
    if (*(unsigned char*)m == 0) return NULL;
    /* Check if m is a typed struct (type_id > 7) — redirect to tree_get.
       URcHeader's type_id is the first int32_t; UTree's kind is 0-7.
       Values 8+ indicate a typed struct, not a UTree/UMap. */
    /* URcHeader: { int32_t refcount; int32_t type_id; } — type_id at offset 4 */
    { int32_t _tid = ((int32_t*)m)[1]; if (_tid > 7 && _tid < 1000) return _u_poly_tree_get(m, key); }
    /* Handle key as small integer (from codegen: src[idx] where idx is int) */
    if ((intptr_t)key > 0 && (intptr_t)key < 0x10000) {
        int idx = (int)(intptr_t)key - 1; /* 1-based to 0-based */
        UTree* _t2 = (UTree*)m;
        if (_t2->kind == U_TREE_STR || _t2->kind == U_TREE_LIST || _t2->kind == U_TREE_NODE ||
            _t2->kind == U_TREE_NONE || _t2->kind == U_TREE_INT) {
            if (_t2->kind == U_TREE_STR && _t2->as.s) {
                if (idx >= 0 && idx < (int)strlen(_t2->as.s)) {
                    char _ch[2] = {_t2->as.s[idx], 0};
                    return u_tree_str(_ch);
                }
                return NULL;
            }
            if (_t2->kind == U_TREE_LIST) {
                if (idx >= 0 && idx < _t2->as.list.len) return _t2->as.list.items[idx];
                return NULL;
            }
        }
        /* Check if m is a plain char* string BEFORE the UList heuristic.
           A string starts with printable ASCII; UList/UMap start with refcount. */
        {
            const unsigned char* _sp = (const unsigned char*)m;
            if (_sp[0] >= 9 && _sp[0] < 128) {
                /* Raw char* string — index by character */
                const char* _str = (const char*)m;
                if (idx >= 0 && idx < (int)strlen(_str)) {
                    char _ch[2] = {_str[idx], 0};
                    return u_tree_str(_ch);
                }
                return NULL;
            }
        }
        /* Check if this is a UList (runtime list with stride heuristic) */
        {
            typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _ULL2;
            _ULL2* _ul = (_ULL2*)m;
            if (_ul->stride > 0 && _ul->stride <= 64 && _ul->count >= 0 && _ul->init_elems > 0) {
                /* It's a UList — access element by index */
                if (idx >= 0 && idx < _ul->count) {
                    UListGeneric* _lg = (UListGeneric*)m;
                    return *(void**)ulist_get_ptr(&_lg->_slab, idx);
                }
                return NULL;
            }
        }
        /* Raw char* string */
        const char* _str = (const char*)m;
        const unsigned char* _probe = (const unsigned char*)m;
        if (_probe[0] >= 9 && _probe[0] < 128) {
            if (idx >= 0 && idx < (int)strlen(_str)) {
                char _ch[2] = {_str[idx], 0};
                return u_tree_str(_ch);
            }
        }
        return NULL;
    }
    if (!key) return NULL;
    UTree* _t = (UTree*)m;
    /* Check for exact valid UTree kinds — not a range, because UMapRc's
       refcount=1 falls in the 0-7 range but isn't a valid UTree kind */
    if (_t->kind == U_TREE_STR || _t->kind == U_TREE_LIST || _t->kind == U_TREE_NODE ||
        _t->kind == U_TREE_NONE || _t->kind == U_TREE_INT) {
        if (_t->kind == U_TREE_NODE) return u_tree_get(_t, key);
        if (_t->kind == U_TREE_STR && _t->as.s) {
            int idx = atoi(key) - 1;
            if (idx >= 0 && idx < (int)strlen(_t->as.s)) {
                char _ch[2] = {_t->as.s[idx], 0};
                return u_tree_str(_ch);
            }
            return NULL;
        }
        if (_t->kind == U_TREE_LIST) {
            int idx = atoi(key) - 1;
            if (idx >= 0 && idx < _t->as.list.len) return _t->as.list.items[idx];
            return NULL;
        }
        return NULL;
    }
    /* Check if this is a raw char* string (not UTree, not UMapRc).
       UMapRc starts with an index pointer or NULL. A string starts with
       a printable ASCII character. Use a heuristic: if the first byte
       is a printable char (32-126), treat it as a string. */
    {
        const unsigned char* _probe = (const unsigned char*)m;
        if (_probe[0] >= 9 && _probe[0] < 128) {
            /* Likely a char* string — do character indexing */
            const char* _str = (const char*)m;
            int idx = atoi(key) - 1;
            if (idx >= 0 && idx < (int)strlen(_str)) {
                char _ch[2] = {_str[idx], 0};
                return u_tree_str(_ch);
            }
            return NULL;
        }
    }
    /* Typed struct field dispatch — structs store fields as C members, not map entries */
    {
        int32_t _tid2 = ((int32_t*)m)[1]; /* type_id at offset 4 in URcHeader */
        /* ModType (type_id=29): URcHeader(8) + _u_py_identity(8) + base(8) + mods(8) */
        if (_tid2 == 29) {
            typedef struct { uint64_t hdr; uint64_t id; char* base; void* mods; } _MT;
            _MT* _mt = (_MT*)m;
            if (strcmp(key, "base") == 0) return (void*)_mt->base;
            if (strcmp(key, "mods") == 0) return _mt->mods;
            return NULL;
        }
        /* FuncSig (type_id=25): URcHeader(8) + _u_py_identity(8) + decl(8) + name(8) + params(8) + trailing(8) + ret(8) + is_async(1+pad) + owner_class(8) + error_types(8) + parent_func(8) */
        if (_tid2 == 25) {
            typedef struct { uint64_t hdr; uint64_t id; void* decl; char* name; void* params; void* trailing; void* ret; uint64_t is_async_pad; char* owner_class; void* error_types; char* parent_func; } _FS;
            _FS* _fs = (_FS*)m;
            if (strcmp(key, "decl") == 0) return _fs->decl;
            if (strcmp(key, "name") == 0) return (void*)u_tree_str(_fs->name ? _fs->name : "");
            if (strcmp(key, "params") == 0) return _fs->params;
            if (strcmp(key, "trailing") == 0) return _fs->trailing;
            if (strcmp(key, "ret") == 0) return _fs->ret;
            if (strcmp(key, "is_async") == 0) return (void*)(intptr_t)(_fs->is_async_pad & 1);
            if (strcmp(key, "owner_class") == 0) return (void*)u_tree_str(_fs->owner_class ? _fs->owner_class : "");
            if (strcmp(key, "error_types") == 0) return _fs->error_types;
            if (strcmp(key, "parent_func") == 0) return (void*)u_tree_str(_fs->parent_func ? _fs->parent_func : "");
            return NULL;
        }
        /* Token (type_id=77): URcHeader(8) + _u_py_identity(8) + kind(8) + value(8) + line(4) + col(4) */
        if (_tid2 == 77) {
            typedef struct { uint64_t hdr; uint64_t id; char* kind; void* value; int32_t line; int32_t col; } _TK;
            _TK* _tk = (_TK*)m;
            if (strcmp(key, "kind") == 0) return (void*)u_tree_str(_tk->kind ? _tk->kind : "");
            if (strcmp(key, "value") == 0) return _tk->value;
            if (strcmp(key, "line") == 0) return (void*)(intptr_t)_tk->line;
            if (strcmp(key, "col") == 0) return (void*)(intptr_t)_tk->col;
            return NULL;
        }
    }
    return u_map_get((UMapRc*)m, key);
}
#define u_map_get(m, k) _u_poly_map_get((void*)(m), (k))

typedef UTree* UTree_ptr;

static inline const char* u_path_join(const char* a, const char* b, ...) { return u_str_concat(u_str_concat(a, "/"), b); }
static inline void* u_set_diff_generic(void* a, void* b) { (void)a; (void)b; return NULL; }

static inline int32_t _u_len_impl(void* p) {
    if (!p) return 0;
    /* UTree has `kind` as first 4 bytes (enum, 0-7). UList has `rc` (int32) as
       first 4 bytes, usually 1-5. Raw char* has first byte >= 9 (printable/ws).
       Read 1 byte to decide the fast path, avoiding 4-byte reads on short strings.
       But first byte 1-7 is ambiguous (UTree kind vs UList refcount). */
    unsigned char _fb = *(unsigned char*)p;
    if (_fb == 0) return 0; /* empty string — don't read 4 bytes */
    if (_fb >= 9 && _fb < 128) {
        /* Raw char* string */
        return (int32_t)strlen((const char*)p);
    }
    /* For first byte 0-8: could be UTree (kind 0-7) or UList/UMap (rc 1-5).
       UTree is 32 bytes (from calloc in u_tree_new). UList is larger.
       Try UTree first (read the full 4-byte kind), then fall back to UList. */
    UTree* t = (UTree*)p;
    if (t->kind >= 0 && t->kind <= 7) {
        switch (t->kind) {
            case U_TREE_LIST: return t->as.list.len;
            case U_TREE_NODE: return t->as.node.len;
            case U_TREE_STR:  return (int32_t)strlen(t->as.s ? t->as.s : "");
            case U_TREE_NONE: break; /* fall through to UList check */
            default:          break; /* includes U_TREE_BOOL (1) = same as rc=1 */
        }
    }
    /* Check UList (stride heuristic) */
    typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _UListLike;
    _UListLike* ul = (_UListLike*)p;
    if (ul->stride > 0 && ul->stride <= 64 && ul->count >= 0 && ul->init_elems > 0) {
        return ul->count;
    }
    return 0;
}
#define _u_len(p) _u_len_impl((void*)(p))

static inline void _u_setlen(void* p, int32_t n) {
    if (!p) return;
    typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _UListLike;
    _UListLike* ul = (_UListLike*)p;
    if (ul->stride > 0 && ul->stride <= 64 && ul->init_elems > 0) { ul->count = n; return; }
    UTree* t = (UTree*)p;
    if (t->kind >= U_TREE_NONE && t->kind <= U_TREE_NODE) { if (t->kind == U_TREE_LIST) t->as.list.len = n; return; }
    ul->count = n;
}

/* Files, TRANSPILED_MODE — declared in generated globals */

static inline void* _u_list_reverse(void* p) {
    if (!p) return NULL;
    UTree* t = (UTree*)p;
    if (t->kind == U_TREE_LIST) {
        int32_t len = t->as.list.len;
        UTree* out = u_tree_new(U_TREE_LIST);
        for (int32_t i = len - 1; i >= 0; i--) u_tree_push(out, t->as.list.items[i]);
        return out;
    }
    return p;
}

typedef UTree* ModType_;
typedef UTree* Identifier_;
typedef struct { UTree* value; } UBox_ModType_;
typedef UTree* R;

static inline bool _u_str_in_list(const char* needle, char** haystack, int32_t len) {
    if (!needle || !haystack) return false;
    for (int32_t i = 0; i < len; i++) if (haystack[i] && strcmp(needle, haystack[i]) == 0) return true;
    return false;
}

/* DEFAULT_POLICY, _json, os_environ, JSON, _REGISTRY — declared in generated globals */

static inline const char* _u_as_str(const void* p) {
    if (!p) return "";
    /* Read 1 byte first to avoid 4-byte overflow on short strings */
    unsigned char _fb = *(const unsigned char*)p;
    if (_fb == 0) return ""; /* empty string — don't read 4 bytes */
    if (_fb >= 9 && _fb < 128) return (const char*)p; /* raw char* string */
    const UTree* t = (const UTree*)p;
    if (t->kind == U_TREE_STR && t->as.s) return t->as.s;
    if (t->kind == U_TREE_INT) { static char _buf[24]; snprintf(_buf, 24, "%lld", (long long)t->as.i); return _buf; }
    return (const char*)p;
}

static inline bool _u_contains(void* collection, void* needle) {
    if (!collection) return false;
    /* Safe first-byte check: read 1 byte, not the full 4-byte kind enum.
       This avoids reading past the end of a short string literal. */
    unsigned char _fb = *(unsigned char*)collection;
    if (_fb == 0) return false; /* empty string contains nothing */
    if (_fb >= 9 && _fb < 128) {
        /* Likely a char* string (starts with printable/whitespace) */
        const char* ns = _u_as_str(needle);
        return ns && strstr((const char*)collection, ns) != NULL;
    }
    UTree* t = (UTree*)collection;
    if (t->kind == U_TREE_STR || t->kind == U_TREE_LIST || t->kind == U_TREE_NODE ||
        t->kind == U_TREE_NONE || t->kind == U_TREE_INT) {
        if (t->kind == U_TREE_STR && t->as.s) { const char* ns = _u_as_str(needle); return ns && strstr(t->as.s, ns) != NULL; }
        if (t->kind == U_TREE_LIST) return u_tree_contains(t, (UTree*)needle);
        if (t->kind == U_TREE_NODE) { const char* key = _u_as_str(needle); return key && u_tree_get(t, key) != NULL; }
        return false;
    }
    /* Check if collection is a raw char* string */
    {
        const unsigned char* _probe = (const unsigned char*)collection;
        if (_probe[0] >= 9 && _probe[0] < 128) {
            const char* ns = _u_as_str(needle);
            return ns && strstr((const char*)collection, ns) != NULL;
        }
    }
    if (needle && collection) {
        /* Check if collection is a UList (stride check from _u_len_impl) */
        typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _ULL;
        _ULL* _ul = (_ULL*)collection;
        if (_ul->stride > 0 && _ul->stride <= 64 && _ul->count >= 0 && _ul->init_elems > 0) {
            /* It's a UList — linear search */
            const char* _ns = _u_as_str(needle);
            if (!_ns) return false;
            /* Use ulist_get_ptr via the UListGeneric* path */
            UListGeneric* _lg = (UListGeneric*)collection;
            for (int32_t _ci = 0; _ci < _lg->_slab.count; _ci++) {
                void* _item = *(void**)ulist_get_ptr(&_lg->_slab, _ci);
                const char* _is = _u_as_str(_item);
                if (_is && strcmp(_is, _ns) == 0) return true;
            }
            return false;
        }
        /* Check if collection is a USet (keys/state/cap/count after header) */
        typedef struct { URcHeader h; void* k; void* s; int32_t cap; int32_t cnt; } _USP;
        _USP* _sp = (_USP*)collection;
        if (_sp->cap > 0 && (_sp->cap & (_sp->cap - 1)) == 0 && _sp->cnt >= 0 && _sp->cnt <= _sp->cap && _sp->s != NULL) {
            const char* _ns = _u_as_str(needle);
            if (!_ns) return false;
            uint32_t _si = U_HASH_STR_(_ns) & (uint32_t)(_sp->cap - 1);
            char** _skeys = (char**)_sp->k;
            uint8_t* _sstate = (uint8_t*)_sp->s;
            for (int32_t _probe = 0; _probe < _sp->cap; _probe++) {
                if (_sstate[_si] == 0) return false;
                if (_sstate[_si] == 1 && _skeys[_si] && strcmp(_skeys[_si], _ns) == 0) return true;
                _si = (_si + 1) & (uint32_t)(_sp->cap - 1);
            }
            return false;
        }
        /* Fallback: try as UMapRc */
        return u_map_has((UMapRc*)collection, (const char*)needle) != 0;
    }
    return false;
}

static char* u_str_trim(const char* s) {
    if (!s) return strdup("");
    while (*s && (*s == ' ' || *s == '\\t' || *s == '\\n' || *s == '\\r')) s++;
    size_t len = strlen(s);
    while (len > 0 && (s[len-1] == ' ' || s[len-1] == '\\t' || s[len-1] == '\\n' || s[len-1] == '\\r')) len--;
    char* r = (char*)malloc(len + 1); memcpy(r, s, len); r[len] = 0; return r;
}

/* u_str_isdigit: polymorphic — accepts const char* or UTree* (heap pointer > 127) */
static inline bool u_str_isdigit(const void* p) {
    if (!p) return false;
    const char* s = (const char*)p;
    /* If pointer looks like a heap address (> 127), extract string from UTree */
    if ((intptr_t)p > 127) { s = u_tree_as_str((UTree*)p); }
    if (!s || !s[0]) return false;
    for (; *s; s++) if (*s < '0' || *s > '9') return false;
    return true;
}
static inline bool u_str_isalpha(const char* s) { if (!s || !*s) return false; for (; *s; s++) if (!((*s >= 'a' && *s <= 'z') || (*s >= 'A' && *s <= 'Z') || *s == '_')) return false; return true; }
static inline bool u_str_isupper(const char* s) { if (!s || !*s) return false; return (*s >= 'A' && *s <= 'Z'); }

static inline UTree* u_map_entries(UMapRc* m) {
    if (!m) return u_tree_new(U_TREE_LIST);
    UTree* _entries_list = u_tree_new(U_TREE_LIST);
    UMAP_FOREACH(&m->map, _ek, _ev) {
        const char* _ekey = uval_as_str(_ek);
        UTree* _epair = u_tree_new(U_TREE_LIST);
        u_tree_push(_epair, u_tree_str(_ekey));
        u_tree_push(_epair, (UTree*)uval_as_ptr(_ev));
        u_tree_push(_entries_list, _epair);
    }
    return _entries_list;
}

static inline UTree* re_findall(const void* pat, const void* text) { (void)pat; (void)text; return u_tree_new(U_TREE_LIST); }
static inline char* re_sub(const void* pat, const void* repl, const void* text, ...) { (void)pat; (void)repl; return text ? strdup(_u_as_str(text)) : strdup(""); }
static inline UTree* re_compile(const char* pattern, ...) { (void)pattern; return u_tree_str(pattern); }
static inline UTree* re_finditer(const void* pat, const void* text, ...) { (void)pat; (void)text; return u_tree_new(U_TREE_LIST); }
static inline bool re_fullmatch(const char* pat, const char* text) { (void)pat; (void)text; return false; }

static inline char* os_path_join(const void* _a, const void* _b) {
    const char* a = _u_as_str(_a); const char* b = _u_as_str(_b);
    if (!a || !*a) return b ? strdup(b) : strdup("");
    if (!b || !*b) return strdup(a);
    size_t la = strlen(a);
    char* r = (char*)malloc(la + strlen(b) + 2);
    strcpy(r, a); if (a[la-1] != '/') strcat(r, "/"); strcat(r, b);
    return r;
}
static inline char* os_path_dirname(const void* _p) { const char* p = _u_as_str(_p); if (!p) return strdup("."); char* r = strdup(p); char* s = strrchr(r, '/'); if (s) { *s = 0; return r; } free(r); return strdup("."); }
static inline char* os_path_basename(const void* _p) { const char* p = _u_as_str(_p); if (!p) return strdup(""); const char* s = strrchr(p, '/'); return strdup(s ? s + 1 : p); }
static inline bool os_path_exists(const void* _p) { const char* p = _u_as_str(_p); struct stat _st; return p && stat(p, &_st) == 0; }
static inline bool os_path_isdir(const void* _p) { const char* p = _u_as_str(_p); struct stat _st; return p && stat(p, &_st) == 0 && S_ISDIR(_st.st_mode); }
static inline bool os_path_isfile(const void* _p) { const char* p = _u_as_str(_p); struct stat _st; return p && stat(p, &_st) == 0 && S_ISREG(_st.st_mode); }
static inline char* os_path_abspath(const void* _p) { const char* p = _u_as_str(_p); if (!p) return strdup("."); char buf[4096]; char* r = realpath(p, buf); return r ? strdup(r) : strdup(p); }
static inline char* os_path_realpath(const void* _p) { return os_path_abspath(_p); }
static inline char* os_path_normpath(const void* _p) { const char* p = _u_as_str(_p); return p ? strdup(p) : strdup("."); }
static inline void os_makedirs(const void* _p, ...) { const char* p = _u_as_str(_p); if (p) mkdir(p, 0755); }

static inline char* repr(UTree* v) { return u_tree_to_str(v); }
static inline int64_t id(void* p) { return (int64_t)(intptr_t)p; }
static inline UTree* vars(void* p) { return (UTree*)p; }
static inline UTree* base64_b64encode(const char* s) { (void)s; return u_tree_str(""); }
static inline UTree* bytearray() { return u_tree_none(); }
static inline UTree* ArgumentParser() { return u_tree_none(); }
/* Path_new: construct a path-like tree from a string */
static inline UTree* u_Path_new(const void* p) { return u_tree_str(_u_as_str(p)); }
static inline bool u_bool(intptr_t v) { return v != 0 && (void*)v != (void*)u_tree_none(); }
static inline char* find_project_root(const char* p) { (void)p; return NULL; }
/* Reflector stub removed — struct Reflector provides the type */

static inline char* u_Database_Query__join__Database_Relation(const void* sep_, ...) {
    const char* sep = _u_as_str(sep_);
    /* Variadic: takes (sep, items) or (sep, a, b, c, ...) — always use first vararg as items */
    va_list _ap; va_start(_ap, sep_); void* items = va_arg(_ap, void*); va_end(_ap);
    if (!items) return strdup("");
    int32_t len = _u_len(items);
    if (!len) return strdup("");
    char* result = strdup("");
    for (int32_t i = 0; i < len; i++) {
        /* Get element: try UTree list, then UList (runtime list), then NULL */
        void* elem = NULL;
        UTree* _t = (UTree*)items;
        if (_t->kind == U_TREE_LIST && i < _t->as.list.len) {
            elem = _t->as.list.items[i];
        } else {
            /* Try as UList — use the generic get_ptr */
            typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _ULL3;
            _ULL3* _ul = (_ULL3*)items;
            if (_ul->stride > 0 && _ul->stride <= 64 && _ul->count > 0 && _ul->init_elems > 0 && i < _ul->count) {
                UListGeneric* _lg = (UListGeneric*)items;
                elem = *(void**)ulist_get_ptr(&_lg->_slab, i);
            }
        }
        const char* s = elem ? u_tree_as_str((UTree*)elem) : "";
        if (!s) s = "";
        if (i > 0) { char* tmp = (char*)malloc(strlen(result)+strlen(sep)+strlen(s)+1); sprintf(tmp, "%s%s%s", result, sep, s); free(result); result = tmp; }
        else { free(result); result = strdup(s); }
    }
    return result;
}
static inline char* u_Database_Query__replace(const char* s, const char* old, const char* new_, ...) {
    if (!s || !old) return s ? strdup(s) : strdup("");
    size_t ol = strlen(old), nl = strlen(new_);
    const char* p = strstr(s, old); if (!p) return strdup(s);
    size_t before = p - s;
    char* r = (char*)malloc(strlen(s)-ol+nl+1); memcpy(r, s, before); memcpy(r+before, new_, nl); strcpy(r+before+nl, p+ol); return r;
}

/* u_rx_emit routes to real ExprCodegen__emit via function pointer (types not yet available here) */
typedef char* (*_rx_emit_fn)(void*, void*);
static _rx_emit_fn _u_rx_emit_impl = NULL;
static inline char* u_rx_emit(void* self, UTree* node) {
    if (_u_rx_emit_impl) return _u_rx_emit_impl(self, (void*)node);
    return strdup("/* u_rx_emit: not yet initialized */NULL");
}

/* ── Stubs for inner/local functions that u2c didn't prefix with u_ ── */
static int walk() { return 0; }
static int walk_infer() { return 0; }
static int is_pure_expr() { return 0; }
static int expr() { return 0; }
static int expr_in_range() { return 0; }
static int visit() { return 0; }
static int collect() { return 0; }
static int emit_one() { return 0; }
static int extract_vars() { return 0; }
static int extract_metadata() { return 0; }
static int metadata_to_c_section() { return 0; }
static int find_taint() { return 0; }
static int find_untrusted() { return 0; }
static int find_exits() { return 0; }
static int find_sql_literals() { return 0; }
static int find_select_all() { return 0; }
static int has_sql_keyword() { return 0; }
static int get_taint_sources() { return 0; }
static int get_receiver_root() { return 0; }
static int check_concat() { return 0; }
static int check_logs() { return 0; }
static int check_response() { return 0; }
static int check_returns() { return 0; }
static int check_sinks() { return 0; }
static int _collect_throws() { return 0; }
static int metadata_to_json() { return 0; }
static int metadata_summary() { return 0; }
static int _log() { return 0; }
static int next() { return 0; }
static int dfs() { return 0; }
static int find_calls() { return 0; }
static int strongconnect() { return 0; }

static inline void* Counter_new() { return NULL; }
/* RField, RType, UGen stubs removed — they collide with struct typedefs */
static inline char* os_path_splitext(const char* p) { (void)p; return ""; }
static inline char* os_getcwd() { static char _cwd[1024]; if(getcwd(_cwd,sizeof(_cwd))) return _cwd; return "."; }
static inline void* subprocess_run() { return NULL; }
static inline char* tempfile_mkdtemp() {
    static char tmpl[] = "/tmp/u_XXXXXX";
    char* d = mkdtemp(tmpl);
    return d ? d : "/tmp";
}
static inline void shutil_copy(const char* src, const char* dst) {
    if (!src || !dst) return;
    FILE* in = fopen(src, "rb"); if (!in) return;
    FILE* out = fopen(dst, "wb"); if (!out) { fclose(in); return; }
    char buf[8192]; size_t n;
    while ((n = fread(buf, 1, sizeof(buf), in)) > 0) fwrite(buf, 1, n, out);
    fclose(in); fclose(out);
}
static inline char* shutil_which(const char* cmd) {
    if (!cmd) return NULL;
    char check[1024];
    snprintf(check, sizeof(check), "which %s 2>/dev/null", cmd);
    FILE* fp = popen(check, "r");
    if (!fp) return NULL;
    static char path[1024];
    if (fgets(path, sizeof(path), fp)) { pclose(fp); char* nl = strchr(path, '\\n'); if (nl) *nl = 0; return path[0] ? path : NULL; }
    pclose(fp);
    return NULL;
}

/* Polymorphic u_tree_get — handles typed structs (AST nodes) with known fields.
   When the object has type_id > 0, it's a struct, not a UTree node.
   For AST nodes, common fields are: kind (base.kind for Node subclasses),
   line (base.line), col (base.col), value, name, body, params, etc.
   We use the Node base struct for kind/line/col since all AST nodes have it. */
static inline UTree* _u_poly_tree_get(void* o, const char* k) {
    if (!o || !k) return NULL;
    /* Check for empty or short raw string before any 4-byte read */
    unsigned char _fb0 = *(unsigned char*)o;
    if (_fb0 == 0) return NULL; /* empty string */
    if (_fb0 >= 9 && _fb0 < 128) {
        /* Raw string fast path — handle character indexing and "length" */
        const char* _str = (const char*)o;
        if (strcmp(k, "length") == 0) return (UTree*)(intptr_t)strlen(_str);
        int _idx = atoi(k);
        if (_idx > 0 && _idx <= (int)strlen(_str)) {
            char _ch[2] = {_str[_idx - 1], 0};
            return u_tree_str(_ch);
        }
        return NULL;
    }
    URcHeader* _h = (URcHeader*)o;
    if (_h->type_id > 0) {
        /* Dispatch to specific struct handlers first (Token has no vtable) */
        /* Token (type_id=77): header(8) + identity(8) + kind(8) + value(8) + line(4) + col(4) */
        if (_h->type_id == 77) {
            typedef struct { URcHeader h; uint64_t _id; char* kind; UTree* value; int32_t line; int32_t col; } _Tok;
            if (strcmp(k, "kind") == 0) return (UTree*)((_Tok*)o)->kind;
            if (strcmp(k, "value") == 0) return ((_Tok*)o)->value;
            if (strcmp(k, "line") == 0) return (UTree*)(intptr_t)((_Tok*)o)->line;
            if (strcmp(k, "col") == 0) return (UTree*)(intptr_t)((_Tok*)o)->col;
            return NULL;
        }
        /* FuncSig (type_id=25): header(8) + identity(8) + decl(8) + name(8) + params(8) + trailing(8) + ret(8) + is_async(1) + ... */
        if (_h->type_id == 25) {
            typedef struct { URcHeader h; uint64_t _id; void* decl; char* name; void* params; void* trailing; void* ret; bool is_async; char* owner_class; void* error_types; char* parent_func; } _FS;
            _FS* _fs = (_FS*)o;
            if (strcmp(k, "decl") == 0) return (UTree*)_fs->decl;
            if (strcmp(k, "name") == 0) return (UTree*)_fs->name;
            if (strcmp(k, "params") == 0) return (UTree*)_fs->params;
            if (strcmp(k, "ret") == 0) return (UTree*)_fs->ret;
            if (strcmp(k, "is_async") == 0) return (UTree*)(intptr_t)_fs->is_async;
            if (strcmp(k, "trailing") == 0) return (UTree*)_fs->trailing;
            if (strcmp(k, "owner_class") == 0) return (UTree*)_fs->owner_class;
            if (strcmp(k, "error_types") == 0) return (UTree*)_fs->error_types;
            if (strcmp(k, "mangled_name") == 0) return NULL; /* computed, not stored */
            return NULL;
        }
        /* For ALL typed structs except Token/FuncSig: check side table first,
           then fall through to UTree node lookup. Direct struct field access
           is unreliable due to _u_py_identity and embedded struct offsets. */
        if (_typed_attrs) {
            char _skey[80]; snprintf(_skey, sizeof(_skey), "%p.%s", o, k);
            UTree* _sv = _utree_get_raw(_typed_attrs, _skey);
            if (_sv) return _sv;
        }
        /* Fall through to UTree node lookup */
    }
    /* Safe first-byte check: read 1 byte to detect raw char* strings
       before reading the full 4-byte UTree kind enum (which would overflow
       a short string allocation). Printable/whitespace bytes (9-127) mean
       it's likely a string. UTree kind values are 0-7 so they don't trigger. */
    {
        unsigned char _fb = *(unsigned char*)o;
        if (_fb >= 9 && _fb < 128) {
            /* Raw string — handle character indexing and "length" */
            const char* _str = (const char*)o;
            if (strcmp(k, "length") == 0) return (UTree*)(intptr_t)strlen(_str);
            int _idx = atoi(k);
            if (_idx > 0 && _idx <= (int)strlen(_str)) {
                char _ch[2] = {_str[_idx - 1], 0};
                return u_tree_str(_ch);
            }
            return NULL;
        }
    }
    /* Now safe to read UTree kind (4 bytes) since first byte is 0-8 or >=128 */
    {
        UTree* _t = (UTree*)o;
        if (_t->kind <= 7) {
            /* It's a UTree — use the real u_tree_get for NODE kind */
            return u_tree_get(_t, k);
        }
    }
    /* Check if o is a UList (stride heuristic from _u_len_impl) */
    {
        typedef struct { int32_t rc; int32_t tid; void* sd; void* src; int32_t sc; int32_t scap; int32_t count; int32_t capacity; uint16_t stride; uint16_t init_elems; } _ULL2;
        _ULL2* _ul2 = (_ULL2*)o;
        if (_ul2->stride > 0 && _ul2->stride <= 64 && _ul2->count >= 0 && _ul2->init_elems > 0) {
            /* It's a UList — handle "length" and integer index keys */
            if (strcmp(k, "length") == 0) return (UTree*)(intptr_t)_ul2->count;
            /* Try numeric key */
            int _idx = atoi(k);
            if (_idx > 0 && _idx <= _ul2->count) {
                /* 1-based access */
                UListGeneric* _lg2 = (UListGeneric*)o;
                return *(UTree**)ulist_get_ptr(&_lg2->_slab, _idx - 1);
            }
            return NULL;
        }
    }
    return u_tree_get((UTree*)o, k);
}
#define u_tree_get(o, k) _u_poly_tree_get((void*)(o), (k))

/* UTree list accessor — 0-based (raw) indexing on UTree LIST kind */
static inline UTree* u_tree_list_get_0based(UTree* list, int32_t idx) {
    if (!list) return NULL;
    if (list->kind == U_TREE_LIST) {
        if (idx >= 0 && idx < list->as.list.len) return list->as.list.items[idx];
        return NULL;
    }
    return u_tree_get(list, u_int_to_str(idx + 1));
}

/* UTree list accessor — 1-based indexing on UTree LIST kind
   (u_list_get_void_ptr expects UList layout, not UTree) */
static inline UTree* u_tree_list_get_1based(UTree* list, int32_t idx) {
    if (!list) return NULL;
    if (list->kind == U_TREE_LIST) {
        int32_t real = idx - 1;
        if (real >= 0 && real < list->as.list.len) return list->as.list.items[real];
        return NULL;
    }
    /* Fallback: try as UTree node with string key */
    return u_tree_get(list, u_int_to_str(idx));
}

/* === u_tree_set override for typed structs ===
   Typed structs (Linter, etc.) have kind != U_TREE_NODE at offset 0,
   so the original u_tree_set silently does nothing. We store their
   dynamic attributes in a global side table keyed by "ptr.field". */
static UTree* _typed_attrs = NULL;

static inline void _utree_set_raw(UTree* o, const char* k, UTree* v) {
    if (!o) return;
    for (int32_t i = 0; i < o->as.node.len; i++)
        if (strcmp(o->as.node.keys[i], k) == 0) { o->as.node.vals[i] = v; return; }
    if (o->as.node.len == o->as.node.cap) {
        int32_t nc = o->as.node.cap ? o->as.node.cap * 2 : 4;
        char** nk = (char**)calloc(nc, sizeof(char*));
        UTree** nv = (UTree**)calloc(nc, sizeof(UTree*));
        if (o->as.node.cap > 0 && o->as.node.keys) {
            memcpy(nk, o->as.node.keys, sizeof(char*) * o->as.node.len);
            memcpy(nv, o->as.node.vals, sizeof(UTree*) * o->as.node.len);
            free(o->as.node.keys); free(o->as.node.vals);
        }
        o->as.node.keys = nk; o->as.node.vals = nv; o->as.node.cap = nc;
    }
    o->as.node.keys[o->as.node.len] = u_tree_strdup(k);
    o->as.node.vals[o->as.node.len] = v;
    o->as.node.len++;
}

static inline UTree* _utree_get_raw(UTree* o, const char* k) {
    if (!o) return NULL;
    for (int32_t i = 0; i < o->as.node.len; i++)
        if (strcmp(o->as.node.keys[i], k) == 0) return o->as.node.vals[i];
    return NULL;
}

static void _u_poly_tree_set(void* o, const char* k, UTree* v) {
    if (!o || !k) return;
    UTree* t = (UTree*)o;
    /* Plain UTree NODE — use inline storage directly */
    if (t->kind == U_TREE_NODE) { _utree_set_raw(t, k, v); return; }
    /* Typed struct (kind != U_TREE_NODE) — use side table */
    if (!_typed_attrs) {
        _typed_attrs = (UTree*)calloc(1, sizeof(UTree));
        _typed_attrs->kind = U_TREE_NODE;
    }
    char key[80]; snprintf(key, sizeof(key), "%p.%s", o, k);
    _utree_set_raw(_typed_attrs, key, v);
}
#define u_tree_set(o, k, v) _u_poly_tree_set((void*)(o), (k), (UTree*)(v))

/* Polymorphic u_map_set — dispatches UTree NODE writes to _utree_set_raw,
   typed struct writes to _u_poly_tree_set, real UMapRc to original u_map_set.
   Placed BEFORE the #define so u_map_set() inside calls the original function. */
static inline void _u_poly_map_set(void* m, const char* k, void* v) {
    if (!m || !k) return;
    int32_t _kind = *(int32_t*)m;
    int32_t _tid = ((int32_t*)m)[1];
    /* Typed struct: type_id > 7 at offset 4 (URcHeader layout) */
    if (_tid > 7 && _tid < 1000) {
        _u_poly_tree_set(m, k, (UTree*)v);
        return;
    }
    /* UTree NODE: kind == U_TREE_NODE (6) at offset 0 */
    if (_kind == U_TREE_NODE) {
        _utree_set_raw((UTree*)m, k, (UTree*)v);
        return;
    }
    /* Real UMapRc — call original u_map_set (before our #define) */
    u_map_set((UMapRc*)m, k, v);
}
#define u_map_set(m, k, v) _u_poly_map_set((void*)(m), (const char*)(k), (void*)(v))

/* S.from_code(codepoint) — convert integer to single-char string */
static inline char* u_chr_to_str(int32_t code) {
    if (code < 0 || code > 127) { char* s = (char*)calloc(1, 5); s[0] = '?'; return s; }
    char* s = (char*)calloc(1, 2);
    s[0] = (char)code;
    return s;
}

/* Implementations of u_tree_none / u_tree_to_str (forward-declared at top of HELPERS) */
static inline UTree* u_tree_none(void) { return NULL; }
static char* u_tree_to_str(UTree* t) { return t && t->kind == U_TREE_STR ? t->as.s : ""; }
static inline UTree* u_tree_new_list(void) { UTree* t = (UTree*)calloc(1,sizeof(UTree)); t->kind = U_TREE_LIST; return t; }
static inline void u_tree_list_push(UTree* list, UTree* item) {
    if(!list) return;
    if(list->as.list.len >= list->as.list.cap) {
        list->as.list.cap = list->as.list.cap < 8 ? 8 : list->as.list.cap * 2;
        list->as.list.items = (UTree**)realloc(list->as.list.items, sizeof(UTree*)*list->as.list.cap);
    }
    list->as.list.items[list->as.list.len++] = item;
}
static inline UTree* u_tree_new_node(void) { UTree* t = (UTree*)calloc(1,sizeof(UTree)); t->kind = U_TREE_NODE; return t; }

static inline UTree* json_load(const char* s) {
    if (!s) return u_tree_none();
    FILE* fp = fopen(s, "r"); if (!fp) return u_tree_none();
    fseek(fp, 0, SEEK_END); long sz = ftell(fp); rewind(fp);
    char* buf = malloc(sz+1); fread(buf, 1, sz, fp); buf[sz] = 0; fclose(fp);
    UTree* result = u_json_decode(buf);
    free(buf);
    return result ? result : u_tree_none();
}
static inline UTree* os_listdir(void* _p) {
    const char* p = (const char*)_p;
    if (!p) return NULL;
    /* If p is a UTree string, extract the char* */
    UTree* _tp = (UTree*)_p;
    if (_tp->kind == U_TREE_STR && _tp->as.s) p = _tp->as.s;
    DIR* dp = opendir(p); if (!dp) return NULL;
    UTree* list = u_tree_new_list();
    struct dirent* de;
    while ((de = readdir(dp)) != NULL) {
        if (de->d_name[0] == '.' && (de->d_name[1] == 0 || (de->d_name[1] == '.' && de->d_name[2] == 0)))
            continue;
        u_tree_list_push(list, u_tree_str(de->d_name));
    }
    closedir(dp);
    return list;
}
static inline const char* _u_tree_as_str(UTree* t) {
    return (t && t->kind == U_TREE_STR && t->as.s) ? t->as.s : "";
}

static inline void* find_uproject() { return NULL; }
static inline void* load_project_config() { return NULL; }
static inline void* load_manifest() { return NULL; }
static inline void* load_schema() { return NULL; }
static inline void* resolve_project() { return NULL; }
static inline void* resolve_deps() { return NULL; }
static inline void* discover_migrations() { return NULL; }
static inline void* filter_pending() { return NULL; }
static inline void* derive_module() { return NULL; }
static inline void* extract_module_names() { return NULL; }
static inline void* generate_all() { return NULL; }
static inline void* inject_gen_bodies(void* src, ...) { return src; }
static inline void* attach_endorsement() { return NULL; }
static inline void* endorse() { return NULL; }
static inline void* evaluate() { return NULL; }
static inline char* format_evaluation() { return ""; }
static inline char* to_json() { return "{}"; }
static inline char* to_prose() { return ""; }
static inline void* generate_key() { return NULL; }
static inline UTree* re_split(const char* pat, const char* s) {
    (void)pat;
    UTree* _rs = u_tree_new(U_TREE_LIST);
    u_tree_push(_rs, u_tree_str(s));
    return _rs;
}
static inline UTree* u_Token__new(UTree* kind, UTree* value, UTree* ln, UTree* col) {
    UTree* t = u_tree_new(U_TREE_NODE);
    u_tree_set(t, "kind", kind); u_tree_set(t, "value", value);
    u_tree_set(t, "line", ln); u_tree_set(t, "col", col);
    return t;
}

static inline UMapIter u_map_iter(UMapRc* m) {
    if (m) return umap_iter_begin(&m->map);
    UMapIter it = {0}; return it;
}
static inline bool u_map_next(UMapIter* it, const char** k, UTree** v) {
    if (!it || !umap_iter_valid(it)) return false;
    UVal _kv = umap_iter_key(it);
    UVal _vv = umap_iter_val(it);
    if (k) *k = uval_as_str(_kv);
    if (v) *v = (UTree*)uval_as_ptr(_vv);
    umap_iter_next(it);
    return true;
}

static inline int32_t u_CookieJar__count(UTree* s, const char* ch) { (void)s; (void)ch; return 0; }
static inline UTree* type_(UTree* obj) {
    UTree* t = u_tree_new(U_TREE_NODE);
    u_tree_set(t, "__name__", obj ? u_tree_str("object") : u_tree_str("NoneType"));
    return t;
}
static inline char* _c_type(UTree* t, ...) { (void)t; return "void*"; }
static inline UTree* _tok(UTree* src, ...) { (void)src; return NULL; }
static inline UTree* ct(UTree* node, ...) { (void)node; return NULL; }
static inline UTree* load_private(UTree* path) { (void)path; return NULL; }
static inline char* lit(UTree* val) { return val ? (char*)val : "0"; }
/* _ascii_alpha: polymorphic — accepts int (char value) or UTree* (tree node).
   When called with a UTree*, extracts the first character via u_tree_as_str. */
static inline int _ascii_alpha(intptr_t c) {
    if (c > 127) {
        /* Likely a pointer (UTree*) — extract the character */
        const char* s = u_tree_as_str((UTree*)c);
        if (!s || !s[0]) return 0;
        c = (unsigned char)s[0];
    }
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
}
static inline int _ascii_alnum(intptr_t c) {
    if (c > 127) {
        const char* s = u_tree_as_str((UTree*)c);
        if (!s || !s[0]) return 0;
        c = (unsigned char)s[0];
    }
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_';
}
static inline void* u_Linter__get() { return NULL; }
static inline void* glob_glob() { return NULL; }
static inline void* globals() { return NULL; }
static inline void* _mkv() { return NULL; }
static inline void* _strchr() { return NULL; }
static inline void* load_build_config() { return NULL; }
static inline void* load_runtime_config() { return NULL; }
static inline void* lockfile_drift() { return NULL; }
static inline void* missing_local_values() { return NULL; }
static inline void* read_lockfile() { return NULL; }
static inline void* required_keys_for() { return NULL; }
static inline void* resolve_bindings() { return NULL; }
static inline UTree* u_if() { return NULL; }
static inline void* write_lockfile() { return NULL; }
static inline char* zero_value_for() { return "0"; }
static inline UTree* u_for() { return NULL; }

/* Global variables — __name__, __file__, __builtins__ declared in generated code */
int __u_argc = 0;
char** __u_argv = NULL;

/* ── Real regex implementation using POSIX regex.h ──────────────────── */
#include <regex.h>

/* Forward declarations for types used in regex implementation */
#ifndef U_LIST_UTREE_FWD
#define U_LIST_UTREE_FWD
/* UList_UTree_ is declared by u_runtime.h's U_LIST_DECLARE macro —
   if not yet available here, use a compatible void* list. */
#endif

/* Match object: a UTree node with "0", "1", "2"... keys for captured groups,
   plus "_start_N" and "_end_N" for group positions. */
static UTree* _u_re_exec(const char* pattern, const char* text, bool anchored) {
    if (!pattern || !text) return NULL;
    regex_t rx;
    /* Convert Python regex to POSIX ERE — basic conversion */
    int flags = REG_EXTENDED;
    if (regcomp(&rx, pattern, flags) != 0) {
        /* Compilation failed — try without special features */
        return NULL;
    }
    regmatch_t matches[32];
    int rc = regexec(&rx, text, 32, matches, 0);
    if (rc != 0) { regfree(&rx); return NULL; }
    /* If anchored (match vs search), check that match starts at position 0 */
    if (anchored && matches[0].rm_so != 0) { regfree(&rx); return NULL; }
    UTree* result = u_tree_new(U_TREE_NODE);
    /* Store full match and groups */
    for (int i = 0; i < 32; i++) {
        if (matches[i].rm_so == -1) break;
        int len = matches[i].rm_eo - matches[i].rm_so;
        char* grp = malloc(len + 1);
        memcpy(grp, text + matches[i].rm_so, len);
        grp[len] = 0;
        char key[8]; snprintf(key, sizeof(key), "%d", i);
        u_tree_set(result, key, u_tree_str(grp));
        /* Store start/end positions */
        char skey[16]; snprintf(skey, sizeof(skey), "_start_%d", i);
        u_tree_set(result, skey, (UTree*)(intptr_t)matches[i].rm_so);
        char ekey[16]; snprintf(ekey, sizeof(ekey), "_end_%d", i);
        u_tree_set(result, ekey, (UTree*)(intptr_t)matches[i].rm_eo);
    }
    regfree(&rx);
    return result;
}

/* Python-compatible regex functions — override the stubs */
#undef re_match
#undef re_search
#define re_match u_re_match_py
#define re_search u_re_search_py
static inline UTree* u_re_match_py(const char* p, const char* t, ...) { return _u_re_exec(p, t, true); }
static inline UTree* u_re_search_py(const char* p, const char* t, ...) { return _u_re_exec(p, t, false); }

/* re_sub with real regex — callback or string replacement */
#undef re_sub
static inline char* re_sub(const void* pat, const void* repl, const void* text, ...) {
    if (!pat || !text) return text ? strdup(_u_as_str(text)) : strdup("");
    const char* pattern = _u_as_str(pat);
    const char* replacement = _u_as_str(repl);
    const char* input = _u_as_str(text);
    /* Handle optional count and flags args */
    va_list ap; va_start(ap, text);
    int count = 0; /* 0 = replace all */
    void* arg3 = va_arg(ap, void*);
    if ((intptr_t)arg3 > 0 && (intptr_t)arg3 < 10000) count = (int)(intptr_t)arg3;
    va_end(ap);

    regex_t rx;
    if (regcomp(&rx, pattern, REG_EXTENDED) != 0) return strdup(input);

    /* Build result by repeated matching */
    size_t cap = strlen(input) * 2 + 256;
    char* result = malloc(cap);
    size_t rpos = 0;
    const char* cur = input;
    int replacements = 0;
    regmatch_t m[1];

    while (regexec(&rx, cur, 1, m, 0) == 0) {
        if (count > 0 && replacements >= count) break;
        /* Copy text before match */
        size_t pre = m[0].rm_so;
        if (rpos + pre + strlen(replacement) + 1 >= cap) {
            cap = (rpos + pre + strlen(replacement)) * 2 + 256;
            result = realloc(result, cap);
        }
        memcpy(result + rpos, cur, pre); rpos += pre;
        /* Copy replacement */
        size_t rlen = strlen(replacement);
        memcpy(result + rpos, replacement, rlen); rpos += rlen;
        cur += m[0].rm_eo;
        if (m[0].rm_so == m[0].rm_eo) { /* zero-length match — advance */
            if (*cur) { result[rpos++] = *cur++; } else break;
        }
        replacements++;
    }
    /* Copy remaining */
    size_t rest = strlen(cur);
    if (rpos + rest + 1 >= cap) { cap = rpos + rest + 2; result = realloc(result, cap); }
    memcpy(result + rpos, cur, rest); rpos += rest;
    result[rpos] = 0;
    regfree(&rx);
    return result;
}

/* re_findall — returns a list of all matches (uses UTree list) */
#undef re_findall
static inline UTree* re_findall(const void* pat, const void* text) {
    if (!pat || !text) return u_tree_new(U_TREE_LIST);
    const char* pattern = _u_as_str(pat);
    const char* input = _u_as_str(text);
    regex_t rx;
    if (regcomp(&rx, pattern, REG_EXTENDED) != 0) return u_tree_new(U_TREE_LIST);
    UTree* results = u_tree_new(U_TREE_LIST);
    const char* cur = input;
    regmatch_t m[2];
    while (regexec(&rx, cur, 2, m, 0) == 0) {
        int gi = (m[1].rm_so != -1) ? 1 : 0; /* use group 1 if present */
        int len = m[gi].rm_eo - m[gi].rm_so;
        char* grp = malloc(len + 1);
        memcpy(grp, cur + m[gi].rm_so, len); grp[len] = 0;
        u_tree_list_push(results, u_tree_str(grp));
        cur += m[0].rm_eo;
        if (m[0].rm_so == m[0].rm_eo) { if (*cur) cur++; else break; }
    }
    regfree(&rx);
    return results;
}

/* re_finditer — returns a list of match objects */
#undef re_finditer
static inline UTree* re_finditer(const void* pat, const void* text, ...) {
    if (!pat || !text) return u_tree_new(U_TREE_LIST);
    const char* pattern = _u_as_str(pat);
    const char* input = _u_as_str(text);
    regex_t rx;
    if (regcomp(&rx, pattern, REG_EXTENDED | REG_NEWLINE) != 0) return u_tree_new(U_TREE_LIST);
    UTree* results = u_tree_new(U_TREE_LIST);
    const char* cur = input;
    regmatch_t matches[32];
    while (regexec(&rx, cur, 32, matches, 0) == 0) {
        UTree* mobj = u_tree_new(U_TREE_NODE);
        for (int i = 0; i < 32; i++) {
            if (matches[i].rm_so == -1) break;
            int len = matches[i].rm_eo - matches[i].rm_so;
            char* grp = malloc(len + 1);
            memcpy(grp, cur + matches[i].rm_so, len); grp[len] = 0;
            char key[8]; snprintf(key, sizeof(key), "%d", i);
            u_tree_set(mobj, key, u_tree_str(grp));
            int offset = (int)(cur - input);
            char skey[16]; snprintf(skey, sizeof(skey), "_start_%d", i);
            u_tree_set(mobj, skey, (UTree*)(intptr_t)(offset + matches[i].rm_so));
            char ekey[16]; snprintf(ekey, sizeof(ekey), "_end_%d", i);
            u_tree_set(mobj, ekey, (UTree*)(intptr_t)(offset + matches[i].rm_eo));
        }
        u_tree_list_push(results, mobj);
        cur += matches[0].rm_eo;
        if (matches[0].rm_so == matches[0].rm_eo) { if (*cur) cur++; else break; }
    }
    regfree(&rx);
    return results;
}

/* Match object .group(n) — just tree_get with the index as string key */
static inline char* _u_re_group(UTree* match, int n) {
    if (!match) return NULL;
    char key[8]; snprintf(key, sizeof(key), "%d", n);
    UTree* v = u_tree_get(match, key);
    return v ? u_tree_as_str(v) : NULL;
}
static inline int _u_re_start(UTree* match, int n) {
    if (!match) return -1;
    char key[16]; snprintf(key, sizeof(key), "_start_%d", n);
    return (int)(intptr_t)u_tree_get(match, key);
}
static inline int _u_re_end(UTree* match, int n) {
    if (!match) return -1;
    char key[16]; snprintf(key, sizeof(key), "_end_%d", n);
    return (int)(intptr_t)u_tree_get(match, key);
}

/* re_fullmatch — anchored match that must consume entire string */
static inline bool re_fullmatch(const char* pat, const char* text) {
    if (!pat || !text) return false;
    /* Wrap pattern in ^..$ for full match */
    size_t plen = strlen(pat);
    char* full = malloc(plen + 3);
    full[0] = '^';
    memcpy(full + 1, pat, plen);
    full[plen + 1] = '$';
    full[plen + 2] = 0;
    regex_t rx;
    if (regcomp(&rx, full, REG_EXTENDED) != 0) { free(full); return false; }
    int rc = regexec(&rx, text, 0, NULL, 0);
    regfree(&rx); free(full);
    return rc == 0;
}

/* u_list_insert_UTree_ — insert at position */
static inline void u_list_insert_UTree_(void* list, int32_t pos, void* val) {
    /* For now, just push to end — position tracking in UTree lists is limited */
    u_tree_list_push((UTree*)list, (UTree*)val);
}

/* u_map_copy — shallow copy of a map */
static inline void* u_map_copy(void* src) {
    if (!src) return u_map_new(8);
    UMapRc* result = u_map_new(8);
    UTree* entries = u_map_entries(src);
    int32_t len = _u_len(entries);
    for (int32_t i = 0; i < len; i++) {
        UTree* entry = u_tree_list_get_0based(entries, i);
        char* k = (char*)u_tree_list_get_1based(entry, 1);
        void* v = (void*)u_tree_list_get_1based(entry, 2);
        u_map_set(result, k, v);
    }
    return result;
}

/* File I/O helpers for selfhost */
static inline char* u_file_read(const char* path) {
    if (!path) return strdup("");
    FILE* f = fopen(path, "rb");
    if (!f) return strdup("");
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    char* buf = malloc(sz + 1);
    if (buf) { fread(buf, 1, sz, f); buf[sz] = 0; }
    fclose(f);
    return buf ? buf : strdup("");
}
static inline int u_file_write(const char* path, const char* data) {
    if (!path || !data) return 0;
    FILE* f = fopen(path, "wb");
    if (!f) return 0;
    size_t len = strlen(data);
    fwrite(data, 1, len, f);
    fclose(f);
    return 1;
}
static inline bool u_file_exists(const char* path) {
    if (!path) return false;
    struct stat st;
    return stat(path, &st) == 0;
}
static inline int u_file_mkdir(const char* path) {
    if (!path) return 0;
    return mkdir(path, 0755) == 0 || errno == EEXIST;
}
static inline UTree* u_file_glob(const char* dir, const char* pattern) {
    (void)dir; (void)pattern;
    return u_tree_new(U_TREE_LIST); /* stub */
}
static inline char* u_str_replace_suffix(const char* path, const char* new_suffix) {
    if (!path) return strdup("");
    const char* dot = strrchr(path, '.');
    if (!dot) return u_str_concat(path, new_suffix ? new_suffix : "");
    size_t base_len = dot - path;
    char* result = malloc(base_len + strlen(new_suffix ? new_suffix : "") + 1);
    memcpy(result, path, base_len);
    strcpy(result + base_len, new_suffix ? new_suffix : "");
    return result;
}
static inline char* u_path_dirname(const char* path) {
    if (!path) return strdup(".");
    char* p = strdup(path);
    char* last = strrchr(p, '/');
    if (last) { *last = 0; return p; }
    free(p);
    return strdup(".");
}
static inline char* u_path_relpath(const char* path, const char* base) {
    (void)base;
    return path ? strdup(path) : strdup("");
}

/* NULL-safe list push — codegen sometimes passes NULL lists */
