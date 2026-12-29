# Change log for Menai

## v0.14.0 (2026-xx-xx)

New features:

- `datetime` is a new standard library capability module: calendar dates,
  wall-clock and absolute timestamps, and durations, as four structs of integer
  fields (`date`, `datetime`, `zoned`, `duration`).  A wall clock and an instant
  are separate types, so nothing silently assumes an offset; the module works in
  fixed UTC offsets only, with no time-zone database and no clock.  Calendar
  arithmetic is proleptic Gregorian, the text forms are ISO 8601 / RFC 3339, and
  the module exports one operation per type rather than any operation that
  dispatches on a runtime type.  See
  [ADR-0087](docs/adr/0087-datetime-is-a-standard-library-capability.md).
- `gif-decode` decodes GIF files and `gif-encode` writes them back, as a codec
  pair.  A pixel is a palette index rather than a colour, so the shared colour
  tables, animation and transparency survive the round trip.
- Renamed the old `MOVE` VM opcode to `COPY` because it has copy semantics, not
  move semantics.
- Added a new `MOVE` opcode that has move semantics (doesn't change the reference
  count of the source operand).
- A staged argument is transferred whenever nothing can read its slot afterwards, not
  only when it is the last use of its definition: 69.5% of staging instructions are
  transfers now, against 46.1%.
- `list-prepend` into the accumulator it prepends to hands the accumulator's reference to
  the new cell instead of retaining it and releasing the slot, which cancel.
- A tail call hands each argument to the callee instead of retaining it, so a collection
  accumulator it passes arrives with one reference and stays in place.
- Returning a value hands it to the caller for the same reason: the frame is popped, so
  its slot is dead.
- A collection literal hands its staged elements to the collection instead of retaining
  them.  `alloc_menai_struct` borrows its fields like the other constructors, so a struct
  transfers too.  Reference counts only; this does not move wall clock.
- `alloc_menai_struct` returns the instance with its fields unfilled, like
  `alloc_menai_vector`, so the caller filling them is not a second traversal.
- A loop that updates a value it also reads no longer pays a `MOVE` for the
  update.  The scheduler now places a back-edge update after every read of the
  parameter it updates, which is the order the slot allocator needs to write the
  update into the parameter's own slot.
- A self-loop back edge that resets a parameter to a constant no longer costs a
  `MOVE` for the other parameters it updates.
- `bytes-concat` appends in place when its receiver is uniquely owned, as
  ADR-0064 intended and `string-concat` already did. Building 256 KB one append
  per iteration took 456 ms and now takes 1.6 ms, linear rather than quadratic.
- `vector-concat` appends in place under the same conditions, which vectors were
  the last collection to be left out of; building 102,400 elements one piece per
  iteration took 278 ms and now takes 0.20 ms.
- `vector-fill` is an opcode rather than a prelude loop that built a list and
  converted it: 15.5 ns/element against 0.5 ns/element, and it rejects a
  negative count instead of looping forever.
- An n-ary concatenation folds right-associated, so the accumulator is the
  receiver of the outermost link and that link appends in place.  Folding left
  put it in the deepest call, whose receiver is always a temporary, so no link
  could append in place and a loop appending several pieces per iteration was
  quadratic in its output length.  `replace-whitespace` goes from 102.8 ms to
  8.7 ms.
- An n-ary concatenation now folds right-associated only when its first operand is not
  a literal.  A literal is shared from the constant pool, so it cannot grow in place:
  right-associating a call such as `(string-concat "<" tag ... )` copied the whole
  nested tail once per link.  `html-encode`'s `deep-200` case took 0.139 ms against
  0.082 ms left-associated; the whole encode suite is faster and no case regresses.
- `list->string` returns its single element without copying it, and otherwise fills the
  result string directly instead of copying the concatenation into a staging buffer and
  then copying it into the string.  The one-element case is what
  `(list->string (map-list ...))` costs for a node with one child, which a recursive
  encoder reaches once per level; `html-encode`'s `deep-200` case goes from 0.082 ms to
  0.056 ms.
- `bytes->string` and `bytes->string-hex` fill the result string directly instead of
  building a staging buffer and copying it in, so a conversion no longer allocates the
  buffer or copies the whole text a second time.  `bytes->string` already counts the
  codepoints to size the result, and the hex form's length is twice the input's, so
  neither needed the staging buffer.  The gain is a fraction of the parse cost on the
  OOXML decoders, which convert each part once.
- `vector-concat` is variadic like the other concatenations:
  `(vector-concat a b c)` and `(vector-concat)` are now accepted.
