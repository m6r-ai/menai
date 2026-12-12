# AGENTS.md - Menai standard library

Guardrails for the `.menai` modules in `src/menai/stdlib/`. These are package data of the
`menai` package, so they ship in the wheel and are located through `importlib.resources`; a
new module is picked up by the `stdlib/*.menai` package-data glob with no registration step.

The root [`AGENTS.md`](../../../AGENTS.md) covers how to work in the repository, and
[`../AGENTS.md`](../AGENTS.md) covers the compiler that compiles these modules.

## A check that must raise cannot be a dead binding

Dead binding elimination removes a `let` binding whose variable is never used, and it takes the
binding's whole value expression with it. A raise is no exemption: `(let ((x (error "bad"))) 7)`
evaluates to `7` and nothing is raised. A validation written as a binding that is never read back
is therefore silently a no-op, and the suite covering it still passes, because the code it
guards was never reached.

Perform the check where its result is consumed: as an `if` condition, as an operand of `and`, or
in tail position. `(and (validate ...) (build ...))` is the idiom, which is why `base64-decode`
writes `(and (validate-padding-position text n) (list->bytes ...))` rather than binding the
validation's result.

## Module header comments

A `.menai` module opens with a single comment block, then the code. The block carries what
applies to the module as a whole: a one-line summary, any framing, the shape of the values the
module produces or consumes, and any module-wide constraints (supported inputs, what raises).
Keep it to things a caller or maintainer needs and cannot read directly off the code.

The contract for each export belongs next to the export, as a comment immediately above its
binding, not in the top block. Documenting an export in two places invites the two copies to
disagree. When a module exports data with no enclosing lambda (a table, a constant), comment
each exported binding individually.

The result looks like this:

```menai
; module-name — one-line summary.
;
; Module-wide framing: what it is, the shape of the values it works with, and
; any constraints.

(let
  ((helper ...)

   ; What this export does, its arguments, and what it raises.
   (exported-thing
    (lambda ...)))

  (export exported-thing))
```

## Naming

A module's own bindings shadow same-named builtins and prelude functions throughout its body,
so a module and export name must avoid the names of the builtins and prelude functions the
module itself uses. There is no escape hatch: the `$`-prefixed form reaches only opcode-backed
primitives, and a prelude function such as `list` is not one. This is why the ZIP reader
exports `entries` rather than the naturally-named `list`.

A capability module exports the members of one capability under their bare operation names,
with no module-name prefix: `regexp` exports `compile`, `search`, `search?`, `search-all`,
`split` and `replace`, plus its compiled-regexp type, because the module name already supplies
the capability. An operation module exports one operation under its own name, and its decode
and encode halves pair by name rather than by structure.

A capability whose members operate on more than one of its own types is the exception: the
name carries the subject type and no member dispatches on a runtime type, so `datetime`
exports `date-add-months` and `zoned-between` beside the bare `year` and `offset`, and a
value conversion is named `source->target`. See
[ADR-0087](../../../docs/adr/0087-datetime-is-a-standard-library-capability.md).

See [ADR-0041](../../../docs/adr/0041-standard-library-module-taxonomy.md) and
[ADR-0052](../../../docs/adr/0052-regular-expression-captures.md).

## Codecs are capture layers, not document models

The OOXML and HTML codecs (`docx-decode`/`docx-encode`, `xlsx-*`, `pptx-*`, `html-*`) are
symmetric operation-module pairs that decode a package to a value tree and encode it back,
carrying a value round-trip guarantee. The representation is a faithful capture of the
package's parts: nothing is interpreted, namespace prefixes are kept verbatim as `xml-decode`
keeps them, and `[Content_Types].xml` and `_rels/.rels` are generated rather than carried, so
the round-trip is a value round-trip and not a byte round-trip.

A semantic document model — headings, paragraphs, runs, lists, tables, with styles and
numbering resolved — is deliberately not part of any codec. It is not specific to one format,
so it belongs in a separate higher layer that DOCX, HTML and Markdown can share, rather than
duplicated inside each codec. Do not fold interpretation into a decoder: the codec stays a
codec.

Format-specific details that must not be "helpfully" resolved:

- A relationships entry keeps the relationship's type and target mode, not only its target:
  the type is what distinguishes an image from a hyperlink, and a relationship without it is
  unusable.
- In XLSX, `sheets` is an ordered list carrying each sheet's name and part, because neither
  sheet order nor sheet name is recoverable from the worksheet part name; and a cell's
  `"s"`-typed value is not resolved to the shared string it indexes.
- In PPTX and XLSX, the package and its relationships are carried verbatim on encode rather
  than regenerated from the decoded structure, which is what makes the round-trip exact.

See [ADR-0046](../../../docs/adr/0046-docx-codec-ooxml-capture-layer.md),
[ADR-0047](../../../docs/adr/0047-pptx-codec-ooxml-capture-layer.md),
[ADR-0050](../../../docs/adr/0050-xlsx-codec-ooxml-capture-layer.md) and
[ADR-0055](../../../docs/adr/0055-html-codec-capture-layer.md).

## Tests

Each module has a `<module>.test.menai` suite beside it in `src/menai/stdlib/`, plus
`<name>-round-trip.test.menai` where the module has an encode/decode pair. These suites are the
module's specification and are driven from Python by `tests/src/menai/stdlib/`.

Run them with `menai-test src/menai/stdlib/` for the whole set, or name a single suite. They
are slow — each parametrised case compiles and runs a full Menai suite — so `make test-fast`
skips them while iterating, and `make test` and CI run everything.

To see what a suite does not reach, measure it through the suite rather than through a
program of your own: `menai-test <suite> --function-coverage` names the functions with a gap
and the instructions that never ran, and `menai-test <suite> --annotate <function>` prints
that run's disassembly with a count against every instruction, so the unexecuted arm can be
read in context. Not every reported gap is a missing test — an arm a module's own constants
rule out is unreachable by construction, and is documented as such in the suite that owns it.
A gap can also be a copy of an arm rather than a path: inlining duplicates a helper's body per
call site, so an arm one call site can take may sit in a copy whose call site cannot, and it is
the copy, not the arm, that has to be exercised.

Check a claimed unreachable instruction before documenting it as one. `frame-bytes` in
`gif-encode` carried such a note for a loop exit nobody had exercised; it turned out to be
reachable through the dictionary-restart arm and a fixture was added, which closed that module's
coverage.

`menai-format` is the canonical formatter for these files; formatting is a fixed style rather
than a description of the existing corpus, so do not adjust the formatter to match a file.
