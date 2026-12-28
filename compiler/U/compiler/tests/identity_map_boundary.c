#include "u_runtime.h"
int main(void) {
    UMapRc* map = u_map_new(8);
    void* v1 = u_alloc_heap(sizeof(URcHeader)+sizeof(int));
    void* v2 = u_alloc_heap(sizeof(URcHeader)+sizeof(int));
    void* v3 = u_alloc_heap(sizeof(URcHeader)+sizeof(int));
    u_map_set_u64(map, UINT64_MAX, v1);
    u_map_set_u64(map, UINT64_C(9223372036854775808), v2);
    u_map_set_u64(map, 0, v3);
    if (u_map_size(map)!=3 || u_map_get_u64(map, UINT64_MAX)!=v1 || u_map_get_u64(map, UINT64_C(9223372036854775808))!=v2 || u_map_get_u64(map, 0)!=v3) return 1;
    if (!u_map_has_u64(map, UINT64_MAX) || u_map_has_u64(map, 1)) return 2;
    puts("PASS native U64 map boundary values 0, 2^63, 2^64-1");
    return 0;
}
