# ADR-0082: A result is a function of the program and its version, not of the platform

Date: 2026-12-09
Status: Accepted

## Context

Menai's safety argument rests on purity: a program cannot touch the filesystem, the
network, or any external state, so it needs no sandbox. ADR-0007 records the
consequence that an unused expression can be discarded, and ADR-0049 records the
subtler one that a raise is observable even though it is not a side effect.

Purity establishes that a value is a function of its operands. It does not establish
*which* function. Two hosts can both be pure and disagree, because a pure program is
still allowed to consult the platform it is built and run against. Menai currently does
so in at least six ways, and each becomes an observable difference the moment two hosts
have to agree on a result rather than merely each get *a* result:

- **Unpinned mathematical functions.** `float-exp`, `float-pow`, `float-log*`,
  `float-sin`/`cos`/`tan`, the inverse trigonometric and hyperbolic functions,
  `float-cbrt` and `float-hypot` call the C library's implementation. The C standard
  does not specify their results to the last bit, and glibc, musl, Apple's libm and the
  Windows UCRT do not agree. The extension resolves those symbols from the host C
  library at run time, so even two nodes running the *same* wheel can differ, because
  their C libraries differ. The codebase already knows this and patches it locally: the
  `float-ldexp` opcode declines to consult `errno` because "glibc sets ERANGE for it
  while macOS's libm does not". That workaround is the shape of the problem — a
  divergence noticed at one opcode and fixed there, with nothing preventing the next
  one.
- **Decimal↔binary conversion through the platform.** `string->float` is `strtod`, and
  `float->string` loops `snprintf` at increasing precision until `strtod` round-trips.
  Both are locale-sensitive, and nothing in the VM calls `setlocale`, so the process's
  `LC_NUMERIC` decides whether `"3.14"` parses or whether `"3,14"` does. Both accept a
  wider grammar than the language documents: `strtod` reads `"inf"`, `"nan(...)"` and
  hexadecimal floats. And there are two independent float formatters in the codebase —
  the C one and Python's `str(float)` behind the value's display — which are not
  guaranteed to agree.
- **The build toolchain.** The extension is compiled at `-O3` with clang and `-O2` with
  GCC; no flag pins floating-point contraction and no flag forbids the fast-math
  transformations.
- **The host's Unicode data.** `string-upcase` and `string-downcase` use tables compiled
  into the VM, which is the right choice, but they are frozen at an unstated Unicode
  version and a second implementation built from a current database would disagree on
  recently assigned and special-case mappings.
- **Ambient module resolution.** A program's meaning depends on the module set it
  resolves, and resolution walks a search path composed from an environment variable,
  the source file's directory and the standard library, first match wins. The same
  source can therefore compile to different programs on two hosts.
- **No code identity.** The compiled form is a Python object graph with no serialised
  representation and no version stamp, so there is nothing to commit to, hash, or
  compare between hosts. The prelude and standard library ship inside the compiler
  package, so upgrading Menai changes the meaning of every program that calls them.

The problem is bounded and enumerable rather than diffuse, because an external standard
already fixes most of the arithmetic. IEEE 754 specifies `+`, `-`, `*`, `/` and `sqrt`
exactly, and fixes `floor`, `ceil`, `trunc`, `round`, `fabs`, `copysign`, `fmod`,
`modf`, `frexp` and `ldexp` as exact operations. Those are safe to delegate. What is
*not* fixed is the transcendental set and the conversion between binary and decimal,
and that is a closed list that can be counted and closed off.

Purity also does not give **termination on the same input in the same amount of work**.
A pure computation can still consume unbounded memory or call depth, so whether a
particular program completes is a property of the host's resources. The VM's frame limit
is a compiled-in constant, and worse, it is a *structural* quantity: inlining and the
conversion of a self tail call into a loop change how many frames a program uses, so a
program can be made to raise "call depth exceeded" by a change that is otherwise
unobservable. A bound that optimisation can move is not a specification of anything.

For an AI agent on a single machine none of this is visible, and that is why it has not
mattered. It becomes visible as soon as a second machine has to reproduce a first one's
answer, a third party has to verify a result it did not compute, or a second binding of
the language has to exist — which the project already commits to. The repository has
precedent for promoting a representation detail to a specification obligation when a
second implementation depends on it: ADR-0028 makes the code-object walk order a
contract between the Python compiler and the C VM precisely because two implementations
that drift produce silently wrong results.

The obligation below is settled, and this ADR records it as Accepted. The mechanisms
that satisfy it are decisions of their own and are recorded in their own ADRs; where
one of them answers a question left open here, the question says so.

## Decision

**D1. Determinism is an obligation of the language.** The observable behaviour of a
program — the value it produces, whether it raises, and which error it raises — is a
function of the program text, the module set it resolves, the prelude and standard
library it is compiled against, and a declared language version. Nothing else may be
observable. Not the host C library, not the process locale or environment, not the build
toolchain or its optimisation level, not the host's Unicode data, not the number of
processors or the amount of memory installed.

