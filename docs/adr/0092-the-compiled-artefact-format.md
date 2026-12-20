# ADR-0092: A compiled artefact is a canonical, versioned encoding

Date: 2026-12-19
Status: Proposed

Proposed for the same reason as ADR-0082 and ADR-0091: the requirements are settled,
the byte-level choices are a specification to be written against them, and several are
listed as open questions rather than guessed at here.

## Context

ADR-0091 D2 requires that compiled code cross an embedding boundary in a versioned,
self-contained form, with a loader and a writer in the core. That form does not exist.
A code object is a Python object graph whose `instructions` field is already a packed
array of 64-bit words, but the graph itself has no serialised representation, so today
the only thing that can produce one is the bridge, and the only thing that can consume one
is the bridge.

Three separate forces converge on the same artefact, which is why it is worth specifying
rather than improvising:

- **Embedding.** A host that is not a Python program has to obtain code somehow. Without a
  file format the answer is "compile with CPython in your build", which is the dependency
  ADR-0091 exists to remove.
- **The compiler port.** A compiler written in Menai must emit its output as a value, not
  as a Python object graph. The format is therefore the compiler's output type, and the
  seam between the Python stages and the Menai stages while the port is in progress.
- **ADR-0082 D3.** A value that crosses a host boundary is encoded in a specified form, and
  ADR-0082 leaves the canonical value encoding as an open question. The artefact's constant
  pool is a narrow instance of that question and can be settled now, without pretending to
  settle the general one.

Two constraints shape the answer. First, ADR-0082 D5 makes the sealed source bundle the
unit of meaning, so the encoding is an implementation detail: its layout may change between
builds, and a program's identity is not its bytecode. Second, ADR-0091 D3 makes trust a
property of provenance rather than of structure, so the format is not a security mechanism
and must not be designed as one. It is an interchange format for code the host already
trusts, plus the boundary at which trust is either asserted or checked.

## Decision

**D1. One syntax, two roles, one reader.** The encoding is a single specified syntax used
for both the artefact and for values crossing a host boundary under ADR-0082 D3. The
artefact admits a declared subset of the value kinds and rejects anything else, so there is
one reader to test rather than two, and the constant pool cannot become the place a general
value serializer is invented by accident.

That subset is broader than scalars and narrower than the language, and the measurement
that fixes it is in the repository's own corpus — 124 programs, 5,089 code objects, 32,442
pool entries. The pool holds strings, integers, function references, symbols, `#none`,
bytes, vectors, lists, floats, struct type descriptors, dicts, booleans and enum type
descriptors, and lists, vectors and dicts hold other values inside them, so a pool entry is
an arbitrarily nested tree of immutable values. It holds no nominal struct or enum
*instance*, and no closure with a capture, so the encoder rejects both rather than
inventing an encoding for a value the compiler has never had reason to place there.

**D2. The container is a flat byte string that decodes to one code object.** It carries a
magic number, a format version, and the version tuple: language version, opcode ABI, and
the identity of the compiler that produced it. The root code object and its descendants
form a table addressed by index, so that a constant referring to a code object — a
capture-less closure, a struct type descriptor, a function constant — is a reference rather
than a nested copy. The pool is therefore a DAG with explicit indices, not a tree.

**D3. The instruction stream is the packed word, not a byte stream to be interpreted.** The
word layout that `pack_instruction` and the dispatch loop already agree on is the format:
a 13-bit opcode, four 12-bit fields and a 3-bit tag, in a fixed position. Fields that are
currently generous are kept generous rather than compacted, because a compacted operand
encoding would couple the file format to the opcode count and make an opcode addition a
format break.

