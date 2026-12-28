/* Forces the suspend->reactor-wake path: start an accept with NO client
   waiting, step the scheduler (must SUSPEND), THEN connect, and verify the
   reactor wakes the frame to completion. This is what proves sockets are
   genuinely non-blocking +A values driven by readiness, not lucky fast paths. */
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#define U_FIBER_SUSPENDED 0
#define U_FIBER_DONE 1
typedef int32_t (*UFiberRunFn)(void*);
#include "u_net.h"

int main(void){
    int lfd = u_tcp_listen(54340, 4);
    if(lfd<0){ printf("listen failed\n"); return 1; }

    UNetAcceptFrame* acc = u_net_accept_async(lfd);

    /* Step it several times with NO client — must stay SUSPENDED every time. */
    int suspends = 0;
    for(int i=0;i<5;i++){
        int32_t st = u_net_accept_step(acc);
        if(st == U_NET_SUSPENDED) suspends++;
    }
    printf("steps with no client -> suspended %d/5 (want 5)\n", suspends);

    /* It should now be registered with the reactor. Prove the reactor reports
       nothing ready yet. */
    int ready_before = u_net_reactor_wait(50);
    printf("reactor ready-count before connect: %d (want 0)\n", ready_before);

    /* NOW connect. The reactor should report the listener readable. */
    int cfd = u_tcp_connect("127.0.0.1", 54340);
    int ready_after = u_net_reactor_wait(1000);
    printf("reactor ready-count after connect: %d (want >=1)\n", ready_after);

    /* Stepping again must now COMPLETE the accept. */
    int32_t st = u_net_accept_step(acc);
    printf("accept after wake: status=%d fd=%d\n", st, acc->client_fd);

    int ok = (suspends==5) && (ready_before==0) && (ready_after>=1)
             && (st==U_NET_DONE) && (acc->client_fd>=0);
    printf("CORRECT: %d\n", ok);
    u_tcp_close(cfd); u_tcp_close(acc->client_fd); u_tcp_close(lfd);
    return ok?0:1;
}
