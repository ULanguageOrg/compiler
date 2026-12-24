
#include "u_tls.h"
#include "u_net.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>

static int drive(UTls* t, int fd){
    for(int i=0;i<600;i++){
        UTlsStatus st = u_tls_handshake(t);
        if(st==U_TLS_OK) return 1;
        if(st==U_TLS_ERROR) return 0;
        int fds[1]={fd}; int evs[1]={ st==U_TLS_WANT_WRITE?U_SEL_WRITE:U_SEL_READ };
        int rdy[1]={0}; u_net_select(fds,evs,rdy,1,1000);
    }
    return 0;
}
static int fetch(UTls* t, int fd, char* out, size_t cap){
    const char* req="GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
    UTlsStatus st;
    /* the write itself can defer on a non-blocking socket -- loop it */
    size_t sent=0, len=strlen(req);
    for(int i=0;i<600 && sent<len;i++){
        long w=u_tls_write(t, req+sent, len-sent, &st);
        if(w>0){ sent+=(size_t)w; continue; }
        if(st==U_TLS_WANT_READ||st==U_TLS_WANT_WRITE){
            int fds[1]={fd}; int evs[1]={ st==U_TLS_WANT_WRITE?U_SEL_WRITE:U_SEL_READ };
            int rdy[1]={0}; u_net_select(fds,evs,rdy,1,1000); continue;
        }
        printf("        write failed st=%d err=%s\n",(int)st,t->err);
        return 0;
    }
    size_t total=0;
    for(;;){
        long n=u_tls_read(t, out+total, cap-total-1, &st);
        if(n>0){ total+=(size_t)n; continue; }
        if(st==U_TLS_WANT_READ||st==U_TLS_WANT_WRITE){
            int fds[1]={fd}; int evs[1]={U_SEL_READ}; int rdy[1]={0};
            if(u_net_select(fds,evs,rdy,1,1000)<=0) break;
            continue;
        }
        break;
    }
    out[total]=0; return (int)total;
}

int main(void){
    char buf[8192];

    U_TEST("mutual TLS: client certificate accepted by a CERT_REQUIRED server") {
        int fd=u_tcp_connect("127.0.0.1",8444);
        U_ASSERT(fd>=0);
        UTls t;
        U_ASSERT_EQ_INT(u_tls_client(&t,fd,"localhost",1), 0);
        U_ASSERT_EQ_INT(u_tls_use_ca_file(&t,"/tmp/pki/ca.crt"), 0);
        U_ASSERT_EQ_INT(u_tls_use_client_cert(&t,"/tmp/pki/cli.crt","/tmp/pki/cli.key"), 0);
        int hs=drive(&t,fd);
        if(!hs) printf("        handshake err: %s\n", t.err);
        U_ASSERT_EQ_INT(hs, 1);
        /* full verification against our CA must now PASS */
        U_ASSERT_EQ_INT((int)u_tls_verify_result(&t), 0);
        int n=fetch(&t,fd,buf,sizeof(buf));
        printf("        got %d bytes: [%.120s]\n", n, buf);
        U_ASSERT(n>0);
        U_ASSERT(strstr(buf,"mutual TLS ok")!=NULL);
        u_tls_close(&t); u_tcp_close(fd);
    }

    U_TEST("mutual TLS: WITHOUT a client cert the server rejects us") {
        int fd=u_tcp_connect("127.0.0.1",8444);
        UTls t;
        u_tls_client(&t,fd,"localhost",1);
        u_tls_use_ca_file(&t,"/tmp/pki/ca.crt");
        /* deliberately no client certificate */
        int hs=drive(&t,fd);
        int ok_read=0;
        if(hs){ int n=fetch(&t,fd,buf,sizeof(buf)); ok_read = (n>0 && strstr(buf,"mutual TLS ok")!=NULL); }
        U_ASSERT_EQ_INT(ok_read, 0);       /* must NOT get a successful response */
        u_tls_close(&t); u_tcp_close(fd);
    }

    U_TEST("TLS: a mismatched cert/key pair is caught at load time") {
        int fd=u_tcp_connect("127.0.0.1",8444);
        UTls t;
        u_tls_client(&t,fd,"localhost",0);
        /* client cert with the SERVER's key -- they do not match */
        int rc=u_tls_use_client_cert(&t,"/tmp/pki/cli.crt","/tmp/pki/srv.key");
        U_ASSERT_EQ_INT(rc, -1);
        U_ASSERT(strlen(t.err)>0);
        u_tls_close(&t); u_tcp_close(fd);
    }

    U_TEST("TLS: a session ticket is captured and can be handed to a new connection") {
        /* HONEST SCOPE: what this proves is that the NewSessionTicket callback
           fires and the saved session is ACCEPTED by a fresh connection. It
           does NOT prove an actually-resumed handshake -- against Python's test
           server OpenSSL reports the negotiated session as non-resumable, and
           SSL_session_reused() stays 0. The API is in place; a demonstrated
           resumption needs a server that issues resumable tickets. */
        int fd=u_tcp_connect("127.0.0.1",8444);
        UTls t;
        u_tls_client(&t,fd,"localhost",1);
        u_tls_use_ca_file(&t,"/tmp/pki/ca.crt");
        u_tls_use_client_cert(&t,"/tmp/pki/cli.crt","/tmp/pki/cli.key");
        U_ASSERT_EQ_INT(drive(&t,fd), 1);
        fetch(&t,fd,buf,sizeof(buf));
        U_ASSERT(t.captured != NULL);            /* the ticket callback fired */
        UTlsSession sess = u_tls_save_session(&t);
        U_ASSERT(sess.s != NULL);
        U_ASSERT_EQ_INT(u_tls_was_resumed(&t), 0);   /* first is a full handshake */
        u_tls_close(&t); u_tcp_close(fd);

        int fd2=u_tcp_connect("127.0.0.1",8444);
        UTls t2;
        u_tls_client(&t2,fd2,"localhost",1);
        u_tls_use_ca_file(&t2,"/tmp/pki/ca.crt");
        u_tls_use_client_cert(&t2,"/tmp/pki/cli.crt","/tmp/pki/cli.key");
        U_ASSERT_EQ_INT(u_tls_resume_session(&t2,&sess), 0);   /* accepted */
        U_ASSERT_EQ_INT(drive(&t2,fd2), 1);                    /* still connects */
        printf("        resumed=%d (0 here: see scope note)\n", u_tls_was_resumed(&t2));
        u_tls_free_session(&sess);
        u_tls_close(&t2); u_tcp_close(fd2);
    }

    return u_test_summary();
}
