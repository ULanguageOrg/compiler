#include "u_runtime.h"
#include <stdio.h>

static UTree* rec(int id, const char* n) {
    UTree* r = u_tree_new(U_TREE_NODE);
    u_tree_set(r, "id", u_tree_int(id));
    u_tree_set(r, "n", u_tree_str(n));
    return r;
}
static UTree* L(void) { return u_tree_new(U_TREE_LIST); }
static void show(UTree* l) {
    if (!l || l->kind != U_TREE_LIST) { printf("(nil)"); return; }
    for (int i = 0; i < l->as.list.len; i++) {
        UTree* o = l->as.list.items[i];
        if (o->kind == U_TREE_NODE)
            printf("%lld%s ", (long long)u_tree_get(o, "id")->as.i, u_tree_get(o, "n")->as.s);
        else
            printf("%s ", o->as.s);
    }
}

int main(void) {
    /* add — the exact PHP trace from the discussion */
    UTree* base = L(); u_tree_push(base, rec(1, "a")); u_tree_push(base, rec(2, "b"));
    UTree* addl = L(); u_tree_push(addl, rec(2, "B2")); u_tree_push(addl, rec(3, "c"));
    UTree* dir = u_tree_new(U_TREE_NODE); u_tree_set(dir, "add", addl);
    printf("add:      "); show(u_tree_merge_keyed(base, dir, "id")); printf("\n");

    /* replace */
    UTree* b2 = L(); u_tree_push(b2, u_tree_str("x"));
    UTree* rp = L(); u_tree_push(rp, u_tree_str("y")); u_tree_push(rp, u_tree_str("z"));
    UTree* d2 = u_tree_new(U_TREE_NODE); u_tree_set(d2, "replace", rp);
    printf("replace:  "); show(u_tree_merge_keyed(b2, d2, "id")); printf("\n");

    /* prepend + append, both deduped */
    UTree* b3 = L(); u_tree_push(b3, u_tree_str("b")); u_tree_push(b3, u_tree_str("c"));
    UTree* pp = L(); u_tree_push(pp, u_tree_str("a")); u_tree_push(pp, u_tree_str("b"));
    UTree* ap = L(); u_tree_push(ap, u_tree_str("c")); u_tree_push(ap, u_tree_str("d"));
    UTree* d3 = u_tree_new(U_TREE_NODE);
    u_tree_set(d3, "prepend", pp); u_tree_set(d3, "append", ap);
    printf("pre/app:  "); show(u_tree_merge_keyed(b3, d3, "id")); printf("\n");

    /* updates + remove */
    UTree* b4 = L(); u_tree_push(b4, rec(1, "a")); u_tree_push(b4, rec(2, "b"));
    UTree* up = L(); u_tree_push(up, rec(2, "B!"));
    UTree* rm = L(); u_tree_push(rm, rec(1, "?"));
    UTree* d4 = u_tree_new(U_TREE_NODE);
    u_tree_set(d4, "updates", up); u_tree_set(d4, "remove", rm);
    printf("upd+rem:  "); show(u_tree_merge_keyed(b4, d4, "id")); printf("\n");
    return 0;
}
