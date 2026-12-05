# ADR-0078: The inliner's recursion guard is the sibling-capture rule

Date: 2026-12-05
Status: Accepted. Supersedes
[ADR-0059](0059-inliner-guards-are-intrinsic-to-the-lambda.md) in part.

ADR-0059 decided two guards. Its capture half stands: a lambda's capture lists are
recomputed from its optimised body, and a lambda bound elsewhere with sibling
captures is not inlined. Its recursion half is replaced here — not because the
requirement changed, but because the guard implementing it could not change any
decision, and removing it makes the remaining guard's job explicit.

## Context

ADR-0059 kept two guards and stated that they were "no longer load-bearing for
each other, so they can be reasoned about, and relaxed, independently". The
implementation showed the opposite: the recursion test was the capture test.

The recursion test was `binding_name in sibling_free_vars`. Every lambda that
satisfies it has a non-empty `sibling_free_vars`, and the capture rule refuses
every lambda bound elsewhere whose `sibling_free_vars` is non-empty — in the
branch that is taken first. A direct lambda application never reached the
recursion test at all, because it was guarded on the callee being a variable. So
the test was unreachable, and the requirement "do not inline a recursive call"
was being enforced entirely by the capture rule: a self-recursive lambda captures
its own binding name, and a mutually-recursive one captures its sibling.

## Decision

A lambda bound elsewhere is not inlined when it has sibling captures. That is the
only guard; the separate intrinsic recursion test is removed.

The capture lists are recomputed from the body the inliner is about to compile,
so the guard is derived from the body rather than fixed at definition. This has a
consequence that neither ADR-0031 nor ADR-0059 anticipated, and that must be
stated because it is invisible at the call site:

**A pass that rewrites a function's own body from recursion into a loop retires
this guard for that function.** The rewritten body no longer captures the
function's own name, so the lambda stops looking recursive, and the inliner
substitutes it at every call site — duplicating the loop where the recursion used
to be a single call. That is sound, because there is no call left to reintroduce,
but it is a silent corpus-wide change to inlining decisions.

It was measured. `MenaiIRLetrecToLoop` was generalised from ADR-0032's
immediately-invoked shape to convert a self-tail-recursive function in place,
leaving it bound and callable. On `jpeg-decode`'s `colour-420-64x64`:

| | before | after |
|---|---|---|
| executed instructions | 1,012,532 | 1,753,303 |
| function calls | 7,698 | 14,386 |
| wall clock | — | roughly doubled |

Instrumenting the inliner showed eleven functions in that module had been relying
on the guard in its self-recursion form. Four became inlinable and had their
bodies duplicated into per-component and per-row call sites; call counts elsewhere
tripled as the copies ran. The conversion was therefore restricted back to
ADR-0032's shape, where the loop is dissolved and nothing is left to inline — that
shape measured 1.4% *better* than before (36,112 → 35,618 instructions on
`json-decode`'s `deep_array`).

So the guard stands as one rule, and any pass that wants to convert recursion to a
loop in place must account for the inlining decision in the same change.

## Alternatives considered

### Keep the recursion test as belt and braces, or as documentation

It reads as load-bearing and is not. Code that states a condition it cannot
achieve is worse than no code: the next reader either trusts it and reasons
wrongly about which guard refuses what, as ADR-0059 did, or discovers the
redundancy and has to decide whether removing it is safe. The repository's own
rule is that a method with no caller is removed rather than left in place.

### Treat the recursion test as the guard and relax the capture rule

This is the inverse arrangement, and it does not work: a sibling capture that is
not the lambda's own name — a genuine mutual recursion partner — cannot be
reproduced at the call site, so the capture rule has to stand regardless. The
recursion test would then still be subsumed.

### Teach the inliner a structural fingerprint for a converted loop

A lambda whose entire body is a loop over its own parameters is still, in effect,
that function, and could be refused inlining. Rejected because it is a guard whose
meaning depends on a shape another pass happens to produce — the class of
position-keyed guard ADR-0059 exists to get away from.

## Consequences

### Positive

- The guard count matches reality, so the reasoning about what refuses what is
  correct for the first time.
- Inlining decisions are unchanged by the removal; the pass gets smaller.
- The coupling between recursion-to-loop conversion and inlining is recorded with
  a measurement, so the plausible generalisation of ADR-0032 is not attempted
  again without it.

### Negative

- The reason a self-recursive lambda is not inlined is now indirect: a reader must
  know that such a lambda captures its own name. A direct test was easier to read
  even though it decided nothing.
- Nothing tests the coupling. A future pass that converts recursion to a loop
  leaves every test passing and the corpus slower; the failure is silent and only
  a benchmark catches it.
- A lambda whose body is a loop is inlined wherever the size budget allows, which
  duplicates the loop per call site. Sound and pre-existing, but it means
  per-function bytecode coverage is a property of how a module's helpers happen to
  be inlined into it.

## Related

- [ADR-0059](0059-inliner-guards-are-intrinsic-to-the-lambda.md) is superseded in
  part by this decision. Its capture rule, its rejection of position-keyed guards,
  and its requirement that `_free_vars` stay exact are all in force.
- [ADR-0031](0031-inliner-does-not-inline-recursive-calls.md) established the
  requirement this guard enforces. It is superseded by ADR-0059 and, transitively,
  by this decision; the requirement itself has never changed.
- [ADR-0008](0008-letrec-is-genuine-mutual-recursion.md) establishes that a
  `$letrec` group is a single strongly-connected component, which is why a sibling
  capture is the right signal for both shapes.
- [ADR-0032](0032-single-binding-tail-recursive-letrecs-become-loops.md) converts
  the immediately-invoked self-recursive shape to a loop and dissolves it, so
  nothing remains to inline. That is the conversion shape this decision leaves
  standing.
