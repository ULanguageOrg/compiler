#include "u_runtime.h"
#include <stdio.h>
int main(void) {
    UTree* t = u_tree_new(U_TREE_NODE);
    u_tree_set(t, "chainId", u_tree_int(8453));                 /* safe → number */
    u_tree_set(t, "max",     u_tree_int(9007199254740993LL));   /* 2^53+1 → STRING */
    u_tree_set(t, "neg",     u_tree_int(-9007199254740993LL));
    u_tree_set(t, "name",    u_tree_str("a\"b\\c\nd"));
    u_tree_set(t, "ok",      u_tree_bool(true));
    u_tree_set(t, "nil",     u_tree_null());
    u_tree_set(t, "rate",    u_tree_num(1.5));
    UTree* l = u_tree_new(U_TREE_LIST);
    u_tree_push(l, u_tree_int(1)); u_tree_push(l, u_tree_str("x"));
    u_tree_set(t, "lst", l);
    uint8_t raw[4] = {0xDE, 0xAD, 0x00, 0xBE};
    u_tree_set(t, "bin", u_tree_bytes(raw, 4));
    printf("%s\n", u_json_encode(t));
    return 0;
}