**D4. Nothing is derived at load time, and nothing host-dependent is stored.** The artefact
contains every quantity the VM would otherwise compute: instruction count, constant and
jump-table counts, parameter and capture counts, local and outgoing-argument slot counts,
and the variadic flag. The frame size is not a further field: it is the sum of the local and
outgoing-argument slot counts, which the VM already asks for at the root and at every call,
so a kernel image sizes its register file once — the frame depth limit times the largest
frame size, which the corpus puts at 7.5 MiB — rather than growing it during execution,
which is what ADR-0091 D6 requires. It contains no addresses, no object sizes, no alignment
padding that is not specified, no
timestamps and no build identifiers beyond the version tuple. All multi-byte scalars have a
specified byte order and width, so the same source produces the same bytes on every host.
String data is stored in one canonical form and expanded by the loader; the VM's internal
representation is not the file's representation.

**D5. The encoding is canonical: one byte string per code object.** Any two encoders
implementing this decision produce identical bytes for the same input, which is what makes
a digest meaning anything. Ordering, padding, string form, the encoding of a single NaN and
of signed zero, the representation of an arbitrary-precision integer, and the treatment of
insignificant fields are all specified rather than left to an implementation. This is the
same obligation ADR-0080 states for compiler cache keys, applied to the artefact itself.

**D6. Decoding is total and separately testable from validation.** A decoder consumes an
arbitrary byte string and produces either one code object or an error: it never returns a
partly built object, never trusts a count, and never recurses without a bound. Structural
validation remains `menai_validate`'s job, defined on the decoded object, so the project has
one validator rather than one per representation. A decoder bug must be a decode error, not
a crash, and the decoder plus the validator plus the interpreter is the fuzzing target
ADR-0091 D5 requires.

**D7. Version mismatch is a refusal, never a best effort.** A loader compares the language
version and the opcode ABI in the tuple against its own and refuses on any difference,
naming both. It does not attempt to adapt, and it does not accept an artefact with no tuple
on the grounds that it is probably current. A release build may compile the loader out
entirely (ADR-0091 D3), in which case the artefact is a build input and the tuple is
checked by whatever produced the image.

**D8. The container carries no source text, and what it carries for diagnostics is
strippable.** A program's text is the bundle's business under ADR-0082 D5, not the
artefact's. Names, source file and source line are present because a runtime error that
cannot name a function or a line is not diagnosable, and they are marked as a distinct
section so a kernel image may omit them and lose nothing but the quality of its messages.
Error *codes* are the contract; rendered messages are the host's, consistent with
ADR-0091 D6's requirement that the VM own no formatting.

**D9. The artefact is not a trust boundary, and the format says so.** Nothing in the
encoding asserts safety, and no digest in it makes bytes sound: a digest says which bytes,
not whether they may be interpreted. The loader therefore has two entry points, matching
ADR-0091: one for code the host produced, and one for code it did not, which requires the
checked configuration. Which one is in a build is a deployment decision, not a file
property.

## Alternatives considered

### Keep the Python object graph and serialise it with `pickle`

Cheapest by far: one call, no specification, no decoder to write or fuzz. Rejected because
it makes the artefact a Python artefact — loading it needs CPython, which is the dependency
ADR-0091 removes — and because `pickle` is a code-execution format: unpickling untrusted
input runs code, so the one thing an embedding format must never do it would do by design.
It also has no canonical form, so no digest of it could mean anything.

### Emit a textual form — S-expressions or JSON — and parse it at load

Tempting for inspectability, and it would let a human read an artefact. Rejected for the
kernel profile: parsing text at load costs an allocation pattern and a parser in ring 0
that ADR-0091 D6 exists to keep out, and a canonical textual form is harder to specify than
a canonical binary one, not easier. Inspectability is preserved by the disassembler, which
already renders a code object symbolically and does not need the file to be text.

### Make the container a self-describing section tree with extensible tags

Forward compatibility: a loader skips sections it does not know. Rejected because code is
not extensible — an unknown opcode is not skippable, and an unknown constant kind is not
skippable, so the only thing sections buy is the ability to smuggle in fields whose meaning
a loader ignores, which is a way to be wrong quietly. A single version number that is
compared and refused is simpler to specify, simpler to test, and impossible to half-support.

