
#include "u_ftp.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
int main(void){
    UFtp f;
    U_TEST("ftp: connect and log in (multiline greeting consumed whole)") {
        int rc = u_ftp_connect(&f, "127.0.0.1", 2121, "utest", "upass");
        if (rc) printf("        err: %s | reply: %.90s\n", f.err, f.reply);
        U_ASSERT_EQ_INT(rc, 0);
    }
    U_TEST("ftp: LIST over a passive data connection") {
        size_t n = 0;
        char* out = u_ftp_list(&f, "", &n);
        if (!out) printf("        err: %s\n", f.err);
        U_ASSERT(out != NULL);
        printf("        %zu bytes, mentions greeting.txt: %d\n", n,
               strstr(out, "greeting.txt") != NULL);
        U_ASSERT(strstr(out, "greeting.txt") != NULL);
        free(out);
    }
    U_TEST("ftp: RETR returns the file bytes") {
        size_t n = 0;
        char* out = u_ftp_retrieve(&f, "greeting.txt", &n);
        U_ASSERT(out != NULL);
        printf("        got: %.28s", out);
        U_ASSERT(strstr(out, "hello from ftp") != NULL);
        U_ASSERT(strstr(out, "second line") != NULL);
        free(out);
    }
    U_TEST("ftp: STOR then read it back") {
        const char* body = "written by U\n";
        U_ASSERT_EQ_INT(u_ftp_store(&f, "uploaded.txt", body, strlen(body)), 0);
        size_t n = 0;
        char* back = u_ftp_retrieve(&f, "uploaded.txt", &n);
        U_ASSERT(back != NULL);
        U_ASSERT_EQ_STR(back, body);
        free(back);
    }
    U_TEST("ftp: MKD / CWD / DELE") {
        U_ASSERT_EQ_INT(u_ftp_mkdir(&f, "sub"), 0);
        U_ASSERT_EQ_INT(u_ftp_cwd(&f, "sub"), 0);
        U_ASSERT_EQ_INT(u_ftp_cwd(&f, ".."), 0);
        U_ASSERT_EQ_INT(u_ftp_delete(&f, "uploaded.txt"), 0);
    }
    U_TEST("ftp: a bad login is refused, not assumed") {
        UFtp bad;
        U_ASSERT_EQ_INT(u_ftp_connect(&bad, "127.0.0.1", 2121, "utest", "wrong"), -1);
        U_ASSERT(strlen(bad.err) > 0);
        printf("        %.60s\n", bad.err);
    }
    u_ftp_close(&f);
    return u_test_summary();
}
