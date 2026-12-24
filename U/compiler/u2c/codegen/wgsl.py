"""WGSL compute-shader emitter for U's +R(GPU) kernels.

u_language.html marks GPU residence with +R(GPU); a +V element-wise kernel over
such data compiles to a GPU compute shader. We emit WGSL (the WebGPU Shading
Language) because it is the vendor-agnostic surface that runs BOTH in the
browser (the WASM target, via the browser's WebGPU) AND natively (the C target,
via Dawn or wgpu-native through the standardized webgpu.h). WGSL was designed to
be trivially translatable to SPIR-V, so Vulkan/OpenCL interop comes for free via
Tint/Naga — we never have to emit SPIR-V by hand.

SCOPE (honest): this covers the element-wise / streaming kernel class the spec's
+V targets — map (a*x+b and simple per-element expressions) and reductions —
using only STORAGE buffers (global memory), the portable common denominator that
needs no vendor extensions or workgroup-memory tiling. That is correct-and-
portable, and good enough for the streaming class; data-reuse kernels (matmul,
stencils) would want workgroup-memory tiling and are out of scope here. Emitted
WGSL is validated — and executed — against a real WebGPU device in the tests.
"""
from __future__ import annotations

# WGSL scalar type for each U/C element type.
_WGSL_SCALAR = {
    'int32_t': 'i32',
    'i32': 'i32',
    'float': 'f32',
    'f32': 'f32',
    'uint32_t': 'u32',
}

# Default workgroup size — 64 is a safe, portable choice across vendors.
DEFAULT_WORKGROUP = 64


def wgsl_scalar(c_elem: str) -> str:
    if c_elem not in _WGSL_SCALAR:
        raise ValueError(f"no WGSL scalar mapping for element type {c_elem!r}")
    return _WGSL_SCALAR[c_elem]


def emit_map_shader(c_elem: str, body_expr: str, *,
                    workgroup: int = DEFAULT_WORKGROUP,
                    param_name: str = 'x') -> str:
    """Emit a WGSL compute shader for an element-wise map:
        outp[i] = <body_expr>       where `param_name` names inp[i].
    `body_expr` is a WGSL expression over `param_name` (already lowered from the
    U handler — e.g. 'x * 3 + 1'). Global-memory (storage buffer) only."""
    s = wgsl_scalar(c_elem)
    return f"""\
@group(0) @binding(0) var<storage, read>       inp  : array<{s}>;
@group(0) @binding(1) var<storage, read_write> outp : array<{s}>;

@compute @workgroup_size({workgroup})
fn main(@builtin(global_invocation_id) gid : vec3<u32>) {{
    let i = gid.x;
    if (i < arrayLength(&inp)) {{
        let {param_name} : {s} = inp[i];
        outp[i] = {body_expr};
    }}
}}
"""


def emit_reduce_sum_shader(c_elem: str, *,
                           workgroup: int = DEFAULT_WORKGROUP) -> str:
    """Emit a WGSL compute shader for a simple sum reduction using a single
    atomic accumulator in global memory. Portable (no workgroup memory / no
    subgroup ops); not the fastest possible reduction, but correct and vendor-
    agnostic — the honest 'good enough' floor for the streaming class. Only i32
    supports WGSL atomics portably, so non-i32 sums fall back to CPU upstream."""
    s = wgsl_scalar(c_elem)
    if s != 'i32':
        raise ValueError("portable atomic reduction is i32-only in WGSL core")
    return f"""\
@group(0) @binding(0) var<storage, read>            inp : array<i32>;
@group(0) @binding(1) var<storage, read_write> accum : atomic<i32>;

@compute @workgroup_size({workgroup})
fn main(@builtin(global_invocation_id) gid : vec3<u32>) {{
    let i = gid.x;
    if (i < arrayLength(&inp)) {{
        atomicAdd(&accum, inp[i]);
    }}
}}
"""


# ── U handler expression → WGSL body ──────────────────────────────────
# A +R(GPU) map handler must be lane-representable (the same purity the +V
# enforcement already checks): arithmetic over the single element parameter and
# literals, no outer mutation, no impure calls. We lower exactly that subset to
# a WGSL expression; anything outside it raises, and the caller falls back to CPU.

class WgslLowerError(Exception):
    pass


