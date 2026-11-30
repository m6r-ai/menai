# ADR-0075: A copy and a move are different operations

Date: 2026-11-30  
Status: Accepted

## Context

The instruction that writes one register's value into another was called `MOVE`, and
every layer above it used the same word: `MenaiVCodeMove`, `Opcode.MOVE`, `OP_MOVE`,
`is_phi_move`.  It moves nothing.  It retains the source and leaves both slots holding a
reference, so it is a copy, and a name that says otherwise invites two distinct mistakes.

The first is a wrong cost model.  In-place update turns on two things: the collection is
uniquely owned, and the register being read is the register being written (ADR-0063).  A
reader who believes that `MOVE` transfers ownership will also believe that staging an
operand into the outgoing argument zone costs nothing, when staging is the single most
common reason a callee cannot update in place.  The callee's parameter is a second
reference for as long as it runs, and a parameter's slot is never a destination, so an
update inside a helper copies — with no diagnostic, and no way to see it in the opcode
profile.

The second is a lost invariant.  A copy of a slot onto itself is a no-op, which is why the
peephole deletes one and why the VCode builder is free to emit them for liveness.  Under a
transfer that statement is false: copying a slot onto itself would clear the value just
read.  The rule is sound only for as long as the operation retains.

The instruction also covers three roles that share nothing but their shape: phi
elimination, function-level self-loop reassignment, and operand staging before a call or a
make-*.  Only the last is ever a candidate for a transfer, so a name that describes the
transfer would be wrong for two of the three.

## Decision

**`COPY` is the operation that retains.**  The name is the same at every layer — `Opcode.COPY`,
`OP_COPY`, `MenaiVCodeCopy`, `is_phi_copy` — so that one word finds the whole story and the
Python enum and the generated C header stay aligned.  The opcode number does not change:
this is a renaming, not a new instruction, and the bytecode a compiled program produces is
identical.

**`MOVE` is reserved for a transfer that consumes its source.**  No instruction may be
called a move unless, after it runs, the source slot no longer holds the value.  Reserving
the name is what lets the distinction be made later without another renaming, and it fixes
the terms of that decision:

- A move is the last use of its source.  Any other use of the slot afterwards is a
  compiler bug, not an ordinary program, so the proof belongs to the slot allocator's
  per-definition last-use, which it already computes.
- A move whose source and destination are the same slot is invalid rather than a no-op.
  This is the exact inverse of the copy rule, and it is why the peephole's helper is named
  `_eliminate_self_copies`: the elimination is a property of copying, not of the
  instruction's shape.
- The cleared slot holds `#none`, never `NULL`.  `menai_value_release` requires a non-NULL
  value and treats an immediate as a no-op, so `#none` costs nothing, keeps the register
  file sweepable, and makes a stale read a type error rather than a fault.
- A move is an opcode, not a flag on the copy.  A boolean operand on `MenaiVCodeCopy`
  would be dropped silently by every pass that rebuilds an instruction by explicit
  constructor call.

**The historical records keep their text.**  ADR-0063 and ADR-0065 describe this
instruction as `MOVE`, which was its name when they were written.  An accepted ADR is not
edited to track a rename; the words below record that the two names are the same opcode.

## Alternatives considered

### Keep the name and document the retain

Correctness is not at stake, so the cheapest option is a docstring saying what `MOVE` does.
Rejected because the name is read in every disassembly, every trace and every diff, and is
read far more often than the docstring is.  A wrong name that is explained once is still
read as a wrong name everywhere else.

### Rename the opcode only

Leave `MenaiVCodeMove` and the peephole's and allocator's vocabulary alone.  Rejected: the
layers are one-to-one by construction, and a reader who follows a `COPY` in a disassembly
back to the VCode that produced it would find the old word and conclude they are different
operations.

### Keep one opcode and add a consume flag for the transfer

The encoding ADR-0063 rejected, in its new setting.  Rejected on the same grounds, plus a
concrete one: `menai_vcode_fold_constants` and the peephole rebuild instruction objects
through explicit constructor calls, so a new field defaults silently wherever a rebuild
site is missed.  A distinct instruction type makes those sites fail loudly.

### Name the two operations more explicitly

`COPY_TO_OWNED`, `RETAIN_COPY`, `SHALLOW_CLONE`.  Rejected as noise: `COPY` and `MOVE` are
the words the rest of the literature uses for exactly this pair, and the pair is only a
distinction once both are named.

## Consequences

### Positive

- The vocabulary states the cost.  A `COPY` into the outgoing zone reads as the second
  reference it creates, so the reason a callee copies is visible at the call site.
- The staging sites are now findable: `COPY` is greppable across the emitter, the VCode
  and the C VM, which is what a future transfer has to replace.
- The `src == dst` no-op rule is attached to the operation it depends on, in the name of
  the pass that implements it.

### Negative

- The rename touches every layer and every test that names the instruction, so it is a
  large diff with no behaviour in it.  It is only defensible as one commit for that
  reason: mixed with a semantic change, neither would be reviewable.
- Disassembly, traces and opcode profiles now print `COPY`, so any stored baseline that
  quotes the old mnemonic no longer matches.  The opcode number and the counts are
  unchanged, so a comparison on values still holds.
- ADR-0063 and ADR-0065 name an instruction that no longer exists under that name.  A
  reader who finds `MOVE` in them and greps for it will find nothing.

## Related

- [ADR-0063](0063-in-place-update-of-uniquely-owned-collections.md) defines the in-place
  update whose reach this rename is about, and calls the instruction by its former name.
- [ADR-0065](0065-string-append-in-place.md) does the same for strings.
- [ADR-0010](0010-register-based-vm-instead-of-stack-based-vm.md) is why there is a
  register-to-register instruction at all.
- [ADR-0060](0060-immediate-values-in-tagged-words.md) is why `#none` is a free sentinel
  for a cleared slot: it is an immediate, so retaining and releasing it are no-ops.
