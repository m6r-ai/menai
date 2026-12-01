# ADR-0076: MOVE transfers a value out of its source slot

Date: 2026-11-30  
Status: Accepted

## Context

[ADR-0075](0075-a-copy-and-a-move-are-different-operations.md) renamed the
register-to-register instruction to `COPY` and reserved `MOVE` for an operation that
consumes its source.  This records the operation.

The reason to have one is the in-place update path (ADR-0063).  An update opcode writes
into its collection only when the collection is uniquely owned *and* the register read is
the register written.  A `COPY` into the outgoing argument zone defeats the first
condition for the whole of the callee's execution: the staging slot holds a reference while
the callee runs, so a callee that receives a collection as an argument can never update it
in place.  That is most of the reason an object-oriented style, in which every operation
takes the object as a first argument, cannot be efficient.

There is a second, smaller cost.  A staging slot keeps its reference until something
overwrites the slot, and a tail call's move-down leaves the outgoing copy behind entirely,
so arguments stay referenced for longer than the program needs them.

## Decision

`MOVE` writes the source into the destination and clears the source to `#none`.

**`#none`, not `NULL`.**  `menai_value_release` requires a non-NULL value, and
`menai_is_immediate(NULL)` is false because a NULL word fails the tag test, so a NULL
sentinel would need a branch in the most frequently executed inline function in the VM.
`#none` is an immediate: retaining it and releasing it are already no-ops, the register
file stays sweepable, and a stale read produces a type error rather than a fault.

**Only a transfer that leaves the source dead.**  The emitter asks the slot allocator for
backward liveness over the block graph and emits `MOVE` only where nothing can read the
slot afterwards.  The question is asked about the **slot**, not the register, because the
allocator hands a freed slot to the next register that needs one: two registers can share
a slot without either being the other's last use, and a read of the second is a read of
the value being transferred.

**Positional last use is not enough, and this is the trap.**  The allocator frees a slot
at the last use *in the instruction list*, which is sound for reuse because a definition
dominates its uses.  It is not sound for consumption, for two reasons that each produce a
wrong program rather than a slow one:

- A loop re-executes the instructions in its body.  A value defined before the loop and
  read inside it has one read in the list and is read on every iteration; a register
  hoisted out of a loop is the common case.
- A definition does not kill the previous value on a path that reaches it from the back
  edge.  A loop-carried variable is written at the end of one iteration and read at the
  start of the next, so between those two points the older value is still live.

Both were observed as segfaults while this was being built, from a first implementation
that trusted the positional answer.

**Liveness over the block graph is not enough either, and it fails the same way.**  A block
whose start is the target of a later jump repeats, and the edge that repeats it is not in the
graph: `MenaiVCodeJump` to `__entry__` resolves to the function body's first instruction, which
has no label and therefore no block of its own to point at.  Nothing is live out of that block's
last instruction, so a walk of the graph sees a body that runs once.  The question has to be
asked of the block as well: does anything before this instruction read the slot, and is the slot
live in to the block's start.  This is the shape a self-loop makes — its back-edge copies and
the read that consumes them are all in one block — which is why getting it wrong destroys a
loop-carried value on the first iteration rather than at the end.

**The decision must be made once the emission order is known.**  A consecutive run of copies is
a parallel assignment, emitted in dependency order, so the pair that is last in the instruction
list can be emitted first.  The liveness fact is still true for every pair, but a transfer of a
slot that another pair in the same group has not yet read destroys that pair's source.  The
emitter therefore downgrades a transfer to a copy whenever a pair still to be emitted reads the
same slot, which is the same rule it applies to repeated operands within one instruction.

**One transfer per instruction.**  Two reads of one register in one instruction's operands,
as in `(list v v)`, are both staged at that instruction, and only the last of them can be a
transfer.  The emitter checks the remaining operands directly, because the liveness fact
covers the instruction and not the order of its operands.  It also excludes the register
the instruction reads itself: a call reads its callee operand after the arguments are
staged.

