# ADR-0088: A type fact carries a union and its container's elements

Date: 2026-12-14
Status: Accepted

## Context

The interprocedural type analysis decides where guard insertion emits a runtime
type check. Each check it cannot avoid is an executed instruction, and the
checks are not free: on the benchmark corpus about one executed instruction in
six is a type guard in the collection-heavy cases, and about one in twenty in the
arithmetic ones. The eleven standard-library instructions that no execution
reaches cost nothing at run time; the guards cost millions.

The fact lattice has three levels — `Bottom`, `Known(kind)` and `Any`. Two
properties of that lattice leave guards behind.

**A union has nowhere to be recorded.** `Known('integer') ⊔ Known('none')` is
`Any`, so every option-returning builtin (`dict-get`, `string-index`,
`find-list`, `list-index`, `vector-index`, `bytes-index`, `string->number`)
loses what it knows on its first join. `Any` conflates "the paths disagree" with
"the value may be one of two known kinds", and only the first is genuinely
uninformative.

**A container says nothing about its elements.** `Known('list')` and
`Known('vector')` describe the container alone, so `list-first`, `list-nth` and
`vector-nth` return `Any` even when every element the container can hold is known.
This is the largest cost: a table looked up per character, a pixel read per
pixel, and a tuple unpacked per decoded symbol all pay a guard per read.

An earlier attempt attacked the container gap with a separate `DictEntries`
domain. It was built and reverted twice. The blockers are recorded here because
the shape of this decision is a direct answer to them:

- the sound entry join for a *must* domain is an intersection, so a loop's empty
  seed erases the key the loop adds;
- loop back-edges contribute the parameter's or phi's own unknown value, so a
  must-entry map is dominated by it;
- `dict-get` is always three-argument after desugaring, so a two-argument match
  finds nothing.

Those are properties of *must* presence. This decision records a *may* lattice
instead, where the join is a union and absence is handled by the default value
rather than by erasing the entry.

A third proposed mechanism, narrowing a value to its consumer's expected type
because "the operation would have raised otherwise", is rejected below: it is
unsound while the operational opcodes do not check their operands.

## Decision

Extend `TypeFact` with a union level and a container component. There is one
lattice, not a second analysis pass per question.

### The lattice

```text
TypeFact = Bottom | Known(kind, struct_type?, enum_type?, container?) | Union{...} | Any
```

`Bottom` is the fixed-point identity and the join identity, as before. `Any`
absorbs. `Union` holds facts of different known kinds, is flattened, and is
deduplicated. It is bounded at four members; a join that would exceed the bound
falls back to `Any`, because a larger union no longer decides a guard and the
join must stay cheap. A union never holds `Any` as a member: `Any` absorbs every
fact, so a union holding it names nothing its other members say, and two unions
differing only in which `Any` members they hold are each below the other, which
no fixed point can converge on. A join that would need such a member — two
members of the same kind whose merge exceeds the nesting bound — is `Any`.

Two facts of the same `Known` kind join their container components rather than
becoming `Any`:

```text
Known('vector', elements=a) ⊔ Known('vector', elements=b)
    = Known('vector', elements=a ⊔ b)
```

Two facts of different kinds join to a `Union`:

```text
Known('integer') ⊔ Known('none') = Union{Known('integer'), Known('none')}
```

### The container component

The component is a may-description of what a container can hold.

- **Lists, vectors, byte strings, strings and sets** carry one `element` fact: the
  join over every element the value may hold. `Bottom` means the container is
  empty; `Any` means its elements are unknown. A join over elements is a join,
  so an empty seed contributes nothing and a loop that adds an integer to an
  empty vector yields `Union{none, integer}`, not `Any` and not an erased entry.
- **Dicts** carry a `entries` map from a constant key to the fact of the value
  that key may hold, and an `element` fact that is the join over values. An
  entry present in the map means the key *may* be present with that fact; it
  does not mean the key is present on every path. A read therefore joins the
  entry's fact with the read's default, which is always present after
  desugaring. Absence from the map means no entry is proven, so a read joins
  the container's element fact with its default; the map is never used to
  prove a key absent.
- **A dict is `complete`** when its entry map is the whole key set on every
  path, so a key absent from a complete map is absent from the dict. A join of
  two complete dicts is complete only when both name the same keys; a key
  present in one and absent from the other may be absent on a path, so the
  joined map is no longer exact.
- A container component of `None` means no information about the contents. A
  join where either side has no component yields no component: the paths do not
  agree closely enough to say what the value holds.
- **`Any` reaches a read as `Any`, never as a union arm.** `Any` may be a
  container of any kind holding anything, so the named arms of a union do not
  describe the value it stands for. Because a union cannot hold `Any` as a
  member, an arm of a union is always a named kind: a read joins the element
  facts of the arms that are containers, and `Any` in that position arises only
  from the value itself being `Any`, which absorbs the join anyway.

