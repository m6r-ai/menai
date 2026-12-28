# AGENTS.md - Menai C VM

Guardrails for `src/menai/vm/`: the C VM (`menai_vm_c.c` and its companions), the bridge to
Python, the value representation and the collector. `vm/menai_vm.py` is a thin wrapper that
exposes the C VM's `execute` and `cancel` to the rest of the codebase.

The root [`AGENTS.md`](../../../AGENTS.md) covers how to work in the repository, and
[`../AGENTS.md`](../AGENTS.md) covers the compiler that produces the bytecode this VM runs.

## The C VM has no process-global mutable state

All mutable VM state (pool allocator free-lists, singletons, the closure registry) is owned by
`MenaiVMState`, a per-instance struct allocated by the Python `MenaiVM` wrapper. A
`MenaiVMState *` is passed explicitly as the first argument to every C function that
allocates, frees or touches singletons; there are no file-level mutable statics outside the
bridge, which holds only read-only Python type references fetched at module init.

`menai_value_retain` is the one exception, since it only increments `ob_refcnt`. `MenaiCodeObject`
retain/release also omits the state pointer: C code objects are ephemeral (built and destroyed
within one `execute()` call) and never shared across instances or threads.

See [ADR-0006](../../../docs/adr/0006-no-process-global-mutable-state-in-c-vm.md).

## A value may not depend on the process or the platform

ADR-0006 above is one half of a rule; this is the other half. No part of the *process* may
influence a computation, and no part of the *platform* may influence a value either. The
observed value, whether a program raises and which error it raises must be a function of the
program, its module set, its prelude and a declared language version.

The C VM is where that is currently broken, in a closed and enumerated set: the transcendental
opcodes call the host C library, whose results the C standard does not pin; the build picks `-O3`
or `-O2` by compiler and pins neither floating-point contraction nor the fast-math
transformations; and `MAX_FRAME_DEPTH` is a compiled-in resource bound that inlining can move, so
an otherwise unobservable optimisation can decide whether a program raises.

Decimal conversion is not on that list any more. `float->string` and `string->float` are the
VM's own (`menai_vm_decimal.c`): `menai_double_to_text` writes the shortest round-trip decimal
and `menai_double_from_text` rounds exactly, both agreeing with Python's `repr(float)` and
`float(str)`. `string->float`'s grammar is there rather than in the standard library: an optional
sign, digits with an optional point and exponent, or `inf`/`infinity`/`nan` in any case, the
whole string consumed. The compiler's constant folder calls the same parser through
`fold_string_to_float` rather than Python's `float()`, so a folded constant and the run-time
value cannot disagree.

Do not add a new instance. An operation the C standard does not fix to the last bit is
implemented here, not delegated; a float is formatted and parsed by our own routine in the C
locale, not by `printf`/`strtod`; and a bound that changes what a program does is metered, not
`#define`d. IEEE 754 does pin `+ - * /`, `sqrt`, `floor`, `ceil`, `trunc`, `round`, `fabs`,
`copysign`, `fmod`, `modf`, `frexp` and `ldexp`, so those may stay as they are.

## The core links no libc beyond the freestanding subset

ADR-0091 D6's clause, and `make libmenai-freestanding` is the check: it compiles the core with
`-ffreestanding` and fails if the archive names `malloc`, `free`, `printf`, `strtod`, `strlen`
and the rest of that family. What may remain undefined is the `mem*` family the compiler
lowered a struct copy or a block move into, which the freestanding environment supplies, and
libm's transcendentals — the item above that is still open.

The consequences to keep when adding code:

- Diagnostics are composed with `menai_vm_fmt`/`menai_vm_vfmt` (`menai_vm_format.c`), a bounded
  formatter over the specifiers the call sites use — `%d %u %x %lld %llu %zu %zd %s` — not with
  `snprintf`. There is no width, precision or float conversion to add; a new diagnostic that
  needs one wants a different shape, not a wider formatter.
- `MenaiValidationError.message` is a fixed array the record owns: a rejected load allocates
  nothing and the caller has nothing to free. Do not turn it back into a heap copy.
- `menai_strlen` in `menai_vm_c.h` stands in for `strlen`, which the compiler does not emit on
  its own the way it emits `memcpy`.
