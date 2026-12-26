# ADR-0084: The signature table describes what the VM checks

Date: 2026-12-10
Status: Superseded by [ADR-0094](0094-the-vm-checks-its-operands.md)

Supersedes [ADR-0061](0061-type-signature-table-is-the-builtin-contract.md).

## Context

[ADR-0061](0061-type-signature-table-is-the-builtin-contract.md) established that
`BUILTIN_TYPE_SIGNATURES` is the single place the compiler learns a builtin's argument types
and result type, and that both are consumed as proven facts. That decision stands. What does
not stand is the framing around it.

It described the table as the *compiler's* contract, and it rejected "give each operational
opcode its own operand type checks" on two grounds: that it "contradicts the VM design, in
which operational opcodes omit type checks and rely on the compiler having inserted guards",
and that it "pays a runtime check on every execution of the opcode to catch what is a
compile-time mistake".

Both grounds have moved. [ADR-0082](0082-determinism-is-a-language-property.md) D5 now makes
a sealed source bundle the artefact, so the compiler is the only producer of executable code
and a type-analysis mistake is a compiler bug rather than a hostile input. And the operand
types themselves are already declared per opcode, in the `Opcode` enum's fourth `_op` element
and the generated `MENAI_OPCODE_OPERAND_TYPES` table, precisely so that a checker can know
what each opcode assumes. The table therefore already describes what the VM would check; it
was only ever read by a verifier.

## Decision

**`BUILTIN_TYPE_SIGNATURES` remains the single description of a builtin's types. It is the
contract the type analysis reads and the specification the VM's checks implement.**

- An operand an opcode assumes must be declared with that type. The declaration is what
  licenses the guard the analysis emits, and it is also what a debug build's opcode check
  enforces.
- A declared result type must be the type the builtin actually produces, and every declared
  result type is checked against the type the builtin produces by a test, so an entry that
  drifts fails that test rather than silently miscompiling.
- **The per-opcode declarations are the projection of that table into the VM.** The generated
  `MENAI_OPCODE_OPERAND_TYPES` table and the per-opcode argument count are derived from the
  same source and cannot drift from it; a test asserts the agreement.
- **Release builds omit the per-instruction checks; debug builds implement them from the
  table.** In release, the compiler is the only producer of code (D5), so a check at each
  read would guard against a bug in code the language already trusts to choose the opcode.
  In debug, the check is the oracle that makes the analysis trustworthy: it is generated
  mechanically from the same table, so it cannot omit a position the table declares, and a
  disagreement between the analysis and the check is a compiler bug caught in CI rather than
  a corrupted value in production.
- **A program's meaning does not depend on which build it runs under.** A check placed at the
  read is unobservable when the analysis is correct, and when the analysis is wrong the debug
  build raises where the release build corrupts. That difference is a defect report, not a
  language feature.

## Alternatives considered

### Keep the table as the compiler's contract only, with no VM-side checks

The status quo before this ADR. Rejected because it leaves the analysis unverified: the
compiler's operand assumptions are correct or they are a miscompile, and nothing in the
build says which. A debug-mode check generated from the table turns that into a test.

### Check every operand in release builds as well

Safe under any producer, and it would remove the need for guards entirely. Rejected for
this artefact model because the compiler is the only producer: the checks would guard
against a bug in the compiler that also chose the opcodes, and the cost — one compare per
typed operand read on every execution — buys a property the sealed bundle already gives.
It remains the right answer if bytecode ever becomes an artefact accepted from elsewhere,
and the table is what would drive it.

### Put the operand types in the opcode definitions a second time

Rejected in [ADR-0061](0061-type-signature-table-is-the-builtin-contract.md) for the reason
ADR-0026 gives for arity: a builtin's description split between two places drifts. The
generated table is a projection, not a second source.

## Consequences

### Positive

- The analysis has an oracle. Every operand assumption is exercised against a check derived
  from the same declaration, in the build configuration where a mistake is cheap.
- The declarations gain a second consumer without gaining a second source, so the table
  cannot drift from either.
- The release configuration stays small and fast, and the artefact stays free of type
  information.

### Negative

- Two behaviours of the same program are possible across build configurations when the
  analysis is wrong, which makes the debug build mandatory in CI rather than a convenience.
- A debug build is meaningfully slower, so benchmarks must not be run against it.
- Totality is enforced where the tables are generated, so an undeclared contract fails every
  build rather than only the one configuration that would have checked it.

## Related

- [ADR-0061](0061-type-signature-table-is-the-builtin-contract.md) is superseded: its decision
  on the table as the single description stands, its framing as a compiler-only contract and
  its rejection of per-opcode checks do not.
- [ADR-0082](0082-determinism-is-a-language-property.md) D5 is why release builds may omit
  the checks: the compiler is the only producer.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) fixes where a check may
  fire, which is what makes the two configurations agree whenever the analysis is right.
