
#include "u_hpack.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
static void hex(const uint8_t* b, size_t n, char* out){
    for(size_t i=0;i<n;i++) sprintf(out+i*2, "%02x", b[i]);
    out[n*2]=0;
}
int main(void){
    uint8_t buf[512]; size_t used; char h[1200];

    U_TEST("RFC 7541 C.1: integer encoding") {
        /* C.1.1 -- 10 in a 5-bit prefix */
        U_ASSERT_EQ_INT(u_hpack_int_encode(buf,sizeof(buf),&used,10,5,0x00), 0);
        hex(buf,used,h); U_ASSERT_EQ_STR(h,"0a");
        /* C.1.2 -- 1337 in a 5-bit prefix: prefix all-ones, then continuation */
        U_ASSERT_EQ_INT(u_hpack_int_encode(buf,sizeof(buf),&used,1337,5,0x00), 0);
        hex(buf,used,h); U_ASSERT_EQ_STR(h,"1f9a0a");
        /* C.1.3 -- 42 at an octet boundary */
        U_ASSERT_EQ_INT(u_hpack_int_encode(buf,sizeof(buf),&used,42,8,0x00), 0);
        hex(buf,used,h); U_ASSERT_EQ_STR(h,"2a");
    }

    U_TEST("RFC 7541 C.1: integers round-trip, including the boundary") {
        uint32_t vals[] = {0,1,30,31,32,127,128,1337,16383,16384,1000000};
        for(unsigned i=0;i<sizeof(vals)/sizeof(vals[0]);i++){
            for(int pb=4; pb<=8; pb++){
                U_ASSERT_EQ_INT(u_hpack_int_encode(buf,sizeof(buf),&used,vals[i],pb,0), 0);
                size_t pos=0; uint32_t got=0;
                U_ASSERT_EQ_INT(u_hpack_int_decode(buf,used,&pos,pb,&got), 0);
                U_ASSERT_EQ_INT((int)got, (int)vals[i]);
                U_ASSERT_EQ_INT((int)pos, (int)used);
            }
        }
    }

    U_TEST("RFC 7541 C.2.1: literal with incremental indexing") {
        UHpackTable t; u_hpack_init(&t, 4096);
        U_ASSERT_EQ_INT(u_hpack_encode_literal(&t,buf,sizeof(buf),&used,
                        "custom-key","custom-header",1), 0);
        hex(buf,used,h);
        printf("        %s\n", h);
        U_ASSERT_EQ_STR(h,"400a637573746f6d2d6b65790d637573746f6d2d686561646572");
        /* and the pair MUST now be in the dynamic table -- both peers depend on it */
        U_ASSERT_EQ_INT(t.count, 1);
        U_ASSERT_EQ_INT((int)t.size, 55);          /* 10 + 13 + 32 */
        u_hpack_free(&t);
    }

    U_TEST("RFC 7541 C.2.4: indexed header field") {
        U_ASSERT_EQ_INT(u_hpack_encode_indexed(buf,sizeof(buf),&used,2), 0);
        hex(buf,used,h); U_ASSERT_EQ_STR(h,"82");
        UHpackTable t; u_hpack_init(&t,4096);
        size_t pos=0; UHpackHeader hd;
        U_ASSERT_EQ_INT(u_hpack_decode_field(&t,buf,used,&pos,&hd), 0);
        U_ASSERT_EQ_STR(hd.name,":method");
        U_ASSERT_EQ_STR(hd.value,"GET");
        u_hpack_free(&t);
    }

    U_TEST("RFC 7541 C.3.1: decode a real first request") {
        /* 8286 8441 0f77 7777 2e65 7861 6d70 6c65 2e63 6f6d */
        uint8_t req[] = {0x82,0x86,0x84,0x41,0x0f,'w','w','w','.','e','x','a','m',
                         'p','l','e','.','c','o','m'};
        UHpackTable t; u_hpack_init(&t,4096);
        const char* want_n[] = {":method",":scheme",":path",":authority"};
        const char* want_v[] = {"GET","http","/","www.example.com"};
        size_t pos=0; int i=0;
        while(pos < sizeof(req)){
            UHpackHeader hd;
            int rc = u_hpack_decode_field(&t,req,sizeof(req),&pos,&hd);
            U_ASSERT_EQ_INT(rc, 0);
            printf("        %s: %s\n", hd.name, hd.value);
            U_ASSERT_EQ_STR(hd.name, want_n[i]);
            U_ASSERT_EQ_STR(hd.value, want_v[i]);
            i++;
        }
        U_ASSERT_EQ_INT(i, 4);
        /* :authority was literal-with-indexing, so it entered the table */
        U_ASSERT_EQ_INT(t.count, 1);
        U_ASSERT_EQ_INT((int)t.size, 57);
        u_hpack_free(&t);
    }

    U_TEST("dynamic table: eviction is FIFO and lockstep-safe") {
        UHpackTable t; u_hpack_init(&t, 100);      /* room for ~1 small entry */
        u_hpack_add(&t, "aaa", "111");             /* 3+3+32 = 38 */
        u_hpack_add(&t, "bbb", "222");             /* 76 */
        u_hpack_add(&t, "ccc", "333");             /* would be 114 -> evict oldest */
        U_ASSERT(t.size <= t.max_size);
        const char *n=NULL,*v=NULL;
        /* newest first, right after the 61 static entries */
        U_ASSERT_EQ_INT(u_hpack_lookup(&t, 62, &n, &v), 0);
        U_ASSERT_EQ_STR(n, "ccc");
        u_hpack_free(&t);
    }

    U_TEST("malformed input is refused, not guessed") {
        size_t pos=0; uint32_t v=0;
        uint8_t trunc[] = {0xff};                  /* prefix says continue, nothing follows */
        U_ASSERT_EQ_INT(u_hpack_int_decode(trunc,sizeof(trunc),&pos,5,&v), -1);
        uint8_t overlong[] = {0x1f,0x80,0x80,0x80,0x80,0x80,0x80};
        pos=0;
        U_ASSERT_EQ_INT(u_hpack_int_decode(overlong,sizeof(overlong),&pos,5,&v), -1);
        UHpackTable t; u_hpack_init(&t,4096);
        uint8_t badidx[] = {0xfe};                 /* index 126: past the table */
        pos=0; UHpackHeader hd;
        U_ASSERT_EQ_INT(u_hpack_decode_field(&t,badidx,sizeof(badidx),&pos,&hd), -1);
        u_hpack_free(&t);
    }
    return u_test_summary();
}
