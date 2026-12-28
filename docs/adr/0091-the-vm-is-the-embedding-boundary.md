# ADR-0091: The VM is the embedding boundary, and bytecode is trusted by provenance

Date: 2026-12-19
Status: Accepted; D3, D4, D5 and D8 amended by [ADR-0094](0094-the-vm-checks-its-operands.md)

## Context

Menai is meant to be embedded. The README says so, `blueprint.md` names "platforms that
embed AI agents" as a user population, and the project's stated goal is a language that can
travel: a future C or Rust binding, an agent host, a kernel. Today the runtime does not
travel. The VM is written in C, but it is built as a CPython extension and reached through
a bridge, and the bridge is the only producer of the VM's input type. An embedder that does
not have CPython has no way in.

This is narrow, and it is worth stating exactly how narrow, because the width of the gap
determines the cost of closing it. Almost everything the VM does is already free of
CPython. The core exposes state allocation, execution, validation, value construction,
cancellation and profiling over native types; runtime errors accumulate in a structure on
the VM state that the bridge merely renders into a Python exception; and the interpreter
reaches CPython nowhere. What is missing is not the engine but the *door*: there is no
Python-free way to construct a code object, no serialised form for one, and no public
header or library target, because the extension *is* the module rather than a binding over
a library.

Separately, ADR-0082 D5 settled that the artefact is a sealed source bundle and that
bytecode is an implementation detail: "its encoding, its opcode numbering and its guard
placement may change between builds without changing what any program means". That
decision is what allows the compiler to be the only producer of executable code, and
ADR-0084 builds on it: release builds omit the per-instruction operand checks, because a
check at each read would guard against a bug in a compiler the language already trusts to
choose the opcode.

Both decisions are correct for a host that compiles its own bundles. Neither covers a host
that is *handed* bytecode: a second process, a cache written by another build, an artefact
shipped alongside a kernel, or a compiler that a user supplied. ADR-0084 says as much,
and leaves the door open: "It remains the right answer if bytecode ever becomes an artefact
accepted from elsewhere, and the table is what would drive it."

A standalone VM makes that day arrive, because a portable artefact is the whole point of
one. The moment there is a serialised form, there is a file that a host did not produce,
and the release configuration's safety argument — the compiler is the only producer —
stops being an argument about *this* artefact and becomes an argument about *provenance*.
That has to be decided rather than inherited.

There is a second force. The intended deployment for a standalone VM is not only a
userspace application. The strongest form of "embed anywhere" is an engine that runs
inside an operating-system kernel, and there the usual answer — isolate the interpreter
behind a sandbox and let isolation carry the safety argument — is unavailable, because the
point of the exercise is to be *inside* the trusted computing base rather than beside it.
No process boundary, no address-space protection, no second implementation of the language
to fall back on. In that setting the checked interpreter is not a performance option that a
host may decline; it is the mechanism.

## Decision

**D1. The VM is the runtime artefact; CPython becomes one embedder among several.** The C
core exposes a public interface covering state lifetime, code loading, execution, error
inspection, value marshalling, cancellation and profiling. The CPython extension is
reimplemented as a binding over that interface rather than being the module, so that
removing CPython from the runtime path removes nothing else. Nothing in the public
interface may require a Python runtime, a libc beyond the freestanding subset, or process
state.

**D2. Compiled code crosses the boundary in a versioned, self-contained form.** A code
object has a portable serialised encoding with a loader and a writer in the core. The
encoding carries the instruction words, the constant pool, the jump tables, the child code
objects and the structural facts validation needs, together with a version tuple —
language version, opcode ABI, and the compiler that produced it. A loader refuses a tuple
it does not match rather than attempting to interpret it. Under ADR-0082 D5 this encoding
is an implementation detail rather than a language artefact: its identity is a
deployment-level digest, not a program's meaning, and two builds may differ in encoding
while agreeing on behaviour.

**D3. Bytecode is trusted by provenance, and the boundary is stated rather than assumed.**
The release configuration is memory-safe only for bytecode produced by the matching
compiler. That sentence is the contract, it is written where an embedder reads it, and the
loader that accepts untrusted bytes is a distinct entry point that a release build may
compile out entirely. A host that accepts bytecode it did not produce is opting into D4.
Decoding and validation are separate steps in both shapes: the decoder establishes that
the bytes are a well-formed tree of code, and the host validates the decoded object before
it runs it.

**D4. The checked configuration is a delivery mode, not a debug mode.** It checks every
declared operand position and every structural assumption at the point of use, raises a
Menai error on a mismatch, and leaves the reference graph consistent — it may not abort,
and it may not rely on a slot's contents being sane. The existing debug configurations
are oracles for the project's own compiler bugs and are allowed to abort; the checked
configuration is a product and is not. ADR-0084's rule that release builds omit the
per-instruction checks is unchanged; D4 adds the configuration that ADR-0084 anticipated
for a different artefact model, and does not reopen that decision for this one. The
validator is not part of that configuration: it is a separate mechanism present in every
build, and the checked configuration adds the point-of-use checks on top of it.

