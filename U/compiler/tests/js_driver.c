
#include "u_js.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    char out[1024];
    U_TEST("js encoder does NOT over-escape < — that is not a JS hazard") {
        u_js_string("if (a < b) { x(); }", out, sizeof(out));
        printf("        %s\n", out);
        U_ASSERT(strstr(out, "<") != NULL);          /* left alone */
        U_ASSERT(strstr(out, "u003c") == NULL);
    }
    U_TEST("composition: </script> broken up only when embedding in HTML") {
        char js[256];
        snprintf(js, sizeof(js), "var s = \"</script><img onerror=alert(1)>\";");
        u_js_for_script(js, out, sizeof(out));
        printf("        %s\n", out);
        U_ASSERT(strstr(out, "</script") == NULL);   /* cannot close the element */
        U_ASSERT(strstr(out, "<\\/script") != NULL); /* and JS still reads it as "</script" */
    }
    U_TEST("composition: ordinary < is untouched") {
        u_js_for_script("if (a < b) { x(); }", out, sizeof(out));
        U_ASSERT_EQ_STR(out, "if (a < b) { x(); }");
    }
    U_TEST("js encoder: U+2028 / U+2029 escaped") {
        /* split literals: C hex escapes are GREEDY, so "\xa8b" would parse
           as hex a8b and overflow. */
        u_js_string("a" "\xe2\x80\xa8" "b" "\xe2\x80\xa9" "c", out, sizeof(out));
        printf("        %s\n", out);
        U_ASSERT(strstr(out, "\\u2028") != NULL);
        U_ASSERT(strstr(out, "\\u2029") != NULL);
    }
    U_TEST("js encoder: ordinary JSON escapes still correct") {
        u_js_string("he said \"hi\"\nnext\\path", out, sizeof(out));
        printf("        %s\n", out);
        U_ASSERT(strstr(out, "\\\"") != NULL);
        U_ASSERT(strstr(out, "\\n") != NULL);
        U_ASSERT(strstr(out, "\\\\") != NULL);
    }
    U_TEST("js encoder: scalars") {
        u_js_int(42, out, sizeof(out));       U_ASSERT_EQ_STR(out, "42");
        u_js_bool(1, out, sizeof(out));       U_ASSERT_EQ_STR(out, "true");
        u_js_null(out, sizeof(out));          U_ASSERT_EQ_STR(out, "null");
        u_js_num(1.5, out, sizeof(out));      U_ASSERT(strstr(out,"1.5") != NULL);
        u_js_num(0.0/0.0, out, sizeof(out));  U_ASSERT_EQ_STR(out, "null");  /* NaN has no JSON spelling */
    }
    U_TEST("js encoder: re-escaping an existing JSON document for <script>") {
        u_js_from_json("{\"a\":\"</script>\",\"b\":1}", out, sizeof(out));
        printf("        %s\n", out);
        U_ASSERT(strstr(out, "</script>") == NULL);
        U_ASSERT(strstr(out, "\"b\":1") != NULL);      /* structure preserved */
    }
    U_TEST("js encoder: refuses to overflow the buffer") {
        char tiny[8];
        U_ASSERT_EQ_INT((int)u_js_string("a much longer string than fits", tiny, sizeof(tiny)), -1);
    }
    return u_test_summary();
}