- A swap of two values at a loop's back edge now costs no copies.
- An element accessor whose receiver's shape the compiler can see folds into the element it
  selects — through a phi over container literals, or a literal the accessor can reach — so a
  value packed into a list and unpacked again no longer builds the list.  2,092,909 fewer
  executed instructions over the benchmark corpus (-0.87%), -31% on `csv-decode`'s
  `plain-1000x10` and -7.8% on `xml-decode`'s `entities-2000`, with no case slower.
- `string-index` builds its Boyer-Moore-Horspool skip table only for a haystack of at
  least 512 codepoints, and sizes it to 256 entries rather than 4096.  1,000,000 searches
  of a 21-codepoint haystack go from 0.53 s to 0.16 s.
- `string-upcase` skips the expansion lookup for every codepoint below U+00DF, the
  smallest that has one: 1,000,000 uppercases of a 21-codepoint string go from 0.20 s
  to 0.16 s.
- The VM dispatch loop keeps the instruction pointer in a register, writing it back only
  across a call or a return.  The benchmark corpus drops 13%; `rubiks-list`'s `7-move` goes
  from 41.5 ms to 36.6 ms.
- The dispatch loop reads the profiling flag from a local.  Below the noise floor; kept
  because it removes a load from every instruction.
- Enums are now unboxed within the VM.

Bug fixes:

- Jump-over-jump elimination rewrote a conditional and the jump after it when a
  label between them was another jump's target, so a block that control could
  enter at that label lost its exit and ran on into the wrong block.  The
  branch/load/return fold skipped targeted labels the same way, dropping a load
  that a path entering between the branch and the return could reach.
- A pass that removed the blocks a fold disconnected left the phi entries naming
  them behind, so the sweep kept a chain that could never run.
  `remove_unreachable_blocks` now drops them with the blocks.
- A value substitution skipped a `$letrec` capture patch, which is an ordinary
  instruction of the block but defines no value of its own.  Its operands were
  therefore left naming the value they had before the substitution, which a later
  pass could remove as unread.  A value read only by a patch was missed the same
  way by the reference counter, so its definition could be dropped while the patch
  still named it.

Internal structure changes:

- Added `gif-decode` and `gif-encode` benchmark suites.
- The CFG pass manager asserts that every phi entry names a block that exists,
  so a pass that disconnects blocks and forgets their entries fails where the
  mistake is made.
- Added a `string-ops` case for a short haystack, which every existing case missed by
  searching 20,000 codepoints: 0.78 ms with the old skip table, 0.17 ms now.
- Removed `MenaiCFGBlock.patch_instrs`.  The field was never written: the CFG builder
  emits a `$letrec` capture patch as an ordinary instruction of the block, so every
  guard that declined to transform a block holding one was vacuous, and so was every
  loop that walked them.
- A test states the operands of every CFG instruction type and checks the three value
  walkers against it, so an instruction type cannot join the union without being
  handled by each of them.
- Cleaned up the internal handling of inline floats and integers.
- The VM checks each operand it reads, at the point of use, instead of trusting the
  compiler's type assertions: the `ASSERT_*` opcodes, guard insertion and the
  `MENAI_CHECKED`/`MENAI_DEBUG_TYPES` builds are gone.  Costs 12-15% wall clock.  See
  [ADR-0094](docs/adr/0094-the-vm-checks-its-operands.md).
- Each check is written in the opcode's own case body instead of being generated from an
  operand-contract table, so a checked operand is resolved once rather than twice and an
  arm says what it checks.  The contract tuple on `_op`, the generated `MENAI_CHECK_OP_*`
  macros and the build's totality check on that table are gone; `python -m tools.opcode_audit`
  lists the arms that read an operand and raise nothing.
- Every raise in the VM is one shared block per type, or per error code, reached by a `goto`:
  a body sets what is specific to the failure — the expected type, the arity, the raised value —
  releases what it must, and jumps, so the code is stated once and the check is a branch.  The
  VM's object text is 10% smaller than with the same raise written out at each site.
- `integer-bit-or` raised an allocation failure without an error code, so a failed allocation
  there returned a NULL result with the code left at zero.

## v0.13.0 (2026-11-30)

Breaking changes:

- Complex numbers are no longer a language type.  There is no complex value, no
  dedicated arithmetic and no `3+4j` literal — a trailing `j` now raises a
  compile-time error that points at the standard library as the place to construct
  one.  The numeric types are `integer` and `float`: `number->string` and
  `string->number` handle those two only, and `string->number` returns `#none` for
  `"1+2j"`.  See ADR-0074.

New features:

- `jpeg-encode` writes a pixel dict as a baseline sequential JPEG file, so
- `jpeg-decode` decodes baseline sequential JPEG files to the pixel-dict shape
  the other image codecs use.  `jpeg-decode` and `jpeg-encode` form a codec pair.
  JPEG is lossy, so the round-trip suite asserts a tolerance rather than equality.
- `bmp-decode` walks each row by byte offset and takes the bit depth out of the
  pixel loop; 20% faster, 28% fewer instructions.
- Reintroduce some Python reference examples in the benchmark suite.
- A callback passed to a higher-order prelude function is inlined into that
  function's loop, whether it is written as a literal argument or bound first.
  A loop parameter the loop cannot rebind now resolves to the lambda it was
  seeded with, so `(fold-list integer+ 0 lst)` and `(map-list (lambda (x) ...) lst)`
  no longer pay an indirect call, a frame and an argument move per element.
- An accessor applied to a container literal folds, so a call to a variadic
  prelude function no longer allocates its rest list and its dispatch collapses
  to the arm the call's arity selects.  `(list-length (list a b))` folds too,
  which is the shape every hand-rolled variadic builtin emits.
- The loop parameter and closure that inlining makes dead are dropped, so
  inlining a callback no longer leaves an uncalled function in the module.
- Added an `--annotate` command line argument to `menai-test`.
- Renamed the `bytes` element-access operations to the `-nth`/`-with` verbs, so
  `bytes` matches every other type.  `bytes-read-{width}-{endian}` reads a field
  and becomes `bytes-nth-{width}-{endian}`.  `bytes-write-{width}-{endian}`
  replaces a field and becomes `bytes-with-{width}-{endian}`.  `bytes-read-u8`
  is removed, since `bytes-nth` already reads a single byte.
- Added `string-with` and `list-with`, so that every container with a positional
  element read has a matching element update: `(string-with s i ch)` replaces the
  codepoint at an index and `(list-with lst i x)` replaces the element.
- `complex` is a standard library module: complex arithmetic over a struct of two
  floats, with the `"3+4j"` text form in `to-string` and `from-string`.  It replaces
  the language type removed above, so a caller imports the capability and constructs
  values by calling the type; see ADR-0074.

Internal structure changes:

- Added `jpeg-decode` and `jpeg-encode` benchmark suites.
- The 58 opcodes taking an index, offset or slice bound reject a bignum outright
  instead of decoding it first; a bignum operand now reports a range error.
- Benchmark suite names are hyphenated throughout.  Eight suites used an
  underscore, so `menai-benchmark --suite sort-list` now selects what was
  `--suite sort_list`.

Bug fixes:

- A call whose function position was a loop parameter could be inlined as an
  outer binding of the same name, ignoring the value the parameter held, so a
  loop that rebound its function argument computed the wrong answer.
- A nested loop whose initial value is the enclosing loop's parameter — the
  shape inlining an inner loop into an outer loop's body leaves behind — could
  lose the definition of the enclosing loop's variable, so modules that
  inlined such a function failed bytecode validation instead of running.
- `menai-format` dropped a binding's value and its closing parenthesis when a
  comment sat between the binding's name and its value.
- A program whose code object tree could not be converted to native code objects,
  because a host-supplied value was of a type the bridge cannot convert, crashed
  the interpreter instead of raising the conversion error.
- A float constant's identity was its value, so `0.0` and `-0.0` shared one constant
  pool entry and one literal silently took the other's sign.  Floats are now keyed by
  bit pattern in the constant pool, in VCode constant coalescing, and in CSE, so a
  signed zero keeps its sign whatever else the program contains.

## v0.12.1 (2026-11-23)

Bug fixes:

- The `base64-encode` library has suffered a performance regression.  Fixed so it's
  now faster than v0.11.

## v0.12.0 (2026-11-23)

New features:

- The VM now implements in-place modification of containers (vectors, sets, dicts,
  structs and bytes) where a source goes dead during the operation.
- Appending to a `bytes` value now updates it in place, carrying spare capacity and
  growing geometrically, so building a byte sequence in steps is linear.
- Appending to a `string` value now updates it in place on the same conditions, so
  building a string in steps is linear.
- `string-slice`, `string-trim`, `string-trim-left` and `string-trim-right` now
  return a view into their source rather than copying the codepoints, so trimming
  no longer moves the text it keeps and slicing a document into tokens no longer
  copies each token.
- `map-vector`, `map-set` and `filter-set` now build their result in place
  rather than converting it through a list.
- `sort-vector` is a native bottom-up merge sort, and `sort-list` sorts through it.
- The DEFLATE LZ77 candidate table is now one dictionary updated in place rather
  than sixteen shards, which existed only because every update copied.  30–50%
  faster compression on run-heavy inputs.
