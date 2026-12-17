# ADR-0090: A schedule over compiler objects is derived from the program, never from `id()`

Date: 2026-12-17  
Status: Accepted

## Context

Several passes run a worklist to a fixed point over the objects of the program — functions,
bindings, values — and a few of those worklists carry a budget so that a fact which will not
settle cannot consume the compilation. The budget is a bound on work, so where it expires is a
point in the *sequence* of visits, not a property of any single visit. Whatever the pass does at
that point — give up on the functions that are still changing, keep the facts proved so far,
stop widening — is therefore decided by the order the worklist happened to run in.

Compiler objects are internally identified by `id()`, because they are mutable dataclasses with
no hashable identity of their own. An identifier is fine as a key. It is not fine as an order: a
set of ids iterates in the order the addresses that produced them fall, and an address is a
property of the process, not of the program. A worklist seeded from such a set runs in a
different order in every process and in every compilation within a process, so a pass whose
result depends on where its budget expired produces a different result each time.

The consequence is not a performance difference. Where the pass is the type analysis, its facts
decide whether a runtime guard is emitted, so the same source yields different bytecode in
different processes: emitted code that is not a function of its input, which
[ADR-0080](0080-cache-keys-derive-from-data.md) already forbids for a cache key and which
[ADR-0082](0082-determinism-is-a-language-property.md) makes a property of the language rather
than of the deployment.

The failure reached a test before it reached a user. A conformance test asserts that a standard
library module's own suite exercises every instruction of it; it passed in most runs and failed
in others, naming five functions whose guards had been emitted in one variant of the program and
elided in another. Two compilations of the same suite in one process produced three different
programs. The valve was firing four times on that program, and the analysis settles in about
four visits per function, so the budget it was firing against was an order of magnitude too
small: the bound meant to catch a pathological input was deciding the result of an ordinary one.

## Decision

**D1. A schedule is a pure function of the program.** Where a pass turns a collection of program
objects into an order — a worklist's initial queue, the dependents it enqueues, the candidates a
budget gives up on — the order is derived from the program's own structure. For functions that
structure is their position in the compiler's canonical function walk, which is already the
order [ADR-0028](0028-instruction-tracing-by-ordinal.md) makes a contract for tracing. A
collection of `id()`s may be a key, a membership test or a counter; it may not be an order.

**D2. A budget is stated in a quantity that scales with the program.** A flat number of visits
is a bound on the size of the program being compiled rather than on the pathology it is meant to
catch: a program that legitimately needs more visits than the flat number is truncated, and its
facts are then whatever the traversal order left behind. The interprocedural analysis therefore
budgets visits *per function*, which is what its cost actually grows with.

## Alternatives considered

### Raise the flat budget until it stops firing

This was the smaller change, and on the measured corpus it would have worked: every standard
library suite settles within four visits per function. It is rejected as the whole answer
because it does not make the truncated case deterministic, and a truncated case is reachable
whenever a program is larger than the number the author had in mind. A bound that a program's
size can outgrow is a bound whose behaviour has to be correct, not merely unlikely.

### Sort the worklist by source location

Source location is a property of the source text, and it reads as though it were structural. It
is not unique: a lambda has the line of its definition, several closures can share one, and
inlining gives a substituted body its original line, so two distinct functions can carry the
same location and their order would then fall back on whatever the sort happens to be given.
The function walk's position is the identity the compiler already defines and uses elsewhere.

### Give up on the whole program when the budget expires

Deterministic, and cheap to write. Rejected because the valve's purpose is to charge one
non-convergent function to itself: saturating every function throws away every fact the program
proved, which is the difference between one guard and hundreds, and it is the behaviour the
local valve exists to replace.

### Fix the budget only, leaving the order

The order is the bug and the budget is what makes it visible. A budget that never fires hides a
nondeterminism that any future input can expose — the next program whose facts do not settle,
or the next pass to add a bound of its own.

## Consequences

### Positive

- The emitted code is a function of its input for every program, including one whose analysis
  is truncated, so the compiler's output can be compared, cached and reproduced across hosts.
- A truncated analysis becomes a measurable object rather than a lottery: what the valve does
  can be tested, and its cost can be counted.
- The valve stops firing on ordinary programs, since its budget now scales with what the
  analysis legitimately needs. On the standard library corpus, compile time and executed
  instruction counts are unchanged; the analysis simply no longer re-runs itself.
- The rule is checkable: a worklist that iterates a set of `id()`s to decide what to do next is
  visible in review and in a test that compiles the same source twice.

### Negative

- Every enqueue sorts a small batch, so a pass pays a comparison per queued object. It is
  below measurement against the work each queued visit performs, but it is not free.
- The per-function budget is an empirical constant. It has to be revisited when the analysis
  changes shape, and a value that is too generous weakens the only bound on a pathological
  input.
- The ordering makes the worklist's behaviour depend on the function walk's order, so that walk
  becomes a contract every pass with a worklist inherits. Changing it is no longer a local
  decision.

## Related

- [ADR-0080](0080-cache-keys-derive-from-data.md) states the same requirement for a key that
  this one states for an order: an address answers "the same object", not "the same program".
- [ADR-0082](0082-determinism-is-a-language-property.md) makes the result of a program a
  function of its source and its declared version, which is what a nondeterministic compiler
  violates in the deployment it produces.
- [ADR-0028](0028-instruction-tracing-by-ordinal.md) makes the code-object walk order a
  contract between two implementations; this ADR uses the same order as the canonical
  structural order of the compiler's functions.
- [ADR-0027](0027-recursion-cycle-parameter-grounding.md) fixes what the analysis may conclude
  from a recursion cycle; the budget's valve must not become a second, accidental, source of
  the same conclusion.