- Everything the state owns — code objects, the validator's working arrays, the error names
  copied out of code objects, the UTF-8 buffers `alloc_utf8_from_menai_string` returns — comes
  from `menai_vm_mem_alloc` and goes back with `menai_vm_mem_free`. A block freed one way and
  allocated the other is only invisible while the default allocator is in use.

See [ADR-0082](../../../docs/adr/0082-determinism-is-a-language-property.md).

## The dispatch loop keeps the instruction pointer in a local

`execute_loop` runs the instruction pointer as a C local, `ip`, and writes it into `frame->ip`
only where control leaves the instruction stream.  A frame struct sits in the `frames` array
and its address escapes to `call_setup` and to the error path, so the compiler cannot prove
`frame_regs` does not alias it: reading and advancing `frame->ip` in the loop is a load and a
store on the critical path of every instruction.  Keeping it in a register is worth about 12%
on a program that is call- and branch-heavy, and nothing measurable on a case that spends its
time inside one opcode body.

Two obligations follow, and both are silent when broken:

- **A call stores it.** `OP_CALL` and `OP_APPLY` write `frame->ip = ip` before pushing the
  callee, because that is the position a return to this frame resumes at.  A tail call does
  not: it replaces the frame, and `call_setup` sets the new one's `ip` to 0.
- **Every frame transition reloads it.** A push, a pop and a tail call each end with
  `ip = frame->ip`, so an opcode added later that pushes or pops a frame must do the same.
  Forgetting it does not fail loudly: the loop resumes the caller at whatever its frame last
  held.

Do not restore `frame->ip` as the loop's working copy for consistency with the other opcode
loops.  They are not per-instruction.

## Nothing new is inlined into `execute_loop`

`execute_loop` is one enormous function, and the compiler's inlining is not free: a helper it
decides to inline there is inlined *into the whole switch*, and the loop pays for it in
register pressure and instruction-cache footprint even on opcodes that do not call it.

Measured: adding `menai_string_to_double` and the error-path string copy to `menai_vm_c.c`
cost 3.6–4.9% of wall clock across the benchmark corpus at *identical* executed instruction
counts (1.036–1.049× baseline, all 30 cases above 5 ms slower) — the opcode profile cannot see
this class of change.  Marking the two helpers noinline gave 0.962×, and moving them into other
translation units (a C function is not inlined across a translation unit without LTO) gave
0.993×, both below baseline.  They now live in `menai_vm_string.c` (`menai_string_to_double`,
`menai_string_trim_ascii`) and `menai_vm_state.c` (`menai_vm_strdup`).

So a helper called from the loop belongs in another translation unit, not beside it.  A change
to `menai_vm_c.c` that alters code *inside* `execute_loop` — even on a cold path such as the
`error:` label — is a change to the hot loop's code generation, and needs a wall-clock check
against an A/A control, not just an instruction count.

The converse applies too, and is why the per-opcode fast paths are written in the body rather
than factored into a helper: a `static inline` store helper is *not* inlined into
`execute_loop` by clang.  `float_store`/`integer_store` were tried and removed — 38 out-of-line
calls, 1.037× baseline at identical executed instruction counts, and forcing the inline with
`always_inline` still left a ratio the A/A control could not distinguish from a regression.  Do
not re-factor the float and integer result idioms into a helper, a macro or otherwise, for
consistency or brevity; the duplication is the price of the inline path.

## A `MenaiValue` must be tag-tested before it is dereferenced

`#none`, the booleans, integers in the inline range and floats in the inline window are
immediates: the value lives in the word and the low bits carry a tag, with tag zero meaning
"pointer to a pool object". A tagged word is not an address, so reading a pool header, testing
`ob_type`, touching `ob_refcnt` or casting to a `MenaiFoo *` will fault — and fault a long way
from the code that caused it.

Every place that turns a value into a type or a header carries the test first. These are the
choke points to check when adding an opcode, a builtin, a value type or a helper that walks
values:

- `menai_value_retain` / `menai_value_release` are already tag-aware. Do not inline a bare
  `ob_refcnt` adjustment anywhere else.
- The `IS_MENAI_*` macros are already tag-aware. Never write a bare
  `menai_get_pool_header(v)->ob_type == ...` comparison outside them.
- `menai_value_free`, `menai_value_hash`, `menai_value_equal` and the bridge's
  `menai_value_to_slow_value` each dispatch on the tag before the header.
- The cycle collector: `gc_mark_value`, `_gc_is_dead` and the Phase 3 capture edge-breaking.
  An immediate needs no count adjustment.

