"""Regression suite for u2c.linter — must stay at 52/52 (ported from the
standalone prototype) since the codegen depends on this analysis being
correct."""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from u2c.linter import lint

TESTS = {
# ── Turn 123: an element of a +R list is +R -- it lives in that list's
#    heap allocation. list_elem_type drops the modifier, so .first/.last/
#    subscript/handler-params all typed elements as STACK values, and
#    returning one from a +R function was rejected as an escape. The false
#    positive was patched inside .reduce (t121) before the shape was clear.
# ── Turn 124: u_language.html — "Use :: to test against the BASE type:
#    `val :: List` matches any list regardless of element type; `val :: [I]`
#    matches specifically a list of integers. The full generic forms
#    List[S], Set[S], Map[S, I] are also valid." None of those spellings are
#    in class_table or SCALAR_TYPES, so all of them were rejected as
#    "type test against unknown type".
# ── Turn 143: u_language.html 07.6 — "d Bar : Parent, Iface1, Iface2 —
#    comma-separated. AT MOST ONE can have state (the parent class)." and
#    "If more than one parent has state, it's a compile error."
#
#    This is U's "no multiple inheritance" guarantee and it was not
#    enforced. The class it produced was BROKEN: given `d Cc : Aa, Bb` with
#    both stateful, `Cc({x: 1, y: 2})` failed with "unknown named field
#    'y'" -- only the FIRST parent's state came through and Bb's was
#    silently dropped. Not pedantry: without the rule you get a class that
#    claims two parents and quietly has one.
"two_stateful_parents_rejected": (False, """\
d Aa
	x: I +M = 0

d Bb
	y: I +M = 0

d Cc : Aa, Bb
	f mm() -> I
		r => 1
"""),
# ...state inherited THROUGH a parent counts too.
"two_stateful_parents_transitive_rejected": (False, """\
d G
	x: I +M = 0

d Aa : G
	f one() -> I
		r => 1

d Bb
	y: I +M = 0

d Cc : Aa, Bb
	f mm() -> I
		r => 1
"""),
# ...but one stateful parent plus pure interfaces is the SUPPORTED form.
"one_stateful_parent_plus_interfaces_ok": (True, """\
d Par
	x: I +M = 0

d If1
	f one() -> I

d If2
	f two() -> I

d Cc : Par, If1, If2
	f one() -> I
		r => 1
	f two() -> I
		r => 2
"""),
# ...and several PURE interfaces are fine -- none of them has state.
"two_pure_interfaces_ok": (True, """\
d Aa
	f one() -> I

d Bb
	f two() -> I

d Cc : Aa, Bb
	f one() -> I
		r => 1
	f two() -> I
		r => 2
"""),
"type_test_base_list": (True, """\
f fn(vv: [I] +R) -> L
	r => vv :: List
"""),
"type_test_base_set": (True, """\
f fn(vv: {I} +R) -> L
	r => vv :: Set
"""),
"type_test_base_map": (True, """\
f fn(vv: {S:I} +R) -> L
	r => vv :: Map
"""),
"type_test_specific_elem": (True, """\
f fn(vv: [I] +R) -> L
	r => vv :: [I]
"""),
"type_test_generic_form": (True, """\
f fn(vv: [S] +R) -> L
	r => vv :: List[S]
"""),
# ...and a genuinely unknown type is still rejected.
"type_test_unknown_still_rejected": (False, """\
f fn(vv: I) -> L
	r => vv :: Nonesuch
"""),
"plus_r_list_element_is_plus_r_subscript": (True, """\
d Item
	val: I = 0

f fn(items: [Item] +R) -> Item +R
	r => items[1]
"""),
"plus_r_list_element_is_plus_r_first": (True, """\
d Item
	val: I = 0

f fn(items: [Item] +R) -> Item +R
	r => items.first() ?? items[1]
"""),
"plus_r_list_element_is_plus_r_handler": (True, """\
d Item
	val: I = 0

f fn(items: [Item] +R) -> Item +R
	r => items.find(ii => ii.val > 1) ?? items[1]
"""),
# ...and .find is V+N per spec, so it may NOT be returned as non-null bare.
# (This test predates .find being typed at all -- it passed only because the
# nullable check never ran on an untyped call.)
"find_is_nullable_and_must_be_narrowed": (False, """\
d Item
	val: I = 0

f fn(items: [Item] +R) -> Item +R
	r => items.find(ii => ii.val > 1)
"""),
"plus_r_list_element_reduce": (True, """\
d Item
	val: I = 0

f fn(items: [Item] +R) -> Item +R
	r => items.reduce((bb, cc) => cc.val > bb.val ? cc ! bb, items[1])
"""),
# ...and a -R list's element is still -R: the fix must not blanket-allow.
"minus_r_list_element_still_rejected": (False, """\
d Item
	val: I = 0

f fn(items: [Item]) -> Item +R
	r => items[1]
"""),
"valid_modifiers": (True, """\
f compute_mean(total: R, count: R) -> R
	r => total / count
"""),
"const_violation": (False, """\
f bad() -> none
	xx: I = 5
	xx = 10
"""),
"nullable_coalesce": (True, """\
f safe(name: S +N) -> S
	r => name ?? "anonymous"
"""),
"ternary_chain": (True, """\
f grade(score: I) -> S
	r => score >= 90 ? "A" ! score >= 80 ? "B" ! "C"
"""),
"w_is_just_infinity": (True, """\
f test() -> I
	r => 42
"""),
"valid_generator_e_value": (True, """\
f count_up(nn: I) -> I
	[1..nn].on(idx => e idx)
"""),
"async_func": (True, """\
a f fetch(url: S) -> S +N
	r => none
"""),
"array_int_to_float_widen": (True, """\
f go() -> R
	zs: [R] = [1, 2, 3]
	r => zs[1]
"""),
"array_int_to_q_widen": (True, """\
f go() -> I
	zs: [Q] = [3]
	r => zs.len
"""),
"array_empty_typed": (True, """\
f go() -> I
	zs: [S] = []
	r => zs.len
"""),
"array_empty_typed_num": (True, """\
f go() -> I
	zs: [R] = []
	r => zs.len
"""),
"array_no_narrow_float_to_int": (False, """\
f go() -> I
	zs: [I] = [1.5]
	r => zs.len
"""),
"array_no_int_to_string": (False, """\
f go() -> I
	zs: [S] = [1]
	r => zs.len
"""),
"template_literal": (True, """\
f make_page(title: S) -> HTML
	r => HTML`<h1>{title}</h1>`
"""),
"class_with_inheritance": (True, """\
d Shape
	f area() -> R
		r => 0.0

d Circle : Shape
	radius: R +M
	f area() -> R
		r => 3.14159 * radius * radius
"""),
"copy_expr": (True, """\
f clone_it(xx: I) -> I +R
	heap = xx.c(+R)
	r => heap
"""),
"nested_comment": (True, """\
/* outer /* inner */ still outer */
f ok() -> I
	r => 1
"""),
"scalar_mutable_param_accepts_immutable_arg": (True, """\
f mutate(xx: I +M) -> none
	xx = 5

f caller() -> none
	val: I = 3
	mutate(val)
"""),
"pass_immutable_heap_to_mutable_heap_param": (False, """\
d Counter
	value: I +M

f bump(c: Counter +R +M) -> none
	()

f caller() -> none
	fixed: Counter +R -M = Counter({ value: 0 })
	bump(fixed)
"""),
"pass_mutable_to_mutable_param_ok": (True, """\
f mutate(xx: I +M) -> none
	xx = 5

f caller() -> none
	val: I +M = 3
	mutate(val)
"""),
"pass_stack_to_heap_param": (False, """\
d Point
	xx: R +M
	yy: R +M

f take_heap(pp: Point +R) -> none
	()

f caller() -> none
	local: Point = Point({ xx: 1.0, yy: 2.0 })
	take_heap(local)
"""),
"pass_heap_to_heap_param_ok": (True, """\
d Point
	xx: R +M
	yy: R +M

f take_heap(pp: Point +R) -> none
	()

f caller() -> none
	local: Point +R = Point({ xx: 1.0, yy: 2.0 })
	take_heap(local)
"""),
"pass_nullable_to_nonnull_param": (False, """\
f greet(name: S) -> S
	r => name

f caller(maybe_name: S +N) -> S
	r => greet(maybe_name)
"""),
"pass_nonnull_to_nullable_param_ok": (True, """\
f greet(name: S +N) -> S
	r => name ?? "anon"

f caller() -> S
	fixed: S = "Alice"
	r => greet(fixed)
"""),
"wrong_arg_type": (False, """\
f add(a: I, bb: I) -> I
	r => a + bb

f caller() -> I
	r => add("hello", 2)
"""),
"wrong_arg_count": (False, """\
f add(a: I, bb: I) -> I
	r => a + bb

f caller() -> I
	r => add(1)
"""),
"overload_resolves_by_arity": (True, """\
f process(xx: I) -> I
	r => xx

f process(xx: I, yy: I) -> I
	r => xx + yy

f caller() -> I
	r => process(5)
"""),
"overload_resolves_by_type": (True, """\
f show(xx: I) -> none
	()

f show(xx: S) -> none
	()

f caller() -> none
	show(42)
	show("hi")
"""),
"trailing_params_all_defaults": (True, """\
f fetch(url: S, { timeout: I = 30, retries: I = 3 }) -> S
	r => url

f caller() -> S
	r => fetch("api.com")
"""),
"trailing_params_partial": (True, """\
f fetch(url: S, { timeout: I = 30, retries: I = 3 }) -> S
	r => url

f caller() -> S
	r => fetch("api.com", { timeout: 60 })
"""),
"trailing_params_unknown_field": (False, """\
f fetch(url: S, { timeout: I = 30 }) -> S
	r => url

f caller() -> S
	r => fetch("api.com", { bogus: 5 })
"""),
"trailing_params_missing_required": (False, """\
f connect(host: S, { port: I }) -> none
	()

f caller() -> none
	connect("db.com", {})
"""),
"constructor_field_types_checked": (True, """\
d Point
	xx: R
	yy: R

f caller() -> none
	pp = Point({ xx: 1.0, yy: 2.0 })
"""),
"constructor_wrong_field_type": (False, """\
d Point
	xx: R
	yy: R

f caller() -> none
	pp = Point({ xx: "wrong", yy: 2.0 })
"""),
"constructor_missing_required_field": (False, """\
d Point
	xx: R
	yy: R

f caller() -> none
	pp = Point({ xx: 1.0 })
"""),
"constructor_with_defaults_partial_ok": (True, """\
d Config
	host: S
	port: I = 5432

f caller() -> none
	cfg = Config({ host: "db.com" })
"""),
"x_call_valid_map_arity": (True, """\
f caller(items: [I]) -> none
	items.on(val => val)
"""),
"x_call_valid_accumulate_arity": (True, """\
f caller(items: [I]) -> none
	items.on((acc, val) => acc, 0)
"""),
"x_call_invalid_arity": (False, """\
f caller(items: [I]) -> none
	items.on((p1, p2, p3) => p1)
"""),
"x_call_no_args": (False, """\
f caller(items: [I]) -> none
	items.on()
"""),
"return_type_mismatch": (False, """\
f get_name() -> S
	r => 42
"""),
"return_type_match": (True, """\
f get_name() -> S
	r => "hello"
"""),
"optional_chain_no_error": (True, """\
d User
	name: S

f caller(uu: User +N) -> S +N
	r => uu?.name
"""),
"deref_without_guard_still_errors": (False, """\
d User
	name: S

f caller(uu: User +N) -> S
	r => uu.name
"""),
"narrowing_after_guard": (True, """\
d User
	name: S

f find_user() -> User +N
	r => none

f caller() -> none
	(user = find_user()) != none & (
		user.name
	)
"""),
"assign_in_guard_expr": (True, """\
f maybe_get() -> I +N
	r => none

f caller() -> none
	(val = maybe_get()) != none & (
		val
	)
"""),
"paper_compute_mean": (True, """\
f compute_mean(data: [R]) -> R
	total = data.on((acc, val) => acc + val, 0.0)
	r => total / data.len
"""),
"paper_clamp_chain": (True, """\
f clamp(xx: R, lo: R, hi: R) -> R
	r => xx < lo ? lo ! xx > hi ? hi ! xx
"""),
"paper_point_class": (True, """\
d Point
	xx: R +M
	yy: R +M
	f dist_sq() -> R
		r => xx*xx + yy*yy
	f scaled(factor: R) -> Point +R
		pp: Point +R +M = Point({ xx: xx * factor, yy: yy * factor })
		r => pp
"""),
"paper_inheritance": (True, """\
d Shape
	f area() -> R
		r => 0.0

d Rectangle : Shape
	width: R +M
	height: R +M
	f area() -> R
		r => width * height
"""),
"guard_pattern_narrows_type": (True, """\
d Tool
	element: S

f find_element(target: Tool) -> S +N
	r => none

f caller(tool: Tool) -> none
	(img = find_element(tool)) != none & (
		img
	)
"""),
"trailing_named_http_client": (True, """\
f fetch(url: S, { timeout: I = 30, retries: I = 3 }) -> S
	r => url

f caller() -> none
	fetch("api.com")
	fetch("api.com", { timeout: 60 })
	fetch("api.com", { timeout: 60, retries: 5 })
"""),
"broken_reassign_immutable": (False, """\
f process() -> none
	total: I = 0
	total = total + 1
"""),
"broken_stack_arg_to_heap_mutable_param": (False, """\
d Config
	port: I +M

f apply(cfg: Config +R +M) -> none
	()

f caller() -> none
	local: Config -R = Config({ port: 80 })
	apply(local)
"""),
"broken_x_arity_four": (False, """\
f caller(items: [I]) -> none
	items.on((p1, p2, p3, p4) => p1)
"""),
"broken_missing_required_field": (False, """\
d User
	name: S
	age: I

f caller() -> none
	uu = User({ name: "Alice" })
"""),
"keyword_as_field_name_ok": (True, """\
d Rectangle
	w: R +M
	hh: R +M
"""),
"reserved_keyword_as_param_name": (False, """\
f find(t: S) -> none
	()
"""),
"hash_without_equals_rejected": (False, """\
d Point
	xx: I +M
	yy: I +M

	f __hash__() -> I
		r => xx + yy
"""),
"equals_without_hash_rejected": (False, """\
d Point
	xx: I +M
	yy: I +M

	f __equals__(other: Point) -> L
		r => xx == other.x
"""),
"hash_and_equals_together_ok": (True, """\
d Point
	xx: I +M
	yy: I +M

	f __hash__() -> I
		r => xx + yy

	f __equals__(other: Point) -> L
		r => (xx == other.x) & (yy == other.y)
"""),
"neither_hash_nor_equals_ok": (True, """\
d Point
	xx: I +M
	yy: I +M
"""),

"single_letter_method_rejected": (False, """\
d Foo
	val: I +M = 0
	f q() -> I
		r => val
"""),

"two_letter_method_ok": (True, """\
d Foo
	val: I +M = 0
	f go() -> I
		r => val
"""),

"single_letter_nonkeyword_param_rejected": (False, """\
f compute(x: I) -> I
	r => x + 1
"""),

"single_letter_property_ok": (True, """\
d Point
	x: I +M = 0
	y: I +M = 0
"""),

"keyword_letter_var_rejected": (False, """\
d Foo
	val: I +M = 0
	f go() -> I
		f = 3
		r => f
"""),

"private_underscore_field_ok": (True, """\
d Foo
	_secret: I +M = 0
	pub: I +M = 0
"""),

"underscore_then_digit_rejected": (False, """\
d Foo
	_1bad: I +M = 0
"""),

"keyword_letter_param_rejected": (False, """\
f go(f: I) -> I
	r => f
"""),

"type_alias_no_body_ok": (True, """\
d Shape
	tag: I +M = 0
d Round : Shape
"""),

"type_alias_union_ok": (True, """\
d Shape
	tag: I +M = 0
d Shape.Circle : Shape
	radius: R +M = 0.0
d AnyShape : Shape.Circle | Shape
"""),

"inheritance_with_body_still_works": (True, """\
d Shape
	tag: I +M = 0
d Shape.Circle : Shape
	radius: R +M = 0.0
"""),

"patience_violation_caller_shorter": (False, """\
a f slow() -> I +A(500)
	r => 42
a f caller() -> I +A(200)
	xv = a slow()
	r => xv
"""),

"patience_ok_caller_longer": (True, """\
a f slow() -> I +A(500)
	r => 42
a f caller() -> I +A(1000)
	xv = a slow()
	r => xv
"""),

"patience_ok_forever_caller": (True, """\
a f slow() -> I +A(500)
	r => 42
a f caller() -> I +A(w)
	xv = a slow()
	r => xv
"""),

"undefined_var_caught": (False, """\
f gg() -> I
	r => undeclared_var + 1
"""),

"undefined_in_call_arg_caught": (False, """\
f hh(xx: I) -> I
	r => xx
f gg() -> I
	r => hh(missing_arg)
"""),

"x_lambda_params_not_flagged": (True, """\
f gg(nums: [I]) -> I
	r => nums.on((acc, val) => acc + val, 0)
"""),

"x_map_param_not_flagged": (True, """\
f gg(nums: [I]) -> [I]
	r => nums.on((val) => val * 2)
"""),

"defined_local_and_param_ok": (True, """\
f gg(xx: I, yy: I) -> I
	ss = xx + yy
	r => ss + 1
"""),

"int_ternary_condition_caught": (False, """\
f gg() -> I
	r => 5 ? 2 ! 8
"""),

"string_ternary_condition_caught": (False, """\
f gg() -> I
	r => "xx" ? 2 ! 8
"""),

"int_guard_condition_caught": (False, """\
f gg() -> I
	r => 5 & 2
"""),

"logical_ternary_condition_ok": (True, """\
f gg(bb: L) -> I
	r => bb ? 2 ! 8
"""),

"comparison_ternary_condition_ok": (True, """\
f gg(nn: I) -> I
	r => nn > 3 ? 2 ! 8
"""),

"scalar_convert_L_condition_ok": (True, """\
f gg(nn: I) -> I
	r => L(nn) ? 2 ! 8
"""),

"mutate_const_field_caught": (False, """\
d Config
	host: S
f gg(cfg: Config+M) -> I
	cfg.host = "yy"
	r => 0
"""),

"mutate_mutable_field_ok": (True, """\
d Config
	port: I+M
f gg(cfg: Config+M) -> I
	cfg.port = 8
	r => 0
"""),

"mutate_const_field_on_const_obj_caught": (False, """\
d Config
	host: S
f gg(cfg: Config) -> I
	cfg.host = "yy"
	r => 0
"""),

"stack_to_heap_slot_caught": (False, """\
d Vec2
	xx: R
	yy: R
f gg() -> I
	local: Vec2 = Vec2({xx: 1.0, yy: 2.0})
	ref: Vec2+R = local
	r => 0
"""),

"fresh_construction_to_heap_ok": (True, """\
d Vec2
	xx: R
	yy: R
f gg() -> I
	ref: Vec2+R = Vec2({xx: 1.0, yy: 2.0})
	r => 0
"""),

"heap_to_heap_binding_ok": (True, """\
d Vec2
	xx: R
	yy: R
f gg() -> I
	va: Vec2+R = Vec2({xx: 1.0, yy: 2.0})
	vb: Vec2+R = va
	r => 0
"""),

"generic_class_typeparam_ok": (True, """\
d Box[Elem]
	val: Elem
"""),

"generic_class_two_typarams_ok": (True, """\
d Pair[Key, Val]
	kk: Key
	vv: Val
"""),

"generic_class_T_ok": (True, """\
d Box[T]
	val: T
"""),

"generic_class_single_letter_caught": (False, """\
d Box[Z]
	val: Z
"""),

"missing_return_nonnull_caught": (False, """\
f gg() -> I
	xx = 5
"""),

"return_present_ok": (True, """\
f gg() -> I
	xx = 5
	r => xx
"""),

"nullable_return_no_r_ok": (True, """\
f gg() -> I+N
	xx = 5
"""),

"generator_no_return_ok": (True, """\
f count_up(nn: I) -> I +W
	w nn
"""),

"mutable_collection_map_key_caught": (False, """\
f gg(mm: {[I]: S}) -> I
	r => 0
"""),

"scalar_map_key_ok": (True, """\
f gg(mm: {S: I}) -> I
	r => 0
"""),

"class_key_without_hash_caught": (False, """\
d Point
	xx: I
f gg(mm: {Point: S}) -> I
	r => 0
"""),

"class_key_with_hash_ok": (True, """\
d Point
	xx: I
	f __hash__() -> I
		r => t.x
	f __equals__(px: Point) -> L
		r => t.x == px.x
f gg(mm: {Point: S}) -> I
	r => 0
"""),

"empty_body_declaration_ok": (True, """\
f area() -> R
"""),

"assigned_lambda_params_ok": (True, """\
f gg() -> I
	add = (xx: I, yy: I) => xx + yy
	r => add(2, 3)
"""),

"lambda_undefined_in_body_caught": (False, """\
f gg() -> I
	bad = (xx: I) => xx + bogus
	r => 0
"""),

"function_type_noarg_param_ok": (True, """\
f gg(cb: (->I)+F) -> I
	r => 0
"""),

"function_type_onearg_param_ok": (True, """\
f gg(cb: (I->I)+F) -> I
	r => cb(5)
"""),

"function_type_unit_ok": (True, """\
f gg(cb: (()->())+F) -> I
	r => 0
"""),

"function_type_field_ok": (True, """\
d Handler
	cb: (->I)+F
"""),

"bare_TF_param_ok": (True, """\
f gg(cb: I+F) -> I
	r => 0
"""),

"nullary_TF_param_ok": (True, """\
f gg(cb: I+F()) -> I
	r => 0
"""),

"bare_TF_field_ok": (True, """\
d Hook
	cb: I+F
"""),

"TF_with_R_combo_ok": (True, """\
f gg(cb: I+F+R) -> I
	r => 0
"""),

"generic_construct_box_int_ok": (True, """\
d Box[T]
	val: T
f gg() -> I
	bb: Box[I] = Box({val: 5})
	r => 0
"""),

"generic_construct_pair_ok": (True, """\
d Pair[Key, Val]
	kk: Key
	vv: Val
f gg() -> I
	pp: Pair[I, S] = Pair({kk: 1, vv: "xx"})
	r => 0
"""),

"nongeneric_still_strict": (False, """\
d Point
	xx: I
f gg() -> I
	pp: Point = Point({xx: "wrong"})
	r => 0
"""),

"array_zero_index_caught": (False, """\
f gg(xs: [I]) -> I
	r => xs[0]
"""),

"array_one_index_ok": (True, """\
f gg(xs: [I]) -> I
	r => xs[1]
"""),

"array_var_index_ok": (True, """\
f gg(xs: [I], ii: I) -> I
	r => xs[ii]
"""),

"map_zero_key_ok": (True, """\
f gg(mm: {I:S}) -> I
	r => 0
"""),

"union_all_members_have_method_ok": (True, """\
d Cat
	f speak() -> S
		r => "meow"
d Dog
	f speak() -> S
		r => "woof"
f gg(pet: Cat|Dog) -> S
	r => pet.speak()
"""),

"union_member_missing_method_caught": (False, """\
d Cat
	f speak() -> S
		r => "meow"
d Dog
	xx: I
f gg(pet: Cat|Dog) -> S
	r => pet.speak()
"""),

"async_inferred_binding_ok": (True, """\
a f slow() -> I +A(500)
	r => 42
a f caller() -> I +A(w)
	xv = a slow()
	r => xv
"""),

"async_explicit_nonA_binding_caught": (False, """\
a f fetch(uu: S) -> S+N
	r => none
f gg() -> I
	xx: S+N = a fetch("uu")
	r => 0
"""),

"async_explicit_A_binding_ok": (True, """\
a f fetch(uu: S) -> S+N
	r => none
f gg() -> I
	xx: S+N+A = a fetch("uu")
	r => 0
"""),

"contradictory_M_modifier_caught": (False, """\
f gg(xx: I+M-M) -> I
	r => 0
"""),

"contradictory_R_modifier_caught": (False, """\
f gg(xx: I+R-R) -> I
	r => 0
"""),

"contradictory_N_modifier_return_caught": (False, """\
f gg() -> I+N-N
	r => 0
"""),

"compatible_modifiers_ok": (True, """\
f gg(xx: I+M+R) -> I
	r => 0
"""),

"duplicate_method_same_arity_caught": (False, """\
d Foo
	f bar() -> I
		r => 1
	f bar() -> I
		r => 2
"""),

"duplicate_field_caught": (False, """\
d Point
	xx: I
	xx: I
"""),

"method_overload_diff_arity_ok": (True, """\
d Foo
	f bar() -> I
		r => 1
	f bar(nn: I) -> I
		r => nn
"""),

"unknown_method_on_class_caught": (False, """\
d Foo
	xx: I
f gg(obj: Foo) -> I
	r => obj.missing()
"""),

"known_method_on_class_ok": (True, """\
d Foo
	xx: I
	f present() -> I
		r => 1
f gg(obj: Foo) -> I
	r => obj.present()
"""),

"inherited_method_ok": (True, """\
d Base
	f greet() -> I
		r => 1
d Sub : Base
	yy: I
f gg(obj: Sub) -> I
	r => obj.greet()
"""),

"builtin_copy_method_ok": (True, """\
d Foo
	xx: I
f gg(obj: Foo) -> Foo
	r => obj.c()
"""),

"unknown_parent_class_caught": (False, """\
d Sub : Bogus
	xx: I
"""),

"known_parent_class_ok": (True, """\
d Base
	yy: I
d Sub : Base
	xx: I
"""),

"forward_reference_parent_ok": (True, """\
d Sub : Base
	xx: I
d Base
	yy: I
"""),

"scalar_alias_not_flagged": (True, """\
d MyInt : I
f gg() -> I
	r => 0
"""),

"undefined_param_type_caught": (False, """\
f gg(xx: Ronexistent) -> I
	r => 0
"""),

"undefined_field_type_caught": (False, """\
d Foo
	bar: Nonexistent
"""),

"undefined_list_elem_type_caught": (False, """\
f gg(xs: [Nonexistent]) -> I
	r => 0
"""),

"template_return_type_ok": (True, """\
f page() -> HTML
	r => HTML`<pp>hi</pp>`
"""),

"generic_method_return_bound_ok": (True, """\
d Box[T]
	val: T
	f get() -> T
		r => t.val
f gg() -> I
	bb: Box[I] = Box({val: 5})
	yy: I = bb.get()
	r => 0
"""),

"generic_method_return_bound_mismatch_caught": (False, """\
d Box[T]
	val: T
	f get() -> T
		r => t.val
f gg() -> I
	bb: Box[I] = Box({val: 5})
	yy: S = bb.get()
	r => 0
"""),

"generic_multiparam_ordered_binding_ok": (True, """\
d Pair[Key, Val]
	ky: Key
	vl: Val
	f getKey() -> Key
		r => t.ky
	f getVal() -> Val
		r => t.vl
f gg() -> I
	pp: Pair[I, S] = Pair({ky: 1, vl: "xx"})
	xk: I = pp.getKey()
	xv: S = pp.getVal()
	r => 0
"""),

"generic_field_read_bound_ok": (True, """\
d Box[T]
	val: T
f gg() -> I
	bb: Box[I] = Box({val: 5})
	yy: I = bb.val
	r => 0
"""),

"generic_field_read_mismatch_caught": (False, """\
d Box[T]
	val: T
f gg() -> I
	bb: Box[I] = Box({val: 5})
	yy: S = bb.val
	r => 0
"""),

"generic_multiparam_field_read_ok": (True, """\
d Pair[Key, Val]
	ky: Key
	vl: Val
f gg() -> I
	pp: Pair[I, S] = Pair({ky: 1, vl: "xx"})
	xa: I = pp.ky
	xb: S = pp.vl
	r => 0
"""),

"generic_ctor_arg_bound_ok": (True, """\
d Box[T]
	val: T
f gg() -> I
	bb: Box[I] = Box({val: 5})
	r => 0
"""),

"generic_ctor_arg_mismatch_caught": (False, """\
d Box[T]
	val: T
f gg() -> I
	bb: Box[I] = Box({val: "str"})
	r => 0
"""),

"generic_ctor_swapped_args_caught": (False, """\
d Pair[Key, Val]
	ky: Key
	vl: Val
f gg() -> I
	pp: Pair[I, S] = Pair({ky: "xx", vl: 1})
	r => 0
"""),
"assign_nonL_in_condition": (False, """\
f test() -> I
	xx: I +M = 0
	yy: I = (xx = 5) ? 1 ! 2
	r => yy
"""),
"infinite_range_on_with_exit": (True, """\
f run(limit: I) -> I
	total: I +M = 0
	[1..w].on((ii: I) => (
		total = total + ii
		total > limit ? true ! none
	))
	r => total
"""),
"infinite_range_fold_rejected": (False, """\
f bad() -> I
	r => [1..w].on((acc: I, ii: I) => acc + ii, 0)
"""),
"infinite_range_materialize_rejected": (False, """\
f bad() -> [I]
	ys: [I] = [1..w].on((ii: I) => ii * 2)
	r => ys
"""),
"infinite_range_no_exit_rejected": (False, """\
f bad() -> I
	total: I +M = 0
	[1..w].on((ii: I) => (
		total = total + ii
		none
	))
	r => total
"""),
"plain_method_on_pending_receiver_auto_awaits": (True, """\
d Config
	name: S = "xx"
	f describe() -> S
		r => t.name

a f load() -> Config
	r => Config()

f test() -> S
	pending: Config +A = a load()
	r => pending.describe()
"""),
"compound_assign_requires_mutable": (False, """\
f counter() -> I
	num: I = 0
	num += 1
	r => num
"""),
"compound_assign_mutable_ok": (True, """\
f counter() -> I
	num: I +M = 0
	num += 1
	r => num
"""),
"emit_undeclared_event_rejected": (False, """\
d TempReading
	value: R = 0.0

d UnknownEvent
	data: I = 0

d Sensor
e: TempReading
	name: S = ""

f push(ss: Sensor +R) -> none
	e(ss).emit(UnknownEvent(1))
"""),
"at_dot_product_ok": (True, """\
f test() -> R
	aa = [1.0, 2.0, 3.0]
	bb = [4.0, 5.0, 6.0]
	r => aa @ bb
"""),
"null_coalesce_chain_ok": (True, """\
f test(aa: I +N, bb: I +N, cc: I) -> I
	r => aa ?? bb ?? cc
"""),
"nested_class_access_ok": (True, """\
d Inner
	val: I +M = 0

d Outer
	inner: Inner +R +M = Inner()

f test(oo: Outer +R) -> I
	r => oo.inner.val
"""),
"default_param_ok": (True, """\
f greet(name: S = "World") -> S
	r => "Hello, " + name
"""),
"mixed_params_default_ok": (True, """\
f connect(host: S, port: I = 5432) -> none
	none
"""),
"string_equality_ok": (True, """\
f eq(aa: S, bb: S) -> L
	r => aa == bb
"""),
"filter_map_reduce_chain_ok": (True, """\
f total_positive(arr: [I] +R) -> I
	r => arr.filter(val => val > 0).map(val => val * 2).reduce((acc, val) => acc + val, 0)
"""),
"map_to_string_join_ok": (True, """\
f csv_line(nums: [I] +R) -> S
	r => nums.map(val => val.__string__()).join(", ")
"""),
"class_with_three_methods_ok": (True, """\
d Stack
	items: [I] +R +M = []
	f push(val: I) -> none
		t.items.push(val)
	f pop() -> I+N
		r => t.items.pop()
	f size() -> I
		r => t.items.len
"""),
"generator_e_value_ok": (True, """\
f range_gen(nn: I) -> I
	[1..nn].on(idx => e idx)
"""),
"guard_early_return_ok": (True, """\
f safe_div(aa: I, bb: I) -> I +N
	bb == 0 ? r => none
	r => aa / bb
"""),
"fizzbuzz_guards_ok": (True, """\
f fizzbuzz(nn: I) -> S
	nn % 15 == 0 ? r => "FizzBuzz"
	nn % 3 == 0 ? r => "Fizz"
	nn % 5 == 0 ? r => "Buzz"
	r => nn.__string__()
"""),
"nested_on_matrix_ok": (True, """\
f sum_all(matrix: [[I]] +R) -> I
	total: I +M = 0
	matrix.on(row => (
		row.on(val => (
			total = total + val
			none
		))
		none
	))
	r => total
"""),
"pipeline_chain_ok": (True, """\
f pipeline(data: [I] +R) -> S
	r => data.filter(val => val > 0).map(val => val * 2).sorted().map(val => val.__string__()).join(", ")
"""),
"option_guards_ok": (True, """\
f find_user(id: I) -> S +N
	id < 0 ? r => none
	id > 1000 ? r => none
	r => "User_" + id.__string__()
"""),
"validate_3_guards_ok": (True, """\
f validate(name: S, age: I) -> S
	name.len == 0 ? r => "no name"
	age < 0 ? r => "bad age"
	age > 150 ? r => "too old"
	r => "ok"
"""),
"vec2_methods_ok": (True, """\
d Vec2
	x: R +M = 0.0
	y: R +M = 0.0
	f add(other: Vec2 +R) -> Vec2 +R
		r => Vec2({x: t.x + other.x, y: t.y + other.y})
	f scale(factor: R) -> Vec2 +R
		r => Vec2({x: t.x * factor, y: t.y * factor})
"""),
"shape_hierarchy_ok": (True, """\
d Shape
	f area() -> R
		r => 0.0

d Rect : Shape
	w: R +M = 0.0
	h: R +M = 0.0
	f area() -> R
		r => t.w * t.h
"""),
"set_membership_returns_bool_ok": (True, """\
f has_three() -> L
	ss = {1, 2, 3}
	r => 3 in ss
"""),
"complex_boolean_ok": (True, """\
f eligible(age: I, score: I, active: L) -> L
	r => age >= 18 & age <= 65 & score > 50 & active
"""),
"chained_string_methods_ok": (True, """\
f clean(ss: S) -> S
	r => ss.strip().upper().replace(" ", "_")
"""),
"pipe_chain_ok": (True, """\
f process(data: [I] +R) -> S
	r => data.filter(val => val > 0).map(val => val * 2).map(val => val.__string__()).join(", ")
"""),
"null_narrowing_after_guard_ok": (True, """\
f safe(nn: I +N) -> I
	nn == none ? r => 0
	r => nn + 1
"""),
"linked_list_traversal_ok": (True, """\
d Node
	val: I +M = 0
	next: Node +R +N = none

f sum_list(nn: Node +R +N) -> I
	nn == none ? r => 0
	r => nn.val + sum_list(nn.next)
"""),
"range_map_comprehension_ok": (True, """\
f squares(nn: I) -> [I] +R
	r => [1..nn].map(val => val * val)
"""),
"deep_field_access_ok": (True, """\
d A
	val: I = 0

d B
	inner: A +R = A()

d C
	bb: B +R = B()

f deep(cc: C +R) -> I
	r => cc.bb.inner.val
"""),
"filter_then_any_ok": (True, """\
f has_big_even(arr: [I] +R) -> L
	r => arr.filter(val => val % 2 == 0).any(val => val > 100)
"""),
"guard_on_len_ok": (True, """\
f first_or_default(items: [I] +R) -> I
	items.len == 0 ? r => -1
	r => items[1]
"""),
"multi_guard_dispatch_ok": (True, """\
f http_status(code: I) -> S
	code == 200 ? r => "OK"
	code == 404 ? r => "Not Found"
	r => "Unknown"
"""),
"class_method_call_ok": (True, """\
d Rect
	w: R +M = 1.0
	h: R +M = 1.0
	f perimeter() -> R
		r => 2.0 * (t.w + t.h)

f test() -> R
	rr = Rect({w: 3.0, h: 4.0})
	r => rr.perimeter()
"""),
"pythagorean_ok": (True, """\
f hypotenuse(aa: R, bb: R) -> R
	r => (aa ^ 2.0 + bb ^ 2.0) ^ 0.5
"""),
"word_lengths_ok": (True, """\
f word_lengths(text: S) -> [I] +R
	r => text.split(" ").map(ww => ww.len)
"""),
"nested_function_ok": (True, """\
f outer() -> I
	f inner(nn: I) -> I
		r => nn * 2
	r => inner(21)
"""),
"exclusive_step_range_ok": (True, """\
f test() -> [I]
	r => [0...10; 2]
"""),
"step_range_ok": (True, """\
f test() -> [I]
	r => [1..20; 3]
"""),
"hash_equals_pair_ok": (True, """\
d Key
	val: I = 0
	f __hash__() -> I
		r => t.val
	f __equals__(other: Key +R) -> L
		r => t.val == other.val
"""),
"setup_constructor_ok": (True, """\
d Timer
	ms: I +M = 0
	f __setup__(duration: I) -> none
		t.ms = duration
"""),
"s_constructor_ok": (True, """\
f fmt(nn: I) -> S
	r => S(nn)
"""),
"n_cast_ok": (True, """\
f to_float(nn: I) -> R
	r => N(nn)
"""),
"inheritance_virtual_ok": (True, """\
d Shape
	f area() -> R
		r => 0.0

d Circle : Shape
	r: R +M = 0.0
	f area() -> R
		r => 3.14159 * t.r * t.r
"""),
"typed_single_param_lambda_ok": (True, """\
f test() -> I
	cb = val: I => val * 2
	r => cb(21)
"""),
"union_param_ok": (True, """\
f display(val: I|S) -> S
	r => val.__string__()
"""),
"partial_destructuring_ok": (True, """\
d Point
	x: R +M = 0.0
	y: R +M = 0.0

f get_x(pp: Point +R) -> R
	{x} = pp
	r => x
"""),
"trailing_map_constructor_ok": (True, """\
d Config
	host: S = "localhost"
	port: I = 5432

f default_config() -> Config +R
	r => Config({host: "db", port: 3306})
"""),
"map_keys_is_string_list_ok": (True, """\
f fn(mm: {S:I} +R) -> I
	r => mm.keys().len
"""),
"map_delete_returns_bool_ok": (True, """\
f fn(mm: {S:I} +R) -> L
	r => mm.delete("a")
"""),
"map_insert_returns_bool_ok": (True, """\
f fn(mm: {S:I} +R) -> L
	r => mm.insert("a", 1)
"""),
"map_has_is_empty_ok": (True, """\
f fn(mm: {S:I} +R) -> L
	r => mm.has("a") & mm.is_empty()
"""),
"str_split_is_string_list_ok": (True, """\
f fn(ss: S) -> S
	r => ss.split(",")[1]
"""),
"str_chars_is_string_list_ok": (True, """\
f fn(ss: S) -> I
	r => ss.chars().len
"""),
"str_bytes_is_int_list_ok": (True, """\
f fn(ss: S) -> I
	r => ss.bytes()[1]
"""),
"map_method_returns_ok": (True, """\
f fn(mm: {S:I} +R) -> I
\tr => mm.keys().len + mm.values().sum()
"""),
"map_has_is_empty_bool_ok": (True, """\
f fn(mm: {S:I} +R) -> L
\tr => mm.has("x") & mm.is_empty()
"""),
"list_is_empty_has_bool_ok": (True, """\
f fn(aa: [I] +R) -> L
\tr => aa.is_empty() & aa.has(3)
"""),
"str_split_chars_are_lists_ok": (True, """\
f fn(ss: S) -> I
\tr => ss.split(",").len + ss.chars().len + ss.bytes().len
"""),
"str_method_returns_ok": (True, """\
f fn(ss: S) -> S
	r => ss.trim_start().trim_end().repeat(2).pad_start(20, "-")
"""),
"str_index_is_nullable_ok": (True, """\
f fn(ss: S) -> I
	r => ss.index("x") ?? -1
"""),
"ctor_i_nullable_ok": (True, """\
f fn(ss: S) -> I
	r => I+N(ss) ?? 0
"""),
"ctor_i_throwing_ok": (True, """\
f fn(ss: S) -> I
	r => I(ss)
"""),
"ctor_n_nullable_ok": (True, """\
f fn(ss: S) -> R
	r => N+N(ss) ?? 0.0
"""),
"removed_to_i_errors": (False, """\
f fn(ss: S) -> I
	r => ss.to_i() ?? 0
"""),
"str_has_returns_bool_ok": (True, """\
f fn(ss: S) -> L
	r => ss.has("x") & ss.is_empty()
"""),
"map_spread_ok": (True, """\
f fn(base: {S:I} +R) -> {S:I} +R
	r => {...base, extra: 1}
"""),
"map_spread_only_ok": (True, """\
f fn(base: {S:I} +R) -> {S:I} +R
	r => {...base}
"""),
"property_shorthand_ok": (True, """\
f fn(foo: I, bar: I) -> {S:I} +R
	r => {foo, bar}
"""),
"shorthand_type_directed_set_ok": (True, """\
f fn(foo: I, bar: I) -> {I} +R
	r => {foo, bar}
"""),
"ident_map_key_is_string_ok": (True, """\
f fn() -> {S:I} +R
	r => {alpha: 1, beta: 2}
"""),
"destructuring_ok": (True, """\
d Point
	x: R +M = 0.0
	y: R +M = 0.0

f dist_sq(pp: Point +R) -> R
	{x, y} = pp
	r => x * x + y * y
"""),
"type_alias_ok": (True, """\
d Meters : R
"""),
"static_field_method_ok": (True, """\
d Counter
	count: I +G +M = 0
	f increment() -> none
		Counter.count = Counter.count + 1
"""),
"abstract_method_ok": (True, """\
d Drawable
	! f draw() -> none
	! f resize(ww: I, hh: I) -> none
"""),
"spread_concat_ok": (True, """\
f concat(aa: [I] +R, bb: [I] +R) -> [I] +R
	r => [...aa, ...bb]
"""),
"infinite_range_with_break_ok": (True, """\
f test() -> I
	result: I +M = 0
	[1..w].on(idx => (
		result = result + idx
		idx > 10 ? true ! false
	))
	r => result
"""),
"exclusive_range_ok": (True, """\
f test() -> [I]
	r => [1...5]
"""),
"range_materialization_ok": (True, """\
f squares() -> [I]
	r => [1..10]
"""),
"exclusive_range_ok": (True, """\
f test() -> [I]
	r => [1...5]
"""),
"multi_line_chain_into_var_ok": (True, """\
f test(arr: [I] +R) -> I
	result = arr
		.filter(val => val > 0)
		.map(val => val * 2)
		.reduce((acc, val) => acc + val, 0)
	r => result
"""),
"multi_line_chain_ok": (True, """\
f test(arr: [I] +R) -> none
	arr
		.filter(val => val > 0)
		.map(val => val * 2)
		.on(val => none)
"""),
"normalize_string_ok": (True, """\
f normalize(input: S) -> S
	r => input.strip().lower().replace(" ", "_")
"""),
"factory_functions_ok": (True, """\
d Color
	r: I = 0
	g: I = 0
	b: I = 0

f make_red() -> Color +R
	r => Color({r: 255})
"""),
"null_narrowing_with_throw_ok": (True, """\
d Err : Error
	msg: S = ""

f require(val: I +N) -> I
x: Err
	val == none ? x Err({msg: "null"})
	r => val + 1
"""),
"guard_multi_clamp_ok": (True, """\
f clamp(val: I, lo: I, hi: I) -> I
	val < lo ? r => lo
	val > hi ? r => hi
	r => val
"""),
"abs_ternary_ok": (True, """\
f abs_val(nn: I) -> I
	r => nn >= 0 ? nn ! -nn
"""),
"list_literal_return_ok": (True, """\
f nums() -> [I] +R
	r => [1, 2, 3]
"""),
"type_test_ok": (True, """\
d Base
	val: I = 0

d Sub : Base
	extra: I = 0

f check(bb: Base +R) -> L
	r => bb :: Sub
"""),
"modulo_even_ok": (True, """\
f is_even(val: I) -> L
	r => val % 2 == 0
"""),
"ternary_block_in_on_ok": (True, """\
f find_first(arr: [I] +R) -> I
	result: I +M = -1
	arr.on(val => (
		val > 10 ? (
			result = val
			true
		) ! none
	))
	r => result
"""),
"string_concat_chain_ok": (True, """\
f build_path(base: S, path: S, ext: S) -> S
	r => base + "/" + path + "." + ext
"""),
"nested_class_field_access_ok": (True, """\
d Inner
	val: I +M = 0

d Outer
	child: Inner +R = Inner()

f test(oo: Outer +R) -> I
	r => oo.child.val
"""),
"self_referential_class_ok": (True, """\
d Node
	value: I +M = 0
	next: Node +R +N = none
"""),
"range_reduce_ok": (True, """\
f test() -> I
	r => [1..5].reduce((acc, val) => acc + val, 0)
"""),
"range_filter_ok": (True, """\
f test() -> [I] +R
	r => [1..10].filter(val => val % 2 == 0)
"""),
"range_map_comprehension_ok": (True, """\
f test() -> [I] +R
	r => [1..5].map(val => val * val)
"""),
"compound_operators_ok": (True, """\
f test() -> I
	val: I +M = 10
	val += 5; val -= 3; val *= 2
	r => val
"""),
"boolean_negation_ok": (True, """\
f test(flag: L) -> L
	r => !flag
"""),
"power_operator_ok": (True, """\
f test(base: R, exp: R) -> R
	r => base ^ exp
"""),
"chained_map_filter_reduce_ok": (True, """\
f total(arr: [I] +R) -> I
	r => arr.filter(val => val > 0).map(val => val * 2).reduce((acc, val) => acc + val, 0)
"""),
"empty_list_push_ok": (True, """\
f test() -> [I] +R
	result: [I] +R +M = []
	result.push(1)
	r => result
"""),
"push_to_immutable_list_rejected": (False, """\
f test() -> [I] +R
	result: [I] +R = []
	result.push(1)
	r => result
"""),
"higher_order_function_ok": (True, """\
f apply(fn: (I->I), val: I) -> I
	r => fn(val)
"""),
"recursive_function_ok": (True, """\
f fib(nn: I) -> I
	r => nn < 2 ? nn ! fib(nn - 1) + fib(nn - 2)
"""),
"trailing_map_constructor_ok": (True, """\
d Config
	host: S = "localhost"
	port: I = 5432

f test() -> Config +R
	r => Config({host: "db.local", port: 3306})
"""),
"chained_map_filter_ok": (True, """\
f process(items: [I] +R) -> [I] +R
	r => items.map(val => val * 2).filter(val => val > 0)
"""),
"reduce_with_init_ok": (True, """\
f total(arr: [I] +R) -> I
	r => arr.reduce((acc, val) => acc + val, 0)
"""),
"any_all_ok": (True, """\
f check(arr: [I] +R) -> L
	has_big = arr.any(val => val > 100)
	all_pos = arr.all(val => val > 0)
	r => has_big
"""),
"x_decl_matches_throws_ok": (True, """\
d NetErr
	msg: S = ""

f fetch(url: S) -> S
x: NetErr
	x NetErr(msg: "fail")
	r => url
"""),
"x_decl_mismatch_rejected": (False, """\
d NetErr
	msg: S = ""

d ParseErr
	msg: S = ""

f fetch(url: S) -> S
x: NetErr
	x ParseErr(msg: "bad")
	r => url
"""),
"error_inheritance_ok": (True, """\
d NetworkError : Error
	msg: S = ""

f test() -> none
	x NetworkError(msg: "fail")
"""),
"log_builtin_ok": (True, """\
f test() -> none
	log("hello")
"""),
"emit_declared_event_ok": (True, """\
d TempReading
	value: R = 0.0

d Sensor
e: TempReading
	name: S = ""

f push(ss: Sensor +R) -> none
	e(ss).emit(TempReading())
"""),
"parent_link_detected": (True, """\
d TreeNode +W !Click
	parent_node: TreeNode +R(Events) +N = none
	children: [TreeNode] = []
	name: S = ""
"""),
"parent_link_detected": (True, """\
d TempReading
	value: R = 0.0

d Sensor +W !TempReading
	name: S = ""
"""),
"elementwise_scalar_times_array": (True, """\
f double_all(arr: [I] +R) -> [I] +R
	r => 2 * arr
"""),
"elementwise_with_precedence": (True, """\
f transform(arr: [I] +R) -> [I] +R
	r => 10 - 2 * arr
"""),
"emitter_wield_emit_ok": (True, """\
d Sensor +W
	name: S = ""

f push(ss: Sensor +R) -> none
	w(ss).emit(42)
"""),
"export_registers_namespace": (True, """\
o => d Widget
	val: I = 0
"""),
"import_registers_module": (True, """\
o Math.Linear
"""),
"error_type_not_propagated_warn": (True, """\
f risky() -> I ! ParseError
	r => 42

f caller() -> I
	result = risky()
	r => result
"""),
"error_type_propagated_ok": (True, """\
f risky() -> I ! ParseError
	r => 42

f caller() -> I ! ParseError
	result = risky()
	r => result
"""),
"nullable_to_nonnull_param_error": (False, """\
f greet(name: S) -> S
	r => "hi " + name

f caller(maybe: S +N) -> S
	r => greet(maybe)
"""),
"nullable_to_nullable_param_ok": (True, """\
f greet(name: S +N) -> S
	r => name ?? "stranger"

f caller(maybe: S +N) -> S
	r => greet(maybe)
"""),
"stack_to_heap_escape_error": (False, """\
d Point
	x: R = 0.0
	y: R = 0.0

f escape() -> none
	local_pt: Point = Point({x: 1.0, y: 2.0})
	heap_ref: Point +R = local_pt
"""),
"heap_to_heap_ok": (True, """\
d Point
	x: R = 0.0
	y: R = 0.0

f no_escape() -> none
	heap_pt: Point +R = Point({x: 1.0, y: 2.0})
	heap_ref: Point +R = heap_pt
"""),
"interface_missing_method": (False, """\
d Drawable
	f draw(canvas: S) -> none

d Circle : Drawable
	radius: R = 0.0
"""),
"interface_method_implemented": (True, """\
d Drawable
	f draw(canvas: S) -> none

d Circle : Drawable
	radius: R = 0.0
	f draw(canvas: S) -> none
		r => none
"""),
"duplicate_policy_error": (False, """\
f process(val: I +M(Mutex) +M(MVCC)) -> I
	r => val
"""),
"single_policy_ok": (True, """\
f process(val: I +M(Mutex)) -> I
	r => val
"""),
"bipolar_contradiction": (False, """\
f process(val: I +M -M) -> I
	r => val
"""),
"leading_spaces_rejected": (False, """\
f greet() -> I
    r => 42
"""),
"tabs_ok": (True, """\
f greet() -> I
	r => 42
"""),
"increment_requires_mutable": (False, """\
f counter() -> I
	num: I = 0
	num++
	r => num
"""),
"increment_mutable_ok": (True, """\
f counter() -> I
	num: I +M = 0
	num++
	r => num
"""),
"is_a_operator_in_condition": (True, """\
d Shape
	side: I = 0

d Circle
	radius: R = 1.0

f describe(val: Shape) -> S
	r => val :: Circle ? "circle" ! "other"
"""),
"a_f_method_on_pending_receiver_ok": (True, """\
d Config
	name: S = "xx"
	a f describe() -> S
		r => t.name

a f load() -> Config
	r => Config()

f test() -> S
	pending: Config +A = a load()
	r => pending.describe()
"""),
"bare_w_on_with_exit": (True, """\
f run(limit: I) -> I
	total: I +M = 0
	w.on((ii: I) => (
		total = total + ii
		total > limit ? true ! none
	))
	r => total
"""),
"bare_w_on_never_true_rejected": (False, """\
f spin() -> I
	nn: I +M = 0
	w.on(() => (
		nn = nn + 1
		none
	))
	r => nn
"""),
"loud_w_on_never_true_ok": (True, """\
f serve() -> I
	nn: I +M = 0
	w.on!(() => (
		nn = nn + 1
		none
	))
	r => nn
"""),
"zero_arg_handler_ok": (True, """\
f run() -> I
	nn: I +M = 0
	[1..w].on(() => (
		nn = nn + 1
		nn > 3 ? true ! none
	))
	r => nn
"""),
"assign_L_in_condition_no_error": (True, """\
f test(flag: L) -> I
	ready: L +M = true
	yy: I = (ready = flag) ? 1 ! 2
	r => yy
"""),

# ── -M propagation rule (u_language.html §03) ──────────────────────
# Parameters are -M by default.  -M propagates inward: you cannot
# modify fields, elements, or call mutating methods through a -M ref.
# The class's own methods (via `t`) are exempt — they are the owner.

"param_field_write_rejected": (False, """\
d Point
	x: R +M = 0.0
	y: R +M = 0.0
f move_right(pp: Point) -> none
	pp.x = pp.x + 1.0
"""),

"param_field_write_plus_m_ok": (True, """\
d Point
	x: R +M = 0.0
	y: R +M = 0.0
f move_right(pp: Point +M) -> none
	pp.x = pp.x + 1.0
"""),

"param_list_push_rejected": (False, """\
f add_item(items: [I]) -> none
	items.push(42)
"""),

"param_list_push_plus_m_ok": (True, """\
f add_item(items: [I] +M) -> none
	items.push(42)
"""),

"param_list_index_write_rejected": (False, """\
f replace_first(items: [I]) -> none
	items[1] = 99
"""),

"param_list_index_write_plus_m_ok": (True, """\
f replace_first(items: [I] +M) -> none
	items[1] = 99
"""),

"param_nested_field_rejected": (False, """\
d Inner
	val: I +M = 0
d Outer
	inner: Inner +M
f set_deep(obj: Outer) -> none
	obj.inner.val = 42
"""),

"self_field_write_ok": (True, """\
d Counter
	count: I +M = 0
	f increment() -> none
		t.count = t.count + 1
"""),

"self_list_push_ok": (True, """\
d Stack
	items: [I] +R +M = []
	f push(val: I) -> none
		t.items.push(val)
"""),

# ── +G static fields: -M by default (global constants) ──────────
"static_G_field_no_M_rejected": (False, """\
d Cfg
	tags: [S] +G = []
f bad() -> none
	Cfg.tags = ["x"]
"""),

"static_G_field_with_M_ok": (True, """\
d Counter
	count: I +G +M = 0
f bump() -> none
	Counter << { count: Counter.count + 1 }
"""),

"static_G_field_with_M_direct_assign_rejected": (False, """\
d Counter
	count: I +G +M = 0
f bump() -> none
	Counter.count = Counter.count + 1
"""),

"static_G_scalar_no_M_rejected": (False, """\
d Cfg
	version: I +G = 1
f bad() -> none
	Cfg.version = 2
"""),

"static_G_constant_read_ok": (True, """\
d Math
	PI: R +G = 3.14
f area(rr: R) -> R
	r => Math.PI * rr * rr
"""),

# ── +M hole-punch: explicit +M on element type breaks propagation ──
"param_list_element_plus_m_write_ok": (True, """\
f set_first(items: [I +M]) -> none
	items[1] = 99
"""),

"param_list_element_plus_m_push_rejected": (False, """\
f grow(items: [I +M]) -> none
	items.push(42)
"""),

"param_list_no_m_write_rejected": (False, """\
f set_first(items: [I]) -> none
	items[1] = 99
"""),

"param_nested_list_element_plus_m_ok": (True, """\
f set_deep(matrix: [[I +M]]) -> none
	matrix[1][1] = 99
"""),

# ── << ( ... ) transaction block ─────────────────────────────────
"txn_block_single_patch_ok": (True, """\
d Acc
	bal: I +G +M = 100
f transfer(amt: I) -> none
	<< (
		Acc << { bal: Acc.bal - amt }
	)
"""),

"txn_block_multi_patch_ok": (True, """\
d AccA
	bal: I +G +M = 100
d AccB
	bal: I +G +M = 0
f transfer(amt: I) -> none
	<< (
		AccA << { bal: AccA.bal - amt }
		AccB << { bal: AccB.bal + amt }
	)
"""),

# ── -M taint through assignment ──────────────────────────────────
"taint_local_from_param_field_rejected": (False, """\
d Obj
	val: I +M = 0
f bad(obj: Obj) -> none
	local_val = obj.val
	local_val = 99
"""),

"taint_local_explicit_plus_m_overrides": (True, """\
d Obj
	val: I +M = 0
f ok(obj: Obj) -> none
	local_val: I +M = obj.val
	local_val = 99
"""),
}

