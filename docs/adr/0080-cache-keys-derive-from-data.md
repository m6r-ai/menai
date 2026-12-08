# ADR-0080: A compiler cache key is derived from data, never from `id()`

Date: 2026-12-08
Status: Accepted

## Context

The compiler caches analysis results between visits of a fixed-point worklist, and
those caches are keyed on a summary of what the cached result was computed from. A
key has to answer one question: *have the inputs changed?* It must therefore be a
pure function of the input data, because a wrong answer is not a lost optimisation
but a wrong program: the consumer of the cached result — here, guard insertion — acts
on it.

`id()` cannot answer that question. It answers a different one: *is this the same
object?* The two coincide only while the object is alive and unmodified. A container
that is rebuilt on every recomputation is a fresh object each time, and once the
previous one is freed the allocator hands its address to the next allocation of the
same size class. A key built from `id()` then compares equal for two objects holding
different data — an *unchanged* verdict on changed inputs.

The identity of a compiler object is a legitimate thing to key on when the question
really is "the same object": a function, for instance, carries a stable identity that
survives being rebuilt, and a fact set computed for one function must not be confused
with another's. That is a property of the object, not of its address, and it is
recorded on the object for the purpose.

The failure this decision comes from was of the first kind. The interprocedural type
analysis memoised each function's per-value facts on a signature of its inputs, and
represented one input — the enclosing function's per-value facts, which a nested
function reads for the values it captures — by the address of the dictionary holding
them. A nested function whose captured value's type was established late could be
handed the facts the enclosing function reported several rounds earlier. The symptom
was one extra type guard on one function in roughly one compilation in twenty-five,
in a full benchmark-suite compile sequence only: emitted code that is not a function
of its input, with the analysis' verdict decided by the heap.

Both directions of wrongness are reachable, and neither is bounded by the shape of the
bug. A fact only ever moves up its lattice, so a consumer holding an earlier verdict
may hold either a less precise one — a guard retained that the current facts would
have let it drop — or a more precise one, when the facts have since degraded to "any"
and the guard that degradation demands is the one that was skipped. The second is a
miscompile, not a missed optimisation, which is why the rule is about correctness and
not about stable code size.

Both directions of wrongness are reachable, and neither is bounded by the shape of the
bug. A fact only ever moves up its lattice, so a consumer holding an earlier verdict
may hold either a less precise one — a guard retained that the current facts would
have let it drop — or a more precise one, when the facts have since degraded to "any"
and the guard that degradation demands is the one that was skipped. The second is a
miscompile, not a missed optimisation, which is why the rule is about correctness and
not about stable code size.

## Decision

A cache key is derived from the data it describes. Where the data is a collection, the
key is built from its contents. Where the only stable handle on the data is an object,
the key is built from that object's recorded identity, never from its address.

For the interprocedural type analysis this means the memo's signature carries the
enclosing function's facts *for the values the nested function captures*, as a set of
(value id, fact) pairs. The set of captured value ids is a property of the program's
shape, so it is computed once; only the facts are re-read on each check.

A cache whose key is a summary of its inputs is also to be preferred over a cache
guarded by a validity flag or a version counter, because a counter is a second piece of
state that every write has to keep true, and a write that forgets it reintroduces the
same class of bug silently. A derived key cannot go stale.

## Alternatives considered

### Keep every keyed object alive so its address cannot be reused

This is the rule the bytecode builder's lambda cache follows, and it is correct for the
question that cache asks: within one compilation a nested function must be emitted
once, and holding the source objects alive keeps each address unique. It does not help
here. The address that collides is that of a *rebuilt* container, and the two objects
are different objects at different times by design; forbidding the rebuild would
forbid the recomputation the cache exists to skip.

### A version counter bumped whenever the cached data changes

Correct, and O(1) per check, but it is state that has to be maintained at every write
site. The signature would then be a function of bookkeeping rather than of the data,
and any future write that bypassed the counter would be silently invisible to every
consumer. Measured against a captured-value set that is a handful of entries, the
derived key costs nothing worth trading that for.

### Do not memoise at all

Recomputing every function's facts on every worklist visit is the cost the memo exists
to avoid; a worklist that re-enqueues a caller because a callee's return fact moved
would otherwise re-derive facts that cannot have moved. The analysis is already
super-linear in the program, so this is not a local cost.

### Compare the whole of the enclosing function's facts

Sound, but the nested function reads a handful of captured values out of what may be
thousands, so the key would be proportional to the enclosing function on every check.
The captured-value key is exact for the same reason: those are the only entries the
nested function reads.

## Consequences

### Positive

- The compiler's emitted code is a function of its input, which is what makes any
  measurement of an optimisation meaningful.
- The memo is a pure function of the data it is keyed on, so its correctness can be
  reasoned about, and tested, without reference to the allocator or the process shape.
- The failure mode is gone for the general class, not only for the instance found: a
  key built from a rebuilt container is not possible any more.

### Negative

- Each memo check now costs a pass over the function's free variables rather than a
  single address comparison. On this corpus it is not measurable against the
  fixed-point work the check exists to avoid.
- Keying on contents means the key changes whenever the data changes, including changes
  that turn out not to affect the result. That forfeits some cache hits — the same
  trade the memo already makes for the inputs it summarises exactly.
- A `id()`-keyed cache is still the natural thing to reach for when the question really
  is object identity, so the distinction has to be applied deliberately rather than
  mechanically. The rule is stated per cache, beside it.