Immediates also have one canonical encoding each, which is why word identity is value equality
for them — but that is a property of the immediate types only, not a licence to compare values
by address.

### Integers are the awkward case

An integer is exactly one of two things, an inline integer or a boxed bignum, and the forms
are mutually exclusive. Do not dereference a value you have only proven to be an integer:

- `menai_integer_is_inline(v)` — an inline integer, in
  `[MENAI_INLINE_INTEGER_MIN, MENAI_INLINE_INTEGER_MAX]`. The arithmetic fast paths branch on
  this and never touch memory.
- `menai_integer_is_big(v)` — a bignum; for a value known to be an integer this is just
  `!menai_integer_is_inline`. Narrow with `menai_integer_boxed(v)` and use `->big` rather than
  repeating a cast at every use.
- `menai_integer_to_int64(v, &out)` — either form as an `int64_t`, returning
  `MENAI_ERR_OVERFLOW` when a bignum does not fit. An inline integer always fits. Callers keep
  their own error code, because "too large" is a different diagnosis for a shift count,
  an index and a radix. `menai_integer_to_long` and `menai_integer_to_long_long` narrow on
  purpose, and so report an out-of-range value themselves rather than leaving it to the
  caller.
- `menai_integer_to_inline(v, &out)` — an inline integer's value, and `MENAI_ERR_OVERFLOW` for a
  bignum, without decoding it.

Which of the two an opcode uses follows from what its operand means, and the distinction is
the thing to get right when adding or changing one:

- A **value-carrying** operand accepts either representation, because a bignum is a real
  argument. `SWITCH_INTEGER` compares the scrutinee against its jump table, `RANGE` counts
  between its bounds, `FLOAT_LDEXP` scales by its exponent and `FUNCTION_ACCEPTS_P` compares
  an arity. These use `menai_integer_to_int64` and must keep doing so.
- A **size-carrying** operand is an index, an offset, a slice bound, a field index, a radix,
  a codepoint or a shift count. A bignum can never satisfy one, since it exceeds every
  length the machine can hold, so these use `menai_integer_to_inline` and the diagnostic does
  not depend on the representation the value arrived in.

`menai_integer_to_inline` does change which out-of-range error a bigint operand is named
with when an opcode distinguishes a negative size from an over-large one, so an opcode for
which that distinction is the point needs the `int64_t` extraction and its own check.

An intermediate that holds an integer's value is `int64_t`, never `long`. The inline integer
payload is 61 bits on every target while a C long is 32 bits on Windows, so a fast path
written in `long` truncates the operand there and the same expression yields a different
value per platform: `integer-gcd` of two large inline integers, or a `range` over them, returns
a wrong answer silently rather than boxing. `long` is only for values that really are C-long
sized — a byte value, a radix that has been validated, a count compared against a small
field — and a value on its way into one is range-checked, not cast.

An opcode builds a result that cannot leave the inline range with `menai_make_inline_integer`
at the point of use — a byte, a codepoint, a length, an index, an arity, and a bit operation or
a right shift of inline integers are all cases. Do not route one of those through a
constructor: it reads as an allocation that does not happen, and it invites a null check on a
path that cannot fail.

The two predicates answer different questions and must not be named for one another, because
confusing them reads as a test that can never fail: `menai_integer_fits_inline(int64_t)` is the
*value* test, "would this value fit the inline form", and `menai_integer_is_inline(v)` the
*word* test, "is this operand already one". `menai_float_fits_inline(double)` and
`menai_float_is_inline(v)` are the same pair for floats. An opcode's fast path asks the value
question about its result and the word question about its operands.

`alloc_menai_integer_from_int64`, `alloc_menai_integer_from_bigint` and `alloc_menai_float` are
for a value that may not fit. They return a `MenaiValue *`, not a typed pointer, because the
result may still be the inline form: each decides the representation from the value alone. The
float constructor tests its window and builds the immediate exactly as the integer ones test
the inline range, which is also why `alloc_menai_integer_from_bigint` must test that range
rather than "fits a long": a second path that boxed a value that fits would produce two forms
of one value and break hashing, equality and every dict keyed on it. So a caller that has not
tested the range or the window — an artefact decoder, a host entry point — gets a canonical
value rather than a second representation of one.