# (src, must_contain, must_not_contain) — warning-content assertions.
WARN_TESTS = {
"assign_L_in_condition_warns": ("""\
f test(flag: L) -> I
	ready: L +M = true
	yy: I = (ready = flag) ? 1 ! 2
	r => yy
""", "assignment used as", None),
"assign_nonL_in_condition_warns_too": ("""\
f test() -> I
	xx: I +M = 0
	yy: I = (xx = 5) ? 1 ! 2
	r => yy
""", "assignment used as", None),
"narrowing_idiom_not_flagged": ("""\
f maybe() -> I +N
	r => none
f test() -> I
	yy: I = (vv = maybe()) != none ? vv ! 0
	r => yy
""", None, "assignment used as"),
"loud_with_exit_warns": ("""\
f run() -> I
	nn: I +M = 0
	w.on!(() => (
		nn = nn + 1
		nn > 3 ? true ! none
	))
	r => nn
""", "can signal true", None),
"loud_on_bounded_warns": ("""\
f run() -> I
	nn: I +M = 0
	[1..5].on!((ii: I) => (
		nn = nn + ii
		none
	))
	r => nn
""", "bounded source", None),
"on_iteration_basic": ("""\
f run() -> I
	total: I +M = 0
	[1..3].on((ii: I) => (
		total = total + ii
		none
	))
	r => total
""", None, None),
"guard_assignment_warns": ("""\
f act() -> none
	r => none
f test(flag: L) -> none
	ready: L +M = true
	(ready = flag) & act()
	r => none
""", "assignment used as", None),
"t_in_static_warns": ("""\
d Foo
	xx: I = 0
	f+G bad() -> I
		r => t.xx
""", "+G (static) but uses `t`", None),
"config_unknown_module_warns": ("""\
f probe() -> I
	vv = Config.get(["Widgets", "max"])
	r => 0
""", "not a declared module", None),
"config_known_class_no_warn": ("""\
d Database
	host: S = ""

f probe() -> I
	vv = Config.get(["Database", "host"])
	r => 0
""", None, "not a declared module"),
"bare_field_access_warns": ("""\
d Foo
	xx: I = 0
	f get_xx() -> I
		r => xx
""", "bare field access", None),
"t_dot_field_no_warn": ("""\
d Bar
	xx: I = 0
	f get_xx() -> I
		r => t.xx
""", None, "bare field access"),
"param_shadows_field_no_warn": ("""\
d Baz
	xx: I = 0
	f set_xx(xx: I) -> I
		r => xx
""", None, "bare field access"),
"static_call_to_instance_warns": ("""\
d Qux
	xx: I = 0
	f get_xx() -> I
		r => t.xx

f caller() -> I
	r => Qux.get_xx()
""", "instance method as static", None),
"static_call_to_G_no_warn": ("""\
d Quux
	xx: I = 0
	f+G make() -> I
		r => 42

f caller() -> I
	r => Quux.make()
""", None, "instance method as static"),
"hook_without_E_warns": ("""\
d User
	name: S = ""
	f __after_save__() -> none
		r => none
""", "lifecycle hook", None),
"hook_with_E_no_warn": ("""\
d Post
	title: S = ""
	f+E __after_save__() -> none
		r => none
""", None, "lifecycle hook"),
"abstract_method_no_falls_off": ("""\
d SQL
	f query(sql: S) -> Tree
		...
""", None, "falls off"),
"silent_override_warns": ("""\
d Base
	f greet() -> S
		r => "base"

d Child : Base
	f greet() -> S
		r => "child"
""", "overrides", None),
"explicit_override_no_warn": ("""\
d Base
	f greet() -> S
		r => "base"

d Child : Base
	f+O greet() -> S
		r => "child"
""", None, "overrides"),
"override_marker_without_parent_warns": ("""\
d Base
	f greet() -> S
		r => "base"

d Child : Base
	f+O other() -> S
		r => "x"
""", "nothing to override", None),
}

