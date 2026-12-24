#include "webgpu.h"
#include "wgpu.h"
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <stdlib.h>
#include <stdbool.h>
#define U_FIBER_SUSPENDED 0
#define U_FIBER_DONE 1
typedef int32_t (*UFiberRunFn)(void* frame);
typedef struct UFiberQueueNode { void* frame; UFiberRunFn run; struct UFiberQueueNode* next; } UFiberQueueNode;
typedef struct { UFiberQueueNode* head; UFiberQueueNode* tail; } UReadyQueue;
static UReadyQueue u_ready_queue = { NULL, NULL };
static void u_ready_queue_push(void* frame, UFiberRunFn run){
    UFiberQueueNode* n=(UFiberQueueNode*)malloc(sizeof(UFiberQueueNode)); n->frame=frame; n->run=run; n->next=NULL;
    if(u_ready_queue.tail) u_ready_queue.tail->next=n; else u_ready_queue.head=n; u_ready_queue.tail=n; }
static UFiberQueueNode* u_ready_queue_pop(void){ UFiberQueueNode* n=u_ready_queue.head;
    if(n){ u_ready_queue.head=n->next; if(!u_ready_queue.head) u_ready_queue.tail=NULL; } return n; }
static int g_steps_total=0;
static void u_scheduler_step(void){ UFiberQueueNode* n=u_ready_queue_pop(); if(!n) return; g_steps_total++;
    int32_t s=n->run(n->frame); if(s==U_FIBER_SUSPENDED) u_ready_queue_push(n->frame,n->run); free(n); }
typedef struct { int32_t rc,type_id; void* parent; int32_t resume_point,status; } UGenericFrame;
static void u_drive_until_done(void* t_raw){ UGenericFrame* t=(UGenericFrame*)t_raw;
    while(t->status!=U_FIBER_DONE){ if(!u_ready_queue.head) break; u_scheduler_step(); } }
#include "u_gpu_async.h"
typedef struct{WGPUAdapter a;int d;}AR; static void oa(WGPURequestAdapterStatus s,WGPUAdapter a,WGPUStringView m,void*u,void*v){((AR*)u)->a=a;((AR*)u)->d=1;}
typedef struct{WGPUDevice dv;int d;}DR; static void od(WGPURequestDeviceStatus s,WGPUDevice dv,WGPUStringView m,void*u,void*v){((DR*)u)->dv=dv;((DR*)u)->d=1;}
typedef struct { int32_t rc,type_id; void* parent; int32_t resume_point,status; int steps; } CounterFrame;
static int32_t counter_step(void* fr){ CounterFrame* c=(CounterFrame*)fr; c->steps++; if(c->steps>=2){ c->status=U_FIBER_DONE; return U_FIBER_DONE; } return U_FIBER_SUSPENDED; }
static const char* WGSL="@group(0) @binding(0) var<storage, read> inp:array<i32>;\n@group(0) @binding(1) var<storage,read_write> outp:array<i32>;\n@compute @workgroup_size(64)\nfn main(@builtin(global_invocation_id) gid:vec3<u32>){let i=gid.x; if(i<arrayLength(&inp)){let x=inp[i]; outp[i]=x*3+1;}}\n";
int main(void){
    WGPUInstance inst=wgpuCreateInstance(NULL);
    AR ar={0}; WGPURequestAdapterCallbackInfo aci={0}; aci.mode=WGPUCallbackMode_AllowProcessEvents; aci.callback=oa; aci.userdata1=&ar;
    wgpuInstanceRequestAdapter(inst,NULL,aci); while(!ar.d) wgpuInstanceProcessEvents(inst);
    DR dr={0}; WGPURequestDeviceCallbackInfo dci={0}; dci.mode=WGPUCallbackMode_AllowProcessEvents; dci.callback=od; dci.userdata1=&dr;
    wgpuAdapterRequestDevice(ar.a,NULL,dci); while(!dr.d) wgpuInstanceProcessEvents(inst);
    WGPUQueue q=wgpuDeviceGetQueue(dr.dv);
    int32_t in[10]; for(int i=0;i<10;i++) in[i]=i+1;
    UGpuMapFrame* pending=u_gpu_map_dispatch(inst,dr.dv,q,WGSL,in,10);
    printf("frame status right after dispatch (0=SUSPENDED): %d\n", pending->status);
    CounterFrame* cf=(CounterFrame*)calloc(1,sizeof(CounterFrame));
    /* counter pushed FIRST — proves the scheduler interleaves it before the GPU frame completes */
    u_ready_queue_push(cf, counter_step);
    u_ready_queue_push(pending, u_gpu_map_step);
    u_drive_until_done(pending);
    int ok=1; for(int i=0;i<10;i++) if(pending->out[i]!=(i+1)*3+1) ok=0;
    printf("gpu result correct: %d | concurrent fiber steps: %d | total sched steps: %d\n", ok, cf->steps, g_steps_total);
    printf("CORRECT: %d\n", ok && cf->steps>=1);
    return (ok && cf->steps>=1)?0:1;
}