The hot paths in `menai_vm_c.c` keep their own test, because a call in the common case costs
more than the test; the re-test inside the constructor is then paid for only when the box is
actually built. So an opcode body still spells the test, the `menai_make_inline_*`, the release
and the store out, exactly as the float bodies always have. That repetition is deliberate: see
the section above on why it is not factored into a helper.

Read the value out of the source *before* releasing the destination register, because the
source may be that same register: for `(string-length s)` with a non-constant `s`, the
compiler puts `s` in the destination, so reading `a->length` after the release reads a freed
block and yields whatever the reused memory now holds. The value goes into a local first, and
the store into `frame_regs[dest]` comes last.

### Floats follow the same pattern with a different window

A float is inline when its exponent is inside `[MENAI_FLOAT_EXP_BASE, MENAI_FLOAT_EXP_MAX]`
and boxed otherwise; zero, denormals, NaN, the infinities and magnitudes outside the window are
the boxed cases. Read a float through `menai_float_value(v)`, never
`((MenaiFloat *)v)->value`. `menai_float_fits_inline(value)` is the range test and
`menai_float_is_inline(v)` the word test. The inline encoding keeps the full 52-bit mantissa and
uses an *offset* exponent window, because an aligned 256-exponent block could not cover both 1.5
and 3.0.

An opcode tests its result and builds the immediate with `menai_make_inline_float`;
`alloc_menai_float` is the total constructor and boxes only what does not fit, so a caller that
has not tested gets the canonical value. Unlike an inline integer, the test can almost never be
dropped, because zero, denormals, NaN, the infinities and both ends of the range are all
ordinary results of the arithmetic. `frexp`'s mantissa is the one exception: it is in [0.5, 1)
by definition. A float written from Python — a literal in the constant pool — and one decoded
from an artefact each go through that constructor, so a literal and the same value computed
agree; if they did not, `menai_value_equal` would call them different values, since it compares
two immediates by word identity and an immediate never equals a boxed value.

`menai_hash_double` collapses both zeros to one bucket, because IEEE equality says
`0.0 == -0.0` and a dict or set must not miss a key that compares equal; the sign survives in
the value, so `float-copysign` and division still observe it. It also normalises every NaN to
one pattern for the same reason.

See [ADR-0060](../../../docs/adr/0060-immediate-values-in-tagged-words.md).

## The closure cycle collector only frees closures with refcnt == 0

The collector runs at the end of every `menai_vm_execute_native` call and at teardown. It marks
closures reachable from globals and the execute result, then sweeps unreachable ones. Phase 3
breaks internal edges (dead-to-dead capture references) with bare refcount decrements, so Phase
4 must only call `menai_value_free` on closures whose `ob_refcnt` is exactly 0. A closure with a
positive refcount has an external reference — for example from a code object's constant pool,
which is released after the collector runs — and must be returned to the registry instead.

The collector does not trace code object constants as roots. That is safe because closures in
constants are non-cyclic (the bridge strips captures when round-tripping), and the Phase 4
refcount guard prevents a use-after-free when such a closure is unreachable from roots but
still held by the code object. The `MENAI_DEBUG_LEAKS` build monitors this.

See [ADR-0016](../../../docs/adr/0016-reference-counting-with-closure-cycle-collection.md).

## An update opcode may write into a uniquely-owned collection, but only on four conditions

Menai values never change, so `vector-with`, `dict-with` and their relatives allocate a
replacement. They also update in place when nothing else can observe the collection, which is
what makes an accumulating loop O(n) rather than O(n²). The conditions, all of which must hold,
are listed at the `OP_VECTOR_WITH` fast path; the two that are easy to get wrong are:

- `dest == src0` is required, not merely `ob_refcnt == 1`. A register that is still live below
  the instruction holds a reference, so a count of one does not mean the value is unobservable:
  `(let ((a (vector 1 2 3))) (list a (vector-with a 0 8)))` has one reference and must not
  mutate. Only the slot allocator knows when a reference is being consumed, and `dest == src0`
  is the runtime-visible form of that.
- A slice view can be uniquely owned, so the ownership test is independent of the count:
  writing through a view's element pointer would corrupt the vector it views.
- A dictionary records `cap`, which may exceed `length`. A uniquely-owned dictionary that
  is appended to in place uses the spare slots and is grown geometrically when full, so a
  sequence of appends is O(n) overall rather than O(n²). A *shared* dictionary is still
  allocated tight: slack is only requested by the in-place path.
