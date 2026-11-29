# ADR-0074: Complex numbers are a standard library capability, not a language type

Date: 2026-11-29  
Status: Accepted

## Context

Menai places a feature at one of three levels, and where it sits is a cost decision:

- the **VM core** — a native value type with dedicated opcodes, which costs a value
  representation, allocation, hashing, equality, collection, bridge conversion, an opcode
  per operation, and an arm in every analysis that switches on value type;
- the **prelude** — always-visible Menai bindings recompiled into every program;
- the **standard library** — capability and operation modules a program imports.

A feature earns a place in the core by being either a fixed, published specification
implemented once for the whole language (hashing, CRC-32) or a hot kernel that the
language's own arithmetic would make disproportionately slow. Being useful is not a
criterion; being *unrepresentable at a lower level* is the criterion.

Complex numbers have occupied the core without meeting either test.

**The specification is not Menai's.** Parsing and formatting are defined by Python's
`complex()` constructor, `str(complex)`, and `cmath`. The behaviour is therefore specified
three times — in the VM's string parser, in the VM's formatter, and again in the constant
folder — and all three must agree with each other and with another language. Menai's own
design contributes nothing to the definition; it only inherits it.

**Nothing measures it.** The benchmark corpus contains no case that uses a complex number,
so the performance argument that would justify a native implementation has never been
tested. The portable math layer in the VM exists for a portability reason (a standard header
missing on one toolchain), not a performance one.

**Nothing in the standard library uses it.** The two functions commonly assumed to depend on
it do not. `number->string` has no caller in the standard library. `string->number` has
exactly one, in the JSON decoder, which has no complex numbers. Their complex branches are
untested dead weight, not dependencies.

The obvious move is to demote it. That forces a question the three levels do not answer
neatly, because **the literal syntax is the one thing that cannot follow the type out of the
language**. Struct types are resolved lexically: the desugarer resolves a type by looking in
its own scope stack, and it runs before the prelude is wrapped around the program and before
any import is bound. A type declared in a module is import-scoped and, worse, alpha-renamed
per import by the resolver. So a literal can only name a type that is unconditionally in
scope, which means the prelude.

That gives two coherent options and one incoherent one. Keep the type in the prelude and keep
the literal, at the price of a prelude-declared struct — introducing a type-identity problem,
because nominal identity compares a per-compilation integer tag and the prelude is analysed
and cached separately from the program. Or move the type to the standard library and give up
the literal. What does not work is a module type plus a literal, unless the compiler reserves
the name `complex` and requires a program to bind that exact name before `3+4j` resolves —
a reserved word doing double duty as a required import binding, which is worse than either
clean option.

## Decision

Complex numbers are a standard library capability, not a language type.

The core keeps no complex support: no native value, no opcodes, no C math layer, no
constant-folder mirror, no bridge conversion, and no entry in the type signature table or the
type analyses. The prelude keeps no complex functions, so nothing about complex is in scope
in a program that has not asked for it.

Instead the standard library provides a capability module named `complex`, shaped as
[ADR-0041](0041-standard-library-module-taxonomy.md) prescribes for a capability: it exports
its struct type under the type name and its operations under bare names, with the module name
supplying the capability, so that `(:: complex add a b)` reads as what it is. The type is a
two-field struct of floats, which makes hashing, equality, set and dict membership and
pattern destructuring `(: complex re im)` fall out of the existing struct rules rather than
needing support of their own.

**There is no complex literal.** `3+4j` is a lexical error. A program constructs a complex
value by calling the type: `((:: complex complex) 3.0 4.0)`, or by aliasing it to a local name
first, which is the ordinary idiom for an imported type. The literal is lost because it
cannot name an import-scoped type, and reinstating it would require a language change
reserving the name, which this ADR declines to make.

**The numeric types are `integer` and `float`.** `number->string` and `string->number` handle
those two only; a complex value is a struct, so formatting one is the module's `to-string` and
parsing one is the module's `from-string`.

[ADR-0004](0004-strict-numeric-typing.md)'s decision is unchanged: there is no implicit
coercion between the numeric types, and every arithmetic operator is type-specific. That ADR
enumerated three numeric types and now enumerates two; its reasoning is untouched, and this
ADR is the authority for the enumeration.

## Alternatives considered

### Keep the native type in the core

