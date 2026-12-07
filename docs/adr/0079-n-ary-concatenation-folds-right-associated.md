# ADR-0079: An n-ary concatenation folds right-associated

Date: 2026-12-07
Status: Accepted

## Context

[ADR-0063](0063-in-place-update-of-uniquely-owned-collections.md),
[ADR-0064](0064-bytes-update-in-place.md), [ADR-0065](0065-string-append-in-place.md) and
[ADR-0077](0077-vector-growth-in-place.md) let a concatenation append to its receiver in
place when nothing else can observe it. The runtime test is a slot identity: the result is
written back into the receiver's own slot (`dest == src0`), which is the emitter's
runtime-visible form of "this write consumes the only reference". So the optimisation fires
only when the accumulator is **the receiver of a concat whose result returns to the
accumulator's slot**.

That is a property of the shape the language lowers to, and the desugarer chose it. A
variadic call `(concat a b c)` is a fold of two-argument calls, and folding to the left —
`(concat (concat a b) c)` — puts the accumulator in the **deepest** call, where the receiver
is the previous link's result. Every link then has a fresh temporary as its receiver, and a
temporary never occupies the slot its result is finally written back to. No link can append
in place, so each link copies the whole accumulator, and a loop that appends k pieces per
iteration to an output of length L copies O(k·L) per iteration: quadratic in the output.

Three properties made this expensive to notice and cheap to get wrong:

- **It is invisible to both standard measurements.** The copying happens inside the opcode
  body, so executed instruction counts are identical either way and the opcode profile
  cannot see the difference; a disassembly diff of the two builds shows the same opcodes and
  the same register pressure. A bisect over instruction counts finds nothing.
- **No later pass can repair it.** A loop's accumulator is normally a parameter, and
  parameter slots are fixed and never reused, so a slot allocator cannot later move a
  temporary into it: by the time the chain's first link runs, the accumulator is still live
  in that slot.
- **It is a trap, not a cost.** A library author who has learned from ADR-0063 that a
  collection accumulator is cheap writes the natural multiple-piece form and gets quadratic
  behaviour, with no diagnostic and no profile entry.

Measured on the benchmark corpus, the `replace-whitespace` case — which appends a between-text
fragment and a replacement per match through a three-argument `string-concat` — cost 102.8 ms
before this decision and 8.7 ms after it. A probe appending two pieces per iteration to build
20,000 bytes cost 2.19 ms left-associated and 0.08 ms right-associated; doubling the output
quadrupled the left-associated time and doubled the right-associated time.

## Decision

The desugarer folds the **concatenations** right-associated: `(concat a b c)` lowers to
`(concat a (concat b c))`. The accumulator — by call-site convention the first argument — is
then the receiver of the outermost link, which is the value the loop carries, so that link
appends in place. The nested calls build one temporary from the remaining arguments, which
costs their combined length per iteration rather than the accumulator's.

This applies to `list-concat`, `string-concat`, `bytes-concat` and `vector-concat`. Every
other fold-reducible operation keeps the left fold. Association is a pure cost decision, and
those operations are either non-associative (`integer-min`, `float-max`) or cost-neutral to
associate (`integer-bit-or`, `integer-bit-and`, `integer-bit-xor`), so there is no reason to
change the shape the language lowers to.

`vector-concat` becomes variadic like the other three, with `(vector-concat)` folding to the
empty vector, so that the two-argument opcode has the same source-level form as its
siblings and the same fold applies to it. Being the exception was itself the inconsistency
that let the left fold stand.

## Alternatives considered

**Teach the VM to append in place when the receiver is dead, rather than `dest == src0`.**
This would fix any shape, including a chain whose accumulator is nested. Rejected: `dest ==
src0` is the condition ADR-0063 rests on, because a slot is shared by registers over time
and only the emitter knows when a reference is being consumed; a liveness answer that spans a
back edge is a much weaker guarantee than "this instruction's write consumes the only
reference", and weakening a mutation precondition to buy a cheaper fold is the wrong trade.
It also leaves the deep links' temporaries copying the accumulator.

**Fix the association in the slot allocator instead of the desugarer.** This was attempted
first and miscompiled: the accumulator is usually a parameter, whose slot is fixed, so the
allocation cannot be repaired once the chain's first link still has the accumulator live in
that slot. Making it work needs the transfer to be decided before allocation, which is where
the desugarer sits. The allocator's coalescing phases are also load-bearing for correctness in
ways unrelated to this cost, and adding a whole-function slot rewrite to them was a bad place
to spend the risk.

**Rewrite the affected standard library call sites.** There are around fifty n-ary
concatenations in the standard library, some with nineteen arguments. Rejected: it fixes the
call sites that exist and teaches nothing about the next one, and the two-statement form a
careful author would write instead — bind a temporary, then append it — is equally quadratic
for the same reason.

**Make concatenation a variadic opcode.** Rejected as unnecessary: it needs a new opcode per
container, and the in-place path would still require the same property — the accumulator
being the receiver whose slot is written back — so the association would still have to be
right.

## Consequences

### Positive

- A loop that appends several pieces per iteration to any of the four containers is linear in
  its output rather than quadratic, without the caller being aware of the rule.
- The idiomatic form is the fast form: no caller has to choose between readability and a
  temporary binding.

### Negative

- The gain is asymptotic and invisible to instruction counts, so it cannot be measured by the
  opcode profile. It is measured by wall clock at the largest input the suite has, or by bytes
  copied. A future bisect that relies on instruction counts will report no change.
- The rule depends on a calling convention — the accumulator is the first argument — and that
  is not enforced. A concatenation that accumulates into its *last* argument is still
  quadratic. The convention is what every call site in the standard library follows, and
  nothing checks it.
- The nested temporary is built once per iteration and released; a caller that appends a
  single piece per iteration keeps the simpler two-argument form and is unaffected.
- The desugared tree shape changed, so anything asserting the fold's association must expect
  right association; the desugarer's own tests pin it, and pin that the other folds are
  untouched.
