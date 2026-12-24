
#include "u_tls.h"
#include "u_net.h"
#include <stdio.h>
#include <string.h>
int main(void){
    int ok=1;
    int fd = u_tcp_connect("127.0.0.1", 8443);
    if(fd<0){ printf("connect failed\n"); return 1; }

    UTls t;
    /* self-signed cert in the test, so verification is off HERE only.
       The CA-trust path is exercised separately below. */
    if(u_tls_client(&t, fd, "localhost", 0)){ printf("tls_client: %s\n", t.err); return 1; }

    UTlsStatus st; int spins=0;
    for(;;){
        st = u_tls_handshake(&t);
        if(st==U_TLS_OK) break;
        if(st==U_TLS_ERROR){ printf("handshake failed: %s\n", t.err); return 1; }
        /* WANT_READ / WANT_WRITE -> in a fiber this suspends to the reactor */
        spins++;
        /* WANT_READ / WANT_WRITE tells us WHICH direction to wait on; a fiber
           would suspend here and let the reactor wake it. */
        { int fds[1]={fd}; int evs[1]={ st==U_TLS_WANT_WRITE?U_SEL_WRITE:U_SEL_READ };
          int rdy[1]={0}; u_net_select(fds,evs,rdy,1,1000); }
        if(spins>500){ printf("handshake stalled\n"); return 1; }
    }
    printf("handshake OK after %d suspensions\n", spins);
    printf("protocol=%s cipher=%s\n", u_tls_version(&t), u_tls_cipher(&t));
    if(strncmp(u_tls_version(&t),"TLSv1.",6)) ok=0;

    const char* req="GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
    long w = u_tls_write(&t, req, strlen(req), &st);
    printf("wrote %ld bytes\n", w);
    if(w<=0) ok=0;

    char buf[4096]; size_t total=0;
    for(;;){
        long n = u_tls_read(&t, buf+total, sizeof(buf)-total-1, &st);
        if(n>0){ total+=(size_t)n; continue; }
        if(st==U_TLS_WANT_READ||st==U_TLS_WANT_WRITE){
            int fds[1]={fd}; int evs[1]={ st==U_TLS_WANT_WRITE?U_SEL_WRITE:U_SEL_READ };
            int rdy[1]={0};
            if(u_net_select(fds,evs,rdy,1,1000)<=0) break;
            continue; }
        break;
    }
    buf[total]=0;
    printf("read %zu bytes, status line: %.30s\n", total, buf);
    if(!strstr(buf,"200")) ok=0;
    if(!strstr(buf,"secure hello from TLS")) ok=0;
    u_tls_close(&t); u_tcp_close(fd);

    /* Verification ON against a self-signed cert MUST fail — that is the
       property that makes TLS worth anything. */
    int fd2 = u_tcp_connect("127.0.0.1", 8443);
    UTls t2;
    u_tls_client(&t2, fd2, "localhost", 1);
    int rejected=0; spins=0;
    for(;;){
        UTlsStatus s2 = u_tls_handshake(&t2);
        if(s2==U_TLS_OK) break;
        if(s2==U_TLS_ERROR){ rejected=1; break; }
        if(++spins>300) break;
        { int fds[1]={fd2}; int evs[1]={ s2==U_TLS_WANT_WRITE?U_SEL_WRITE:U_SEL_READ };
          int rdy[1]={0}; u_net_select(fds,evs,rdy,1,1000); }
    }
    printf("verified handshake vs self-signed rejected: %d\n", rejected);
    if(!rejected){ printf("SELF-SIGNED CERT ACCEPTED WITH VERIFY ON\n"); ok=0; }
    u_tls_close(&t2); u_tcp_close(fd2);

    printf("CORRECT: %d\n", ok);
    return ok?0:1;
}