Rejected on the placement test: the specification is another language's, the feature is
unbenchmarked, and the standard library has no user for it. A native value type is the most
expensive home the language has, and its cost is paid by every program, every embedding and
every future binding — not only by programs that use complex numbers.

### Demote to the prelude, keeping the literal

This preserves every name and the whole public surface, and is the shape a "move it out of
the core" refactor naturally takes. Rejected because it buys nothing at the level that
matters: the same names would remain unconditionally in scope, so programs that never use
complex would still pay to have it available. It also forces a prelude-declared struct type,
which collides with program-declared types because type identity is a tag allocated by
whichever analyser declared the type and the prelude is analysed and cached separately from
the program. Fixing that is new machinery, added to a feature being demoted for being
machinery.

### A language-level reserved name for the constructor

Keep the module, and have the compiler accept `3+4j` by lowering it to a call of a
compiler-known name that a program must bind to the module's type. Rejected: a program that
writes a complex literal but fails to bind the name in exactly the right way gets an
unbound-variable error from a form that looks like a numeric literal, and a user binding of
the same name would capture it. Both are the shadowing hazards that
[ADR-0062](0062-name-resolution-respects-lexical-shadowing.md) exists to prevent, with the
compiler on the wrong side of them.

### Delete complex support altogether

Defensible, and considered. Rejected because complex arithmetic is a plausible task for a
computational language — spectral analysis, polynomial roots, rotation geometry — and the
awkward parts (branch cuts, `atan2` conventions, signed zeros) are worth specifying once,
correctly, in Menai rather than leaving each program to re-derive them. The cost of keeping it
as a library is a module and its tests; the cost of the core implementation was a value type
and three implementations of a foreign grammar. Only the second is what this ADR removes.

### Keep the operations but drop the transcendental functions

Rejected: the transcendental operations are the part that is genuinely awkward to write by
hand, and they are also the part whose behaviour is imported from another language's library.
Keeping them preserves most of the specification burden for the least defensible slice.

## Consequences

### Positive

- The VM loses a value type, and with it an arm in every place that dispatches on value type:
  allocation, finalization, hashing, equality, collection, the bridge, and the type-name
  table. Those dispatch points are where a missed case faults far from its cause.
- The compiler loses a block of opcodes, a mirror of the entire complex arithmetic in the
  constant folder, and entries in the type signature table and in both CFG type analyses.
- Three implementations of Python's grammar become one Menai implementation, in a module,
  specified by Menai tests of its own.
- Nothing about complex is in scope unless a program imports it. Programs that do not use
  complex pay nothing, which is the whole point of moving it down a level.
- The value a program holds is an ordinary struct, so its rendering and its conversion to a
  host value are the same as any other struct's — the representation is visible and honest
  rather than special-cased in the value layer.
- The complex tests stop being scattered across the general arithmetic, formatting and
  conversion suites and become one test suite beside the module, which is where a
  specification belongs.

### Negative

- **`3+4j` is gone.** This is the significant cost. Complex construction becomes a call, and
  arithmetic written against structs is noisier than infix-looking literals. Programs that
  build many complex constants will read worse.
- Any program or host that used complex numbers changes: the function names, the literal, the
  types accepted by `number->string` and `string->number`, and the representation of the
  value itself (a struct, not a number).
- The numeric tower no longer includes complex, so a program cannot treat complex as one of
  the language's numbers. `number?`-style reasoning, if it is ever added, must decide what it
  covers.
- The standard library acquires a module whose capability is arithmetic rather than a
  format or a container, so it is the first capability module that is not about
  serialisation. Its naming is therefore precedent-setting, and should be reviewed as such.
- A program that needs complex numbers must import a module, so a capability that was
  previously invisible is now a visible dependency.

## Open questions

### Is a complex literal worth a reserved name?

Not settled. If the loss of `3+4j` proves costly in practice, the design would be to reserve
the token as syntax and define the type it denotes as part of the language — which returns
the type to the prelude and reopens the question this ADR closes. That should be decided on
evidence of use, not in advance.

### Should the module provide a conjugate or polar-form operations?

Not settled. Neither exists in the language today, and neither is needed by the operations
that do. Adding them is a routine module change under
[ADR-0041](0041-standard-library-module-taxonomy.md) and needs no ADR of its own.