**D2. Where no external standard fixes a result, Menai supplies the implementation.** An
operation whose result is pinned by a standard that every conforming implementation must
satisfy may delegate to the platform. An operation whose result is not so pinned may
not: the language provides it. The set is closed, and adding to it is a language change,
not an implementation detail.

**D3. A value that crosses a host boundary has one canonical encoding.** A state, a
result, an error, a call payload — anything a host may hand to, or receive from, another
host — is encoded in a specified form. A display format is not an encoding and may not
be used as one.

**D4. Resource exhaustion is part of the semantics.** An execution carries a budget
whose consumption is a deterministic function of the program and its inputs, and
exhausting it is a defined outcome rather than a host event. A limit that can change
what a program does is declared and versioned, not compiled in.

**D5. Code identity is the source, sealed and versioned.** A program's meaning is pinned
to a declared language version and to a sealed bundle: the program text together with
every module it resolves, vendored into the bundle and addressed by one hash, so that the
artefact is self-contained and its identity is that hash. Compilation resolves nothing
outside the bundle. Bytecode is an implementation detail of a compiler and a VM: its
encoding, its opcode numbering and its guard placement may change between builds without
changing what any program means. What may not drift is the mapping from source to
behaviour, which is what the language version pins.

**D6. A resource bound may only be expressed in a currency the compiler cannot change.**
An optimisation may not change whether a program raises. A bound stated in a structural
quantity — call depth, block count, node count — is violated by any pass that alters the
structure, so a bound that is part of the semantics must be stated in executed
instructions, allocated bytes or a comparable currency that is invariant under
translation.

**D7. Compilation is a deployment-time activity.** A bundle is compiled when it is
deployed, not when a call is evaluated, and no execution budget spans the compilation. A
program cannot observe how long its own compilation took, so a compiler or a VM may be
made faster or cleverer without a language change. The boundary is the request: a bound
that expires during compilation would convert a deterministic outcome into a host event,
and two nodes with compilers of different speeds would disagree about the same bundle.
That is why the deployment cost is metered separately, and why the execution budget is
stated over execution alone.

## Alternatives considered

### Determinism "in practice": pin a build for every node

Require each node to run the same wheel, or the same container image, and treat the
platform as fixed. This is how most deployments would start, and it is genuinely
cheaper. Rejected because it does not deliver the property it appears to: the release
matrix spans four platform families, and the C library is resolved from the host at run
time, so one wheel is not one mathematical implementation. It also makes a third party
unable to verify a result without reproducing a binary artefact byte for byte, which
forecloses independent clients and bindings.

### Remove `float` from the language, or from a deterministic subset

The cheapest correct answer for the arithmetic: integers are already exact and
unbounded, so a language without floats has no unpinned operation left. Rejected as the
language-wide rule because floats carry real use in the standard library — the image
codecs, colour conversion, the `complex` module — and demoting them would need a second
tier of the type system that every host then has to understand. It remains available for
a host that wants it, and D2 leaves the door open by treating the transcendental set as
a closed list that a host may narrow.

### Require a specific C library by fiat

Declare that results are those of one named implementation, at one version. Rejected
because it moves the specification out of the language and into whichever artefact
happens to be present, and because it makes every value depend on a package version the
host did not choose. Vendoring an implementation *inside* the VM is a legitimate
mechanism for satisfying D2 — it is the pinning of the result to the platform's
implementation, rather than to a vendored one, that is rejected.

### Make the compiled artefact the only unit of meaning

Commit bytecode, hash it, and let the hash define the program. Rejected as a substitute
for D5 rather than a complement to it: bytecode is not self-interpreting, so a hash
still does not tell a host what `float-sin` computes. The artefact has to be pinned *and*
the operation it names has to be specified.

### State the requirement in contributor guidance only

Record it as a convention in the project's own documentation. Rejected because the
constraint has to outlive that documentation, and because it is checkable rather than
stylistic: an opcode that calls an unpinned function, a build flag that permits
contraction, and a pass that shifts a structural bound are each violations that a
reviewer or a test can catch.

## Consequences

### Positive

- The property is stated once, in one place, and each violation is local and
  enumerable: an opcode that delegates an unpinned operation, a build flag, a locale
  dependency, a structural bound, an unversioned artefact.
- Independent implementations of the same language become possible, which is the
  precondition for the multi-binding future the project already assumes, and for any host
  that has to verify another's result rather than trust it.
- Replay, state verification by a client that does not re-execute, and reproducible
  fault proofs all follow from the same rules, so they are not separate engineering.
- Stating D6 retires a class of latent bug in the compiler: a bound that a pass can move
  is a semantic change disguised as an optimisation, and there is currently one.

### Negative