- Bytes work the same way, with `cap` replacing the dictionary's, because an append also
  changes the length (`menai_bytes_reserve`, ADR-0064). They need no self-reference test — a
  byte sequence holds only octets — *except* `bytes-concat`, which is two-operand and so needs
  `b != a` for the reason below. They do carry a `hash` field that a lookup reads
  without retaining the value, so every in-place bytes write must set `hash = -1`. A missing
  clear is a silent lookup failure, not a wrong value, so it is the one invariant here that
  the type system cannot help with.
- Strings work the same way as bytes (`menai_string_reserve`, ADR-0065), with one difference:
  `string-slice` and the trims produce slice views into their source (ADR-0066), so the
  ownership test is required here. A view is always allocated exactly tight, so an append to
  one would copy on growth in any case — the test states the invariant rather than depending
  on that. A string also caches its hash, under the same obligation as bytes'.
- Vectors work the same way (`menai_vector_reserve`, ADR-0077), with two differences. They
  carry no hash, so there is nothing to clear; and their elements hold references, so
  `menai_vector_append_slot` retains each element it stores while `menai_vector_reserve`
  copies with a retain and lets the displaced vector release its own. Getting that pairing
  wrong drifts element reference counts rather than corrupting a byte array, so it is a leak
  rather than a wrong value: the leak and magic builds are the check.

The fallback is always correct — it is what the opcode did before — so this is an optimisation
that can only cost time. Never express the prediction as an `assert`: a constant-pool entry, a
closure capture or another collection's element can each hold a second reference to a value
whose only register is the one being overwritten, which is an ordinary legal program rather
than a compiler bug, and `/DNDEBUG` is on in the Windows build.

`OP_MOVE` is the one opcode that takes a reference away from a slot, so its body is the place
to look when a value turns out to be `#none`. It clears the source *before* releasing the
destination, which is what makes a move onto its own slot a no-op rather than a slot that
clears itself; the emitter never produces that shape, so the ordering is a belt, not the
rule. And it writes `menai_none()` rather than NULL, because `menai_value_release` requires a
non-NULL value and `menai_is_immediate(NULL)` is false, so a NULL sentinel would put a branch
in the hottest inline function in the VM. Whether a transfer is safe is the emitter's
question, answered by `SlotLiveness`, except for the steps of a broken parallel-copy cycle,
which are justified by the group being a permutation of the slots it names rather than by a
liveness answer. The VM states no condition of its own beyond that.
See [ADR-0076](../../../docs/adr/0076-move-transfers-a-value.md).

### A frame that is discarded hands its values over, it does not share them

Two opcodes pass a value out of a frame that will not run again, and both must move rather than
retain, for the same reason `OP_MOVE` does. `OP_TAIL_CALL` moves the outgoing arguments down
into the slot range the callee will use, and the `OP_RETURN` family reads the result out of a
register. Retaining leaves the receiver holding a second reference to a value that is otherwise
unreachable, and a value with two references can never be updated in place, so a collection
would copy on its first update instead of staying linear.

A value returned from a *constant* is the exception, because the code object's constant pool
owns its own reference and outlives the frame: that one is retained, and `return_operand` is
where the two cases are decided.

Two details follow from the frame being reused rather than built. A function with no locals
stages its arguments at slot 0, so the outgoing slot and the parameter slot are the same slot
and the pair is a move onto itself: it must be skipped, because releasing a slot that still
holds the value about to be stored would free it. And the arguments live *above* the incoming
parameter range for every function with at least one local, which is why the down-move can
never read a slot it has already written.

`OP_TAIL_APPLY` cannot do this. It takes its arguments from cons cells that go on owning them
until the frame is reused, so its arguments arrive with a reference each from the list. The
duplicate there is real and is not in the same place: it would have to be paid for by donating
the cells of a uniquely-owned argument list.

### `dest == src0` saves a retain and a release for a list accumulator too

`OP_LIST_PREPEND` follows the same rule as the collection update opcodes, with the same test:
when `dest == src0` and `src0` is a register, the reference the slot held for the tail chain is
handed to the new cell instead of being retained into it and released from the slot. The two
cancel exactly, so both are dropped. That is the shape every fold that builds a list has,
because the emitter writes the result straight back into the accumulator.