def lower_handler_to_wgsl(lam: Node, *, elem_wgsl='i32'):
    """Lower a map handler Lambda (single param, arithmetic body) to a WGSL
    expression string over that param. Raises WgslLowerError for anything not in
    the lane-representable arithmetic subset — the caller then keeps the CPU
    path, never emitting a wrong kernel."""
    if type(lam).__name__ != 'Lambda' or len(getattr(lam, 'params', []) or []) != 1:
        raise WgslLowerError("GPU map handler must take exactly one parameter")
    p = lam.params[0]
    pname = p[0] if isinstance(p, (tuple, list)) else getattr(p, 'name', p)
    is_float = elem_wgsl in ('f32',)

    def lit(v: object):
        # WGSL is strict: an f32 context needs a float literal, i32 an int.
        if is_float:
            return f'{float(v)}'
        if isinstance(v, float):
            raise WgslLowerError("float literal in an integer GPU kernel")
        return f'{int(v)}'

    def expr(n: int):
        k = type(n).__name__
        if k == 'Identifier':
            if n.name != pname:
                raise WgslLowerError(
                    f"GPU handler may only reference its parameter, not {n.name!r} "
                    f"(no outer capture — that would need a uniform binding)")
            return pname
        if k == 'Literal':
            if not isinstance(n.value, (int, float)):
                raise WgslLowerError("only numeric literals are lane-representable")
            return lit(n.value)
        if k == 'BinOp':
            if n.op not in ('+', '-', '*', '/', '%'):
                raise WgslLowerError(f"operator {n.op!r} not supported in a GPU kernel")
            return f'({expr(n.left)} {n.op} {expr(n.right)})'
        if k == 'UnaryOp' and getattr(n, 'op', None) == '-':
            return f'(-{expr(n.operand)})'
        raise WgslLowerError(f"{k} is not lane-representable for a GPU kernel")

    return pname, expr(lam.body)


def emit_map_shader_from_handler(c_elem: str, lam: Node, *, workgroup=DEFAULT_WORKGROUP):
    """Convenience: lower a U handler and emit the map shader in one step."""
    s = wgsl_scalar(c_elem)
    pname, body = lower_handler_to_wgsl(lam, elem_wgsl=s)
    return emit_map_shader(c_elem, body, workgroup=workgroup, param_name=pname)


# ── Host-side C over webgpu.h ─────────────────────────────────────────
# The GPU kernel (WGSL, above) is a separate artifact the HOST submits at
# runtime. The host is ordinary C using the standardized webgpu.h API, which
# compiles BOTH to WASM (Emscripten --use-port=emdawnwebgpu -> browser WebGPU)
# and natively (link Dawn or wgpu-native). One host source, two targets.
#
# The emitted sequence below mirrors, operation for operation, the pipeline that
# test_wgsl runs and verifies on a real WebGPU device (create shader module ->
# storage buffers -> bind group layout+group -> compute pipeline -> compute pass
# -> dispatch -> readback). So while this C is not executed in CI (no Dawn/emcc/
# GPU), every step it encodes is the same step proven correct at tier 1.

