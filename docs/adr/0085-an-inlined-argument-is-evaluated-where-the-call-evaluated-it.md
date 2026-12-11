# ADR-0085: An inlined argument is evaluated where the call evaluated it

Date: 2026-12-11
Status: Accepted

## Context

Inlining substitutes a callee's parameters with the call's argument expressions.
Two consequences that are easy to miss follow from where the substitution lands,
and neither is visible in a program's result:

- an argument substituted at a use inside a loop body is evaluated once per
  iteration instead of once at the call site, and is not evaluated at all when
  the loop body is skipped;
- an argument substituted at several uses is evaluated once per use.

Menai is pure, so a duplicated or repeated evaluation cannot be observed through
a side effect. It is still observable in two ways. It costs instructions in
proportion to how hot the position is, which is the difference between a
one-off and an unbounded regression. And it changes whether a raise happens: an
argument that can raise is evaluated exactly once by the call, so an inlined
form that evaluates it zero times on a path where the loop body is skipped has
turned a program that raised into one that returned. [ADR-0082](0082-determinism-is-a-language-property.md)
makes whether a program raises part of its meaning, and which error it raises
too.

The same question arises for a type check. [ADR-0083](0083-a-type-check-executes-where-its-read-does.md)
forbids hoisting a loop-invariant guard out of a loop body into the preamble,
because the zero-trip path runs the preamble and no read. The check then costs
one execution per iteration for a value that cannot have changed, and the
regression is large: re-deriving a hot loop's guards this way cost 2.4% of the
whole benchmark corpus's instructions, and 35% of one suite.

Both cases are the same mistake in different passes: an expression is moved, and
the number of times control reaches it changes.

## Decision

**A transformation that relocates an expression must not change how many times
that expression is evaluated.**

Applied to inlining, this means a non-trivial argument is bound to a fresh
variable at the call site — evaluated once, where the call evaluated it — in two
cases beyond the existing "the parameter occurs more than once" rule:

- the parameter is read between a loop's entry and its back edge. The read may
  be inside the loop body or in a recur argument; a loop's initial values are
  evaluated before the loop is entered and need no binding.
- (existing) the parameter occurs more than once, so substituting at each use
  would duplicate the computation.

Applied to loop transformations, it means a loop-invariant guard may be executed
once per loop *entry* rather than once per iteration, but only from a position
that runs exactly when the body's reads run. Loop rotation provides one: after
it, the header's test executes on the first iteration only, because every back
edge lands on a continue block that re-runs the test and branches straight into
the body. A block inserted between the header and the body therefore executes on
exactly the paths that reach the body's reads — not on the zero-trip path — which
is the condition ADR-0083 states. The guard moves there, and the back edge enters
the body past it.

The transformation is only applied to a guard whose operand already exists at
loop entry: one defined outside the loop, or a parameter or phi that no back edge
rebinds. Such a value is the same on every iteration, so a check that passed on
the first one can never fire on a later one, and re-running it is pure cost. A
guard on a value the loop reassigns stays where it is, because its
first-iteration value says nothing about the rest.

## Alternatives considered

### Accept the cost and require the type analysis to prove the value

ADR-0083 records this as the only recovery it permits. It is not available for a
value read out of an untyped container: `(list-nth face pos)` has no provable
type, so the guard on its result cannot be deleted, and the loop must be made to
run the check once rather than per iteration.

### Give the inliner a cost model instead of a rule

A heuristic ("bind expensive arguments, substitute cheap ones") would leave the
raise-count change in place for whatever it judged cheap, and would make the
question of what a program raises depend on the model. The rule here is about
evaluation count, which is a property of the shape rather than of a cost.

### Peel the whole first iteration

Duplicating the body would let every invariant computation run once. It also
needs the body's side of the loop-carried update to be duplicated correctly, and
it changes the schedule far more than moving the head does. Moving only the
guards keeps the transformation to instructions that define no register, which is
what makes the split safe to perform on a CFG whose slot allocation has not yet
happened.

## Consequences

### Positive

- The two mechanisms that made the ADR-0083 change expensive are removed without
  weakening it. On the benchmark corpus, one iteration and the opcode profile as
  the measurement: the regression at HEAD was +2.35% of instructions; with both
  changes it is +1.47%, and the cases the change was reported for are back to
  their previous cost (rubiks-list +6.62% → +0.29%, bmp-decode +9.26% → +0.00%).
- An inlined argument that can raise now raises exactly when the call raised.
  Before, an argument substituted into a loop body could be skipped entirely.

### Negative

- Binding an argument adds a `let` at the call site, so a call site whose
  argument is read inside a loop pays one extra register move. It is one
  instruction against the argument's own cost per iteration.
- The peel adds a block to every rotated loop that has a movable guard, and a
  block is not free at compile time. It is bounded by the number of guards in
  the loop's body entry.
- The peel only reaches the loop's body-entry block. A guard in a deeper block
  (inside a branch in the body) is not moved, because that block does not
  execute on every first iteration.

## Related

- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) states the
  condition the peel satisfies, and predicted this cost in its own consequences.
- [ADR-0082](0082-determinism-is-a-language-property.md) makes the raise part of
  a program's observable behaviour.