It is a transfer of *this* reference and not a claim of uniqueness, so it holds even when
something else also holds the list — unlike the in-place updates, no refcount test is needed.
The `(tag & 1) == 0` test is needed, because a constant `src0` holds a pool index and comparing
that against `dest` would be meaningless.

Over the whole corpus this measures at the noise floor; it is kept because it completes an
existing rule for two instructions of branch, not because it moves the clock.

The `MAKE_*` opcodes follow the same rule for their elements. A collection literal stages each
element in the outgoing zone and then hands that reference to the new collection, clearing the
slot; retaining instead would leave a reference in the zone that nothing reads again and cost a
release when the slot is next staged into. Every constructor **borrows**: the opcode hands over
an owned reference and keeps none.

`alloc_menai_vector`, `alloc_menai_list` and `alloc_menai_struct` all return a container whose
elements are *unfilled*, and the caller stores them. That is deliberate: the caller is the only
one that knows whether the reference it holds can be transferred or must be retained, and an
array parameter would make it traverse the fields twice — once for the ownership rule and once
inside the constructor for the copy. `alloc_menai_set_element`, `alloc_menai_dict_element` and
the list cells take a single value and borrow that too.

Four consequences to keep in mind when adding a `MAKE_*` or a constructor:

- `alloc_menai_struct` retains the *type descriptor* itself, unlike its fields. The type is not
  a staged value: every caller passes it borrowed from a register or the constant pool, so the
  instance has to own its own reference. It is the one thing that constructor does with the
  values it is given, and it is why `MAKE_STRUCT` clears the field slots only, not slot 0.
- A path that does not consume the staged reference must drop it itself. `MAKE_SET` releases the
  element it skips as a duplicate, and `MAKE_DICT`'s replace path releases the element it
  displaces; the early `goto error` paths in both need nothing, because an untransferred slot
  still owns its reference and `release(r)` drops exactly what the collection took.
- A container whose allocation succeeds but whose fill is interrupted must be released by its
  caller, so every `MAKE_*` fills the fields before it touches `dest` and nothing can fail in
  between.
- `OP_APPLY` and `OP_TAIL_APPLY` with a structtype callee are the one place the caller retains
  first, because `apply_elems` borrows from the argument list's cells. `apply` therefore cannot
  transfer, and `alloc_menai_struct_from_set_operation` keeps retaining for the same reason: its
  operands are a live source struct and a value a register may still hold.

Removing the retain and the stale reference per element is a genuine reduction in refcount work
and in how long a literal's elements stay alive, but it is **below the noise floor** of the
benchmark corpus: measured over all 142 cases the total moved 0.6% with an A/A control of 0.6%,
which is indistinguishable. The same is true of filling the fields at the call site instead of
inside the constructor, which removes one traversal of the field array per construction. Do not
cite either as a throughput win; the allocation and hashing of the container dominate the
per-element work.

An accumulating loop only stays in place while its accumulator is a loop-carried variable of
the loop that performs the write. A helper that survives inlining is called with the collection
as an argument, which is staged into the outgoing slot by a `COPY` unless the register is dead
afterwards, in which case the emitter uses `MOVE` and the callee takes the only reference. An
argument that is still needed — a value read again after the call, or one live across a loop's
back edge — is copied, so every write inside the helper copies, and there is no diagnostic when
a refactor moves the write across that boundary.

Which helpers survive inlining is the inliner's decision, not a property of the accumulator.
A small non-recursive lambda used once or twice is inlined at its call sites, and the write it
contains then happens in the caller's registers, in place, so a higher-order fold or a named
helper is not disqualifying on its own. What cannot be inlined is a recursive lambda (the
merge in `sort-vector`) and one the inliner leaves as a real call. So `sort-vector` must stay
one flat loop because its merge is recursive, not because helpers are inherently wrong.

`dest == src0` also means **one update per iteration**. Two updates chained in one iteration
consume each other's results, so each needs a register distinct from the accumulator and at
most the outermost one can write into it. `(bytes-append-u8 (bytes-append-u8 acc a) b)`
therefore copies the whole accumulator twice per iteration and is quadratic: four nested
appends per iteration building 87 KB took 55.7 ms against 1.14 ms for the same output written
by one append per iteration. Append a single piece per iteration and carry the rest of the
decision as loop state; do not nest updates to save iterations or to avoid recomputing an
operand.

Do not generalise from an inlined helper to a hand-written flat loop: the flat loop is no
faster once the helper is inlined, and it is much harder to read.

