# ADR-0094: The VM checks the operand types it reads

Date: 2026-12-26
Status: Accepted

Supersedes [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md).
Amends [ADR-0091](0091-the-vm-is-the-embedding-boundary.md) D3, D4, D5 and D8.

## Context

The operand contract has been the description of what each opcode assumes since
ADR-0061, and the assertion opcodes (`ASSERT_INTEGER` and its fifteen siblings)
were what discharged that assumption at run time.  The compiler inserted one
ahead of each typed read whose type the interprocedural analysis could not prove,
and release opcodes cast what they were given without testing it.

That arrangement makes memory safety a property of the compiler's type analysis,
which ADR-0091 D3 states as a contract about *provenance* rather than about the
bytecode.  Two things have changed since.

The compiler is being ported into Menai, so the producer of bytecode is itself a
Menai program running on the same VM whose input is untrusted source text.
ADR-0091 D8 anticipated the shape of that and priced a compiler fault as a
safety fault wherever the compiler is trusted for safety.

And the release VM's unchecked opcodes now have a stated alternative that was
never measured in the currency it is paid in.  The 13% ADR-0082 quoted was taken
as the cost of a load-time verifier, and re-quoted in ADR-0091 as the cost of
"checks that make the facts unnecessary".  Neither was the cost of an inline
check at the point of use.

## Decision

**D1. The VM checks each operand its opcode reads, at the point of use, in the
opcode's own case body.**  The check is written where the read is: a tag test
against the type that read requires, raising `MENAI_ERR_TYPE_MISMATCH` with the
type it required (D4).  There is no macro, no table and no call.  A body
resolves the operand once through `operand()`, tests the value it resolved, and
casts it for the read that follows.  The raise itself is not written at the
site: a failing check jumps to one label per type, at the foot of
`execute_loop` beside the `error:` label, where `vm_err`, `vm_expected_type`
and the jump to the unwind are stated once.  A check therefore costs one
conditional branch in the body instead of the two stores and a branch it cost
inline.  Every error code a body names has a label there the same way
(`error_nomem` and its siblings), and a site that has more to say says it before
the jump: it sets the field the code is reported with, or releases what it
holds.  No `vm_err` assignment is written outside the label blocks.

The check was generated when this decision was first taken: the operand
contract table that ADR-0084 made the single description of what an opcode
assumes drove one `MENAI_CHECK_OP_<name>` macro per opcode, which each case
body expanded.  That is gone.  The macro re-resolved every checked position
through `operand()`, so a body loaded each operand twice, and a reader had to
open another file to find out what an opcode checked.  The check beside the
read is the contract now; an arm that reads an operand and tests nothing is
what `tools/opcode_audit` reports (D6).

**A body may test its operands after a fast path that is itself a tag test.**
The check belongs before the first read the type has to discharge, not before
the case statement.  An arithmetic opcode's fast path tests that both operands
are inline integers and, when they are, reads nothing else: the tag test is the
proof that read needs, so a check in front of it tests the same tags twice.
The check therefore sits at the top of the slow path, which is the code that
reads a header.  Division, modulo and the shifts take the same shape: the fast
path runs first and raises the error it can raise there — division by zero, a
negative shift count — and the check is at the top of the slow path, which
extracts a boxed count or reads a bignum.  What the rule forbids is unchanged:
an operand is never dereferenced before its type is established, by the tag
test or by the check.

**D2. A guard instruction is an artefact of the decision D1 replaces, and it is
removed.**  The compiler no longer inserts type assertions, the assertion
opcodes are gone from the instruction set, and with them the machinery the
compiler carried to place guards well: guard insertion itself, the dominance
rules for sharing one, LICM's admitted-guard handling and its rewriting of
guards on loop-carried values, loop rotation's guard dedup and its
first-iteration peel, the schedule's guard-ordering edge, and the one-guard-per-
value-per-block invariant.

**D3. The contract is enforced in every build, so there is one configuration.**
The `MENAI_CHECKED` and `MENAI_DEBUG_TYPES` configurations existed to check what
release did not; a release build that checks has nothing to keep in step, and
the `build-types`, `build-checked`, `test-types` and `test-checked` targets go
with them.

**D4. The error names the type it required.**  `MenaiVMError.expected_type`
carries the type a failing check required, in the same way `arity_expected`
carries an arity, so the message keeps saying "expects a bytes value" rather
than degrading to a bare "type mismatch".

**D5. The instruction set is renumbered densely.**  Opcode numbers are a
deployment ABI (ADR-0091 D2 keeps the version tuple that states them), and the
artefact digest walks the name table, which cannot hold a hole where an opcode
used to be.

**D6. No table states the contract, so the audit reports what the arms do.**
The operand-type tuple of each `_op(...)` declaration, the generated macros it
fed and the build's totality check on that table are removed.  What replaces
them is not a check but a report: `tools/opcode_audit` lists every arm that
reads an operand and raises nothing, which is the row a reviewer has to confirm
by reading it.  The predicates that this flags are safe — a predicate must
accept a value of any type — and any other arm it names is a hole.