**D5. Completeness of the operand contract is an implementation duty with an artefact
attached.** Every memory-safety assumption an opcode makes must be discharged by one of
three means: declared in the operand-contract table and therefore checkable at the point
of use, proven structurally by validation before execution, or checked at run time and
raised. An assumption discharged by none of the three is a defect, not a gap. The audit
that establishes this is maintained as a table alongside the opcode definitions, so that a
new opcode arrives with its assumptions enumerated, and the evidence that it is complete is
a fuzzing target over the loader and the interpreter under sanitizers. Completeness cannot
be proved; it can be maintained and attacked.

**D6. A kernel profile of the VM is a supported configuration.** It requires: an allocator
supplied by the embedder, and a per-state allocation budget the embedder sets, which every
allocation draws on — the register file among them, so an execution whose call chain
exceeds the budget fails with a defined error rather than growing without bound; no libc
dependency beyond the freestanding subset, with the VM's own diagnostic formatting compiled
out in favour of codes the host renders; no abort, assert or debug configuration in a
shipped image; an execution budget, counted in instructions and supplied by the embedder
as an argument to the call rather than a flag set from another thread, consistent with
ADR-0082 D6; and a declared floating-point policy, because the target may have no usable
floating-point unit and the language has `float` as a core type. The core names no
mathematical symbol of the host's, so what a target has to supply is the arithmetic
itself. The policy may be answered by soft-float; it may not be answered by making
well-typed programs trap.

**D7. Two deployment shapes are supported, and they differ in what they trust.** In the
default, a host embeds code compiled at deployment time and accepts no code at run time:
no compiler and no loader are present, the artefact is a build input, and the host trusts
no Menai program at all except those whose bytes it pinned. In the extension, a compiler is
resident and runs on the VM itself, so that code can be generated after deployment; there
the compiler is inside the trusted computing base. The extension is legitimate and it is
the shape a kernel needs if it is to be programmable, but it must be chosen deliberately,
and the compiler it embeds should be one that runs on the same VM under the same budget
and the same checked configuration, so that a fault in it is a contained error rather than
a fault in the host.

**D8. A compiler bug is a correctness bug in every regime, and a safety bug only where
the compiler is trusted for safety.** ADR-0082 already records that with a sealed bundle
the compiler's correctness becomes the safety property for the paths its tests do not
reach. Three mitigations are available and all three are expected of a host that ships a
kernel image: the checked configuration, where a missing or wrong guard costs instructions
rather than integrity; a verification run of the operand oracle over the exact artefact
being shipped, in the build that produced it, so that the claim is about those bytes rather
than about a corpus; and differential compilation against a second, independent
implementation, which is a reason to keep the Python compiler alive beyond its role as the
conformance oracle and the bootstrap.

## Alternatives considered

### Rewrite the compiler in C and ship one binary

A single artefact with no VM-to-compiler boundary at all: compile and execute in one
process, no serialised form, no version tuple, no loader to defend. Rejected because it
trades a bounded integration job for a permanent second implementation of the language. The
compiler is a large body of dense tree manipulation whose properties are maintained by
convention and checked by tests written against the Python implementation; two
implementations of it must agree on every pass, forever, with no compiler-enforced
equivalence to help. It also discards ADR-0034's purpose — that the compiler be expressible
in Menai so that an agent can inspect and transform it — and it enlarges rather than
shrinks the trusted computing base of a kernel embedding, because a C compiler is a second
large C program running in ring 0 with the same hazards as the VM and none of the bounds
that D6 imposes.

### Verify the type facts again at load time

A verifier that re-derives, over the serialised form, every fact the compiler's analysis
established, so that no guard is needed and no compiler need be trusted. This is the
classical answer and it is the wrong one here. The analysis is interprocedural, depends on
recursion grounding, callee may-sets, loop-parameter identity, predicate folding and
dominance-based guard suppression, and a verifier is a second implementation of all of it
in a weaker representation. Any divergence between the two is silent unsoundness — the
verifier accepts what the compiler would not have emitted, or rejects what it would — and
the verifier becomes the most attractive target in the system precisely because it is the
thing that certifies everything else. ADR-0082 already prices the alternative that was
actually considered and rejected: checks that make the facts unnecessary cost roughly 13%
more executed instructions on the standard library corpus. D4 pays that price where it is
required and nowhere else.

### Sandbox the interpreter

Run the VM behind a process boundary or a wasm runtime, and let isolation carry the
argument. Rejected by the deployment requirement rather than on merit: the target is a host
that has no sandbox to offer, and the purpose of the artefact is to be inside that host
rather than beside it. It remains the right answer for a userspace host that must accept
foreign bytecode and does have isolation available.

### Keep CPython in the runtime path, frozen

Ship an interpreter with the application. Rejected because it satisfies "no Python
installed" rather than "no Python machinery", which is the requirement; because it is an
order of magnitude larger than the VM; and because it puts an interpreter with I/O, a
filesystem and an import system inside a boundary that the rest of this ADR exists to keep
small.

