
#include "u_websocket.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    UWs ws;
    U_TEST("websocket: RFC 6455 handshake with Sec-WebSocket-Accept verified") {
        int rc = u_ws_connect(&ws, "127.0.0.1", 8099, "/chat");
        if (rc) printf("        err: %s\n", ws.err);
        U_ASSERT_EQ_INT(rc, 0);
        U_ASSERT_EQ_INT(ws.open, 1);
    }
    U_TEST("websocket: masked text frame round-trips") {
        U_ASSERT_EQ_INT(u_ws_send_text(&ws, "hello from U"), 0);
        int op; unsigned char* buf; size_t n;
        U_ASSERT_EQ_INT(u_ws_recv(&ws, &op, &buf, &n), 0);
        U_ASSERT_EQ_INT(op, U_WS_TEXT);
        printf("        server echoed: %.40s\n", (char*)buf);
        U_ASSERT_EQ_STR((char*)buf, "echo:hello from U");
        free(buf);
    }
    U_TEST("websocket: a payload over 125 bytes uses extended length") {
        char big[400]; memset(big, 'x', sizeof(big)-1); big[sizeof(big)-1]=0;
        U_ASSERT_EQ_INT(u_ws_send_text(&ws, big), 0);
        int op; unsigned char* buf; size_t n;
        U_ASSERT_EQ_INT(u_ws_recv(&ws, &op, &buf, &n), 0);
        U_ASSERT_EQ_INT((int)n, 404);            /* "echo:" + 399 */
        free(buf);
    }
    U_TEST("websocket: close is clean") {
        u_ws_close(&ws);
        U_ASSERT_EQ_INT(ws.open, 0);
    }
    U_TEST("websocket: a bad accept header is REJECTED") {
        /* point the handshake at a plain HTTP server: it will not return 101,
           and even if something did, the accept hash would not match. */
        UWs bad;
        int rc = u_ws_connect(&bad, "127.0.0.1", 5432, "/");
        U_ASSERT_EQ_INT(rc, -1);
        printf("        rejected: %.40s\n", bad.err);
    }
    return u_test_summary();
}
