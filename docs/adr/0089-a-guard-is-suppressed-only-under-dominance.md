# ADR-0089: A guard is suppressed only where dominance proves it redundant

## Context

`MenaiCFGGuardInsertion` decides which runtime type guards a program needs by
computing, per block, the facts known on entry, and inserting a guard wherever a
type-specific operation's operand is not proven to have the expected type.

That fixed point used to **store narrowed maps**. For each block it took the
incoming facts, narrowed the values the block's own guards establish and the
value a type-predicate branch refines, and wrote the result to the block's
outgoing map. Both narrowings are non-monotone: the next visit recomputes the
map from the predecessors, which do not carry the narrowing, so the fact moves
back **down** the lattice.

Two consequences followed, both observed:

- **The fixed point was order-dependent.** Instrumenting the pass over
  `regexp.menai`, `datetime.menai` and `stats.menai` found 4,612 facts that
  degraded after a block's first visit and no cycles. So the iteration settled
  on whichever self-consistent point the visiting order favoured, and a
  worklist replacing the block-order sweep reached a *different* point: two
  guards moved in `regexp.menai`. `test_stdlib_coverage` then failed
  intermittently on `datetime`, reporting different partially-covered functions
  on different runs of the same suite. ADR-0082 requires that what a program
  compiles to is a function of its source alone.
- **Guards that were needed could be dropped.** A self-recursive function's
  own guard, or a loop-end type test, fed back along a back edge to the block's
  *entry*, so the guard was treated as already established and never emitted.
  `TestRecursiveParameterNotProvenFromCycle` catches one instance; a full suite
  run with the defect reached a `datetime` path and segfaulted the release VM,
  which is the failure mode ADR-0084 describes for a wrong fact.

## Decision

Narrowings are carried as **constraint sets**, never as stored facts.

A constraint is `(origin block, value, kind, keep)`: a type-predicate edge
proves the argument's kind (`keep`) or disproves it (not `keep`), and a guard
establishes its operand's kind for the blocks the guarding block dominates.

- A block's stored outgoing map holds only what its predecessors established,
  joined with what was already stored, so it only ever moves up the lattice.
- The block's incoming facts are that map with its inherited constraints applied.
- The constraints a block establishes for its successors are its inherited set
  plus its own guard-derived constraints.
- Inheritance is constrained by dominance twice over: a constraint whose origin
  does not dominate the block is dropped, and a block does not inherit its own
  constraints, because it dominates itself. A join keeps only the constraints
  every predecessor carries, since the value may have been tested differently on
  each path.
- The set is bounded; past the bound a block inherits none, which emits the
  guards the analysis would have emitted anyway.

The fixed point is then monotone in both arguments, unique, and reached in the
same number of visits whatever the order.

## Consequences

### Positive

- The pass is deterministic. The same source emits the same guards in every
  process, which is what the coverage test was detecting.
- Guards are no longer dropped on a path that has not established their operand.
  Over the standard library corpus the pass emits **1,945** guards against
  **1,899** before. Classifying each one, in the compiled module, against the
  analysis facts for its own function puts every guard in the "needed" bucket —
  the analysis does not prove the operand's kind there — except three, on both
  trees: two `boolean` guards after a `dict-get` in the `pptx-decode` and
  `xlsx-decode` module roots, and one `integer` guard in `regexp`'s root. So the
  46-guard difference is entirely checks on operands the analysis does not
  prove: the earlier count was reached partly by omitting them, not by proving
  more. The three redundant guards are pre-existing, in roots the pass is
  deliberately conservative about, and are not a reason to change this
  decision.
- A refinement now reaches further than it did, because a constraint travels
  along single-predecessor chains and into joins instead of being frozen into
  one block's map. That is where the small reductions come from on the suites
  whose paths are all refined (`xlsx-encode` loses one guard, the CSV suites
  lose executed instructions).
- The safety valve `_MAX_TYPE_ITERATIONS` is no longer load-bearing for
  correctness: it bounds a monotone iteration, so exhausting it means less
  precision, not a different answer.

### Negative

- Some hot paths carry a check they did not before. Measured over the benchmark
  corpus the net change in executed instructions is −14,186 over 272 cases
  (−0.001%): the REGEXP suite gains up to 175,144 in its worst case because two
  `search-all` guards are now re-checked inside the loop, while GIF-ENCODE and
  the CSV encoders lose up to 119,355 because a refinement now reaches them.
  That is the price of the two guards that were being skipped; the trade was
  taken knowingly, and per-case executed counts are the measure (AGENTS.md).
- The pass keeps two constraint maps (inherited and established) rather than
  three narrowed-map copies, so its state is comparable but its shape is less
  obvious; the module docstring states the invariant a reader needs.

## Alternatives considered

### Store the join of the narrowed map and the previous one

Monotone and order-independent, but every narrowing is given back at once: 2,091
guards over the corpus, 10% more than before, because storing the narrowed fact
is what suppresses the guard downstream.

### Keep the narrowed map, and iterate in a fixed order

That is what the pass did. It is deterministic only by accident of the block
order, still drops guards on paths that never established them, and the
`TestRecursiveParameterNotProvenFromCycle` failure is reachable from ordinary
source. A guard that is skipped because a loop fed its own proof back to its
entry is a miscompile, not an optimisation.

### Constrain every narrowing but skip the dominance filter

Dropping the filter makes the pass monotone but inherits tests across loop back
edges, which is exactly the unsound case: measured at 1,749 guards, below the
correct count, because guards vanish from the loops that need them.

## Related

- [ADR-0082](0082-determinism-is-a-language-property.md): the requirement that
  the compiled form depends on the source alone.
- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md): why a
  missing guard is a segfault in a release build rather than a caught error.
- [ADR-0088](0088-type-facts-carry-unions-and-container-elements.md): the fact
  lattice this pass consumes.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md): a check may not
  be moved to a point where it would not have executed, which is why guard
  sharing is restricted to a dominance anchor.