Iterate a dictionary or set with `length`, never with `cap`: slots past `length` are
uninitialised, and `menai_dict_final` and `menai_set_final` depend on that. The hash table
borrows its keys from the elements array, so replacing an element must call
`menai_ht_replace_key` and shifting elements must clear and re-insert the table.

A two-operand operation (`dict-merge`, `set-union`, `set-intersection`, `set-difference`)
also needs `b != a` in the in-place test: a count of one does not exclude the operands
being the same object, because both operands may read the same register. Order the work so
every fallible step comes first — size the table for the worst case up front — because a
failure after a partial mutation would leave a collection that later passes cannot
describe.

`struct-with` and `struct-with-indexed` share `menai_struct_set_exclusive` and need no
capacity: a struct's field count is fixed. They still need the self-reference test, because a
record may legally hold a record. Structs are hashable, so unlike the collections the
uniqueness test is also what keeps an enclosing struct's cached hash valid.

The copying happens inside an opcode body, so **executed instruction counts do not change** and
the opcode profile cannot see this class of change at all.

See [ADR-0063](../../../docs/adr/0063-in-place-update-of-uniquely-owned-collections.md).

## A VM error code that needs context gets a typed field for it

`MenaiVMError` carries the context an error code needs, set at the raise site in
`menai_vm_c.c` and threaded to the bridge along with the code and execution context. The C VM
records raw values; `menai_vm_errors.translate_vm_error` formats the message. Message text must
not be composed in C — the Python error table is the single source of truth for the
code-to-message mapping.

`user_value` is the precedent (the raised value for `USER_ERROR`, the variable name for
`UNDEFINED_VARIABLE`); the arity fields (`arity_expected`, `arity_actual`, `arity_callee`) are
the second case. A field shaped to its context is preferred over a general-purpose
formatted-detail string, which would split formatting across two languages.

A field holding a pointer that must outlive the code objects — a name, a string — is a copy
owned by the error struct, made by `dup_error_text` from the state's allocator, and returned to
it by the bridge after translation, because the code objects are released first. The bridge
frees it on every path, and `menai_vm_execute_native` resets it on entry so a run that errors
and is never translated does not leave a stale pointer.

`MenaiValidationError` is the deliberate exception to "message text is not composed in C": it is
a load-time report for the embedder rather than a runtime error about a program, it has always
been composed in the validator, and the bridge renders it as it stands. Its message is a fixed
array of `MENAI_VALIDATION_MESSAGE_MAX` bytes that the record owns, so a rejected load allocates
nothing and the caller has nothing to free.

See [ADR-0048](../../../docs/adr/0048-vm-errors-carry-structured-diagnostic-context.md).

## The operand contract is the safety boundary

The VM checks every operand its opcodes read, at the point of use and before the read it
discharges, so a wrong-typed operand raises `MENAI_ERR_TYPE_MISMATCH` rather than being
reinterpreted. The check is written in the case body beside the read: resolve the position once
through `operand()`, test the value you resolved, jump to the label naming the type, and cast
the value for the read that follows.

```c
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                goto type_mismatch_string;
            }

            MenaiString *a = (MenaiString *)a_value;
```

The raise lives once per type in a block at the foot of `execute_loop`, beside the `error:`
label, so a check costs one conditional branch and the three statements that set the error are
written once.  Every other code a body raises has a label of its own there (`error_nomem` and
its siblings), and a site that has more to say puts that before the jump: it sets the field the
code is reported with — `vm_arity_expected`, `vm_expected_type`, `vm_user_value` — or releases
what it holds, then jumps.  Nothing but the jump is duplicated, and a `vm_err` assignment
appears in the file only in the label blocks.  The labels are not a macro, and a `goto` to one
is a plain branch, so nothing rewrites or re-resolves an operand behind the body's back and an
arm with no check is visible as one. See
[ADR-0094](../../../docs/adr/0094-the-vm-checks-its-operands.md) and
[ADR-0091](../../../docs/adr/0091-the-vm-is-the-embedding-boundary.md).

An operand is never dereferenced before its type is established, by the tag test or by the
check. Where the body's fast path is itself a tag test — "both operands are inline integers?"
— the check sits at the top of the slow path rather than in front of the fast one, because the
tag test is already the proof that path needs; `OP_INTEGER_DIV`, `OP_INTEGER_MOD` and the two
shifts take that shape too, raising the error the fast path can raise before the check is
reached.

