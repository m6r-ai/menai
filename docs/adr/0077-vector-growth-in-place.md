# ADR-0077: A vector grows in place under ADR-0063's conditions, and `vector-fill` is an opcode

Date: 2026-12-04
Status: Accepted

## Context

[ADR-0064](0064-bytes-update-in-place.md) gave `MenaiBytes` a `cap` field and an in-place
append path, and [ADR-0065](0065-string-append-in-place.md) did the same for `MenaiString`.
`MenaiVector` was left out. That left vectors as the only collection that cannot be resized:
a byte sequence can be built with `bytes-append-u8` and `bytes-concat`, a string with
`string-concat`, a list with `list-prepend`, and a dictionary or set with `dict-with` and
`set-add` — all in place when the value is uniquely owned — while a vector could only be
grown by `vector-concat`, which allocates a copy of the whole receiver every time.

Two consequences, one of them a straight inconsistency:

- Building a vector of n elements by concatenation was O(n²): a loop appending one piece per
  iteration copied the whole accumulator each time. Measured on a build of 12,800 pieces
  (102,400 elements), that cost 278 ms; with the path below it costs 0.20 ms, and the
  per-element cost is flat instead of rising with the size.
- There was no primitive that creates a vector at a known length. `vector-fill` was a prelude
  lambda that built a list of n cells and converted it with `list->vector`, which costs two
  allocations and two retains per element: 15.5 ns/element against 6.5 ns/element for the
  bytes append path doing the same "allocate and write n times" work. Because the inliner
  folds the lambda into its callers, it did not appear in a profile at all — the cost was
  real but invisible, which is worse than being slow.

The reasoning that justified ADR-0063 for the other collections applies unchanged to vectors:
when nothing can observe a value, replacing its contents is not observable, and the VM's
reference counting can tell when nothing can. A vector needs what bytes needed beyond
ADR-0063's four conditions — **capacity** — and that mechanism already exists.

## Decision

`MenaiVector` gains a `cap` field recording how many element slots its inline array holds,
which may exceed `length` exactly as `MenaiBytes`' `cap` may exceed its length.
`alloc_menai_vector` sets `cap = length`, so a shared vector is still allocated tight and
slack is only ever requested by the in-place path. A slice view's `cap` always equals its
`length`.

`vector-concat` appends in place when **all** of the conditions hold:

1. The destination field equals the source field, and the source operand is a register.
2. The value's reference count is exactly one.
3. The value owns its element array — it is not a slice view.
4. The second operand is not the receiver. This is the self-reference test every two-operand
   operation needs: both operands may read the same register, so a count of one does not
   exclude them being the same value, and appending a vector to itself must read every
   element it writes while a growth step would move the storage out from under the source.
   Unlike a string or a dictionary a vector cannot contain itself, so no cycle can arise once
   the operands differ.

An append uses `menai_vector_reserve`, which returns the value unchanged when
`extra <= cap - length` and otherwise allocates a replacement with `cap = 2 * (length + extra)`
whose first `length` slots are a retained copy. A sequence of n appends therefore copies
`n + n/2 + n/4 + ... = 2n` elements in total, which is linear. A vector is not hashable, so
unlike bytes and strings there is no cached hash to clear.

`vector-fill` becomes an opcode rather than a prelude lambda. It allocates exactly n slots and
writes n references into them, so it is a single allocation and n stores, and it rejects a
negative or non-integer count instead of looping forever.

## Alternatives considered

**Leave `vector-concat` copying and keep `vector-fill` in the prelude.** This is what the
previous state did. It is defensible on measurement alone — nothing in the standard library
builds a vector by concatenation in a loop today, and `vector-fill`'s cost is small next to
the encoders' hot loops. It was rejected because the asymmetry is a trap rather than a cost:
a library author who has learned that bytes and strings accumulate in place will write a
vector accumulator, and the code will be silently quadratic. The rule the other collections
follow is "the container's update is cheap when the container is yours"; a type that is the
exception to it has to be discovered.

**Give `vector-fill` a `cap`-sized allocation with slack.** Rejected: fill knows the final
size, so slack would only waste memory, and a filled vector is the natural starting point for
a sequence of in-place concatenations — which requests its own growth from an exact start.

**A separate `vector-append` opcode for the one-element case.** Rejected as YAGNI: the
concatenation path costs one extra retain and covers it, and no caller wants it yet.

## Consequences

- `MenaiVector` is 8 bytes larger. The struct is the header of every vector allocation.
- Every in-place append carries a branch that fails whenever the value is shared. That is the
  same cost every other collection already pays, and AGENTS.md's note applies: the copying it
  removes happens inside an opcode body, so executed instruction counts do not change and the
  opcode profile cannot see this class of change. Wall clock at the largest input is the
  measurement.
- Growth carries slack, so a vector that has grown may hold more memory than its length
  suggests. Nothing may iterate a vector's storage by `cap`: slots past `length` are
  uninitialised.
- `menai_vector_reserve` transfers references by retaining them into the replacement and
  letting the old object release its own, which mirrors `menai_bytes_reserve`. A change here
  must preserve that pairing or element reference counts will drift; the leak and magic debug
  builds are the check for it.
- `vector-fill` rejects a negative count, which it previously looped forever on.