- `bmp-encode` appends to its output in the pixel loop rather than through a
  helper, which had made it quadratic in the image size.
- `png-encode` now builds each scanline in place.
- `csv-encode` now decides quoting and doubles quotes with native scans and
  replacement; 87% fewer instructions on the quoted-table benchmark.
- `xml-encode` and `html-encode` escape with native replacement behind a native
  presence check, so text with nothing to escape costs no allocation.
- `csv-decode` now finds fields with native searches and takes them as slices of
  the input; up to 59% fewer instructions.
- `html-decode` now finds markup and character references with native searches
  and takes text runs and attribute values as slices; 13–46% faster.
- `xml-decode` now finds markup and entities natively and takes text runs and
  attribute values as slices; 37–43% faster, which the OOXML decoders inherit.
- `json-encode` examines a string's body as bytes and copies it whole when it holds
  nothing to escape; the long-string benchmark is 72% faster.
- `base64-encode` and `base64-decode` read the alphabet and the input as bytes and
  look values up in a table built once, so neither costs a string per character.
- Loop rotation now also rotates a loop whose test loops out of both arms,
  removing a jump per merged element in the sort benchmarks.
- `menai-format` now formats files in place by default and accepts several files at
  once; `-o -` writes the result to stdout and `-` still reads stdin.  The `--in-place`
  option is gone because it is now the default.
- The Sudoku benchmarks were improved to avoid doing unnecessary work, and thus making
  them more interesting as comparisons with other languages.
- `string-index-any` is a new builtin: it returns the index of the first character in a
  set of inclusive codepoint ranges, or `#none`, so finding any of several terminators is
  one native scan rather than one scan per character or one test per position.
- `regexp` compiles a pattern's first-character set and jumps to it with
  `string-index-any`, including the union of an alternation's branches and the complement
  of a negated class.  Class-first patterns execute 44–81% fewer instructions; replacing
  `\s+` is 11% faster because allocation in the matcher now dominates it.
- `csv-decode`, `html-decode` and `xml-decode` find the end of a field, a name and an
  unquoted attribute value with that one set search, replacing three searches or a
  per-character loop.

Bug fixes:

- Loop rotation now sees a terminator's operands when deciding whether the loop
  body consumes a header-test result.
- An `error` used as an operand rather than in tail position failed to compile with a
  slot-allocation error, and a later operand could raise in its place.
- `html-decode` raised a slice error on a quoted attribute value that is never closed.

## v0.11.0 (2026-11-18)

New features:

- The `menai-test` support module now ships as package data of the `menai`
  package and is located through `importlib.resources` by
  `menai.support_module_dir()` and `menai.support_module_source()`, so a host
  test tool can make it available without depending on a source checkout.
- Added `menai.run_test_suite()`, a library form of the test runner that
  returns structured outcomes for a host tool to render, without depending on
  the `menai-test` console script or its coverage support.
- The `.test.menai` suite format is now documented in the AI reference and in
  the language manual.

Bug fixes:

- Fixed some older document references that had become stale.

## v0.10.0 (2026-11-16)

New features:

- Added a `--width N` option to `menai-eval`, `menai-test`, `menai-benchmark`,
  `menai-pipeline`, and `menai-disassemble`.  Output is no longer clipped by
  default.  When a width is given, lines longer than that width are clipped.  This
  keeps long function names and constants visible unless the caller asks for a
  fixed width.
- Added bytecode instruction coverage.  `menai-eval --coverage` reports how much
  of a program's compiled bytecode executed.  `menai-test --coverage` and
  `menai-benchmark --coverage` merge coverage across all selected test files or
  benchmark suites and cases, counting each function once by source identity, so
  the report shows how much of the library was exercised across all scenarios.
  Unexercised functions are reported with 0% coverage.
- `#none`, the booleans, fixnum integers and most floats are now immediate values
  held in the `MenaiValue` word rather than pool objects.  They are never allocated
  or reference counted, and the small-integer cache is gone.  Mean performance gain
  of about 6%.
- Added a new branch fact CFG optimization to eliminate more dead code.
- Added a CFG pass that folds an enum switch whose scrutinee is a statically-known
  variant into a jump to the selected arm.  This deletes a mode dispatch that
  inlining has made static, and the arms it makes unreachable are never emitted.
- A type guard shared by several blocks is now placed once, in the block that
  dominates every use, rather than repeated in each; the copy in a loop's
  continue block no longer executes once per iteration.
- An `apply`'s result now carries the return type of the functions it may call, so
  a field read on an applied function's result can resolve to a constant index.