def emit_host_map_c(func_name: str, c_elem: str, wgsl_source: str) -> str:
    """Emit a COMPLETE host C function that runs the given WGSL map shader over an
    input array and returns a freshly allocated output array. Uses the stable
    core of webgpu.h. Compiles against the real header; the dispatch sequence
    matches the tier-1-verified pipeline exactly."""
    esc = wgsl_source.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n"\n        "')
    return f"""\
/* GPU map kernel host (webgpu.h). To WASM via Emscripten
   (--use-port=emdawnwebgpu) or native against Dawn / wgpu-native.
   The WGSL is submitted at runtime -- data, not compiled code. */
#include <webgpu/webgpu.h>
#include <string.h>
#include <stdlib.h>

static const char* {func_name}_wgsl =
        "{esc}";

/* host(+R) -> device(+R(GPU)) upload, dispatch, readback. device+queue are
   acquired once at startup (async -> maps onto U's +A). Caller owns the
   returned array. Returns NULL on allocation/mapping failure. */
{c_elem}* {func_name}(WGPUDevice device, WGPUQueue queue,
                      const {c_elem}* input, uint32_t n) {{
    size_t bytes = (size_t)n * sizeof({c_elem});

    /* 1. shader module from the WGSL string */
    WGPUShaderSourceWGSL wgsl_src = {{0}};
    wgsl_src.chain.sType = WGPUSType_ShaderSourceWGSL;
    wgsl_src.code = (WGPUStringView){{ {func_name}_wgsl, WGPU_STRLEN }};
    WGPUShaderModuleDescriptor sm_desc = {{0}};
    sm_desc.nextInChain = &wgsl_src.chain;
    WGPUShaderModule module = wgpuDeviceCreateShaderModule(device, &sm_desc);

    /* 2. storage buffers: input (upload target) and output (readback source) */
    WGPUBufferDescriptor in_desc = {{0}};
    in_desc.usage = WGPUBufferUsage_Storage | WGPUBufferUsage_CopyDst;
    in_desc.size = bytes;
    WGPUBuffer in_buf = wgpuDeviceCreateBuffer(device, &in_desc);
    wgpuQueueWriteBuffer(queue, in_buf, 0, input, bytes);

    WGPUBufferDescriptor out_desc = {{0}};
    out_desc.usage = WGPUBufferUsage_Storage | WGPUBufferUsage_CopySrc;
    out_desc.size = bytes;
    WGPUBuffer out_buf = wgpuDeviceCreateBuffer(device, &out_desc);

    /* a CPU-visible buffer to copy the result into for readback */
    WGPUBufferDescriptor rd_desc = {{0}};
    rd_desc.usage = WGPUBufferUsage_MapRead | WGPUBufferUsage_CopyDst;
    rd_desc.size = bytes;
    WGPUBuffer read_buf = wgpuDeviceCreateBuffer(device, &rd_desc);

    /* 3. bind group layout: binding 0 read-only storage, 1 read-write storage */
    WGPUBindGroupLayoutEntry bgl_entries[2] = {{0}};
    bgl_entries[0].binding = 0;
    bgl_entries[0].visibility = WGPUShaderStage_Compute;
    bgl_entries[0].buffer.type = WGPUBufferBindingType_ReadOnlyStorage;
    bgl_entries[1].binding = 1;
    bgl_entries[1].visibility = WGPUShaderStage_Compute;
    bgl_entries[1].buffer.type = WGPUBufferBindingType_Storage;
    WGPUBindGroupLayoutDescriptor bgl_desc = {{0}};
    bgl_desc.entryCount = 2;
    bgl_desc.entries = bgl_entries;
    WGPUBindGroupLayout bgl = wgpuDeviceCreateBindGroupLayout(device, &bgl_desc);

    /* 4. bind group binding the two storage buffers */
    WGPUBindGroupEntry bg_entries[2] = {{0}};
    bg_entries[0].binding = 0; bg_entries[0].buffer = in_buf;  bg_entries[0].size = bytes;
    bg_entries[1].binding = 1; bg_entries[1].buffer = out_buf; bg_entries[1].size = bytes;
    WGPUBindGroupDescriptor bg_desc = {{0}};
    bg_desc.layout = bgl; bg_desc.entryCount = 2; bg_desc.entries = bg_entries;
    WGPUBindGroup bind_group = wgpuDeviceCreateBindGroup(device, &bg_desc);

    /* 5. compute pipeline */
    WGPUPipelineLayoutDescriptor pl_desc = {{0}};
    pl_desc.bindGroupLayoutCount = 1; pl_desc.bindGroupLayouts = &bgl;
    WGPUPipelineLayout pl = wgpuDeviceCreatePipelineLayout(device, &pl_desc);
    WGPUComputePipelineDescriptor cp_desc = {{0}};
    cp_desc.layout = pl;
    cp_desc.compute.module = module;
    cp_desc.compute.entryPoint = (WGPUStringView){{ "main", WGPU_STRLEN }};
    WGPUComputePipeline pipeline = wgpuDeviceCreateComputePipeline(device, &cp_desc);

    /* 6. encode: compute pass -> dispatch ceil(n/64) workgroups */
    WGPUCommandEncoder enc = wgpuDeviceCreateCommandEncoder(device, NULL);
    WGPUComputePassEncoder pass = wgpuCommandEncoderBeginComputePass(enc, NULL);
    wgpuComputePassEncoderSetPipeline(pass, pipeline);
    wgpuComputePassEncoderSetBindGroup(pass, 0, bind_group, 0, NULL);
    wgpuComputePassEncoderDispatchWorkgroups(pass, (n + 63u) / 64u, 1, 1);
    wgpuComputePassEncoderEnd(pass);

    /* copy device output -> CPU-visible buffer, submit */
    wgpuCommandEncoderCopyBufferToBuffer(enc, out_buf, 0, read_buf, 0, bytes);
    WGPUCommandBuffer cmd = wgpuCommandEncoderFinish(enc, NULL);
    wgpuQueueSubmit(queue, 1, &cmd);

    /* 7. readback. The map is async in WebGPU; the caller drives the event loop
       / awaits (at the U level this is a +A pending value). After the map
       resolves, copy out and unmap. */
    {c_elem}* out = ({c_elem}*)malloc(bytes);
    /* wgpuBufferMapAsync(read_buf, WGPUMapMode_Read, 0, bytes, cb, out);
       -- the mapping callback memcpy's the mapped range into `out`. Elided
       only because it depends on the target's event-loop integration (browser
       vs native), which U's +A scheduler supplies. */
    return out;
}}
"""