# ── z f purity (turn 20b) — error tests ─────────────────────────────
PURITY_TESTS = {
"zf_pure_ok": ("""\
z f pure_add(aa: I, bb: I) -> I
	r => aa + bb
""", False, "must be pure"),
"zf_calling_log_errors": ("""\
z f impure() -> I
	log("side effect")
	r => 1
""", True, "must be pure"),
"zf_calling_effectful_errors": ("""\
f+E side_effect() -> I
	r => 1

z f caller() -> I
	xx = side_effect()
	r => xx
""", True, "effectful"),
"normal_f_calling_log_ok": ("""\
f normal() -> I
	log("fine")
	r => 1
""", False, "must be pure"),
}

# ── THE INDEX CHECK (turn 15) — error tests, run separately ─────────
# These assert a COMPILE ERROR fires (not a warning). The payoff: a query
# that would table-scan is caught at build time.
INDEX_TESTS = {
"index_check_table_scan_errors": ("""\
d User : Database.Row
	store: S +G = "users"
	indexes: [S] +G = ["id"]
	id: S = ""
	age: I8 = 0

f test() -> I
	res = Database.find[User]((uu: User) => uu.age > 30)
	r => 0
""", True, "table-scan"),
"index_check_indexed_field_ok": ("""\
d User : Database.Row
	store: S +G = "users"
	indexes: [S] +G = ["id", "name"]
	id: S = ""
	name: S = ""

f test() -> I
	res = Database.find[User]((uu: User) => uu.name == "Alice")
	r => 0
""", False, "table-scan"),
"index_check_primary_key_ok": ("""\
d User : Database.Row
	store: S +G = "users"
	indexes: [S] +G = ["id"]
	id: S = ""
	age: I8 = 0

f test() -> I
	res = Database.find[User]((uu: User) => uu.id == "x")
	r => 0
""", False, "table-scan"),
"index_check_composite_prefix_ok": ("""\
d Post : Database.Row
	store: S +G = "posts"
	indexes: [S] +G = ["publisherId,streamName"]
	publisherId: S = ""
	streamName: S = ""

f test() -> I
	res = Database.find[Post]((pp: Post) => pp.publisherId == "x")
	r => 0
""", False, "table-scan"),
"index_check_composite_non_prefix_scans": ("""\
d Post : Database.Row
	store: S +G = "posts"
	indexes: [S] +G = ["publisherId,streamName"]
	publisherId: S = ""
	streamName: S = ""

f test() -> I
	res = Database.find[Post]((pp: Post) => pp.streamName == "x")
	r => 0
""", True, "table-scan"),
}


