
#include "u_encoding.h"
#include "u_random.h"
#include "u_dns.h"
#include "u_regex.h"
#include "u_compress.h"
#include "u_cookie.h"
#include <stdio.h>
#include <string.h>
int main(void){
    int ok = 1;
    char buf[4096]; unsigned char bin[4096];

    /* ---------- ENCODING ---------- */
    u_b64_encode((const unsigned char*)"Man", 3, buf, sizeof(buf));
    printf("b64('Man') = %s (want TWFu)\n", buf);
    if(strcmp(buf,"TWFu")) ok=0;
    u_b64_encode((const unsigned char*)"a", 1, buf, sizeof(buf));
    printf("b64('a')   = %s (want YQ==)\n", buf);
    if(strcmp(buf,"YQ==")) ok=0;
    long dn = u_b64_decode("TWFu", 4, bin, sizeof(bin));
    bin[dn]=0; printf("b64 decode = %s len=%ld\n", bin, dn);
    if(dn!=3 || memcmp(bin,"Man",3)) ok=0;
    if(u_b64_decode("!!!!",4,bin,sizeof(bin)) != -1){ printf("b64 must reject junk\n"); ok=0; }
    u_b64url_encode((const unsigned char*)"\xfb\xff", 2, buf, sizeof(buf));
    printf("b64url     = %s (no padding, - _)\n", buf);

    u_hex_encode_n((const unsigned char*)"\xde\xad\xbe\xef", 4, buf, sizeof(buf), 0);
    printf("hex        = %s (want deadbeef)\n", buf);
    if(strcmp(buf,"deadbeef")) ok=0;
    long hn = u_hex_decode("deadbeef", 8, bin, sizeof(bin));
    if(hn!=4 || bin[0]!=0xde || bin[3]!=0xef) ok=0;
    if(u_hex_decode("abc",3,bin,sizeof(bin)) != -1){ printf("odd hex must fail\n"); ok=0; }

    u_url_encode("a b&c=d/e", 9, buf, sizeof(buf));
    printf("urlenc     = %s\n", buf);
    if(strcmp(buf,"a%20b%26c%3Dd%2Fe")) ok=0;
    u_url_decode("a%20b%26c", 9, buf, sizeof(buf));
    printf("urldec     = %s (want 'a b&c')\n", buf);
    if(strcmp(buf,"a b&c")) ok=0;

    printf("utf8 len('h\xc3\xa9llo') = %ld (want 5)\n", u_utf8_length("h\xc3\xa9llo", 6));
    if(u_utf8_length("h\xc3\xa9llo",6)!=5) ok=0;
    if(u_utf8_valid("\xc0\x80",2)){ printf("overlong must be invalid\n"); ok=0; }
    if(u_utf8_valid("\xed\xa0\x80",3)){ printf("surrogate must be invalid\n"); ok=0; }
    int k = u_utf8_encode(0x4E2D, buf, sizeof(buf));
    printf("utf8 encode U+4E2D -> %d bytes\n", k);
    if(k!=3) ok=0;

    /* ---------- RANDOM ---------- */
    unsigned char r1[16], r2[16];
    if(u_rand_secure(r1,16)||u_rand_secure(r2,16)){ printf("csprng failed\n"); ok=0; }
    printf("csprng differs: %d\n", memcmp(r1,r2,16)!=0);
    if(memcmp(r1,r2,16)==0) ok=0;
    URng a,b; u_rng_seed(&a,12345); u_rng_seed(&b,12345);
    int same=1; for(int i=0;i<50;i++) if(u_rng_next(&a)!=u_rng_next(&b)) same=0;
    printf("prng reproducible from same seed: %d\n", same);
    if(!same) ok=0;
    URng c1; u_rng_seed(&c1,99); double d=u_rng_double(&c1);
    printf("prng double in [0,1): %d\n", d>=0.0 && d<1.0);
    if(!(d>=0.0&&d<1.0)) ok=0;
    char uu[40]; u_uuid4(uu,sizeof(uu));
    printf("uuid4      = %s\n", uu);
    if(strlen(uu)!=36 || uu[8]!='-' || uu[14]!='4') ok=0;

    /* ---------- DNS ---------- */
    UDnsResult dr = u_dns_resolve("localhost", NULL);
    printf("dns localhost -> count=%d first=%s\n", dr.count, dr.count?dr.addr[0]:"(none)");
    if(dr.count < 1) ok=0;
    printf("is_ip_literal(127.0.0.1)=%d  (example.com)=%d\n",
           u_dns_is_ip_literal("127.0.0.1"), u_dns_is_ip_literal("example.com"));
    if(!u_dns_is_ip_literal("127.0.0.1") || u_dns_is_ip_literal("example.com")) ok=0;

    /* ---------- REGEX ---------- */
    URegex re;
    if(u_re_compile(&re, "([a-z]+)@([a-z.]+)", 0, 0)){ printf("compile failed\n"); ok=0; }
    UReMatch m = u_re_search(&re, "mail greg@example.com now");
    printf("regex matched=%d groups=%d\n", m.matched, m.ngroups);
    char g[128];
    u_re_group(&m,1,"mail greg@example.com now",g,sizeof(g));
    printf("  group1=%s (want greg)\n", g);
    if(strcmp(g,"greg")) ok=0;
    u_re_group(&m,2,"mail greg@example.com now",g,sizeof(g));
    printf("  group2=%s (want example.com)\n", g);
    if(strcmp(g,"example.com")) ok=0;
    u_re_free(&re);
    u_re_compile(&re,"[0-9]+",0,0);
    printf("count digits in 'a1b22c333' = %d (want 3)\n", u_re_count(&re,"a1b22c333"));
    if(u_re_count(&re,"a1b22c333")!=3) ok=0;
    u_re_replace_all(&re,"a1b22c333","#",buf,sizeof(buf));
    printf("replace -> %s (want a#b#c#)\n", buf);
    if(strcmp(buf,"a#b#c#")) ok=0;
    u_re_free(&re);
    URegex bad;
    if(u_re_compile(&bad,"([unclosed",0,0)==0){ printf("bad pattern must fail\n"); ok=0; }
    else printf("bad pattern rejected: %.40s\n", bad.error);

    /* ---------- COMPRESSION ---------- */
    const char* text="the quick brown fox jumps over the lazy dog, repeatedly and repeatedly.";
    size_t tl=strlen(text);
    long cz=u_gzip((const unsigned char*)text,tl,bin,sizeof(bin));
    long uz=u_gunzip(bin,(size_t)cz,(unsigned char*)buf,sizeof(buf));
    buf[uz]=0;
    printf("gzip %zu -> %ld -> %ld bytes, roundtrip ok=%d\n", tl,cz,uz,strcmp(buf,text)==0);
    if(cz<=0||uz!=(long)tl||strcmp(buf,text)) ok=0;
    long dz=u_deflate((const unsigned char*)text,tl,bin,sizeof(bin));
    long iz=u_inflate(bin,(size_t)dz,(unsigned char*)buf,sizeof(buf));
    buf[iz]=0;
    printf("zlib roundtrip ok=%d | crc32=%08x\n", strcmp(buf,text)==0,
           u_crc32((const unsigned char*)"123456789",9));
    if(strcmp(buf,text)) ok=0;
    if(u_crc32((const unsigned char*)"123456789",9)!=0xCBF43926){ printf("crc32 vector wrong\n"); ok=0; }

    /* ---------- COOKIES ---------- */
    UCookieJar jar; u_cookie_jar_init(&jar);
    u_cookie_set(&jar,"sid=abc123; Path=/; HttpOnly","example.com");
    u_cookie_set(&jar,"theme=dark; Domain=example.com; Path=/","example.com");
    u_cookie_set(&jar,"tok=xyz; Secure; Path=/","example.com");
    printf("jar count=%d\n", u_cookie_count(&jar));
    u_cookie_header(&jar,"example.com","/",0,buf,sizeof(buf));
    printf("cookies over http  = %s (Secure must be absent)\n", buf);
    if(strstr(buf,"tok=")){ printf("SECURE COOKIE LEAKED OVER HTTP\n"); ok=0; }
    if(!strstr(buf,"sid=abc123")) ok=0;
    u_cookie_header(&jar,"example.com","/",1,buf,sizeof(buf));
    printf("cookies over https = %s\n", buf);
    if(!strstr(buf,"tok=xyz")) ok=0;
    /* the classic suffix attack */
    u_cookie_header(&jar,"evilexample.com","/",1,buf,sizeof(buf));
    printf("cookies to evilexample.com = '%s' (must be empty)\n", buf);
    if(buf[0]){ printf("DOMAIN SUFFIX ATTACK SUCCEEDED\n"); ok=0; }
    u_cookie_header(&jar,"sub.example.com","/",1,buf,sizeof(buf));
    printf("cookies to sub.example.com = %s (Domain cookie only)\n", buf);
    if(strstr(buf,"sid=")){ printf("host-only cookie leaked to subdomain\n"); ok=0; }
    if(!strstr(buf,"theme=dark")) ok=0;
    u_cookie_set(&jar,"theme=dark; Domain=example.com; Path=/; Max-Age=0","example.com");
    u_cookie_header(&jar,"sub.example.com","/",1,buf,sizeof(buf));
    printf("after Max-Age=0 delete: '%s'\n", buf);
    if(strstr(buf,"theme=")){ printf("cookie delete failed\n"); ok=0; }

    printf("CORRECT: %d\n", ok);
    return ok?0:1;
}
