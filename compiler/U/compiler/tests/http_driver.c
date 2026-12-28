
#include "u_http.h"
#include "u_sched.h"
#include <stdio.h>
#include <string.h>

/* U's scheduler slice */
typedef int32_t (*RunFn)(void*);
typedef struct QN { void* fr; RunFn run; struct QN* next; } QN;
static QN *qh=NULL,*qt=NULL;
static void push(void* fr, RunFn r){ QN* n=malloc(sizeof(QN)); n->fr=fr;n->run=r;n->next=NULL;
  if(qt) qt->next=n; else qh=n; qt=n; }
static QN* pop(void){ QN* n=qh; if(n){ qh=n->next; if(!qh) qt=NULL; } return n; }
typedef struct { int32_t rc,tid; void* parent; int32_t rp, status; } Frame;
static int g_susp=0, g_other=0;

typedef struct { int32_t rc,tid; void* parent; int32_t rp, status; int n; } Tick;
static int32_t tick(void* f){ Tick* t=(Tick*)f; t->n++; g_other++;
  if(t->n>=3){ t->status=1; return 1; } return 0; }

static void drive(void* target){
  Frame* t=(Frame*)target; int spins=0;
  while(t->status != 1){
    QN* n=pop(); if(!n){ u_net_reactor_wait(50); continue; }
    int32_t st=n->run(n->fr);
    if(st==0){ g_susp++; push(n->fr,n->run); }
    free(n);
    if(++spins%3==0) u_net_reactor_wait(20);
    if(spins>200000) break;
  }
}

int main(int argc, char** argv){
    uint16_t port = (argc>1)? (uint16_t)atoi(argv[1]) : 8099;
    int ok=1;

    /* GET */
    UHttpFrame* req = u_http_get("127.0.0.1", port, "/hello");
    push(req, u_http_step);
    Tick* t = calloc(1,sizeof(Tick));
    push(t, tick);                       /* concurrent fiber */
    drive(req);

    printf("GET  status=%d phase=%d body_len=%d\n", req->code, req->phase, (int)req->body_len);
    if(req->body) printf("GET  body=%.60s\n", req->body);
    if(req->code != 200) ok=0;
    if(!req->body || strstr(req->body,"hello from python")==NULL) ok=0;

    /* POST with a body */
    UHttpFrame* p = u_http_post("127.0.0.1", port, "/echo", "name=U&kind=lang",
                                "application/x-www-form-urlencoded");
    push(p, u_http_step);
    drive(p);
    printf("POST status=%d body=%.60s\n", p->code, p->body?p->body:"(none)");
    if(p->code != 200) ok=0;
    if(!p->body || strstr(p->body,"name=U")==NULL) ok=0;

    /* 404 handled as a normal response, not an error */
    UHttpFrame* nf = u_http_get("127.0.0.1", port, "/nope");
    push(nf, u_http_step); drive(nf);
    printf("404  status=%d (want 404)\n", nf->code);
    if(nf->code != 404) ok=0;

    printf("frames suspended=%d concurrent-fiber steps=%d\n", g_susp, g_other);
    if(g_susp == 0) ok=0;                /* must have actually suspended */
    if(g_other == 0) ok=0;               /* must have interleaved */

    u_http_free(req); u_http_free(p); u_http_free(nf);
    printf("CORRECT: %d\n", ok);
    return ok?0:1;
}