**A move onto its own slot is a no-op.**  The emitter never produces one, because it
already skips a copy whose slots are equal.  The VM body is nonetheless ordered so that
such an instruction would leave the value in place: clearing the source first means the
release of the destination cannot see it.

## Alternatives considered

### Mutate in place whenever the count is one

The alternative ADR-0063 rejects, in its new setting.  A count of one does not mean the
value is unobservable: the register still holds it and a later instruction may read it.
The count has to be one *and* the register dead, and only liveness says the second.

### A consume flag on `COPY`

Rejected when the rename was made, for the reason that still applies:
`menai_vcode_fold_constants` and the peephole rebuild instruction objects through explicit
constructor calls, so a new field defaults silently wherever a rebuild site is missed.  A
distinct opcode makes the rebuild sites fail loudly.

### Poison the source with a value that faults when read

Would turn a liveness bug into an immediate crash instead of a wrong answer.  Rejected as
the production representation, because it puts a check on the read path of every value
rather than on a path the compiler has already proven dead.  The debug builds are the
place for that.

### Emit the transfer for self-loop back-edge copies as well as arguments

It is the same rule and the emitter applies it to both, so this needed no decision of its
own.  It does mean the accumulator idiom's back-edge copies transfer rather than copy when
the temporaries are dead, which is a bonus rather than a second design.

## Consequences

### Positive

- A staged argument that is dead afterwards stops holding a reference for the callee's
  lifetime, so a callee that receives a collection can update it in place.  Measured over
  the benchmark corpus, 22,818,356 of the 32,827,310 staging instructions executed — 69.5% —
  are transfers.  While a parameter, a free variable and a loop-carried variable could never
  be transferred the figure was 46.1%, and every one of them was a copy.
- A tail call transfers each argument rather than sharing it: `OP_TAIL_CALL` clears the
  outgoing slot when it moves the argument down into the callee's parameter slot, so the
  parameter is the only reference and a tail-called accumulator stays linear.
- A returned value is transferred in the same way.  The `OP_RETURN` family reads the result
  out of a register in a frame that is about to be popped, so the caller's slot takes over the
  reference instead of a second one being added.  A constant result is the exception, because
  the constant pool owns its own reference.
- A transferred value is reclaimed as soon as the callee takes it, rather than when the
  staging slot is next overwritten.
- MOVE is the precondition for the change that would make a method call cheap: a callee's
  `self` would then be the only reference, and the remaining obstacle is that a parameter's
  slot is never a destination.

### Negative

- Nearly a third of the staging instructions still copy, and the reason is structural: a value
  live across a back edge, or read again after the instruction that stages it, cannot be
  consumed.  A parameter is transferable now, but only where the call that reads it is its last
  read.
- The OO case where the receiver is a parameter of the enclosing function still pays the
  staging instruction, because a parameter's slot is never a destination.  It no longer pays a
  reference for it.
- The compiler computes backward liveness per function.  It is linear in instructions and
  block edges and runs once, but it is a new pass cost that did not exist.
- The peephole's cycle-breaking path emits copies rather than transfers: it rewrites the
  order and saves a source into a scratch slot, and reasoning about consumption through
  that rewrite buys nothing for the shapes that reach it.
- A wrong liveness answer is a crash or a wrong value, not a missed optimisation, so the
  rule has to be conservative where it cannot be precise.  There is no fallback that is
  correct by construction, which is the opposite of the in-place update's discipline.

## Related

- [ADR-0075](0075-a-copy-and-a-move-are-different-operations.md) reserved this operation
  and fixed the `#none` representation.
- [ADR-0063](0063-in-place-update-of-uniquely-owned-collections.md) defines the in-place
  update whose reach a transfer extends, and explains why a reference count alone decides
  nothing.
- [ADR-0060](0060-immediate-values-in-tagged-words.md) is why `#none` is a free sentinel.
- [ADR-0010](0010-register-based-vm-instead-of-stack-based-vm.md) is why the operation is a
  register-to-register instruction.