This is a *may* lattice in every position. The join is a union, never an
intersection. The seed of a loop is not a veto; it is one of the values the
container may hold. That is what makes the three blockers above disappear.

### Constants

`fact_for_value` records the component of a constant container value: the join
over its elements, and for a dict the fact of each entry. This is what makes a
literal table, a fixture dictionary or a vector built by `make-vector` precise
before any transfer function runs. The computation is bounded by a work budget
and a depth; beyond it the component is `Any`. The bound is a compilation-cost
bound, not a semantic one: exceeding it forfeits precision and never changes a
result.

### Transfers

A builtin that constructs or transforms a container has a transfer on the same
lattice. The categories are fixed here; the table lives with the analysis.

- A constructor (`make-list`, `make-vector`, `make-dict`, `vector-fill`, `list`,
  `vector`, `dict`) records the join of its element facts.
- A read (`list-first`, `list-last`, `list-nth`, `vector-nth`, `bytes-nth`,
  `string-nth`, `dict-get`) returns the element or entry fact. `dict-get` joins
  the entry with its default, so a missing key is typed by the default.
- An update (`vector-with`, `dict-with`, `list-prepend`, `list-append`,
  `dict-merge`, `set-with`) joins the stored fact into the receiver's
  component. A constant key updates that entry; a dynamic key leaves the
  entries unknown but still contributes the value to the element fact.
- A shape-preserving conversion (`list->vector`, `vector->list`, `list-reverse`,
  `list-slice`, `vector-slice`, `sort-list`, `sort-vector`, `list->set`,
  `set->list`) preserves the element fact.
- A builtin with a known element kind (`range` is a list of integers,
  `string->list` a list of strings, `bytes->list` a list of integers) records it.
- A builtin whose element type genuinely depends on a function argument
  (`map-list`, `map-vector`, `filter-list`, `filter-vector`) leaves the element
  `Any` until its callee's return fact is available; that is a later extension,
  not a reason to widen the lattice.

**A read from `Bottom` is `Any`, not `Bottom`.** `Bottom` is the fixed-point
identity, so returning it from a read would let a fact from another path
survive a join as though the read had contributed nothing. A parameter that
has no call-site information is unconstrained, not "not yet computed": a
`list-first` of it may hold anything, and its guards must stay. During the
fixed point a value defined in the same function may be `Bottom` on an early
iteration and become known later; the analysis recomputes that value's fact
from its current operands, so treating the read as `Any` then is conservative
and still refines.

The transfer is applied where the analysis already computes a builtin's result
fact. There is no second pass, no second context, and no per-domain map.

### Refinement on a runtime test, on both edges

A branch whose condition is a type predicate refines the tested value on both
edges, not only the true edge. On the true edge the fact is narrowed to the
members matching the tested kind. On the false edge the matching members are
removed. `none?` on `Union{integer, none}` therefore yields `integer` on the
false edge, which is what makes an option-returning read usable without a guard
after the program has tested it.

A refinement is sound because the branch condition executes at run time. It is
the program's own test, not a compiler assumption.

**A suppressed guard must not enable unsafe motion.** A guard that is redundant
where its read sits is not necessarily redundant at a later hoist target: the
branch refinement that proved the type is local to the branch. Loop-invariant
code motion therefore checks that every typed operand of a read is established
at the target, by the analysis fact or by a guard that dominates the target,
before it moves the read. Otherwise a `bytes-length` proven bytes by a `none?`
test is hoisted out of the branch and reinterprets `#none`.

## Alternatives considered

### A separate element or dict-entry domain per container kind

This is the shape that was built and reverted twice. It needs its own join, its
own fixed point, its own key states and its own placement relative to the type
analysis, and every later pass has to know which domain to consult. The reverted
sessions found that a must-entry map's intersection join erases a loop's seed
and that back-edges dominate it; those are properties of the domain, not of the
implementation. One may-lattice component on the existing fact has neither
problem and is paid for once.

### Precondition narrowing: type a value by what its consumer would accept

The proposal was that `(integer+ (dict-get d "k") 1)` proves the read is an
integer, because `integer+` would raise on `none`. It does not. The release VM's
operational opcodes do not check their operand types; each reinterprets the
tagged payload as the type it expects ([ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md)).
The raise being relied on is the `ASSERT_*` guard, so removing the guard removes
the raise and the opcode reads `#none` as an integer. What is sound is a fact
proved by a test the program actually performs; that is the branch refinement
above. The guard for a read whose result is used without a test stays.

### Union as a language type

