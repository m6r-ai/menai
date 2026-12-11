# ADR-0086: A loop-invariant read moves with the guard on its result

Date: 2026-12-11
Status: Accepted. Supersedes
[ADR-0085](0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md)
in part.

ADR-0085's decision stands: a transformation must not change how many times an
expression is evaluated, and the peeled first iteration is where a
loop-invariant check belongs. What is replaced here is its restriction of the
peel to instructions that define no result, which leaves the largest case — a
read whose own result the guard checks — with nothing to recover it.

## Context

[ADR-0083](0083-a-type-check-executes-where-its-read-does.md) forbids hoisting a
guard on a loop-invariant value out of a loop body into the preamble, because the
zero-trip path executes the preamble and no read. It records that the cost of
following that rule can be recovered only by proving the value's type, which
deletes the check.

[ADR-0085](0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md)
found the recovery that needs no proof: `MenaiCFGLoopRotation` peels the body's
movable guards into a block between the header and the body, which runs exactly
on the paths that reach the body's reads. It moved only instructions that define
no result, and said why: that restriction is what makes the split safe on a CFG
whose slot allocation has not yet happened.

One class of case is left over, and it is the largest one. An element read out of
an untyped container has no provable type, so the guard on its result cannot be
deleted; and the guard's operand is the read's own result, so it does not exist
at loop entry and the guard cannot move on its own. The read itself is
loop-invariant — its operands are the container and an index that no back edge
rebinds — so it used to sit in the preamble, before both the check and the read
were forbidden there. Re-deriving it per iteration costs the read and its check
on every iteration: on the benchmark corpus it accounts for the last remaining
suite above its pre-ADR-0083 cost, `sudoku-vector` at +4.22% (two opcodes,
`ASSERT_VECTOR` and `VECTOR_NTH`, in lockstep, +7,465,896 each).

Leaving the check behind once the read has moved is not an option. The value the
check proves is then consumed by a later opcode that does not check its operand,
so a value of the wrong type would be reinterpreted rather than reported — the
memory-corrupting failure ADR-0083 exists to prevent, and one that is silent.

## Decision

**A loop-invariant read may move into the peeled first iteration, and the guard
on its result moves with it.**

The read qualifies when every operand is one ADR-0085 already accepts — defined
outside the loop, or a constant, free variable, parameter or phi that no back edge
rebinds — and when its result is one the loop actually uses. The guard qualifies
because the read's result is added to the set of available values as the walk
proceeds, so the guard that follows the read in the body finds its operand
available and lands in the same block, after it. Relative order within the block
is preserved, so a guard that is peeled still precedes every reader of the value
it guards.

Three constraints bound what moves, and each is a way to get a wrong program
rather than a slow one:

- **A value a back edge rebinds is not invariant, however it was defined.** When a
  loop is not the whole function, its parameters are defined in the entry block,
  which lies outside the loop region and so looks invariant. A check moved for
  such a value speaks for the first iteration alone and leaves every later
  iteration's value unchecked.
- **A read that a phi in the same block carries does not move.** Phi elimination
  writes a phi's incoming values as copies at the end of the incoming
  predecessor, ahead of that block's own instructions, so the copy of a value the
  block defines runs before the instruction that defines it. The first iteration
  would then carry whatever the slot held before.
- **A read may not pass an instruction that stays behind and can raise.** Whether
  a program raises, and which error it raises, is part of its meaning
  ([ADR-0082](0082-determinism-is-a-language-property.md)), so the peel may not
  reorder two raising instructions relative to each other.

Only a read of an existing container moves — the builtin and struct-field
accessors. The allocators (`make-list`, `make-vector`, `make-struct`,
`make-closure`, and the builtins that build a new collection) are excluded even
when they are invariant. A value the peeled block computes is live across the back
edge, so nothing downstream can own it uniquely, and hoisting an allocation out of
a loop therefore trades an amortised in-place build
([ADR-0063](0063-in-place-update-of-uniquely-owned-collections.md)) for a copy.
On a large input that is a slowdown of the size that reads as a hang, which is
what an earlier attempt at this transformation produced on the DEFLATE compressor.
A read of an existing container returns a value the loop already shares, so moving
it has no such effect.

## Alternatives considered

### Leave the read where it is and accept the cost

This is what ADR-0083 asks for, and it is the correct fallback when the read
cannot move. It is not necessary here: the read and its guard both move to a
position that runs exactly when the body's first read runs, so neither the number
of raises nor the number of reads on any path changes in a way that is observable.

### Move the read and leave the guard behind

Cheapest to implement and wrong: the value is then consumed by an opcode that
does not check it. The read's own guard would have to be re-inserted at the
reader, which is where it started.

### Move invariant calls and allocations too

A call whose operands are all invariant returns the same value every iteration, so
hoisting it looks free. It is not: the callee may allocate, and the result is then
retained across the loop. The restrictions above apply to whatever it allocates
just as they would if the allocation were visible here, and this pass cannot see
inside the callee. Allocations are therefore excluded, and a call is not moved.

### Peel the whole first iteration

Rejected in ADR-0085 for a reason that still holds: duplicating the body needs the
loop-carried update duplicated correctly, and it changes the schedule far more
than moving the head does.

## Consequences

### Positive

- The last mechanism that made the ADR-0083 change expensive is recovered for the
  case that dominated it. On the benchmark corpus, one iteration and the opcode
  profile as the measurement: `sudoku-vector` returns to its pre-ADR-0083 cost
  exactly (353,500,026 instructions, from 368,431,818), and the corpus total is
  +0.04% against the baseline that preceded the whole change set, from +1.47%.
- A peeled read's result is now a value that is live across a back edge while
  being defined outside the loop's cycle. That is the shape a slot allocator gets
  wrong silently, so it is stated here as an obligation on the backend rather than
  as an accident of the region a back edge happens to name.

### Negative

- The peel now defines registers, so the property ADR-0085 relied on — that the
  split moves only instructions that define nothing — is gone. The safety argument
  is now the explicit list of constraints above plus the backend's treatment of a
  value that outlives the iteration that computed it.
- A read that some later pass would have folded away is now executed once per loop
  entry instead of being deleted, which is a cost on a path that runs once.
- The pass does more work per loop: it now computes the set of referenced values
  and the set of phi-carried values in addition to the available set.

### Neutral

- Two guards that were previously peeled are now left in the loop, because their
  operands are values a back edge rebinds. They are re-executed on every iteration,
  which is why `sudoku-mrv` and `jpeg-encode` lose a little against the tree that
  preceded this decision: that tree was hoisting them, which is the first
  constraint above being violated. Both are back at or near their pre-ADR-0083
  cost.

## Related

- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) states the two
  conditions the peel satisfies.
- [ADR-0085](0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md)
  introduced the peel and restricted it to instructions that define no result.
- [ADR-0082](0082-determinism-is-a-language-property.md) makes the raised error
  part of a program's observable behaviour.
- [ADR-0063](0063-in-place-update-of-uniquely-owned-collections.md) explains why a
  value that survives across iterations cannot be updated in place.