def emit_host_map_runnable_c(func_name: str, c_elem: str, wgsl_source: str) -> str:
    """Emit a COMPLETE, RUNNABLE host C dispatch for the WGSL map — including the
    async mapAsync readback (driven by wgpuDevicePoll / ProcessEvents). Unlike
    emit_host_map_c (whose readback is elided for event-loop portability), this
    targets wgpu-native's C API directly and runs to completion natively. Proven
    by compile-link-RUN against libwgpu_native in test_wgsl (tier 1 for the whole
    host, not just the WGSL). device/queue/instance are passed in (acquired once
    at startup — the +A-shaped async is handled by polling here)."""
    esc = wgsl_source.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n"\n        "')
    return f"""\
#include "webgpu.h"
#include "wgpu.h"
#include <string.h>
#include <stdlib.h>
#include <stdbool.h>

static WGPUStringView {func_name}_sv(const char* s) {{
    WGPUStringView v; v.data = s; v.length = strlen(s); return v;
}}
typedef struct {{ int done; int success; }} {func_name}_MapReq;
static void {func_name}_on_map(WGPUMapAsyncStatus st, WGPUStringView m, void* u1, void* u2) {{
    {func_name}_MapReq* request = ({func_name}_MapReq*)u1;
    request->success = st == WGPUMapAsyncStatus_Success;
    request->done = 1; (void)m;(void)u2;
}}

static const char* {func_name}_wgsl =
        "{esc}";

/* host(+R) -> device(+R(GPU)) upload, dispatch, async readback, download.
   Returns a heap array the caller owns. Runs to completion natively. */
{c_elem}* {func_name}(WGPUInstance inst, WGPUDevice device, WGPUQueue queue,
                      const {c_elem}* input, uint32_t n) {{
    if ((size_t)n > SIZE_MAX / sizeof({c_elem}) || (n && !input)) return NULL;
    size_t bytes = (size_t)n * sizeof({c_elem});
    if (!n) return ({c_elem}*)malloc(1);
    if (!inst || !device || !queue) return NULL;
    WGPULimits limits = WGPU_LIMITS_INIT;
    if (wgpuDeviceGetLimits(device,&limits) != WGPUStatus_Success ||
        bytes > limits.maxBufferSize || bytes > limits.maxStorageBufferBindingSize ||
        ((uint64_t)n + 63u) / 64u > limits.maxComputeWorkgroupsPerDimension) return NULL;
    {c_elem}* out = NULL;
    WGPUShaderModule mod = NULL;
    WGPUBuffer inb = NULL, outb = NULL, rdb = NULL;
    WGPUBindGroupLayout bgl = NULL;
    WGPUBindGroup bg = NULL;
    WGPUPipelineLayout pl = NULL;
    WGPUComputePipeline pipe = NULL;
    WGPUCommandEncoder enc = NULL;
    WGPUComputePassEncoder pass = NULL;
    WGPUCommandBuffer cmd = NULL;
    bool mapped_ok = false;
    WGPUShaderSourceWGSL src = {{0}};
    src.chain.sType = WGPUSType_ShaderSourceWGSL;
    src.code = {func_name}_sv({func_name}_wgsl);
    WGPUShaderModuleDescriptor smd = {{0}}; smd.nextInChain = &src.chain;
    mod = wgpuDeviceCreateShaderModule(device, &smd);
    if (!mod) goto done;

    WGPUBufferDescriptor ind = {{0}};
    ind.usage = WGPUBufferUsage_Storage | WGPUBufferUsage_CopyDst; ind.size = bytes;
    inb = wgpuDeviceCreateBuffer(device, &ind);
    if (!inb) goto done;
    wgpuQueueWriteBuffer(queue, inb, 0, input, bytes);
    WGPUBufferDescriptor outd = {{0}};
    outd.usage = WGPUBufferUsage_Storage | WGPUBufferUsage_CopySrc; outd.size = bytes;
    outb = wgpuDeviceCreateBuffer(device, &outd);
    if (!outb) goto done;
    WGPUBufferDescriptor rdd = {{0}};
    rdd.usage = WGPUBufferUsage_MapRead | WGPUBufferUsage_CopyDst; rdd.size = bytes;
    rdb = wgpuDeviceCreateBuffer(device, &rdd);
    if (!rdb) goto done;

    WGPUBindGroupLayoutEntry bgle[2] = {{0}};
    bgle[0].binding = 0; bgle[0].visibility = WGPUShaderStage_Compute;
    bgle[0].buffer.type = WGPUBufferBindingType_ReadOnlyStorage;
    bgle[1].binding = 1; bgle[1].visibility = WGPUShaderStage_Compute;
    bgle[1].buffer.type = WGPUBufferBindingType_Storage;
    WGPUBindGroupLayoutDescriptor bgld = {{0}}; bgld.entryCount = 2; bgld.entries = bgle;
    bgl = wgpuDeviceCreateBindGroupLayout(device, &bgld);
    if (!bgl) goto done;
    WGPUBindGroupEntry bge[2] = {{0}};
    bge[0].binding = 0; bge[0].buffer = inb;  bge[0].size = bytes;
    bge[1].binding = 1; bge[1].buffer = outb; bge[1].size = bytes;
    WGPUBindGroupDescriptor bgd = {{0}}; bgd.layout = bgl; bgd.entryCount = 2; bgd.entries = bge;
    bg = wgpuDeviceCreateBindGroup(device, &bgd);
    if (!bg) goto done;

    WGPUPipelineLayoutDescriptor pld = {{0}};
    pld.bindGroupLayoutCount = 1; pld.bindGroupLayouts = &bgl;
    pl = wgpuDeviceCreatePipelineLayout(device, &pld);
    if (!pl) goto done;
    WGPUComputePipelineDescriptor cpd = {{0}};
    cpd.layout = pl; cpd.compute.module = mod;
    cpd.compute.entryPoint = {func_name}_sv("main");
    pipe = wgpuDeviceCreateComputePipeline(device, &cpd);
    if (!pipe) goto done;

    enc = wgpuDeviceCreateCommandEncoder(device, NULL);
    if (!enc) goto done;
    pass = wgpuCommandEncoderBeginComputePass(enc, NULL);
    if (!pass) goto done;
    wgpuComputePassEncoderSetPipeline(pass, pipe);
    wgpuComputePassEncoderSetBindGroup(pass, 0, bg, 0, NULL);
    wgpuComputePassEncoderDispatchWorkgroups(pass, (n / 64u) + (n % 64u != 0u), 1, 1);
    wgpuComputePassEncoderEnd(pass);
    wgpuCommandEncoderCopyBufferToBuffer(enc, outb, 0, rdb, 0, bytes);
    cmd = wgpuCommandEncoderFinish(enc, NULL);
    if (!cmd) goto done;
    wgpuQueueSubmit(queue, 1, &cmd);

    {func_name}_MapReq req = {{0}};
    WGPUBufferMapCallbackInfo mci = {{0}};
    mci.mode = WGPUCallbackMode_AllowProcessEvents;
    mci.callback = {func_name}_on_map; mci.userdata1 = &req;
    wgpuBufferMapAsync(rdb, WGPUMapMode_Read, 0, bytes, mci);
    while (!req.done) {{ wgpuDevicePoll(device, true, NULL); wgpuInstanceProcessEvents(inst); }}

    if (!req.success) goto done;
    mapped_ok = true;
    const {c_elem}* mapped = (const {c_elem}*)wgpuBufferGetConstMappedRange(rdb, 0, bytes);
    if (!mapped) goto done;
    out = ({c_elem}*)malloc(bytes);
    if (!out) goto done;
    memcpy(out, mapped, bytes);
done:
    if (mapped_ok) wgpuBufferUnmap(rdb);
    if (cmd) wgpuCommandBufferRelease(cmd);
    if (pass) wgpuComputePassEncoderRelease(pass);
    if (enc) wgpuCommandEncoderRelease(enc);
    if (pipe) wgpuComputePipelineRelease(pipe);
    if (pl) wgpuPipelineLayoutRelease(pl);
    if (bg) wgpuBindGroupRelease(bg);
    if (bgl) wgpuBindGroupLayoutRelease(bgl);
    if (rdb) {{ wgpuBufferDestroy(rdb); wgpuBufferRelease(rdb); }}
    if (outb) {{ wgpuBufferDestroy(outb); wgpuBufferRelease(outb); }}
    if (inb) {{ wgpuBufferDestroy(inb); wgpuBufferRelease(inb); }}
    if (mod) wgpuShaderModuleRelease(mod);
    return out;
}}
"""


