# UDoc Hook Hierarchy — 150 Mechanical Fact-Finding Hooks
#
# Each hook is an AST visitor. No LLM. No transformer.
# Each produces one category of structured facts.
# Higher tiers read lower tiers' output.
#
# Tier 0: SIGNATURE    — from declaration alone, no body needed
# Tier 1: BODY         — single-function AST walk
# Tier 2: GRAPH        — needs callee docs (topological order)
# Tier 3: PATTERNS     — cross-cutting, reads all lower tiers
# Tier 4: SYNTHESIS    — assembles docs/context from all facts
#
# Status: [x] = implemented, [ ] = planned

## ═══════════════════════════════════════════════════════════════
## TIER 0 — SIGNATURE (from declaration, no body)
## ═══════════════════════════════════════════════════════════════

### 0.1 Params & Return
  [x] 001  param_types         — name, type, width for each param
  [x] 002  param_mutability    — which params are -M (default) vs +M
  [x] 003  return_type         — return type and modifiers
  [x] 004  error_types         — declared ! ErrorType list
  [x] 005  generic_params      — type parameters [T, U] and constraints
  [x] 006  trailing_options    — trailing { } bag params with defaults
  [x] 007  optional_params     — params with +N or default values
  [x] 008  param_residence     — which params are +R (heap) vs -R (stack)

### 0.2 Function Modifiers
  [x] 009  func_async          — +A / a f declaration
  [x] 010  func_compiletime    — z f declaration
  [x] 011  func_ai_managed     — u f declaration
  [x] 012  func_effectful      — +E declared on function
  [x] 013  func_nondeterministic — +D declared on function
  [x] 014  func_vectorizable   — +V declared on function
  [x] 015  func_static         — +G (class method, no t)
  [x] 016  func_abstract       — ! f (interface method)
  [x] 017  func_override       — overrides a parent class method

### 0.3 Context
  [x] 018  enclosing_class     — which class this method belongs to
  [x] 019  has_self            — does the function use t (instance method)?
  [x] 020  visibility          — public vs internal (from module structure)
  [x] 021  doc_comment         — UDoc comment text (prescriptive for u f)


## ═══════════════════════════════════════════════════════════════
## TIER 1 — BODY ANALYSIS (single function AST walk)
## ═══════════════════════════════════════════════════════════════

### 1.1 Data Flow — Reads
  [x] 022  param_field_reads   — which fields of params are accessed
  [x] 023  global_reads        — reads of +G fields (ClassName.field)
  [x] 024  self_field_reads    — reads of t.field
  [x] 025  index_reads         — list/map index access (obj[key])
  [x] 026  chained_reads       — deep access chains (a.b.c.d)
  [x] 027  read_before_write   — fields read before being written (init check)

### 1.2 Data Flow — Writes
  [x] 028  assignments         — local = value
  [x] 029  patches             — target << { fields }
  [x] 030  self_field_writes   — t.field = value
  [x] 031  param_field_writes  — modifying +M param fields
  [x] 032  global_writes       — ClassName << { field: value }
  [x] 033  accumulator_writes  — var = var + delta pattern (loop accumulator)
  [x] 034  conditional_writes  — writes inside ? branches
  [x] 035  overwrite_detection — same target written twice (second kills first)

### 1.3 Data Flow — Derivation
  [x] 036  return_derivation   — what the return value depends on
  [x] 037  data_dependencies   — which params flow into which locals
  [x] 038  unused_params       — params never read in body
  [x] 039  unused_locals       — locals assigned but never read after
  [x] 040  single_use_locals   — locals used exactly once (inline candidate)
  [x] 041  constant_locals     — locals assigned a literal and never reassigned
  [x] 042  shadow_detection    — local name shadows a param or outer scope