Every memory-safety assumption an opcode makes must therefore be discharged by one of three
means, and an assumption discharged by none of them is a defect rather than an optimisation:

- **checked** in the case body, which is where a tag class the opcode reads belongs;
- **proven** by `menai_validate` before execution, which is where bounds the instruction
  cannot express belong;
- **checked and raised** in the opcode body, which is what a shape-dependent read does.

A tag check is a tag class, not a shape. Testing `IS_MENAI_STRUCT` licenses the fact that the
value is a struct, not that `items[i]` is in range, not that its `struct_type` is the one the
instruction names, and not that a string is long enough for an index the same instruction
carries. Pin the shape in the body, or prove it in validation.

Nothing generates the checks and nothing counts them, so adding an opcode means writing its
checks too. `python -m tools.opcode_audit` lists every arm that reads an operand and raises
nothing: the `*_P` predicates it names are safe, and any other row is a missing check.

The check is the only configuration: there is no build that omits it, so there is no switch to
keep in step. The `MENAI_DEBUG_*` configurations (leaks, magic, GC) are oracles for this
project's own bugs and may abort. Do not confuse them with the operand check, which raises and
never aborts.

## The public interface is `menai_vm.h`

An embedder includes `menai_vm.h` and links `libmenai` (built by `make libmenai`, with no
CPython in it); everything else in this directory — the value layout, the opcode tables,
the allocator — is private to the VM and may change without notice. `tools/menai_run.c` is
the smallest host that includes only that header, and `tools/api_check.c` (built by
`make api-check`) is the conformance check that exercises the whole of it: decoding,
validating, executing, calling an export, building every kind of value and reading the
trace. A need that cannot be expressed through that header is a change to the embedding
interface and not a detail of one tool.

`menai_vm_api.c` is the facade: each function there is a thin adapter over an internal entry
point, or the little a host needs that the core does not offer directly. The CPython bridge
is one more binding over the same core, not the definition of it.

## Debug build flags

The C VM supports compile-time debug features via preprocessor defines:

- `MENAI_DEBUG_LEAKS` — tracks every `MenaiValue` allocation in a per-instance hash set and
  reports anything still tracked at teardown (excluding known singletons) to stderr. Build
  with `make build-leaks`. Used to verify that reference counting reclaims all values,
  including the cyclic closures that need the collector.
- `MENAI_DEBUG_MAGIC` — every `MenaiValue` and `MenaiCodeObject` carries an `ob_magic` field
  set at allocation and cleared before the block is freed or pooled; `MENAI_CHECK_MAGIC` aborts
  on a mismatch, catching use-after-free and double-free at the point of access. Build with
  `make build-magic`, or `make build-debug` for both flags.
- `MENAI_DEBUG_GC` — traces the collector and the pool allocator to stderr: the collector's
  entry state, every closure and orphan it frees or returns to the registry, the
  register-release/collection ordering in the per-execution teardown, and three pool
  invariants (a block returned to a free-list twice, a free-list whose links form a cycle, and
  a closure freed while still in the registry or on a free-list). Build with `make build-gc`.

The `MENAI_DEBUG_GC` signals are what distinguish a lifetime bug from a functional one when a
`MenaiVMState` is reused across many `execute()` calls — the configuration that exposes
registry and pool corruption a fresh VM per run never reaches. `menai-test` reuses one instance
across every leaf of a file by default, so running it against this build exercises that path
(pass `--isolate` to run each leaf on a fresh instance).

## C formatting

Do NOT use lines of characters in comments. E.g. never use something like:

```c
/* --------------------------------
 * This is a bad comment - don't do this!
 * -------------------------------- */
```

For single line comments put the open and close of the comment on the same line:

```c
/* This is a good single line comment */
```

For multi-line comments the open and close go on their own lines:

```c
/*
 * This is a great multiline comment.
 * Where we have more than one line of text.
 */
```

Do NOT use excess whitespace to line up things on adjacent lines. E.g. never do:

```c
int x_with_long_name = 0;
iny y                = 1;
```

Instead do:

```c
int x_with_long_name = 0;
int y = 1;
```

Do NOT put code on the same line after an opening brace. E.g. never do:

```c
if (foo) { something(); }
```

Instead do:

```c
if (foo) {
    something();
}
```