### Make the serialised form the unit of meaning

Commit bytecode, hash it, and define a program by the hash. Rejected for the reason
ADR-0082 rejects it: bytecode is not self-interpreting, so a digest does not tell a host
what `float-sin` computes, and guard placement may legitimately change between builds.
D2 therefore keeps the encoding a versioned implementation detail and leaves identity where
ADR-0082 D5 put it.

## Consequences

### Positive

- The runtime becomes embeddable without CPython, which is the precondition for the
  multi-binding future the project already assumes, and for any host that is not a Python
  program.
- The CPython extension is a binding over the public interface rather than the definition
  of the runtime. The one thing it still reaches into is the compiler's producer path —
  the code-object loader (`menai_code_object_from_python_rec` and `ConversionContext`) —
  which is on the same footing as the artefact encoder and is temporary: the compiler port
  deletes it.
- The trust question stops being implicit. Today a compiler bug that emits a wrong operand
  type corrupts memory in-process with nothing said about it; after this ADR there is a
  stated contract, a configuration that discharges it, and a place to point when a host
  asks.
- A kernel embedding becomes a supported configuration with enumerated constraints rather
  than an aspiration, and the properties it needs — no process-global state (ADR-0006),
  per-state memory budget, no threads, no libc I/O, an iterative interpreter with explicit
  frames — are already present rather than to be added.
- The compiler's privilege is bounded and intended to be removed. Under D4 it is trusted
  for safety only because nobody is checking; the checked configuration turns a wrong
  guard into a wrong answer.
- Determinism (ADR-0082) makes the trust claim checkable rather than declarative: a
  version tuple and a digest let a host verify an artefact instead of believing a vendor.

### Negative

- Two runtime configurations must be maintained, and the checked one must be exercised:
  it is a product, so it cannot be allowed to drift into a debug build that aborts or
  leaks references.
- The operand-contract table gains a second consumer with a stronger obligation. An
  opcode's author must now enumerate its memory-safety assumptions, and reviewing that
  enumeration is work that cannot be automated away.
- A serialised form is a parser, and a parser is an attack surface that did not exist
  before. It has to be fuzzed, and fuzzing is a permanent cost rather than a task.
- The compiler's trusted status becomes explicit, which makes it a more attractive target
  and invites the question of how *it* was built. Keeping a second implementation alive
  for differential compilation is a real ongoing cost, and the bootstrap chain is
  Thompson's problem however carefully the digests are pinned.
- The kernel profile constrains future VM work: a feature that needs libc, a thread, a
  growing register file or an abort is now a feature that cannot ship in one of the two
  supported configurations.
- Floating point, which the language treats as a core type, acquires a portability
  question with no comfortable answer in a no-FPU target.

## Related

- [ADR-0082](0082-determinism-is-a-language-property.md) D5 makes bytecode an
  implementation detail of a compiler and a VM, and its open question on whether the
  budget includes compilation is what decides whether a compiler is inside the trusted
  computing base. D7's rule that compilation is a deployment-time activity is what makes
  the default shape of this ADR the cheap one. Its negative consequence — that the
  compiler's correctness becomes the safety property — is the obligation D8 states three
  mitigations for.
- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) is extended, not
  superseded: its decision that release builds omit the checks rests on the compiler being
  the only producer, which is true of one artefact model and not the other, and it names
  the table as what would drive the checks if that changed.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) is what makes a check at the
  point of use equivalent to the static fact the analysis established, and therefore what
  makes D4 an answer to guard sufficiency rather than a second analysis.
- [ADR-0006](0006-no-process-global-mutable-state-in-c-vm.md) is why several VM instances
  can coexist in one host and why per-tenant embedding is possible at all.
- [ADR-0014](0014-pool-allocator-in-c-vm.md) and
  [ADR-0016](0016-reference-counting-with-closure-cycle-collection.md) are what make a
  per-state memory budget and a freestanding allocator feasible.
- [ADR-0034](0034-the-compiler-is-expressible-in-menai.md) is the reason a resident
  compiler is the natural extension shape: a compiler written in the language it compiles
  can run inside the same boundary as the code it produces.
- [ADR-0028](0028-instruction-tracing-by-ordinal.md) is the precedent for promoting a
  representation detail to a contract between implementations once two of them depend on
  it, which is the position the serialised form puts the opcode ABI in.
- [ADR-0040](0040-module-search-path-and-application-libraries.md) makes resolution
  first-match-wins, so a host that pins a module set must do so explicitly; the search path
  is a trust input, not a convenience.

## Open questions

- **What is the floating-point policy for a target with no floating-point unit?** The core
  names no mathematical symbol of the host's, so what remains is what the target supplies
  for the arithmetic: soft-float satisfies determinism and costs performance, and an
  integer-only subset is a language change that ADR-0082 left open for a host that wants
  it.
- **How is the compiler's own artefact produced?** D8 wants differential compilation against
  a second implementation. Whether that is the Python compiler, a second Menai compiler, or
  both, and how the bootstrap chain is pinned, is a decision in its own right.