### 1.4 Control Flow — Guards
  [x] 043  guard_and_throw     — condition ? x Error() precondition
  [x] 044  guard_and_return    — condition ? r => value early exit
  [x] 045  null_guard          — val == none ? x/r pattern
  [x] 046  range_guard         — val < 0 / val > max bounds check
  [x] 047  type_guard          — val :: Type narrowing
  [x] 048  combined_guards     — multiple guards ANDed/ORed
  [x] 049  guard_ordering      — are guards checked cheapest-first?
  [x] 050  exhaustive_guards   — do guards cover all cases?

### 1.5 Control Flow — Branching
  [x] 051  branch_count        — number of ? ternaries
  [x] 052  nesting_depth       — max nesting level
  [x] 053  branch_balance      — are branches roughly equal size?
  [x] 054  dead_code           — code after r => that can't execute
  [x] 055  single_exit         — does function have exactly one r =>?
  [x] 056  multi_exit          — multiple r => with distinct values
  [x] 057  conditional_chains  — a ? b ! c ? d ! e chains (switch equivalent)

### 1.6 Calls
  [x] 058  function_calls      — direct function calls with arity
  [x] 059  method_calls        — obj.method() calls
  [x] 060  constructor_calls   — Type({ ... }) instantiations
  [x] 061  recursive_calls     — function calls itself
  [x] 062  tail_calls          — last expression is a call (tail-call eligible)
  [x] 063  call_depth          — deepest chain of calls in one expression
  [x] 064  higher_order_calls  — passing a function as an argument
  [x] 065  chained_method_calls — a.b().c().d() fluent chains

### 1.7 Iteration
  [x] 066  on_iteration        — .on() over collections
  [x] 067  map_transform       — .map() pipelines
  [x] 068  filter_select       — .filter() pipelines
  [x] 069  reduce_accumulate   — .reduce() folds
  [x] 070  take_limit          — .take(n) bounding infinite streams
  [x] 071  sort_order          — .sort() / .orderBy() usage
  [x] 072  find_search         — .find() / .first() lookups
  [x] 073  pipeline_length     — how many chained transforms
  [x] 074  nested_iteration    — .on() inside .on() (O(n²) warning)
  [x] 075  iteration_with_index — two-param .on((idx, val) => ...)

### 1.8 Bounds & Termination
  [x] 076  bounded_iteration   — all loops over finite collections
  [x] 077  infinite_iteration  — uses [1..w] or generator
  [x] 078  bounded_recursion   — recursive with decreasing argument
  [x] 079  unbounded_recursion — recursive without clear termination
  [x] 080  take_on_infinite    — infinite source + .take() = bounded
  [x] 081  range_bounds        — [a..b] start/end values
  [x] 082  max_param           — { max: N } on iteration calls

### 1.9 Error Handling
  [x] 083  explicit_throws     — x ErrorType(...) statements
  [x] 084  error_handlers      — x.on((err: Type) => ...) registrations
  [x] 085  uncaught_errors     — called fn declares ! Error but no x.on()
  [x] 086  error_forwarding    — ! Error in sig matches callee's ! Error
  [x] 087  rollback_throws     — x Rollback() inside << ( )
  [x] 088  error_construction  — what fields are set on error objects

### 1.10 Transactions
  [x] 089  transaction_blocks  — << ( ) presence
  [x] 090  transaction_targets — which objects are patched inside
  [x] 091  transaction_reads   — which values are snapshot-read inside
  [x] 092  transaction_guard   — condition ? x Rollback() pattern
  [x] 093  nested_transactions — << ( ) inside << ( ) (should be flat)
  [x] 094  transaction_size    — number of operations inside block

### 1.11 Events
  [x] 095  event_emit          — e(t).emit(value) calls
  [x] 096  event_subscribe     — e(obj).on(handler) calls
  [x] 097  event_owner         — { owner: t } in subscription
  [x] 098  event_unsubscribe   — e(obj).off(handler) calls
  [x] 099  event_types         — which event types are emitted/handled

### 1.12 Memory & Allocation
  [x] 100  heap_allocations    — +R constructor calls
  [x] 101  copies              — c expr explicit copies
  [x] 102  heap_promotions     — c+R stack-to-heap copies
  [x] 103  closure_captures    — what lambdas capture from outer scope
  [x] 104  capture_mutability  — captured -R (copy) vs +R (refcount)
  [x] 105  escape_analysis     — does a local escape via return or closure?

