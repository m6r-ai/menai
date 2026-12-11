# ADR-0083: A type check must execute exactly where its read does

Date: 2026-12-10
Status: Accepted

Supersedes [ADR-0049](0049-hoisting-must-not-introduce-a-raise.md).

## Context

[ADR-0082](0082-determinism-is-a-language-property.md) makes the raised error part of a
program's observable behaviour, and its D6 forbids an optimisation from changing whether a
program raises. The operational opcodes do not check their operand types: each reinterprets
a tagged word's payload as the type it expects, so safety rests on an `ASSERT_*` guard that
the compiler emits where its type analysis cannot prove the operand. Guard placement is
therefore a compiler decision with semantic consequences.

[ADR-0049](0049-hoisting-must-not-introduce-a-raise.md) governs how such a guard may be
moved. It permits a raising instruction to be hoisted into a block that "dominates every
back-edge block of the loop", reasoning that "such a block executes on every iteration".

That condition secures only one of the two things that have to be true. A block that
dominates every back-edge is executed by every iteration that reaches a back-edge, which is
what safety needs: nothing is left unchecked. But the **zero-trip path reaches the loop
header and no back-edge**, so such a block need not execute at all. A check hoisted out of
it may therefore fire on a path where the read it protects never happens, turning a program
that returned a value into one that raises. Dominance of the back-edges is necessary and not
sufficient.

The defect is in the rule's framing, not in the pass that follows it, so the rule is replaced
rather than tightened. The pass's rewriting of a guard on a loop-carried value is *not* an
instance of the defect and is unaffected: see the note on that case below.

## Decision

**A type check may be moved to a point that executes on exactly the paths on which a read of
its slot executes.** Two conditions, both required:

1. **Nothing is left unchecked.** The new point must execute on every path that reaches any
   read the check protects. This is what dominance of the read gives, and it is the only
   condition ADR-0049 stated.
2. **Nothing new fires.** Every path that executes the check must reach a read of that same
   slot. Without this, the check raises on a path where the program previously continued.

Consequences of stating it this way:

- **A check may be deleted, with a proof that it can never fire.** A check proven redundant
  never raises, so removing it cannot change a result or an error. This is the transformation
  the type analysis exists to enable, and it is unrestricted.
- **A check may be added at the read, and nowhere else.** One check immediately before the
  instruction that assumes the type fires exactly when that instruction would have read a
  value of the wrong type.
- **A check may be hoisted to a point that executes only where the slot is read.** This is
  the case a loop presents when the hoist target is a pre-header whose successor is the loop
  header *and* the value being checked is read by the header's exit condition: every path
  through the pre-header then evaluates that condition, including the zero-trip path, so
  condition 2 holds. A guard on a value read only inside the loop body, hoisted out of a body
  block that dominates the back-edges but not the header, satisfies condition 1 and fails
  condition 2, and is forbidden.

The rule applies to any mechanism for the check — an `ASSERT_*` instruction, a test inside an
opcode, or a native-code trap — because what is observable is where the check runs relative
to the read, not how it is written.

Because a check proven redundant is unobservable, and a check placed under both conditions is
a function of the instruction stream, **guard placement is not part of a program's meaning**.
Two implementations that place guards differently agree on every result and every error. That
is what allows the guard set to be an implementation detail, and what allows the checks to
live in the opcodes in one build and be omitted in another.

## Alternatives considered

### Keep ADR-0049 and add "or is the header"

The corrected rule could be stated as "dominates every back-edge block *or* dominates the
header". Rejected as a repair to a rule whose framing is wrong: ADR-0049 reasons about
dominance between blocks, when what decides observability is whether the check executes on a
path that does not reach the read. A pass can satisfy any dominance condition and still move
a check onto such a path — above an exception block, across a tail call, or over a merge that
the read does not post-dominate. Stating the rule over the read is both simpler and total.

### Forbid moving any raising instruction

[ADR-0049](0049-hoisting-must-not-introduce-a-raise.md) considered and rejected this because
it forfeits hoisting a raising computation that genuinely executes on every iteration. That
rejection stands, and it is why this ADR permits hoisting under both conditions rather than
banning it. It also rules out the simpler-sounding "a check never moves", which would forbid
the sound rewriting of a loop-carried value's guard described below.

### Require the guarded value to be read by the loop's exit condition whenever a check is hoisted

A conservative implementation of condition 2 that needs no post-dominance analysis. Sound,
and rejected only as a *language* rule: it would pin an implementation detail. It remains a
reasonable implementation choice.

## Consequences

### Positive

- Guard placement stops being observable, so it can be treated as an implementation detail:
  the compiler may delete checks, the VM may omit them in one build and derive them in
  another, and a native backend may turn them into traps, all without a language change.
- The sound case that ADR-0049's wording could not distinguish — hoisting a check into a
  pre-header when the loop header reads the same value — is permitted by construction rather
  than by inspection.
- The error a program raises is a function of the instruction stream: a check runs exactly
  where its read would.

### Negative

- Condition 2 needs post-dominance information or a conservative equivalent, which is more
  machinery than 0049's single dominance test.
- A guard on a loop-invariant value that is read only in the body can no longer be hoisted,
  so it is re-executed on every iteration where hoisting would have paid it once. It is
  recoverable only by proving the value's type, which deletes the check.
- The rule constrains future passes more than a dominance condition would: any
  transformation that moves a read also moves its check, which couples the two.

## A note on loop-carried values

A guard on a value the loop reassigns is not hoisted but *rewritten*: a guard on the value's
initial incoming value is placed in the pre-header, and the original guard is dropped,
because the back-edge preserves the type on every later iteration. That rewrite is permitted
by this ADR, and for the reason the ADR states: the loop header reads the loop-carried value
to decide whether to exit, so every path through the pre-header reaches a read of the slot,
including the zero-trip path. It is the worked example of condition 2 holding.

## Related

- [ADR-0082](0082-determinism-is-a-language-property.md) is the requirement: the chosen error
  is observable, and D6 forbids an optimisation from changing whether a program raises.
- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) states where the checks
  come from, and why release builds may omit them.