This amends ADR-0091 D5, which names three means of discharging an opcode's
memory-safety assumptions and puts the operand contract in a table beside the
opcode definitions.  There are two means now — checked in the case body, or
proven by validation — and the audit is the report D6 describes rather than a
table maintained beside the definitions.

## Alternatives considered

### Keep the guards and trust the compiler

Status quo.  Rejected on the grounds in the Context: the compiler is no longer
obviously more trustworthy than the bytecode it produces, and the property it
was trusted for is the one an adversary would attack.

### Have the VM derive the facts and insert the guards itself

Measured, not estimated: with guard insertion restricted to the facts an analysis
over the bytecode can derive — constants, declared result types, phis whose arms
agree, and the predicate refinements a branch makes — the guards execute 13.7%
of all instructions over the benchmark corpus, against 7.6% for the compiler's
interprocedural pass.  Parameters, call results and container elements are what
a bytecode-level analysis cannot type, and they are what the analysis spends
itself on.  It would also require an instruction-inserting rewriter and a
second implementation of the fact rules, in C, whose soundness is the safety
property.

### Verify the facts at load and strip the checks

ADR-0091's rejected alternative, and the one a JVM-style verifier would take.
Still rejected for the reasons recorded there — a verifier is a second
implementation of the analysis in a weaker representation — but it is the shape
to revisit if the price measured below is ever judged too high, because it is
the only one that could pay nothing per execution.

### Check only the opcodes whose reads are memory-unsafe

Rejected: the type errors the guards raised are observable behaviour (ADR-0082),
not an implementation detail.  A branch whose condition is not a boolean, an
`integer=?` chain whose scrutinee is not an integer and a `vector-nth` on a
non-vector all raise today, and all three were raised by guards.

### Generate the checks from the contract table

What this decision first took, and what D6 removes.  The generated macro did
the same tag test the body does, and it re-resolved every position it checked
through `operand()`, so a checked operand was loaded twice.  It also put the
contract in a second file: reading an opcode told you nothing about what it
checked, and the declaration could disagree with the arm without anything
noticing.  The check written beside the read costs the same tag tests and is
the only place the contract now lives.

## Consequences

### Positive

- Memory safety no longer depends on how the bytecode was produced.  A wrong
  type fact in the compiler yields a wrong answer where the opcode raises, not
  a reinterpreted payload, and the operand contract is enforced by the code
  that assumes it.
- The compiler's type analysis is left doing what it is good at — deciding
  where a fact is known so that folding can fire — and stops being load-bearing
  for safety.
- A large body of compiler machinery is gone (D2), including the rules that
  existed only to keep a guard next to its read.
- One configuration instead of two: there is no longer a build whose behaviour
  is allowed to differ from another's when the analysis is wrong.

### Negative

- **The checks cost about 12–15% wall clock.**  Measured over the benchmark
  corpus, two runs per build, against the guard-based release build: median
  1.12–1.16× across the cases that take at least a millisecond.  The cost is not
  in the compares — a mask, a compare and a predictable branch — but in the
  size of the dispatch switch, which is why an attempt to remove work from the
  check (reads of positions that can never be constants, folded branch tests)
  moved the timing by less than the noise floor, and one variant that did
  strictly less work measured 8% slower.
- Each check is now written by hand beside its read, so nothing generates it and
  nothing mechanically enforces that it is there: an opcode added without one is
  found by reading it or by the audit (D6), not by the build.  The type a check
  names has to be right as well as present, because one that names the wrong
  type raises on a correct program; correctness is exercised on every execution.
- The instruction set changed incompatibly.  A code object outlives the build
  that made it only through the version tuple, which refuses a mismatch.
- The compile-time saving from deleting the guard machinery is real but small;
  the compiler's own type analysis is unchanged, because folding still uses it.

## Related

- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) is
  superseded: its decision that release builds omit the per-instruction checks
  was conditional on the compiler being the only producer, and its own
  alternative — "the right answer if bytecode ever becomes an artefact accepted
  from elsewhere" — is what is taken here.
- [ADR-0061](0061-type-signature-table-is-the-builtin-contract.md) stands: the
  signature table remains the single description of a builtin's types, and the
  checks D1 writes by hand are written against it.
- [ADR-0091](0091-the-vm-is-the-embedding-boundary.md) D3 and D4 are amended:
  the release configuration is no longer unsafe for foreign bytecode, and the
  checked configuration is the only configuration.  D8's first mitigation is
  discharged by construction rather than by a build choice.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does) is narrowed: a
  check still executes where its read does, because it is *in* the read.  Its
  rule about moving a check no longer has a guard to move, and the recovery it
  described — loop rotation's peel of a checked read — is gone with it.
- [ADR-0085](0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md)
  and [ADR-0086](0086-a-loop-invariant-read-moves-with-the-guard-on-its-result.md)
  are likewise narrowed: a loop-invariant read still moves only where its
  operand exists, and there is no longer a guard to move with it.
- [ADR-0082](0082-determinism-is-a-language-property.md) is why the type errors
  D5's alternatives would have dropped are kept: which error a program raises
  is part of its meaning.
- [ADR-0076](0076-move-transfers-a-value.md) is why the checks need no NULL
  test: no slot is ever NULL, and every type test is tag-safe on `#none`.
