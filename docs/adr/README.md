# Architecture Decision Records (ADRs)

This directory contains ADRs for the Menai project. Each ADR records a significant
architectural or design decision: the context, the decision, the alternatives that
were considered, and the consequences.

## Relationship to other documents

- **AGENTS.md** — the root file, and the `AGENTS.md` files under `src/`, contain
  short summaries of each decision as guardrails for contributors. The summaries
  are split by area so that only the relevant ones are loaded when working in a
  directory, and each links to the full ADR here. The link is one-way: the
  guidance quotes the ADR, never the reverse.
- **blueprint.md** — captures the project's purpose and core principles. ADRs
  record specific decisions that follow from those principles.
- **CONTRIBUTING.md** — points contributors here for design context before
  proposing changes.

## How to write an ADR

Use the next available four-digit number. Copy the structure of an existing ADR:

```markdown
# ADR-NNNN: Title

Date: YYYY-MM-DD  
Status: Accepted

## Context

What problem were we solving? What forces were at play? This should be grounded in how
we want the architecture to be, not in the specifics of how the codebase used to be.

## Decision

What did we decide?

## Alternatives considered

What else was on the table, and why did we reject it?

## Consequences

### Positive

What benefits does this decision bring?

### Negative

What costs, risks, or constraints does this decision impose?
```

### Status values

- **Proposed** — decision is under discussion, not yet final.
- **Accepted** — decision is final and implemented (or being implemented).
- **Superseded by ADR-XXXX** — replaced by a later decision.
- **Deprecated** — no longer relevant, but not superseded by a specific ADR.

### Principles

- An ADR records **context, alternatives, and reasoning** — the things that are
  not in the code. Do not reproduce implementation details that can be read from
  the source.
- An ADR must be **self-contained**. It may cite another ADR, the source, or an
  external specification, but never an `AGENTS.md` file or any other document
  that is expected to change: the ADR outlives them. If a rule needs to be
  restated in guidance, restate it there and link to the ADR, rather than
  pointing the ADR at the guidance.
- An ADR is written when the decision is **settled**, not while it is still under
  discussion. Use a working document for proposals, then create the ADR once the
  approach is confirmed.
- Once accepted, an ADR is not updated to reflect implementation details. If the
  decision itself changes, write a new ADR that supersedes the old one.

## Index

