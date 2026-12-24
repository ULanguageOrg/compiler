#include "u_runtime.h"
#include <stdio.h>
static UTree* L2(const char* a, const char* b) {
    UTree* l = u_tree_new(U_TREE_LIST);
    u_tree_push(l, u_tree_str(a)); u_tree_push(l, u_tree_str(b));
    return l;
}
static void dump(UTree* t, int d) {
    for (int i = 0; i < t->as.node.len; i++) {
        for (int s = 0; s < d; s++) printf("  ");
        UTree* v = t->as.node.vals[i];
        printf("%s=", t->as.node.keys[i]);
        if (v->kind == U_TREE_NODE) { printf("{\n"); dump(v, d+1);
            for (int s = 0; s < d; s++) printf("  "); printf("}\n"); }
        else if (v->kind == U_TREE_LIST) { printf("[");
            for (int j = 0; j < v->as.list.len; j++) printf("%s ", v->as.list.items[j]->as.s);
            printf("]\n"); }
        else if (v->kind == U_TREE_INT) printf("%lld\n", (long long)v->as.i);
        else printf("%s\n", v->as.s);
    }
}
int main(void) {
    UTree* a = u_tree_new(U_TREE_NODE);
    u_tree_set(a, "same", u_tree_int(1));
    u_tree_set(a, "chg",  u_tree_int(2));
    u_tree_set(a, "lst",  L2("x","y"));
    UTree* an = u_tree_new(U_TREE_NODE); u_tree_set(an, "deep", u_tree_int(7));
    u_tree_set(a, "nest", an);

    UTree* b = u_tree_new(U_TREE_NODE);
    u_tree_set(b, "same", u_tree_int(1));
    u_tree_set(b, "chg",  u_tree_int(9));
    u_tree_set(b, "lst",  L2("p","q"));
    UTree* bn = u_tree_new(U_TREE_NODE); u_tree_set(bn, "deep", u_tree_int(8));
    u_tree_set(b, "nest", bn);
    u_tree_set(b, "added", u_tree_str("NEW"));

    printf("--- diff ---\n"); dump(u_tree_diff(a, b), 0);

    /* the invariant: from.merge(from.diff(to)) == to */
    UTree* d = u_tree_diff(a, b);
    UTree* m = u_tree_merge(a, d);
    printf("roundtrip=%d\n", (int)u_tree_equal(m, b));
    return 0;
}
