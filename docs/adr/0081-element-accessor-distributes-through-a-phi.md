# ADR-0081: An element accessor folds where the CFG can see its receiver's shape

Date: 2026-12-08  
Status: Accepted

## Context

A function that returns two values by packing them into a list, and a caller that
immediately unpacks it, is the standard way Menai code returns a tuple:

```menai
(lambda (s pos delim)
  (if (integer>=? pos (string-length s))
      (list (after-field-tag 'end) pos)
      ...
      (list (after-field-tag 'field) (integer+ pos 1))))

...
(let ((dispatch (after-field csv-string pos delim)))
  (let ((tag (list-first dispatch))
        (next (list-nth dispatch 1)))
    ...))
```

After inlining, each arm of `after-field` constructs a list and the caller's
reads sit at the merge, so each read is a `LIST_FIRST`/`LIST_NTH` applied to a
phi whose arms are list constructions.  Nothing folded that, and two things
followed from it.

**A list allocation per call, for a value that never needed to exist.**  The
construction and the read are adjacent in the compiled program; the list is
built, carried across an edge, and taken apart again.

**A type the compiler could not see.**  The interprocedural analysis can say of
a phi of list constructions only that it is a list, and a list says nothing
about its elements.  So the value read out of it had no proven type, even when
every arm's element 0 was a constant of the same enum type.  The guards a
`match` on that value needs therefore survived: `enum?` and the group's
`enum-is-instance?` ahead of a jump table that was already default-free, with
the "no patterns matched" raise as the untaken arm — bytecode that is correct
and can never execute, because the value it guards against cannot occur.

[ADR-0070](0070-accessor-on-a-container-literal-folds.md) folds an accessor
applied to a container literal, and its "known list" alternative was rejected as
disproportionate: "it would fold a literal that reaches an accessor through a
phi or a call — but it duplicates the machinery the local fold gets for free and
needs a lattice, a join and a fixed point".  That judgement was about a
*value-level shape analysis*, and it still holds.  What was not considered is
that the phi case does not need one.

## Decision

An element-selecting accessor whose receiver is a phi, in the same block as the
accessor, distributes into a phi over the elements it selects:

```text
%c = phi [(list a0 a1) <- p0, (list b0 b1) <- p1]
%x = list-first %c
```

becomes

```text
%c = phi [(list a0 a1) <- p0, (list b0 b1) <- p1]
%x = phi [a0 <- p0, b0 <- p1]
```

The same accessor applied to a container literal the accessor can *reach* without a phi
folds to the element directly:

```text
%c = make_list [a0, a1]      %c = make_list [a0, a1]        (block P)
%x = list-first %c                     ...                   (block P)
                             %x = list-first %c              (block B, whose only
becomes                                                       predecessor is P)

%x = a0                      %x = a0
```

That is ADR-0070's inline-literal case, which the IR optimizer misses whenever the literal is
wrapped in the `if` that chooses between building it and raising: the binding's value is then
not a literal, and by the time the CFG exists there is no phi either, because the arm that
raises has no successor to merge with.  `read-chunk` in `png-decode` is exactly that shape, and
the read it feeds lands one block past the construction.  The receiver must be in the
accessor's block or in the block the accessor's block is entered from, which is not the entry
block: with one way in, every execution of the accessor's block follows that predecessor, so
the element is defined when the accessor runs.  A literal further away is declined, because the
element would then have to stay live across more of the function for a reader this replaces.

Neither rule holds ADR-0070's two properties by accident.

**It agrees with the VM on every shape.**  The fold declines unless every arm's
literal actually has the selected element.  An arm whose literal is too short
would raise at runtime, and replacing the accessor with a value would suppress
the raise.  Every arm must also be a container literal of the kind the accessor
reads; an arm that is anything else has an unknown shape.

**A folded element is still evaluated once.**  The element values already exist
on their own paths, so the fold names them; it computes nothing twice and
duplicates no expression.  Once nothing reads the container phi any more, the
cleanup sweeps it and the constructions feeding it, and the allocation goes with
them.

It stays a shape match and not an analysis.  Nothing is tracked between passes,
there is no lattice, no join and no second fixed point: the fold reads a phi's
incoming values, which is exactly as local as reading a literal's elements.

### The rule is stated over the phi, and it runs in the CFG

The receiver is a phi, not the if-tree it came from.  At IR level the same
transformation would have to distribute through the if-tree, because a phi does
not exist there — the binding's value is a nest of `if`s.  Distributing through
that nest duplicates every condition once per reader and rebuilds, per element,
the join the if-tree already has.  The phi *is* that join, and it exists only
once the CFG is built.

Stating it over the phi also covers shapes no single tree describes: a phi
produced by exit-block merging, and the single-entry phi that branch constant
propagation leaves when one arm wins.

ADR-0070 rejected a CFG fold for the *literal* case because the dispatch arms'
deadness has to be established before branch constant propagation, which runs
early in the CFG pass list.  That reason does not apply here: this fold's
consumer is the interprocedural type analysis, which runs later than branch
constant propagation, and the fold must precede the analysis rather than
follow it.

### The new phi keeps the container phi's predecessors

The fold adds a phi to the block the accessor was in, and gives it exactly the
predecessors the container phi names.  Nothing is re-keyed and no block is
inserted, so every entry names a real predecessor and any edge that supplied one
phi's value supplies the other's.

That is load-bearing wherever the container's result is a loop-carried variable.
A back edge names the values it carries and the VCode builder derives the back
edge's copies from those names, so a value that crossed an edge without being
carried would be read at the top of the next iteration with nothing having
written it — a wrong program, not a slow one.

### Scope: selecting, not computing

