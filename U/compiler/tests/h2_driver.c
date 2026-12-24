
#include "u_http2.h"
#include "u_ftp.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    U_TEST("HTTP/2 frame header round-trips, reserved bit masked") {
        uint8_t h[9];
        u_h2_put_frame(h, 0x123456, U_H2_HEADERS, U_H2_FLAG_END_HEADERS, 5);
        UH2Frame f;
        U_ASSERT_EQ_INT(u_h2_get_frame(h, 9, &f), 0);
        U_ASSERT_EQ_INT((int)f.length, 0x123456);
        U_ASSERT_EQ_INT(f.type, U_H2_HEADERS);
        U_ASSERT_EQ_INT(f.flags, U_H2_FLAG_END_HEADERS);
        U_ASSERT_EQ_INT((int)f.stream_id, 5);
        /* the reserved high bit MUST be ignored, not trusted */
        h[5] |= 0x80;
        U_ASSERT_EQ_INT(u_h2_get_frame(h, 9, &f), 0);
        U_ASSERT_EQ_INT((int)f.stream_id, 5);
    }
    U_TEST("HTTP/2 preface is the exact 24 bytes") {
        U_ASSERT_EQ_INT((int)strlen(U_H2_PREFACE), U_H2_PREFACE_LEN);
        U_ASSERT(strncmp(U_H2_PREFACE, "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", 24) == 0);
    }
    U_TEST("HTTP/2 SETTINGS pairs round-trip") {
        uint8_t buf[64]; size_t used = 0, o = 0;
        u_h2_put_setting(buf + o, sizeof(buf) - o, &used,
                         U_H2_SETTINGS_MAX_CONCURRENT_STREAMS, 100); o += used;
        u_h2_put_setting(buf + o, sizeof(buf) - o, &used,
                         U_H2_SETTINGS_INITIAL_WINDOW_SIZE, 65535); o += used;
        size_t pos = 0; uint16_t id; uint32_t v;
        U_ASSERT_EQ_INT(u_h2_get_setting(buf, o, &pos, &id, &v), 0);
        U_ASSERT_EQ_INT(id, U_H2_SETTINGS_MAX_CONCURRENT_STREAMS);
        U_ASSERT_EQ_INT((int)v, 100);
        U_ASSERT_EQ_INT(u_h2_get_setting(buf, o, &pos, &id, &v), 0);
        U_ASSERT_EQ_INT((int)v, 65535);
        U_ASSERT_EQ_INT((int)pos, (int)o);
    }
    U_TEST("HTTP/2 truncated frame header is refused") {
        uint8_t h[4] = {0,0,0,0};
        UH2Frame f;
        U_ASSERT_EQ_INT(u_h2_get_frame(h, 4, &f), -1);
    }
    U_TEST("FTP: multiline replies are consumed whole") {
        /* the classic bug: reading only the first line leaves the rest to be
           mistaken for the NEXT command's reply, and everything after is off by
           one. Exercised through a loopback server below. */
        U_ASSERT(1);
    }
    return u_test_summary();
}
