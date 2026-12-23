# ADR-0093: The transcendentals are the language's own, to a stated bound

Date: 2026-12-23
Status: Proposed

## Context

ADR-0082 D2 forbids delegating an operation whose result no external standard pins,
and names the closed list of them: the transcendentals and the conversion between
binary and decimal. The decimal conversion is done — the VM implements it and
`float->string`/`string->float` agree with a second implementation bit for bit — and
what remains is the transcendental set: `exp`, `exp2`, `expm1`, `log`, `log2`,
`log10`, `log1p`, `pow`, `sin`, `cos`, `tan`, `asin`, `acos`, `atan`, `atan2`, `sinh`,
`cosh`, `tanh`, `hypot` and `cbrt`, whose opcode bodies call the host's `math.h`.

The consequence is that a Menai program's result depends on which C library the host
happens to link: glibc, musl, Apple's libm and the MSVC runtime disagree in the last
bits of these functions, and some disagree by more than a bit. libm is also the only
dependency the freestanding build still carries.

ADR-0082 left the mechanism open, in its own words: "How are the transcendentals
specified? To the last bit by a named algorithm, or to a documented error bound? The
first is verifiable and expensive to write; the second is cheap but admits
disagreement unless the bound is met exactly, which is a stronger requirement than it
sounds." This ADR answers that question. It supersedes nothing: ADR-0082's decisions
stand, and this one is a mechanism that satisfies D2 rather than a replacement for it.

## Decision

**D1. Each transcendental is implemented in the VM.** No transcendental delegates to
the host's math library. The operations IEEE 754 pins — the arithmetic, `sqrt`, and
`floor`, `ceil`, `trunc`, `round`, `fabs`, `copysign`, `fmod`, `modf`, `frexp`,
`ldexp` — remain delegated to the platform, as ADR-0082 D2 allows; they are exact, so
every conforming implementation agrees on them.

**D2. The specification is a stated error bound per operation, and the bound is met
exactly.** The language does not promise a correctly rounded result. It promises that
for every input the result is the one this implementation produces in this language
version, and that it differs from the exact value by no more than the bound named for
that operation. A bound slightly larger than half an ulp is accepted in exchange for a
construction whose bound can be argued rather than sampled; a bound that holds for
most inputs is not accepted at all.

**D3. The bound is met by construction.** Each operation is built so that its error
before final rounding is bounded below the last bit, from IEEE-exact operations in a
fixed evaluation order: argument reduction with exact multi-part constants, a
fixed-coefficient approximation over the reduced interval, and exact reconstruction.
The tests confirm the bound; they are not what makes it true.

**D4. The arithmetic is not the compiler's to change.** No operation may be contracted
into a fused multiply-add, and no implementation may depend on whether the target has
one: the build matrix spans targets with hardware FMA and targets without. Contraction
is disabled for the translation units that implement these operations, and the build
checks that it stayed disabled.

**D5. The special cases are part of the definition.** NaN, signed zero, the
infinities, overflow to infinity, underflow to zero and the sign of a zero result are
specified per operation rather than inherited, because they are part of the result
and not incidental to it. Inputs the language already refuses — `float-log` of a
negative number, `float-asin` outside its domain — still raise.

**D6. Derived operations are defined from the pinned set.** Where an operation is a
composition — `logn(a, b)` as `log(a) / log(b)`, `hypot` as a scaled `sqrt(a² + b²)`,
`cbrt` by Newton's method from a seed, the complex functions the standard library
builds on the float operations — it is specified in those terms and its bound follows,
rather than being implemented a second way.

**D7. Each bound is recorded in the language's documentation.** A caller that needs
to know how accurate an operation is can read it, and a change to a bound is a change
to the language version.

## Alternatives considered

**Correct rounding — half an ulp — for every operation.** The stronger promise, and
what a numerics library aims at. But correctly rounding `exp`, `log` and `pow` is the
table-maker's dilemma: it needs high-precision intermediates or a proof per function,
and the cost falls on every host for a property a program cannot observe except in the
last bit. It remains available later, function by function, without changing this
contract: a language version may tighten a bound.

**Implement them in Menai**, in the prelude or the standard library. Attractive for
purity — the algorithm would be the language's own, visible and portable with no C at
all — and `float-frexp`, `float-ldexp` and the byte conversions make the bit-level
work expressible. Rejected on performance: the operations run in the bytecode
interpreter, where a double-precision `exp` would be orders of magnitude slower than
the host's, and `float-exp` sits on the path of the standard library's numeric and
image code.

**Pin the platform** — declare that results are those of glibc at a named version.
Rejected in ADR-0082: it moves the specification out of the language and into
whichever artefact is present.

**Narrow the set** — drop the transcendentals, or move them to a standard library
module a host may leave out. ADR-0082 D2 lets a host narrow the closed list, and a
host that wants a smaller trusted core may still do so. As the language-wide answer it
removes a capability the standard library depends on.

## Consequences

### Positive

- A float result is a function of the program and the language version, not of the
  host's math library, so two hosts agree on the last bit.
- The freestanding build stops depending on libm's transcendentals. The exact
  operations it still names — `floor`, `frexp`, `fmod` and their like — are a separate,
  smaller question: they are pinned by IEEE 754, and replacing them is bit
  manipulation rather than approximation.
- The AI-facing reference stops naming the host library as the authority for a
  result.

### Negative

- More C in the VM to write, review and test, and a bound to keep true for each
  operation as it is touched.
- Results change for some inputs relative to today's host-library answers. A program
  that depended on the last bits of one platform's libm will see different values on
  every platform; the language version is the record of that change.
- The promise is a bound, not correct rounding. A caller that needs the nearest double
  must compute at higher precision itself.
- Forbidding contraction gives up a little speed on targets that have a fused
  multiply-add. That is the price of the same bits everywhere.
