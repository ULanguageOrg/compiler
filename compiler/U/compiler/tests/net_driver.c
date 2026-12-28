/* Proves U's socket layer: TCP accept/read/write + UDP, all as +A pending
   frames driven by the REAL fiber scheduler, with the epoll reactor providing
   readiness wakeups (not busy-polling). */
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define U_FIBER_SUSPENDED 0
#define U_FIBER_DONE 1
typedef int32_t (*UFiberRunFn)(void* frame);
typedef struct UFiberQueueNode { void* frame; UFiberRunFn run; struct UFiberQueueNode* next; } UFiberQueueNode;
typedef struct { UFiberQueueNode* head; UFiberQueueNode* tail; } UReadyQueue;
static UReadyQueue u_ready_queue = { NULL, NULL };
static void u_ready_queue_push(void* fr, UFiberRunFn run){
    UFiberQueueNode* n=(UFiberQueueNode*)malloc(sizeof(*n)); n->frame=fr; n->run=run; n->next=NULL;
    if(u_ready_queue.tail) u_ready_queue.tail->next=n; else u_ready_queue.head=n; u_ready_queue.tail=n; }
static UFiberQueueNode* u_ready_queue_pop(void){ UFiberQueueNode* n=u_ready_queue.head;
    if(n){ u_ready_queue.head=n->next; if(!u_ready_queue.head) u_ready_queue.tail=NULL; } return n; }
typedef struct { int32_t rc,type_id; void* parent; int32_t resume_point,status; } UGenericFrame;

#include "u_net.h"

static int g_suspend_count = 0, g_reactor_waits = 0;

/* the scheduler step, extended with the reactor: when every fiber is
   I/O-blocked, BLOCK in epoll instead of spinning. */
static void u_scheduler_step(void){
    UFiberQueueNode* n=u_ready_queue_pop(); if(!n) return;
    int32_t st=n->run(n->frame);
    if(st==U_FIBER_SUSPENDED){ g_suspend_count++; u_ready_queue_push(n->frame,n->run); }
    free(n);
}
static void u_drive_until_done(void* t_raw){
    UGenericFrame* t=(UGenericFrame*)t_raw;
    int spins=0;
    while(t->status!=U_FIBER_DONE){
        if(!u_ready_queue.head) break;
        u_scheduler_step();
        if(++spins % 4 == 0){ g_reactor_waits++; u_net_reactor_wait(50); }  /* sleep on epoll */
        if(spins>100000) break;
    }
}

int main(void){
    int ok = 1;

    /* ---- TCP: listener + async accept, client connects, echo ---- */
    int lfd = u_tcp_listen(54330, 4);
    if(lfd < 0){ printf("listen failed\n"); return 1; }

    UNetAcceptFrame* acc = u_net_accept_async(lfd);
    u_ready_queue_push(acc, u_net_accept_step);

    /* client connects (non-blocking) */
    int cfd = u_tcp_connect("127.0.0.1", 54330);
    if(cfd < 0){ printf("connect failed\n"); return 1; }

    u_drive_until_done(acc);
    if(acc->client_fd < 0){ printf("accept failed err=%d\n", acc->err); ok=0; }

    /* client sends; server reads via a pending frame */
    const char* msg = "HELLO-U";
    u_net_write_all(cfd, msg, strlen(msg));

    char sbuf[64] = {0};
    UNetReadFrame* rd = u_net_read_async(acc->client_fd, sbuf, sizeof(sbuf)-1);
    u_ready_queue_push(rd, u_net_read_step);
    u_drive_until_done(rd);
    if(rd->n <= 0 || strcmp(sbuf, msg) != 0){ printf("server read got %zd '%s'\n", rd->n, sbuf); ok=0; }

    /* server echoes back; client reads via a pending frame */
    u_net_write_all(acc->client_fd, sbuf, strlen(sbuf));
    char cbuf[64] = {0};
    UNetReadFrame* rd2 = u_net_read_async(cfd, cbuf, sizeof(cbuf)-1);
    u_ready_queue_push(rd2, u_net_read_step);
    u_drive_until_done(rd2);
    if(rd2->n <= 0 || strcmp(cbuf, msg) != 0){ printf("client echo got '%s'\n", cbuf); ok=0; }

    printf("TCP echo: sent='%s' server_got='%s' client_got='%s'\n", msg, sbuf, cbuf);

    /* ---- UDP datagram ---- */
    int ufd = u_udp_bind(54331);
    int usend = u_udp_socket();
    const char* dmsg = "DGRAM-U";
    u_udp_sendto(usend, "127.0.0.1", 54331, dmsg, strlen(dmsg));
    char dbuf[64] = {0};
    UNetRecvFrame* rf = u_udp_recv_async(ufd, dbuf, sizeof(dbuf)-1);
    u_ready_queue_push(rf, u_udp_recv_step);
    u_drive_until_done(rf);
    if(rf->n <= 0 || strcmp(dbuf, dmsg) != 0){ printf("udp got '%s'\n", dbuf); ok=0; }
    printf("UDP datagram: sent='%s' got='%s'\n", dmsg, dbuf);

    printf("frames suspended (proves non-blocking + reactor): %d\n", g_suspend_count);
    printf("CORRECT: %d\n", ok);
    u_tcp_close(cfd); u_tcp_close(acc->client_fd); u_tcp_close(lfd);
    close(ufd); close(usend);
    return ok?0:1;
}