This ADR changes facts, not the language. Menai's enums are bare-tag and a
payload-carrying union is an undecided feature with its own constraints
([ADR-0043](0043-enum-type.md)). A fact union is internal to the compiler and
does not make a value of two types expressible in a program.

### Function cloning to recover parameter precision

Cloning a callee per call-site signature would let a higher-order helper's body
be typed, and it remains rejected under YAGNI for the reason
[ADR-0021](0021-interprocedural-type-analysis.md) records. Element facts make
the call sites precise first, which is the cheaper half of the same win: a
tuple element that is an integer types the parameter it is passed to without
duplicating any body.

### Keep one unknown element and add the union only

A union alone fixes the option-returning builtins but leaves every element read
untyped, and the measurement says the element reads are the dominant cost. The
two are one decision because the element fact needs the union to describe a
`none | integer` table.

## Consequences

### Positive

- A `vector-nth` or `list-first` whose container's elements are known returns
  that fact, so the guard on the read disappears. The measured cases are a
  Base64 decode table, a BMP encoder's pixel grid and a PNG decoder's tuple
  returns.
- `none | T` is representable, so an option-returning builtin no longer degrades
  to `Any`, and a `none?` test narrows the false edge to `T`.
- A container fact survives a join of its own kind, so a loop that builds a
  collection can be typed by joining what it stores.
- The lattice has one join and one fixed point. No pass has to consult a second
  domain, and the reverted intersection/seed/back-edge problems do not arise.
- Every join is monotone on the whole fact, including at the arm and nesting
  bounds: a bound widens to `Any` rather than leaving a fact that cannot be
  compared with another, so the worklist settled on the prelude's recursive
  merge helper instead of exhausting its step budget and erasing the facts of
  the whole program.

### Negative

- A fact is larger and its join is more expensive. Every compilation pays it,
  so the work budget for constants and the four-arm union bound are part of the
  design rather than an implementation detail.
- The static guard count can rise even while executed guards fall. A union
  of kinds cannot decide an element read the way one kind can, and a value the
  analysis cannot name is `Any` and reads as `Any`, where the old analysis read
  the element of the one kind it happened to name. Guards it omitted unsoundly
  are restored; the field check in `csv-encode` is the worked example. The
  target is executed instructions on paths a program actually takes, not the
  number of checks in the listing.
- A recursive function that maps a container into itself would build a fact
  whose element is the fact, one level per iteration. Container nesting is
  therefore bounded (six levels), and the guard-insertion fixed point has an
  iteration limit that falls back to the analysis baseline. Exceeding either
  forfeits precision and emits more guards; it never changes a result, and it
  keeps compilation terminating.
- The interprocedural propagation has a step budget as its own valve, because a
  fact that is not monotone in some quantity can still change on every visit.
  Exhausting it widens to `Any` the functions that are still changing and the
  functions they recurse with, and leaves the rest of the program at the facts
  it proved. Saturation is absorbing, so a caller cannot restore what was given
  up and the valve fires at most once per function. Widening the whole program
  instead — which is what the valve did before this was made local — costs a
  program every proof it had, because of one function it could not analyse:
  measured on the benchmark corpus, it turned six suites from a small gain into
  a 3–18% regression each.
- A join where one side has no container component loses the component. A
  branch that produces a container on one path and an untyped value on the
  other is still unknown after the join; that is conservative and expected.
- The transfer table must list every builtin that moves an element into or out
  of a container. A missing entry is a missed optimisation, not a miscompile,
  but it is invisible: the guard simply stays.
- A `Union` fact cannot decide a type predicate, so predicate folding does not
  fire on it. Only a narrowed edge does.

### Neutral

- Facts remain transient within a compilation and are keyed by
  `_fact_key`, which now includes the union members and the container
  component. The key must derive from the data, never from `id()`
  ([ADR-0080](0080-cache-keys-derive-from-data.md)).

## Related

- [ADR-0021](0021-interprocedural-type-analysis.md) and
  [ADR-0027](0027-recursion-cycle-parameter-grounding.md) establish the
  analysis, its fixed point and the `Bottom`/`Known`/`Any` distinction this
  decision extends.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) is why
  precondition narrowing is forbidden and why a runtime test is the only sound
  refinement.
- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) is why
  an unguarded operational opcode cannot be relied on to raise.
- [ADR-0070](0070-accessor-on-a-container-literal-folds.md) and
  [ADR-0081](0081-element-accessor-distributes-through-a-phi.md) remove the
  container when its shape is visible; this decision types the element when the
  container survives.
- [ADR-0043](0043-enum-type.md) records why this is a fact union rather than a
  language union.
- [ADR-0080](0080-cache-keys-derive-from-data.md) governs the cache key that
  now includes the new fact components.