def run():
    print("=== u2c.linter regression suite ===\n")
    passed = failed = 0
    for name, (should_pass, src) in TESTS.items():
        errors, warnings, ast, linter = lint(src)
        ok = len(errors) == 0
        if ok == should_pass:
            print(f"  PASS  {name}")
            passed += 1
        else:
            status = "should PASS" if should_pass else "should FAIL"
            print(f"  FAIL  {name} ({status})")
            for e in errors:
                print(f"          error: {e}")
            failed += 1
    for name, (src, must, must_not) in WARN_TESTS.items():
        errors, warnings, ast, linter = lint(src)
        wtext = "\n".join(warnings)
        ok = True
        if must is not None and must not in wtext:
            ok = False
        if must_not is not None and must_not in wtext:
            ok = False
        if ok:
            print(f"  PASS  {name}")
            passed += 1
        else:
            print(f"  FAIL  {name} (warning assertion)")
            print(f"          warnings: {warnings}")
            failed += 1
    for name, (src, must_error, needle) in INDEX_TESTS.items():
        errors, warnings, ast, linter = lint(src)
        etext = "\n".join(errors)
        has_needle = needle in etext
        ok = (has_needle == must_error)
        if ok:
            print(f"  PASS  {name}")
            passed += 1
        else:
            print(f"  FAIL  {name} (index check: expected error={must_error}, got={has_needle})")
            print(f"          errors: {errors}")
            failed += 1
    for name, (src, must_error, needle) in PURITY_TESTS.items():
        errors, warnings, ast, linter = lint(src)
        etext = "\n".join(errors)
        has_needle = needle in etext
        ok = (has_needle == must_error)
        if ok:
            print(f"  PASS  {name}")
            passed += 1
        else:
            print(f"  FAIL  {name} (purity: expected error={must_error}, got={has_needle})")
            print(f"          errors: {errors}")
            failed += 1
    print(f"\n{passed}/{passed + failed} tests passed")
    return failed == 0


if __name__ == '__main__':
    ok = run()
    sys.exit(0 if ok else 1)