- Improved inlining of functions (gain of just over 0.3%).
- A type guard now names the type it required, e.g. `type mismatch: expects a
  bytes value`, rather than a bare `type mismatch`.

Bug fixes:

- Fixed a Unicode parsing error in the JSON decoder library.
- Resolved a problem with opcode type signatures being incorrect.
- Fixed a memory-safety bug in the VM: enum values and enum type descriptors were
  not marked by the garbage collector, so an enum's type descriptor, and an enum
  type's name and variant names, could be freed while still reachable.
- Fixed two LICM hoisting faults: a type guard could be hoisted above the check its
  operand depended on, and an instruction could be hoisted above the definition of
  an operand that is only computed inside the loop.

## v0.9.0 (2026-10-27)

New features:

- Replaced `let`, `letrec`, and `let*` with a single new `let` form that handles
  letrec-like semantics.  This dramatically simplifies the langauge surface.
- Added `pptx-decode` and `pptx-encode` modules to the standard library.
- Significantly improved performance of `deflate-decompress`.
- Significantly improved performance of `deflate-compress`.
- Added a common subexpression elimination (CSE) optimization.
- Added `xlsx-decode` and `xlsx-encode` modules to the standard library.
- Renamed `menai-pretty-print` to `menai-format` as it more accurately reflects its
  role as a canonical formatter.  `menai-format` now has a new canonical format.
- Added capturing groups to the `regexp` module.  `search-groups` and
  `search-all-groups` report each group's extent, and `replace` expands `$1`..`$n`
  in its replacement.
- Unbalanced-parenthesis errors now list the forms still open at end of input,
  innermost first, and name the `)` that closed a form before its body.
- Removed the `Correct:`/`Incorrect:` toy examples from syntax errors.  They
  restated the rule with generic code unrelated to the source being compiled.
  Examples that show the shape of a form the reader may not know are kept.
- Added `html-decode` and `html-encode` modules to the standard library.
- Added `integer-gcd` and `integer-lcm` operations with VM opcode backing.
- Added more float opcode-backed operations to handle things like NaN, Inf, etc.
- Added a `stats` module to the standard library.  It provides descriptive
  statistics — mean, median, variance, quantiles, histograms, correlation, and
  linear fit — over a column of floats, with `vector-` and `list-` forms.
- Added `vector-fill` to the prelude, which builds a vector of n copies of a value.
- Improved constant folding for integer and float comparisons.
- Implemented VCode-level constant folding.
- Implemented VCode branch folding when the condition is a constant.
- Improved interprocedural type analysis.
- Added an instruction scheduling pass.  This pushes definitions close to uses, allowing
  register pressure to be reduced in common loop patterns.
- Improved inlining to enable inlining in a few more places that before.
- Improved type guard hoisting.
- Improved the LICM guard hoisting to cover more scenarios.
- Added an option to reuse VMs in `menai-test`.
- Reduced overall test times by 3x.

Bug fixes:

- Fixed a `regexp` stack overflow.  A repetition recursed once per character, so a
  run of a few hundred characters raised "maximum call depth exceeded".
- Reserved words are now protected correctly.
- Fixed variable capture during inlining.  A binding in the inlined body could
  capture a variable that was free in the argument, silently producing a wrong
  result.
- Fixed namespace names not being shadowable by an inner `let` binding.
- Fixed a problem that prevented VMs from being reused.

## v0.8.0 (2026-10-10)

New features:

- Added a new "trivial phi elimination" operation inside the CFG collapse phi pass.
- Added a register dump capability to capture state when an error is raised inside
  the VM.
- Added a `base64-decode` module to the standard library.  It decodes Base64 text
  (RFC 4648) to bytes.
- Added a `base64-encode` module to the standard library.  It encodes a bytes
  value as Base64 text, selecting the standard or URL-safe alphabet and padded or
  unpadded output.  It is the inverse of `base64-decode`.
- Added a `csv-decode` module to the standard library.  It decodes RFC 4180 CSV
  text (as a string) to a vector of rows, each row a vector of field strings, so
  both rows and fields are reachable in O(1) by position.
- Added a `csv-encode` module to the standard library.  It encodes a vector of
  rows (each a vector of field strings) as RFC 4180 CSV text.  It is the inverse
  of `csv-decode`.
- Added a `regexp` module to the standard library.  It compiles a
  regular-expression pattern and searches, splits, or replaces within strings.
- Added `xml-decode` and `xml-encode` modules to the standard library.  They
  parse XML text into a value tree and serialise it back.
- Added `docx-decode` and `docx-encode` modules to the standard library.  They
  decode a DOCX package into a value tree that faithfully captures its OOXML parts
  and encode it back.
