"""
u2c.codegen.fibers — frame struct + switch-dispatched state machine for
a-f / +W functions. See implementation.html §02–§03 for the design this
implements: a heap-allocated frame (refcount header, parent pointer,
resume-point integer, one field per local) with suspension compiling to
an ordinary function return, resumption to an ordinary call dispatched
via switch on the resume-point — no ISA-specific stack manipulation
anywhere, which is what makes this identical in shape for the WASM
target as well (see the C-vs-WASM rationale blocks throughout
implementation.html).

Frame layout (revised this sprint to support a real multi-fiber
scheduler): every frame's first four fields — header, parent,
resume_point, status — form a common prefix matching UGenericFrame in
u_runtime.h, so the scheduler's ready-queue can check/requeue ANY frame
type without knowing its concrete struct. The run function's signature
is correspondingly uniform: `int32_t {Name}_Frame__run(void* frame_raw)`
— takes and internally casts a void* so one function-pointer type
(UFiberRunFn) can drive fibers of different concrete types through the
same queue. The resolved value, once status is DONE, lives in the
frame's own `result_value` field (typed per-function) rather than a
separate returned struct — the caller (or the scheduler's await path)
reads it directly off the frame after driving it to completion.

Scope of this pass (checked by the linter, not silently assumed):
  - Wield (w) / AsyncYield (a;) must appear only as a top-level
    statement in the function body — FrameInfo.unsupported_nested_wield
    is a hard error if violated, not a silent miscompile.
  - Fork (`pending = a fetch(url)`) is supported for NAMED function
    calls with explicit arguments only — arguments are copied into the
    child frame via ordinary call-argument passing (see
    emit_fork_assignment), so there's no implicit parent-frame capture
    to reason about for this case. Async LAMBDAS closing over parent
    locals (which per u_language.html need the compiler to insert
    copies of captured -R+M references at each `a;` yield) are NOT yet
    implemented — deferred until async lambdas are a first-class
    suspend construct, not just named a-f functions.
"""

from typing import Set

from ..ast_nodes import FuncDecl
from ..linter import Linter
from ..sigs import FrameInfo, FuncSig
from .emit import Emitter
from .ctypes_map import c_type
from .funcs import FuncCodegen


def frame_struct_name(func_name: str) -> str:
    return f'{func_name}_Frame'


def emit_frame_struct(em: Emitter, frame_info: FrameInfo, ret_type: str, known_classes: Set[str]):
    sname = frame_struct_name(frame_info.func_name)
    result_type = frame_info.yield_type or ret_type
    c_result = c_type(result_type, known_classes=known_classes) if result_type else 'int32_t'
    with em.block(f'typedef struct'):
        em.line('URcHeader header;')
        em.line('void* parent;      /* cactus parent pointer — set at fork time */')
        em.line('int32_t resume_point;')
        em.line('int32_t status;    /* U_FIBER_SUSPENDED or U_FIBER_DONE — see u_runtime.h */')
        for name, typ in frame_info.locals:
            if name in frame_info.fork_locals:
                target = frame_info.fork_locals[name]
                em.line(f'{frame_struct_name(target)}* {name};  /* fork target, see FrameInfo.fork_locals */')
            else:
                em.line(f'{c_type(typ, known_classes=known_classes)} {name};')
        em.line(f'{c_result} result_value;   /* valid once status == U_FIBER_DONE */')
    em.line(f'{sname};')
    em.blank()


def emit_frame_constructor(em: Emitter, frame_info: FrameInfo, known_classes: Set[str]):
    sname = frame_struct_name(frame_info.func_name)
    params = [f'{c_type(t, known_classes=known_classes)} {n}' for n, t in frame_info.locals
              if _is_param(frame_info, n)]
    param_str = ', '.join(params) if params else 'void'
    with em.block(f'static inline {sname}* {sname}__new({param_str})'):
        em.line(f'{sname}* frame = ({sname}*)u_alloc(sizeof({sname}));')
        em.line('frame->parent = NULL;')
        em.line('frame->resume_point = 0;')
        em.line('frame->status = U_FIBER_SUSPENDED;')
        for n, t in frame_info.locals:
            if _is_param(frame_info, n):
                em.line(f'frame->{n} = {n};')
        em.line('return frame;')
    em.blank()


def _is_param(frame_info: FrameInfo, name: str) -> bool:
    return name in frame_info._param_names if hasattr(frame_info, '_param_names') else True


def emit_fiber_function(em: Emitter, frame_info: FrameInfo, sig: FuncSig,
                        fc: FuncCodegen, known_classes: Set[str]):
    """Emit the switch-dispatched state machine body. Signature is the
    uniform `int32_t (void*)` shape every fiber shares (see module
    docstring) — internally casts to the concrete frame type."""
    sname = frame_struct_name(frame_info.func_name)

    fc.ex.current_frame_locals = {n for n, _ in frame_info.locals}
    fc.in_frame_function = True
    fc.frame_result_type = sname   # used by stmt_Return/stmt_AsyncYield to know the frame type
    fc._declared_names = set()

    n_states = len(frame_info.segments)

    with em.block(f'static int32_t {sname}__run(void* frame_raw)'):
        em.line(f'{sname}* frame = ({sname}*)frame_raw;')
        if n_states > 1:
            with em.block('switch (frame->resume_point)'):
                for i in range(n_states):
                    em.line(f'case {i}: goto state{i};')
        for i, segment in enumerate(frame_info.segments):
            if n_states > 1:
                em.line(f'state{i}:')
            fc.frame_next_state = i + 1
            for stmt in segment:
                fc.emit_stmt(em, stmt)
        # Terminal transition. Without this the last `state{n}:` label was
        # bare and control fell off the end of a non-void function (gcc:
        # "control reaches end of non-void function"), so a generator COULD
        # NOT COMPLETE: every call past the last `e` returned SUSPENDED with a
        # stale result_value, and a consumer's `while (run(f) != DONE)` spun
        # forever on the last value. Marking DONE here is what makes a
        # generator finite, and it is the precondition for the whole Rx
        # algebra -- every operator needs to know when its source is
        # exhausted. A bare label is also not a statement before C23, so this
        # doubles as the label's required statement.
        em.line('frame->status = U_FIBER_DONE;')
        em.line('return U_FIBER_DONE;')

    fc.ex.current_frame_locals = set()
    fc.in_frame_function = False
    fc.frame_result_type = ''
    em.blank()


def emit_fiber(em: Emitter, func: FuncDecl, linter: Linter, fc: FuncCodegen, known_classes: Set[str]):
    """Top-level entry: emit struct + constructor + run function for one
    a-f / +W FuncDecl, using the FrameInfo the linter already built
    (linter.frame_functions[func.name])."""
    frame_info = linter.frame_functions[func.name]

    param_names = {n for n, _ in func.params}
    frame_info._param_names = param_names  # noqa: attach for _is_param's heuristic

    emit_frame_struct(em, frame_info, func.ret, known_classes)
    emit_frame_constructor(em, frame_info, known_classes)
    emit_fiber_function(em, frame_info, linter.functions[func.name][0], fc, known_classes)