Only the accessors that select an element are folded: `list-first`, `list-last`,
`list-nth` at a constant index, and `vector-nth` at a constant index.  The
result on each arm is then one of the literal's own operand values, which is
what makes naming it correct without recomputation.

`list-length`, `list-rest` and `list-null?` are not folded.  Each would have to
manufacture a fresh value on every arm — a constant per arm for `list-length`, a
construction per arm for `list-rest` — and a phi over manufactured values is a
larger transformation with its own evaluation-count question.  None of the
shapes that motivated this decision needs one.

## Alternatives considered

### The value-level "known shape" analysis

ADR-0070's rejected alternative, and still rejected for the same reason.  A phi
whose arms are all literals of the same shape is decidable by looking at the
arms; carrying a shape as a fact through every pass, to answer the same question
in more places, costs a lattice and a fixed point and buys nothing the local
match cannot do.

### Distribute through the if-tree at IR level

Workable, and it would put the fold in the pass that already folds literals.
Rejected because the if-tree is the wrong object: the merge is what the caller
sees, one phi per merge is the minimum code, and a per-element rebuild of the
if-tree duplicates every condition the arms already evaluated.  It also cannot
see a merge that no if produced.

### Restructure the returning function to pass two values separately

A continuation, or a dispatch lifted into each arm, would delete the list
allocation and make the tag's type local by construction.  That is a change to
`csv-decode` rather than to the compiler, and it is the right change only when
the allocation is worth it: the module is not hot in any benchmark, and the
idiom is general.  Fixing the compiler fixes every occurrence of the idiom at
once, including the ones in the prelude.

### Teach the analysis to look inside a container

Report the type of element 0 of a phi of literals as a fact about the phi.  This
would prove the type without removing the allocation, and it needs a notion of
"element type" the lattice does not have — a container has one type, and a list's
elements need not share one.  The fold answers the same question by removing the
container instead of describing it.

## Consequences

### Positive

- A tuple that is packed by one function and unpacked by its caller no longer
  allocates: the construction is swept once the reads are folded.  `decode` in
  `csv-decode` loses both of its per-field tuple allocations.
- The type of a value read out of a merged container is now provable, so the
  guards a `match` on it needs fold away.  That is what closes the last
  reachable-and-unexecutable instruction in `csv-decode`, and it applies to any
  enum or struct value returned in a tuple, not just to that module.
- The element values were already on their own paths, so the fold adds no
  evaluation and duplicates no expression: its cost is one phi per read.
- On the benchmark corpus the fold is worth 715,054 executed instructions
  (-0.30%): -31% and -26% on two `csv-decode` cases, -33% on a third, -5.3% on the
  largest `xml-decode` case, and small gains on `png-decode`, `xlsx-decode` and
  `pptx-decode`.  No case regresses.

### Negative

- The fold removes the container construction, and with it any element that
  nothing else reads.  This is the same position ADR-0070's `list-length` case
  takes, for the same reason (ADR-0007), and it means an element expression that
  would raise is no longer evaluated.  The two folds are now consistent; it is
  worth knowing that both exist.
- An arm of the merge loses its only reader and becomes an empty jump, which the
  block bypass declines to remove when the container's predecessors are reached
  by a branch.  A branch per element read is cheaper than the allocation, but the
  edge remains.
- One more pass over every block in every function, and one extra phi per folded
  read.  A function with no merged container pays a scan.

### Folding a reader and its reader in one round must resolve the chain

One round folds accessors in program order, so an accessor that reads another accessor the
same round folded records a replacement that is itself replaced.  Substituting once leaves the
outer use naming a value whose definition that round removed, and nothing between this pass and
the slot allocator reports it: the allocator is the first to notice, with a register that has
no slot.  The pass therefore follows every replacement chain to its end before substituting.
Keeping the folds in one round rather than one per round is what makes this possible, and the
cost of resolving the chains is smaller than another pass over every function.

### The fold required the slot allocator to stop reusing a phi result's slot

The slot allocator's linear scan gives each definition its own lifetime and
frees the register's slot at the end of it.  A register defined more than once —
which is every phi result, since phi elimination writes one copy per arm —
therefore looked dead between its copies, and the slot was handed to whatever
needed one next.  That is harmless while nothing else is live across the copies,
which is why a join with one phi result has always worked.  This fold is the
first transformation that puts two or more phi results in one join, and there the
second result is live at the first result's copies: both were given the same
slot and one overwrote the other.

The allocator now checks, for each register it assigned a slot to more than one
definition of, whether another value was defined into that slot between two of
them, and moves such a register to a slot above everything else.  A register
whose definitions the scan placed cleanly is left exactly where it was, so no
existing allocation changes: the repair fires only where the conflict exists.

## Related

- [ADR-0070](0070-accessor-on-a-container-literal-folds.md) folds the same
  accessors over a literal; this decision is its merge-point counterpart and
  leaves that fold, and its placement, unchanged.
- [ADR-0007](0007-dead-code-elimination-always-safe.md) is what makes removing
  the construction safe once its readers are folded.
- [ADR-0043](0043-enum-type.md) is why a fused `SWITCH_ENUM` still carries an
  `enum-is-instance?` test and why proving the scrutinee's enum type is what
  retires it.
- [ADR-0027](0027-recursion-cycle-parameter-grounding.md) and
  [ADR-0036](0036-predicate-fold-may-consume-interprocedural-facts.md) govern what
  is done with the fact once this fold has made it available.
- [ADR-0071](0071-phi-chain-collapse-must-bypass-its-block.md) is the rule this
  fold obeys rather than works around: the new phi keeps the container phi's
  predecessors, so nothing a back edge names is rewritten away.