- Software implementations of the transcendental functions are slower and larger than
  the platform's, and their results differ from it in the last place. Some existing test
  expectations will move, as may the standard library's codecs where they use floats.
- Decimal conversion has to be specified and implemented rather than inherited, and the
  two existing formatters have to be unified into one.
- Naming a Unicode version makes the case tables part of the language artefact, to be
  regenerated deliberately rather than picked up with the toolchain.
- Metering becomes a language feature with a currency, a price table and its own version,
  rather than a host policy the host may vary.
- Pinning the compiler's output costs some freedom: a pass whose benefit depends on a
  quantity that is also a bound cannot be justified by "it is unobservable" alone.
- **The compiler's correctness becomes the safety property.** With D5's sealed source as
  the artefact, the compiler is the only producer of executable code, so a type analysis
  that is unsound produces a program that reads a value as the wrong type. The alternative
  is a checkable artefact: a verifier that re-derives every fact, which costs roughly 13%
  more instructions on the standard library corpus. That price is not paid here, and the
  obligation it would have discharged is stated instead as an implementation duty.

## Related

- [ADR-0006](0006-no-process-global-mutable-state-in-c-vm.md) records that no part of
  the VM's state may be process-global. This ADR is the same principle one level up: no
  part of a *value* may be a property of the process.
- [ADR-0080](0080-cache-keys-derive-from-data.md) records that emitted code must be a
  function of its input. That is the compiler-level statement of determinism; this is
  the language-level one.
- [ADR-0049](0049-hoisting-must-not-introduce-a-raise.md) establishes that a raise is
  observable. This ADR extends observability to *which* value and *which* error, and
  identifies the frame limit as a bound that currently violates ADR-0049's spirit by
  letting an optimisation change whether a program raises.
- [ADR-0028](0028-instruction-tracing-by-ordinal.md) is the precedent for promoting a
  representation detail to a contract between implementations once two of them depend on
  it.
- [ADR-0083](0083-a-type-check-executes-where-its-read-does.md) fixes where a type check
  may fire, which is what makes guard placement an implementation detail under D5 rather
  than part of a program's meaning.
- [ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) makes the type
  signature table the specification the VM's debug-mode checks implement, which is how the
  compiler's type analysis gets an oracle without a second source of truth.
- [ADR-0004](0004-strict-numeric-typing.md) fixes the numeric types. This ADR fixes what
  their operations compute.

## Open questions

Each of these is a decision in its own right, and none is settled here.

- **What is the currency of the budget, and what does an instruction cost?** A count of
  executed instructions is invariant under the compiler, which D6 requires, but several
  opcodes do work that varies with operand size — arbitrary-precision multiplication is
  schoolbook, and one `integer*` of two large operands is asymptotically more expensive
  than one addition. A constant price per opcode would undercharge by orders of
  magnitude, so the price has to be a function of operand magnitude for an enumerated set
  of opcodes. Which set, and what function?
- **How is memory charged?** Allocation is centralised in the pool allocator, so it can
  be metered, but a value's lifetime is decided by reference counting and by the in-place
  update optimisation, so a charge at allocation and a refund at free are both observable
  only in aggregate. Does a budget count live bytes, total bytes allocated, or peak?
- **Does the budget include compilation?** If a program's source is the unit of meaning,
  compiling it is part of executing it, and the front end is unbounded. If bytecode is
  the unit, compilation happens once and its cost is not consensus. The answer decides
  whether the compiler is inside the trusted computing base.
- **How are the transcendentals specified?** To the last bit by a named algorithm, or to
  a documented error bound? The first is verifiable and expensive to write; the second is
  cheap but admits disagreement unless the bound is met exactly, which is a stronger
  requirement than it sounds.
  *Answered by [ADR-0093](0093-the-transcendentals-are-the-languages-own.md): a stated
  error bound per operation, met by construction.*
- **Which decimal conversion algorithm, and is the output the shortest round-tripping
  form?** The current implementation asks the platform, which is what D2 forbids. The
  replacement has to be named, and its exponent format and rounding fixed.
  *Answered: the VM converts in both directions itself — shortest round-trip out, exact
  rounding in, Python's `repr` layout and grammar.*
- **What is the canonical value encoding?** It must cover arbitrary-precision integers,
  a single NaN pattern, signed zero, key order for maps, insertion order for sets, and
  nominal struct and enum identity — a struct's type is a run-time tag, so either the
  encoding carries it or a host cannot validate state it did not produce.
- **What is a program's identity?** A hash of its source, of its resolved module set, of
  its bytecode, or of all three, and which versions are part of the identity?
- **Is the frame limit a language feature at all, or a metered resource?** Under D6 it
  cannot stay a compiled-in constant, because inlining moves it. Either call depth becomes
  a metered resource charged per frame, or the language guarantees unbounded depth for
  tail calls only and says so.