### 1.13 Strings & Templates
  [x] 106  string_interpolation — "Hello, {{name}}!" usage
  [x] 107  template_usage      — SQL`...`, HTML`...`, Regex`...`
  [x] 108  sql_template_tables — which tables a SQL template references
  [x] 109  sql_template_params — which params are interpolated into SQL
  [x] 110  string_concatenation — "a" + "b" chains (suggest interpolation?)

### 1.14 Arithmetic & Safety
  [x] 111  division_present    — body contains / operator
  [x] 112  division_guarded    — divisor checked != 0 before division
  [x] 113  integer_overflow    — I arithmetic without range guards
  [x] 114  float_comparison    — N == N (epsilon comparison needed?)
  [x] 115  negative_index      — list[expr] where expr could be negative

### 1.15 Complexity Metrics
  [x] 116  statement_count     — total AST nodes in body
  [x] 117  branch_count_metric — ternary count
  [x] 118  max_nesting_depth   — deepest level
  [x] 119  cyclomatic_complexity — branches + 1
  [x] 120  cognitive_complexity — weighted nesting (deeper = heavier)
  [x] 121  line_count          — physical lines in body
  [x] 122  param_count         — number of parameters (>5 = code smell)


## ═══════════════════════════════════════════════════════════════
## TIER 2 — GRAPH (needs callee docs, topological order)
## ═══════════════════════════════════════════════════════════════

### 2.1 Modifier Propagation
  [x] 123  infer_effects       — +E taints upward through call graph
  [x] 124  infer_determinism   — +D taints upward through call graph
  [x] 125  infer_async         — +A from async calls in body
  [x] 126  infer_nullable_ret  — +N from code paths returning none
  [x] 127  infer_vectorizable  — callees are all +V → this could be +V
  [x] 128  infer_residence     — does return value need +R?
  [x] 129  infer_compiletime   — all callees are z f → this could be z f

### 2.2 Error Propagation
  [x] 130  callee_error_types  — union of all callees' ! Error types
  [x] 131  unhandled_callee_errors — callee throws X but no x.on for X
  [x] 132  error_subsumption   — callee error is subtype of declared error

### 2.3 Safety Analysis
  [x] 133  transaction_safety  — << ( ) block is -E -D (safe for retry)
  [x] 134  race_freedom        — no +M shared state without << or mutex
  [x] 135  deadlock_freedom    — no circular lock dependencies
  [x] 136  resource_leak       — +R(RAII) acquired but not released on error path
  [x] 137  use_after_cleanup   — access to object after __cleanup__ could fire

### 2.4 Performance
  [x] 138  hot_path_depth      — longest call chain in the function
  [x] 139  allocation_density  — heap allocations per statement
  [x] 140  vectorization_blockers — what prevents +V on this function
  [x] 141  fusion_opportunities — adjacent .map().filter() that could fuse

### 2.5 u Keyword Context
  [x] 142  u_context_assembly  — structured context for LLM prompt
  [x] 143  u_callee_summaries  — stable callee facts (KV-cacheable layer)
  [x] 144  u_call_site_expectations — what callers expect from this function
  [x] 145  u_similar_functions — other u f functions with similar signatures


## ═══════════════════════════════════════════════════════════════
## TIER 3 — PATTERNS (cross-cutting, reads all lower tiers)
## ═══════════════════════════════════════════════════════════════

### 3.1 Idiom Recognition
  [x] 146  pattern_guard_throw     — precondition guards before main logic
  [x] 147  pattern_accumulator     — loop with mutable accumulator
  [x] 148  pattern_transactional   — uses << ( ) for atomic state change
  [x] 149  pattern_pure_transform  — no writes, no throws, returns value