### Let the artefact be the unit of meaning, and pin it by digest

Commit the bytes and define a program by their hash. Rejected in ADR-0082's own terms and
repeated here because it is the obvious wrong turn once a format exists: a digest does not
say what `float-sin` computes, and D5 makes guard placement and opcode numbering free to
change between builds. The encoding is versioned for compatibility, not for identity.

### Specify nothing and let each binding define its own encoding

Rejected because the artefact is the boundary between the compiler and every VM
implementation, so two encodings would be two contracts and the multi-binding future would
begin with a fork. It is also what ADR-0028 already rejected for the code-object walk
order: a representation detail becomes a contract the moment two implementations depend on
it.

## Consequences

### Positive

- The embedding requirement of ADR-0091 acquires a concrete boundary, and the CPython
  extension can become one binding among several rather than the only way in.
- The compiler port acquires an output type, and each ported stage can be differentially
  tested against the Python one at a seam that is a specified encoding rather than a Python
  dataclass.
- A canonical encoding makes artefacts comparable across hosts and builds, which is the
  precondition for caching them, shipping them, and — under ADR-0091 D8 — verifying a digest
  rather than trusting a vendor.
- Declaring the maximum register requirement in the artefact removes the register file's
  growth from the execution path, which is a kernel-profile requirement that is otherwise
  awkward to meet.
- One reader, one validator, one set of tests, and a decoder that is a fuzzing target with a
  total specification behind it.

### Negative

- A decoder is new attack surface and must be maintained as such, including its recursion
  bound and its arithmetic on counts that arrive from the file.
- Canonicality is a permanent obligation on both the writer and anything that edits a code
  object: a second spelling of the same object is a defect that a digest will expose but a
  test had better catch first.
- The format freezes decisions that the compiler would otherwise be free to improve —
  which fields are stored, how a jump table is laid out — and changing any of them is a
  format version bump with a loader that must refuse old artefacts.
- Keeping the generous field widths costs bytes, and a kernel image will care slightly.
- Specifying a canonical value encoding for the constant pool now puts pressure on the
  general question ADR-0082 leaves open, and the two must not drift into disagreement.

## Related

- [ADR-0091](0091-the-vm-is-the-embedding-boundary.md) is the reason the format exists, and
  its D2, D5 and D6 are the requirements this decision implements.
- [ADR-0082](0082-determinism-is-a-language-property.md) D3 asks for a canonical value
  encoding and D5 puts identity in the sealed bundle; this ADR answers the first for the
  artefact's subset and defers to the second on identity.
- [ADR-0028](0028-instruction-tracing-by-ordinal.md) is the precedent for turning a
  representation detail into a contract between implementations; the instruction word and
  the code-object ordering are the two places it already happened.
- [ADR-0080](0080-cache-keys-derive-from-data.md) states the canonicality obligation for
  compiler cache keys; D5 is the same obligation for the artefact.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) and
  [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) explain why the
  artefact carries no type information: guard placement is an implementation detail, and
  the operand contract lives in the opcode table rather than in the file.

## Open questions

- **What is the byte-level layout?** Section order, length encoding, alignment, and whether
  the variable-length parts are length-prefixed or index-addressed. This is a specification
  to write against D4 and D5, not a decision to make here.
- **What are the opcode ABI and the compiler identity?** A count plus a digest of the opcode
  table, a build string, or a digest of the compiler's own artefact. The last is the only
  one that closes the loop under ADR-0091 D8, and it makes the tuple self-referential for a
  compiler that is itself bytecode.
- **Is the artefact one code object or a module set?** A bundle may contain several modules
  and a prelude. Whether that is several artefacts or one container is a deployment
  question, and it decides what a single digest means.
- **How is the diagnostic section stripped?** A flag in the header, a separate section that
  a build tool removes, or two container variants. The first is simplest and the third is
  the hardest to keep canonical.