- Added an `enum` type: a nominal, closed set of named variants, compared for
  identity only.

Bug fixes:

- Updated the LICM pass to handle the nested loops introduced by the letrec inliner
  optimization.
- Fixed a hash reinitialization bug in the VM.
- Parenthesis errors now report the line and column to change rather than the line
  where the offending form opened.  A missing `)` is reported at its insertion
  point, and an extra `)` at the `)` that cannot be matched, naming any earlier `)`
  that closed a form before its body as the likely culprit.  Errors also include a
  per-line parenthesis depth table.
- A parse error no longer leaves the AST builder's unclosed-form stack populated,
  which previously inflated the depth reported for the next parse.
- Two top-level expressions are no longer misreported as a premature closing
  parenthesis.
- A structural error caused by a `)` that closed an enclosing form before its body
  is now reported at that `)`.
- Fixed a miscompile in the CFG branch constant propagation pass.  It dropped a
  phi whose result fed a branch directly and was also used downstream, leaving
  the downstream use undefined.
- Fixed a miscompile in the interprocedural type analysis.  A call whose callee
  could not be resolved contributed no return-type information instead of an
  unknown type, so a function returning such a call was reported as returning
  only the types of its other return paths.
- Fixed a miscompile in the slot allocator.  A closure result coalesced into a
  slot it captured overwrote the captured value before it was patched, so the
  closure captured itself.
- Fixed a scope bug when desugaring a `let*` that binds an imported module.  A
  binding value that referenced a module member failed to compile because the
  module's bindings were not in scope for it.
- Fixed an IR dead binding elimination quirk.  An unreachable group of mutually-
  recursive bindings can now be eliminated.
- Fixed a VCode issue affecting tail recursive variadic functions.

Internal structure changes:

- Any opcode that has a register source operand has now been updated to take an
  optional constant operand too.  A new peephole pass merges constant loads into
  opcodes, giving benchmark gains typically around 4-5%.
- Test `tests` directory now accurately reflects the source tree.
- Removed the `menai-check` tool.  The compiler reports parenthesis errors more
  accurately, and editors highlight matching parentheses visually, so the tool no
  longer earned its place.

## v0.7.0 (2026-10-02)

New features:

- The standard library is now packaged with Menai and available in a wheel install.
  It lives in `src/menai/stdlib/` and can be read by an agent with
  `Menai.stdlib_source`.
- The module search path is now composed from explicit `--module-path` directories,
  the `MENAI_PATH` environment variable, and the source file's directory.
- Added `extract-entry` and `extract-matches` operations to `zip-extract`.
- Added `gzip-compress` and `gzip-decompress` modules to the standard library.
  `gzip-decompress` parses and skips the optional FEXTRA, FNAME, and FCOMMENT
  header fields, and verifies FHCRC when present.
- Added `tar-create`, `tar-entries`, and `tar-extract` modules to the standard library.
  The readers accept both the POSIX ustar and GNU tar formats, including GNU long
  names and PAX extended headers.

## v0.6.0 (2026-10-01)

New features:

- Added `menai-eval`, a tool that compiles and evaluates a `.menai` file (or an
  expression from stdin) and prints the result.  It can optionally profile the
  compiler with `--cprofile` and/or VM execution opcodes with `--opcodes`, and
  both may be combined.
- Removed `menai-profile` as `menai-eval` does everything it did and more.
- Added an approach for implementing negative tests in `menai-test`.
- Added `bmp-decode` and `bmp-encode` modules to read and write BMP image files.
- Added `deflate-compress` and `deflate-decompress` modules.  These compress and
  decompress using DEFLATE (RFC 1951) compression.
- Added `zip-create`, `zip-entries` and `zip-extract` modules.  These write/read a ZIP
  archive's central directory and can process stored and deflated entries.
- Added `zlib-compress` and `zlib-decompress` modules.  These compress and decompress
  a zlib stream (RFC 1950).
- Added `png-decode` and `png-encode` modules.  These read/write non-interlaced 8-bit
  PNG image files.
- Added a `json-encode` module to serialize JSON and renamed `json_parser` to
  `json-decode`.
- Added a `bytes-crc32` primitive.  This computes the CRC-32/ISO-HDLC checksum of
  a bytes value as an integer.
- Added floating-point bytes primitives: `bytes-read-f32-le`/`-be`,
  `bytes-read-f64-le`/`-be`, `bytes-append-f32-le`/`-be`, `bytes-append-f64-le`/`-be`,
  `bytes-write-f32-le`/`-be`, and `bytes-write-f64-le`/`-be`.  These mirror the
  multi-byte integer operations, encoding and decoding IEEE-754 values.