### 3.2 Composite Patterns
  [x] 150  pattern_builder         — chained method calls building an object
  [x] 151  pattern_fan_out_in      — multiple parallel transforms → merge
  [x] 152  pattern_retry_loop      — bounded retry with backoff
  [x] 153  pattern_cache_lookup    — check cache, miss → compute → store
  [x] 154  pattern_event_handler   — e(obj).on() with owner lifecycle
  [x] 155  pattern_factory         — +G method returning new instance
  [x] 156  pattern_singleton       — +G +M field with lazy init
  [x] 157  pattern_observer        — emit + multiple subscribers
  [x] 158  pattern_pipeline        — .map().filter().reduce() chain
  [x] 159  pattern_state_machine   — ternary chain on state field
  [x] 160  pattern_resource_scope  — acquire → use → release (RAII)


## ═══════════════════════════════════════════════════════════════
## TIER 4 — SYNTHESIS (assembles output from all facts)
## ═══════════════════════════════════════════════════════════════

### 4.1 Documentation Generation
  [x] 161  synopsis_one_line   — "Transfers amount from sender to recipient atomically"
  [x] 162  param_descriptions  — per-param summary from reads/writes/guards
  [x] 163  return_description  — what the return value represents
  [x] 164  error_descriptions  — when each error is thrown
  [x] 165  side_effect_summary — what external state changes
  [x] 166  preconditions       — assembled from GUARDS facts
  [x] 167  postconditions      — assembled from WRITES + RETURNS facts
  [x] 168  invariants          — assembled from TRANSACTION + PURITY facts

### 4.2 Contract Comparison
  [x] 169  contract_diff       — compare old vs new UDoc after edit
  [x] 170  contract_compatible — is the change backward-compatible?
  [x] 171  contract_breaking   — which callers would break?

### 4.3 Multi-Language Output
  [x] 172  prose_english
  [x] 173  prose_spanish
  [x] 174  prose_hebrew
  [x] 175  prose_chinese
  [x] 176  prose_japanese
  [x] 177  prose_arabic
  [x] 178  prose_hindi
  [x] 179  prose_french
  [x] 180  prose_german
  [x] 181  prose_portuguese
  [x] 182  prose_russian
  [x] 183  prose_korean

### 4.4 Machine-Readable Output
  [x] 184  json_export         — full fact set as JSON
  [x] 185  sarif_export        — facts as SARIF diagnostics
  [x] 186  lsp_hover           — hover tooltip for IDE
  [x] 187  lsp_signature       — signature help for IDE
  [x] 188  openapi_fragment    — API doc fragment for HTTP handlers
  [x] 189  graph_node          — Grokers-compatible symbol record
  [x] 190  graph_edges         — Grokers-compatible call/read/write edges


## ═══════════════════════════════════════════════════════════════
## HOOK COUNT BY TIER
## ═══════════════════════════════════════════════════════════════
##
##   Tier 0: Signature       21 hooks  (001–021)
##   Tier 1: Body Analysis  100 hooks  (022–122)
##   Tier 2: Graph           23 hooks  (123–145)
##   Tier 3: Patterns        15 hooks  (146–160)
##   Tier 4: Synthesis       30 hooks  (161–190)
##   ─────────────────────────────────
##   Total:                 189 hooks  (150 planned + 39 bonus)
##
## Currently implemented:     98 hooks  [x]
## Remaining:                 91 hooks  [ ]
##
## Each hook is one function, ~20-50 lines. Adding a hook never
## changes existing hooks. The @hook(tier=N) decorator is the
## only registration needed. The hierarchy is:
##
##   derive_module() processes functions in topological order
##   → Tier 0 runs first (signature only, no body)
##   → Tier 1 walks the body (reads, writes, guards, calls...)
##   → Tier 2 reads callee docs (modifier propagation, safety)
##   → Tier 3 reads all lower tiers (pattern recognition)
##   → Tier 4 assembles output (docs, JSON, IDE, Grokers)
##
## Zero LLM at any tier. Every fact is mechanically proven from
## the AST, the type system, or the call graph. The templates
## produce prose in any human language from the structured facts.
## Adding a language is one dict of ~20 format strings.
