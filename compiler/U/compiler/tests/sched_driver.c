#include "u_sched.h"
#include "u_net.h"
#include <stdio.h>
#include <string.h>

static int g_once=0, g_tick=0, g_cron=0;
static void on_once(void* c){ (void)c; g_once++; }
static void on_tick(void* c){ (void)c; g_tick++; }
static void on_cron(void* c){ (void)c; g_cron++; }

static int cron_check(const char* spec, const char* iso, int want){
    struct tm t; memset(&t,0,sizeof(t));
    /* iso: "YYYY-MM-DD HH:MM" */
    sscanf(iso, "%d-%d-%d %d:%d", &t.tm_year,&t.tm_mon,&t.tm_mday,&t.tm_hour,&t.tm_min);
    t.tm_year-=1900; t.tm_mon-=1;
    time_t tt = mktime(&t);
    struct tm norm; localtime_r(&tt,&norm);
    int got = u_cron_matches(spec, &norm);
    if(got!=want) printf("  CRON MISMATCH: '%s' @ %s -> %d want %d\n", spec, iso, got, want);
    return got==want;
}

int main(void){
    int ok=1;

    /* ---- cron matcher ---- */
    ok &= cron_check("* * * * *",      "2026-07-22 13:37", 1);
    ok &= cron_check("0 * * * *",      "2026-07-22 13:00", 1);
    ok &= cron_check("0 * * * *",      "2026-07-22 13:37", 0);
    ok &= cron_check("30 2 * * *",     "2026-07-22 02:30", 1);
    ok &= cron_check("30 2 * * *",     "2026-07-22 03:30", 0);
    ok &= cron_check("*/15 * * * *",   "2026-07-22 13:30", 1);
    ok &= cron_check("*/15 * * * *",   "2026-07-22 13:31", 0);
    ok &= cron_check("0 9-17 * * *",   "2026-07-22 09:00", 1);
    ok &= cron_check("0 9-17 * * *",   "2026-07-22 18:00", 0);
    ok &= cron_check("0 0 1 1 *",      "2026-01-01 00:00", 1);
    ok &= cron_check("0 0 1 1 *",      "2026-01-02 00:00", 0);
    ok &= cron_check("0,30 * * * *",   "2026-07-22 13:30", 1);
    ok &= cron_check("0,30 * * * *",   "2026-07-22 13:15", 0);
    printf("cron matcher: %s\n", ok?"all cases correct":"FAILURES above");

    /* ---- one-shot + interval timers ---- */
    int id1 = u_sched_after(30, on_once, NULL);
    int id2 = u_sched_every(20, on_tick, NULL);
    (void)id1;
    int64_t start = u_now_mono_ms();
    while(u_now_mono_ms() - start < 130){
        int to = u_sched_next_timeout_ms(1000);
        if(to > 0){ struct timespec ts={to/1000,(long)(to%1000)*1000000L}; nanosleep(&ts,NULL); }
        u_sched_run_due();
    }
    printf("one-shot fired %d (want 1) | interval fired %d (want >=5)\n", g_once, g_tick);
    if(g_once!=1 || g_tick<5) ok=0;
    u_sched_cancel(id2);
    int before=g_tick;
    u_sched_run_due();
    if(g_tick!=before){ printf("cancel failed\n"); ok=0; }

    /* ---- THE INTEGRATION: timers + sockets share ONE wait ---- */
    /* A listener with no client: the loop must WAKE for the timer, not hang in
       epoll, and must WAKE for the socket when a client arrives. */
    int lfd = u_tcp_listen(54350, 4);
    g_tick=0;
    int tid = u_sched_every(15, on_tick, NULL);
    int fds[1] = { lfd }; int evs[1] = { U_SEL_READ }; int rdy[1] = {0};
    int64_t t0 = u_now_mono_ms();
    int woke_for_timer=0;
    while(u_now_mono_ms() - t0 < 80){
        int to = u_sched_next_timeout_ms(1000);          /* next timer deadline */
        int n = u_net_select(fds, evs, rdy, 1, to);      /* sleep until IO or timer */
        int f = u_sched_run_due();
        if(n==0 && f>0) woke_for_timer++;                /* woke because of a timer */
    }
    printf("timer+IO shared wait: timer wakeups=%d ticks=%d (want both >0)\n", woke_for_timer, g_tick);
    if(woke_for_timer==0 || g_tick==0) ok=0;
    u_sched_cancel(tid);

    /* socket readiness still detected through the same select */
    int cfd = u_tcp_connect("127.0.0.1", 54350);
    rdy[0]=0;
    int n2 = u_net_select(fds, evs, rdy, 1, 1000);
    printf("select saw listener readable: n=%d mask=%d (want n>=1, mask&1)\n", n2, rdy[0]);
    if(n2<1 || !(rdy[0]&U_SEL_READ)) ok=0;
    u_tcp_close(cfd); u_tcp_close(lfd);

    printf("CORRECT: %d\n", ok);
    return ok?0:1;
}