| Number | Title | Status |
|--------|-------|--------|
| [0001](0001-no-cond-form.md) | No `cond` form | Accepted |
| [0002](0002-symbols-not-strings.md) | Symbols are not strings | Accepted |
| [0003](0003-proper-lists-only.md) | Proper lists only | Superseded by ADR-0017 |
| [0004](0004-strict-numeric-typing.md) | Strict numeric typing | Accepted |
| [0005](0005-ir-tree-immutability.md) | IR tree immutability — passes return new trees | Accepted |
| [0006](0006-no-process-global-mutable-state-in-c-vm.md) | No process-global mutable state in the C VM | Accepted |
| [0007](0007-dead-code-elimination-always-safe.md) | Dead code elimination is always safe | Accepted |
| [0008](0008-letrec-is-genuine-mutual-recursion.md) | `letrec` reaching the IR builder is always genuine mutual recursion | Accepted |
| [0009](0009-prelude-and-builtin-registry-consistency.md) | Prelude and builtin registry must stay consistent | Superseded by ADR-0026 |
| [0010](0010-register-based-vm-instead-of-stack-based-vm.md) | Register-based VM instead of stack-based VM | Accepted |
| [0011](0011-s-expression-syntax.md) | S-expression syntax | Accepted |
| [0012](0012-distinct-none-type-for-absence.md) | Distinct `#none` type for absence | Accepted |
| [0013](0013-two-intermediate-representations.md) | Two intermediate representations — IR tree and SSA CFG | Accepted |
| [0014](0014-pool-allocator-in-c-vm.md) | Pool allocator in the C VM | Accepted |
| [0015](0015-desugar-to-small-core.md) | Desugar to a small core before IR | Superseded by ADR-0054 |
| [0016](0016-reference-counting-with-closure-cycle-collection.md) | Reference counting with closure cycle collection in the C VM | Accepted |
| [0017](0017-cons-cell-internal-representation.md) | Cons-cell internal representation for lists | Accepted |
| [0018](0018-vector-type.md) | Vector type | Accepted |
| [0019](0019-slice-out-of-bounds-raises-error.md) | Slice operations raise errors on out-of-bounds indices | Accepted |
| [0020](0020-cfg-pass-scope-contracts.md) | CFG pass scope contracts — per-function and whole-program | Accepted |
| [0021](0021-interprocedural-type-analysis.md) | Interprocedural flow-based type analysis | Superseded by ADR-0027 |
| [0022](0022-no-runtime-globals.md) | No runtime globals | Accepted |
| [0023](0023-second-class-module-namespaces.md) | Second-class module namespaces | Accepted |
| [0024](0024-hash-primitives-in-c-vm.md) | Hash primitives are native VM operations | Accepted |
| [0025](0025-crc32-primitive-in-c-vm.md) | CRC-32 is a native VM operation | Accepted |
| [0026](0026-single-builtin-table.md) | A single table describes each opcode-backed builtin | Accepted |
| [0027](0027-recursion-cycle-parameter-grounding.md) | Recursion-cycle parameter grounding in the interprocedural type analysis | Accepted |
| [0028](0028-instruction-tracing-by-ordinal.md) | Instruction tracing keyed by walk-order ordinals | Accepted |
| [0029](0029-predicate-fold-locally-proven-only.md) | Type-predicate folding is restricted to locally-proven arguments | Superseded by ADR-0036 |
| [0030](0030-exception-blocks-emitted-last.md) | Exception blocks are laid out after the normal path | Accepted |
| [0031](0031-inliner-does-not-inline-recursive-calls.md) | The IR inliner does not inline recursive or mutually-recursive calls | Superseded by ADR-0059 |
| [0032](0032-single-binding-tail-recursive-letrecs-become-loops.md) | Single-binding tail-recursive letrecs are converted to loops before inlining | Accepted |
| [0033](0033-cfg-is-an-immutable-value.md) | The CFG is an immutable value | Accepted |
| [0034](0034-the-compiler-is-expressible-in-menai.md) | The compiler is expressible in Menai | Accepted |
| [0035](0035-function-provenance-must-follow-containers.md) | Function provenance must follow containers | Accepted |
| [0036](0036-predicate-fold-may-consume-interprocedural-facts.md) | Type-predicate folding may consume interprocedural facts | Accepted |
| [0037](0037-collection-access-verbs.md) | Element access verbs — `-nth`, `-get`, `-with`, and `-without` | Superseded by ADR-0072 |
| [0038](0038-standard-library-packaging-and-location.md) | Standard library packaging and location | Accepted |
| [0039](0039-standard-library-module-naming.md) | Standard library module naming | Superseded by ADR-0041 |
| [0040](0040-module-search-path-and-application-libraries.md) | Module search path and application libraries | Accepted |
| [0041](0041-standard-library-module-taxonomy.md) | Standard library module taxonomy | Accepted |
| [0042](0042-regular-expression-matching.md) | Regular-expression matching — the `regexp` capability module | Superseded by ADR-0052 |
| [0043](0043-enum-type.md) | Enum type | Accepted |
| [0044](0044-type-pattern-heads-are-syntactically-distinct.md) | Type pattern heads are syntactically distinct | Accepted |
| [0045](0045-desugared-match-size-is-bounded.md) | A match's desugared form is bounded | Accepted |
| [0046](0046-docx-codec-ooxml-capture-layer.md) | DOCX codec — the OOXML capture layer | Accepted |
| [0047](0047-pptx-codec-ooxml-capture-layer.md) | PPTX codec — the OOXML capture layer | Accepted |
| [0048](0048-vm-errors-carry-structured-diagnostic-context.md) | VM errors carry structured diagnostic context | Accepted |
| [0049](0049-hoisting-must-not-introduce-a-raise.md) | Hoisting must not introduce a raise on a path that did not have one | Superseded by [0083](0083-a-type-check-executes-where-its-read-does.md) |
| [0050](0050-xlsx-codec-ooxml-capture-layer.md) | XLSX codec — the OOXML capture layer | Accepted |
| [0051](0051-menai-source-formatting-style.md) | Menai source formatting style | Accepted |
| [0052](0052-regular-expression-captures.md) | Regular-expression captures | Accepted |
| [0053](0053-paren-diagnostics-locate-the-line-to-change.md) | Paren diagnostics locate the line to change, not the symptom | Accepted |
| [0054](0054-let-is-the-only-binding-form.md) | `let` is the only binding form | Accepted |
| [0055](0055-html-codec-capture-layer.md) | HTML codec — the tag capture layer | Accepted |
| [0056](0056-integer-gcd-lcm-are-native-vm-operations.md) | Integer gcd and lcm are native VM operations | Accepted |
| [0057](0057-typed-destructuring-patterns.md) | Typed destructuring patterns | Accepted |
| [0058](0058-parameter-callee-sets.md) | Function-valued parameters resolve to their callee may-sets | Accepted |
| [0059](0059-inliner-guards-are-intrinsic-to-the-lambda.md) | The inliner's guards are intrinsic to the lambda | Superseded by ADR-0078 |
| [0060](0060-immediate-values-in-tagged-words.md) | Values that fit in a word are immediates, not heap objects | Accepted |
| [0061](0061-type-signature-table-is-the-builtin-contract.md) | The type-signature table is the builtins' operand and result contract | Superseded by [0084](0084-the-signature-table-describes-what-the-vm-checks.md) |
| [0062](0062-name-resolution-respects-lexical-shadowing.md) | Name-based lowering and validation must respect lexical shadowing | Accepted |
| [0063](0063-in-place-update-of-uniquely-owned-collections.md) | Uniquely-owned collection values are updated in place | Accepted |
| [0064](0064-bytes-update-in-place.md) | Byte-string updates are done in place under ADR-0063's conditions | Accepted |
| [0065](0065-string-append-in-place.md) | A string append is done in place under ADR-0063's conditions | Accepted |
| [0066](0066-string-slices-and-trims-are-views.md) | String slices and trims are views into their source | Accepted |
| [0067](0067-string-index-any-character-set-search.md) | Character-set search is a native VM operation | Accepted |
| [0068](0068-benchmark-reference-implementations.md) | Benchmark suites may time a non-Menai reference implementation | Accepted |
| [0069](0069-loop-parameters-carry-callee-identity.md) | A loop parameter carries callee identity when it cannot be rebound | Accepted |
| [0070](0070-accessor-on-a-container-literal-folds.md) | An accessor applied to a container literal folds | Accepted |
| [0071](0071-phi-chain-collapse-must-bypass-its-block.md) | A phi chain is collapsed only through a bypassed block, never through a loop-carried phi | Accepted |
| [0072](0072-bytes-element-access-verbs.md) | Bytes element access uses `-nth` and `-with` | Superseded by ADR-0073 |
| [0073](0073-uniform-element-access-verbs.md) | Uniform element-access verbs across every container | Accepted |
| [0074](0074-complex-is-a-standard-library-capability.md) | Complex numbers are a standard library capability, not a language type | Accepted |
| [0075](0075-a-copy-and-a-move-are-different-operations.md) | A copy and a move are different operations | Accepted |
| [0076](0076-move-transfers-a-value.md) | MOVE transfers a value out of its source slot | Accepted |
| [0077](0077-vector-growth-in-place.md) | A vector grows in place, and `vector-fill` is an opcode | Accepted |
| [0078](0078-inliner-recursion-guard-is-the-sibling-capture-rule.md) | The inliner's recursion guard is the sibling-capture rule | Accepted |
| [0079](0079-n-ary-concatenation-folds-right-associated.md) | An n-ary concatenation folds right-associated | Accepted |
| [0080](0080-cache-keys-derive-from-data.md) | A compiler cache key is derived from data, never from `id()` | Accepted |
| [0081](0081-element-accessor-distributes-through-a-phi.md) | An element accessor distributes through a phi over container literals | Accepted |
| [0082](0082-determinism-is-a-language-property.md) | A result is a function of the program and its version, not of the platform | Accepted |
| [0083](0083-a-type-check-executes-where-its-read-does.md) | A type check executes exactly where its read does | Accepted |
| [0084](0084-the-signature-table-describes-what-the-vm-checks.md) | The signature table describes what the VM checks | Accepted |
| [0085](0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md) | An inlined argument is evaluated where the call evaluated it | Accepted |
| [0086](0086-a-loop-invariant-read-moves-with-the-guard-on-its-result.md) | A loop-invariant read moves with the guard on its result | Accepted, supersedes ADR-0085 in part |
| [0087](0087-datetime-is-a-standard-library-capability.md) | Date and time are a standard library capability, and an operation names its subject | Proposed |
| [0088](0088-type-facts-carry-unions-and-container-elements.md) | A type fact carries a union and its container's elements | Accepted |
| [0089](0089-a-guard-is-suppressed-only-under-dominance.md) | A guard is suppressed only where dominance proves it redundant | Accepted |
| [0090](0090-a-schedule-is-derived-from-the-program.md) | A schedule over compiler objects is derived from the program, never from `id()` | Accepted |
| [0091](0091-the-vm-is-the-embedding-boundary.md) | The VM is the embedding boundary, and bytecode is trusted by provenance | Proposed |
| [0092](0092-the-compiled-artefact-format.md) | A compiled artefact is a canonical, versioned encoding | Proposed |
| [0093](0093-the-transcendentals-are-the-languages-own.md) | The transcendentals are the language's own, to a stated bound | Proposed |
| [0093](0093-the-transcendentals-are-the-languages-own.md) | The transcendentals are the language's own, to a stated bound | Proposed |