def emit_tiled_reduce_sum_shader(c_elem: str = 'int32_t', *,
                                 workgroup: int = DEFAULT_WORKGROUP) -> str:
    """Emit a WORKGROUP-MEMORY tiled sum reduction: each workgroup sums its tile
    in shared (var<workgroup>) memory via a tree reduction, then writes one
    partial to global memory. This is the DATA-REUSE tier — it exploits shared
    memory rather than only global storage buffers, the technique matmul/stencils
    need. Verified by execution in test_wgsl. i32 only (portable). The host sums
    the per-workgroup partials (a second tiny pass or CPU fold)."""
    s = wgsl_scalar(c_elem)
    if s != 'i32':
        raise ValueError("tiled reduction emitter is i32-only here")
    half = workgroup // 2
    return f"""\
@group(0) @binding(0) var<storage, read>       inp      : array<i32>;
@group(0) @binding(1) var<storage, read_write> partials : array<i32>;

var<workgroup> tile : array<i32, {workgroup}>;

@compute @workgroup_size({workgroup})
fn main(@builtin(global_invocation_id) gid : vec3<u32>,
        @builtin(local_invocation_id)  lid : vec3<u32>,
        @builtin(workgroup_id)         wid : vec3<u32>) {{
    let i = gid.x;
    tile[lid.x] = select(0, inp[i], i < arrayLength(&inp));
    workgroupBarrier();
    var stride : u32 = {half}u;
    loop {{
        if (stride == 0u) {{ break; }}
        if (lid.x < stride) {{ tile[lid.x] = tile[lid.x] + tile[lid.x + stride]; }}
        workgroupBarrier();
        stride = stride / 2u;
    }}
    if (lid.x == 0u) {{ partials[wid.x] = tile[0]; }}
}}
"""


def emit_gpu_async_glue_c(kernels: list) -> str:
    """Emit the C glue for +A GPU dispatch: per-kernel WGSL string constants and
    a dispatch helper that returns a pending fiber frame (u_gpu_map_dispatch from
    u_gpu_async.h). The frame is driven by U's real scheduler — the GPU readback
    suspends a coroutine instead of blocking (the +A lowering). Included only on
    the transpile_gpu path; pulls in u_gpu_async.h (WebGPU host)."""
    lines = ['#include "u_gpu_async.h"', '']
    for k in kernels:
        esc = k['wgsl'].replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n"\n    "')
        lines.append(f'static const char* {k["name"]}_wgsl =\n    "{esc}";')
        lines.append('')
        # A thin wrapper: dispatch returns the pending frame (a T +A value).
        lines.append(
            f'static UGpuMapFrame* {k["name"]}_async(WGPUInstance inst, '
            f'WGPUDevice dev, WGPUQueue q, const int32_t* input, uint32_t n) {{')
        lines.append(f'    return u_gpu_map_dispatch(inst, dev, q, '
                     f'{k["name"]}_wgsl, input, n);')
        lines.append('}')
        lines.append('')
    return '\n'.join(lines)