- Reworked the type propagation optimizations.  Removed the old implementation and added
  a new one based on interprocedural analysis.  This allows return types to be back
  propagated to callers and to remove type guards that are provably not necessary.
- Replaced the concept of the "prelude" functions being special global symbols and
  instead made them a letrec around the user's program.  This removes a number of
  idiosyncracies in the internal design.
- Improved the slot allocator so it eliminates more redundant `MOVE` opcodes in
  self-recursive loops.
- Added a loop rotation CFG pass.  A self-recursive loop with its test at the top
  is rotated so the test is evaluated at the bottom.
- Improved the constant type annotations in the disassembler.
- Added cryptographic hashing of `bytes` values: `bytes-hash-sha2-256`,
  `bytes-hash-sha2-512`, `bytes-hash-sha2-512-256` (FIPS Pub 180-4) and
  `bytes-hash-sha3-256` (FIPS Pub 202).  Each takes a `bytes` value and returns
  the raw digest as `bytes`.
- Added binary floating point read, append, and write operations for bytes.
- Added a peephole optimization that inlines an unconditional jump targeting a
  label immediately followed by a `RETURN`.
- Added the `RETURN_IF_FALSE` and `RETURN_IF_TRUE` opcodes and a peephole
  optimization that fuses a conditional jump leading directly to a `RETURN`
  into a single conditional-return instruction.  A `RETURN` block that becomes
  unreachable after the fusion is removed.
- Added a struct instance folding optimization.  A `struct-is-instance?` test
  whose receiver is proven to be a struct of exactly the tested type is folded
  to `#t` and its branch re-wired.
- Added a tracing/annotating profiler.  `menai-eval --annotate` renders every
  function's disassembly with per-instruction execution counts and shares.
- Added support for disassembling a module with `menai-disassemble`.
- Made constant folding able to create vectors.
- Added missing prelude functions.
- Improved compiler diagnostics and parsing error messages.
- Reworked the module system and introduced the `::` special form.
- Removed `struct-ref` and `struct-set-ref` from the language.
- Renamed the element access operations for consistency and to remove the mutation
  connotation of `set`, `add`, and `remove`.  Positional reads are now `-nth`
  (`string-nth`, `list-nth`, `bytes-nth`, `vector-nth`), keyed reads are `-get`
  (`dict-get`, `struct-get`), additions and replacements are `-with` (`vector-with`,
  `dict-with`, `struct-with`, `set-with`), and removals are `-without`
  (`set-without`, `dict-without`, `list-without`).  This replaces `string-ref`,
  `list-ref`, `bytes-ref`, `vector-ref`, `vector-set`, `dict-set`, `struct-set`,
  `set-add`, `set-remove`, `dict-remove`, and `list-remove`.
- Improved the inliner so it can inline `letrec`-containing bodies.
- Improved performance of integer bitwise VM operations.
- Improved the algorithmic performance of deflate, inflate and the Sudoku and
  Rubik's cube benchmarks.

Bug fixes:

- Fixed a slot allocation bug that could emit a branch on a register in the
  outgoing argument zone.
- Fixed a VM crash when `apply` is used with a large argument list.
  reserved slots corrupted memory.
- Fixed a VM stack overflow when freeing a long list.  The list finalizer
  released the tail recursively, using one C stack frame per element, so freeing
  a list of a few hundred thousand elements overflowed the C stack.  Long lists
  are now freed iteratively.
- Fixed a CFG bug where branch constant propagation could remove a phi node whose
  result was still used by a branch target.
- Fixed a CFG bug where dead capture elimination failed to remove orphaned
  `PATCH_CLOSURE` instructions.
- Dictionaries created with duplicate keys retained the first value, but should have
  retained the last one.
- Sets created with dynamic duplicate elements must not contain duplicates!
- Fixed a crash in the closure cycle collector when a dead closure was destroyed
  twice in one sweep.
- Fixed a problem where desugaring did not correctly honour shadowing of operation names.
- Struct type recognition is now lexically scoped.  Two struct types with the same
  name in different scopes are distinct, and a struct type is not visible outside the
  binder that declares it.
- Fixed a compiler register usage bug.
- Fixed several soundness bugs in the type analysis, including a phi type-fact
  bug and a struct field-access rewrite that could omit a required guard.
- Fixed desugaring of `vector-slice`.
- Fixed inliner shadowing and recursion-checker bugs.
- Fixed a VM crash from deep recursion.
- Fixed non-determinism in the compiler.
- Fixed a type guard problem and regressions in loop-invariant code motion,
  `MOVE` removal, loop rotation and type propagation.

Internal structure changes:

- Made the compiler purely functional.  Every phase is now a pure function over
  immutable values, and the AST, IR, CFG, VCode and bytecode models are
  immutable.  Each layer has an immutability test.
- Made the CFG an immutable value.  Terminators reference blocks by id,
  predecessors are derived rather than stored, and passes receive a context
  carrying cross-pass state.
- Reworked the CFG pass manager to run each pass to its own fixed point.
- Renamed the standard library modules to a `format-operation` convention.
- Removed the last elements of compiler global state.
- Added ADRs recording the inliner recursion rule, letrec-to-loop conversion,
  CFG immutability, compiler purity, function provenance through containers, and
  predicate folding over interprocedural facts.

## v0.5.0 (2026-09-14)

New features:

- Added a `vector` type to Menai.
- Added a loop-invariant-code-motion optimizer.
- Added a constant coalescing optimizer.
- Added a jump threading optimizer.
- Implemented performance improvements for some prelude functions.
- The `error` operation can now take any arbitrary Menai value, allowing for structured error returns.
- Runtime errors now generate a backtrace to make it easier to debug them.

Bug fixes:

- Unified `bytes-slice` so it matches the semantics of the other slice operations.

Internal structure changes:

- Reimplemented the bytecode validator in C rather than Python.  This always runs meaning we can remove runtime
  checks that are now covered by the validator.

## v0.4.0 (2026-09-08)

New features:

- Switched from a vector-like list representation to a cons-cell like representation inside the VM.  This wins up to 6x on
  the sort benchmark while being slightly positive on the JSON parser and slightly negative on rubiks and sudoku.  This does
  not change any visible aspect of the language surface, just performance.
- Added a new peephole opimization to reorder independent operations where this will reduce register pressure and allow
  `MOVE` opcodes to be eliminated.
- Improved closure creation behaviour to allow a greater set of registers and remove more unnecessary `MOVE` opcodes.
- Added fast-paths for many prelude operations where there are only 2 operands.
- Added some syntax detection rules into `menai-check` to improve pinpointing mismatched paren issues.
- Improved syntax checking in the compiler to pinpoint errors and provide better feedback to AI models.

Bug fixes:

- Fixed various help text and documentation issues related to an earlier tool renaming.
- Fixed problems with the VM not returning "no memory" errors.
- Fixed the `string-prefix` and `string-suffix` operations.

Internal structure changes:

- VM opcodes are now a dense set and the C defines are now auto-generated from the Python list, so the two can't get out of sync.

## v0.3.1 (2026-08-30)

Bug fixes:

- Fixed path problems in the `menai-pipeline` tool examples.

## v0.3.0 (2026-08-30)

New features:

- Added more floating point operations.
- Added `string->float` and `string->complex` operations.
- Improved performance of `string->integer`.
- Added a closure garbage collector so Menai can reclaim memory.
- Added a compile-time leak detector (`MENAI_DEBUG_LEAKS`) that tracks all MenaiValue allocations and
  reports any not freed at VM teardown.
- Added a `number->string` operation.
- Removed overly-conservative closure restriction for back-propagating move instructions.
- Added a new CFG dead capture elimination pass that removes captures that are eliminated by other CFG passes.

Bug fixes:

- Menai no longer leaks memory!
- Coallesced type guards that are the same (after propagation).

Internal structure changes:

- Added ADRs into the docs so design choices are visible.

## v0.2.0 (2026-08-10)

New features:

- Added VM opcode profiling support.
- Improved performance of a number of prelude functions by using a `list-append` operation rather
  than `list-prepend` followed by `list-reverse`.
- Improved type assertion removal pass.
- Added a simple function inliner.
- Added support for getting accurate VM timings when benchmarking, so we only measure execution time and not
  execution setup time.
- Improved the `menai-check` tool annotations so they show all closed parens.
- Improved register lifetime analysis to improve code generation.
- Added "names" output to disassembler output.

Bug fixes:

- Fixed a problem with dictionary comparisons.  The order of elements must not matter.
- Fixed several out-of-memory error handling issues.
- Fixed thread-safety issues.
- Fixed a type propagation error that was removing necessary type check opcodes.

Internal structure changes:

- Reworked a huge amount of the VM internals to regularize the implementations.

## v0.1.1 (2026-07-29)

Patch info:

- Updated the pyproject.toml information to provide more metadata on PyPI.

## v0.1.0 (2026-07-29)

This is the initial release as a stand-alone repo.  For earlier history please see the
humbug repo (https://github.com/m6r-ai/humbug).
