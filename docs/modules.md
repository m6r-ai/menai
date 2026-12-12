# Modules

Menai has a module system that lets you write reusable code in `.menai` files and
import them into other programs. Modules are a compile-time feature — they are
resolved, compiled, and cached before optimization passes run, which enables
cross-module optimizations.

## What is a module?

A module is a `.menai` file containing a single expression. The file name (without
the `.menai` extension) is the module name.

A module declares the bindings it makes available to importers with an `export`
form, which must be the final form of the module body:

```menai
(export name1 name2 ...)
```

Each name must be a binding the module defines (by an enclosing `let` or
`let`). A binding not named in the `export` form is private to the module.

### Example module: `math_utils.menai`

```menai
(let ((square (lambda (x) (integer* x x)))
      (cube   (lambda (x) (integer* x (integer* x x)))))
  (export square cube))
```

This module exports two functions: `square` and `cube`.

### Compiling a module directly

A module file is also a valid program. When a module file is compiled directly
(for example by `menai-eval` or `menai-disassemble`) rather than imported, there
is no importer to consume its `export` form, so the module evaluates to a dict
mapping each export name to its value:

```menai
; menai-eval math_utils.menai
{("square" <square (x)>) ("cube" <cube (x)>)}
```

An `export` form that is not the body of a module is a compile-time error.

## Importing a module

`(import "module-name")` loads a module as a **namespace**. Import is a
compile-time operation, and it is only valid as the value of a `let` or
`let` binding:

```menai
(let ((math (import "math_utils")))
  ((:: math square) 5))
→ 25
```

You access an exported binding with member access: `(:: namespace member)`. The
member is resolved at compile time to the declaration that produced it, so the
compiler keeps full static knowledge of it.

## Namespaces are second-class

A namespace is a compile-time construct, not an ordinary value. A namespace name
may only be:

- bound directly by a `let` binding whose value is an `import`, and
- used as the first argument of a member access, `(:: namespace member)`.

Using a namespace name anywhere else — passing it to a function, storing it in a
list, returning it, or calling it as a function — is a compile-time error. This
restriction is what lets the compiler resolve every member access statically.

Member access is a distinct form, `(:: namespace member)`, so the shape of the
form decides its meaning. A namespace name used as a call head is an error, not
member access:

```menai
(let ((math (import "math_utils")))
  (math square))          ; error: a namespace cannot be used as a function
  (:: math square))       ; correct
```

## Renaming on import

A module exports each binding under its own name. To use a different local name,
bind the member to a local name in the importer:

```menai
(let ((shapes (import "shapes")))
  (let ((Point (:: shapes point)))
    (Point 1 2)))
```

## Module search path

Modules are found by searching the module search path — a list of directories.
The path is composed of three layers, in precedence order:

1. **Explicit directories** — a `module_path` argument to `Menai`, or a
   `--module-path` flag on a tool. Highest precedence.
2. **Application library directories** — the directories in the `MENAI_PATH`
   environment variable (a list separated by the platform's path separator: `:`
   on POSIX, `;` on Windows, like `PATH`), then the source file's own directory.
3. **The standard library** — always searched last.

Resolution is first-match-wins in this order, so an application library may
shadow a standard library module of the same name.

When embedding Menai, the search path can be configured explicitly. An explicit
`module_path` is used verbatim, with no composition:

```menai
; In the Python API:
; Menai(module_path=[".", "my_modules"])
```

To compose the default path from its layers instead, use
`Menai.build_module_path(source_dir)`.

Module names can include subdirectories:

```menai
(import "lib/helpers")
```

This searches for `lib/helpers.menai` in each directory on the module search path.

## Module caching

Modules are compiled once and cached. If the same module is imported multiple times
(in the same program or transitively by different modules), the cached result is
used. Since Menai is pure, this is purely a performance consideration.

## Circular imports

Circular imports are detected and prevented with clear error messages. If module A
imports module B, and module B imports module A, the compiler will report the cycle
and refuse to compile.

## Transitive imports

Modules can import other modules. If module A imports module B, and module B
imports module C, then module A transitively depends on module C. All transitive
dependencies are resolved and compiled before the importing module is optimized.

## Private bindings

A binding that is not named in the module's `export` form is private to the module —
it is in scope during the module's own evaluation but is not accessible to importers.

```menai
; secret.menai
(let ((secret-key 42)                          ; private
      (validate (lambda (x) (integer=? x secret-key))))  ; exported
  (export validate))
```

The importer cannot access `secret-key`:

```menai
(let ((secret (import "secret")))
  (:: secret validate))   ; works — returns the validate function
  ; (:: secret secret-key) would be a compile-time error — it is not exported
```

## Struct types in modules

When a module exports a struct type, importers can bring it into scope by binding it
to a local name. Struct destructuring patterns are resolved against the struct types
declared in the enclosing lexical scope, so the local binding makes the imported
struct available as a constructor and pattern head:

```menai
; shapes.menai
(let ((point (struct (x y)))
         (make-point (lambda (x y) (point x y)))
         (point-distance (lambda (p1 p2)
                           (let ((dx (integer- (struct-get p1 'x) (struct-get p2 'x)))
                                 (dy (integer- (struct-get p1 'y) (struct-get p2 'y))))
                             (integer+ (integer* dx dx) (integer* dy dy))))))
  (export point make-point point-distance))
```

Using it:

```menai
(let ((shapes (import "shapes")))
  (let ((Point (:: shapes point))
        (make-point (:: shapes make-point))
        (distance (:: shapes point-distance)))
    (let ((p1 (make-point 0 0))
          (p2 (make-point 3 4)))
      (distance p1 p2))))
→ 25
```

Because `Point` is bound to the imported struct type, it can also be used as a
destructuring pattern head:

```menai
(let ((shapes (import "shapes")))
  (let ((Point (:: shapes point))
        (make-point (:: shapes make-point)))
    (match (make-point 3 4)
      ((: Point x y) (integer+ x y)))))
→ 7
```

## Standard library modules

The standard library ships inside the `menai` package, under `stdlib/`, and is
always the lowest-precedence directory on the module search path. It is
available in every installation, including a wheel installed with `pip install
menai`. Currently it includes:

- `base64-decode.menai` — decodes Base64 text (RFC 4648) to bytes.  The optional
  second argument is a `variant` enum value selecting the alphabet and padding:
  `(variant 'standard)` (standard alphabet, `=` padding required, the default),
  `(variant 'standard-unpadded)`, `(variant 'url)` (URL-safe alphabet, `=` padding
  required), or `(variant 'url-unpadded)`.  Decoding is strict and each variant
  accepts exactly its own form, so a character outside the variant's alphabet, a
  character from the other alphabet, or padding that does not match the variant
  raises a runtime error.  Exports the `variant` enum and `decode`
- `base64-encode.menai` — encodes a bytes value as Base64 text; the inverse of
  `base64-decode`, so `(decode (encode b v) v)` reproduces `b` for every bytes
  value `b` and every variant `v`.  The optional second argument is the same
  `variant` enum, defaulting to `(variant 'standard)`; the output is a single
  unbroken line.  Exports the `variant` enum and `encode`
- `bmp-decode.menai` — decodes uncompressed 24-bit and 32-bit BMP files (as
  bytes) to a dict containing the decoded header, a normalised top-down pixel
  grid, and metadata (`decode`)
- `bmp-encode.menai` — encodes a decoded BMP description (as a dict) to an
  uncompressed 24-bit or 32-bit BMP file; the inverse of `bmp-decode`, so
  `(decode (encode v))` reproduces `v` for every value `encode` accepts.  The
  derived header fields are recomputed and the descriptive fields preserved
  (`encode`)
- `csv-decode.menai` — decodes RFC 4180 CSV text (as a string) to a vector of
  rows, each row a vector of field strings, so both rows and fields are
  reachable in O(1) by position.  Quoted fields, embedded delimiters and line
  terminators, and doubled quotes are handled; the optional second argument is
  the single-character field delimiter (default `,`) (`decode`)
- `csv-encode.menai` — encodes a table of field strings (a vector of rows, each
  a vector of strings) as RFC 4180 CSV text; the inverse of `csv-decode`, so
  `(decode (encode v))` reproduces `v` for every value `encode` accepts.
  Records are separated by CRLF with no trailing terminator, and fields are
  quoted only when necessary; the optional second argument is the
  single-character field delimiter (default `,`) (`encode`)
- `complex.menai` — complex arithmetic over a struct of two floats, `re` and `im`.
  A complex value is an ordinary struct, so equality, hashing, set and dict
  membership and `(: complex re im)` destructuring are the struct rules, and
  construction is a call of the type: `((:: complex complex) 3.0 4.0)`.  Exports
  the `complex` type with `complex?`, `add`, `sub`, `mul`, `div`, `neg`, `abs`,
  `real`, `imag`, `exp`, `expn`, `log`, `log10`, `logn`, `sin`, `cos`, `tan`,
  `sqrt`, plus `to-string` and `from-string` for the `"3+4j"` text form.  `div`
  raises on a zero divisor and `logn` on a zero base; `tan` and a base of `1+0j`
  produce NaN rather than raising
- `datetime.menai` — dates, wall-clock and absolute timestamps, and durations.  Four
  ordinary structs of integer fields: `date` (`year` `month` `day`), `datetime`
  (those plus `hour` `minute` `second` `nanosecond`), `zoned` (those plus `offset`,
  the whole-minute offset east of UTC) and `duration` (`seconds` `nanoseconds`,
  normalized so the nanoseconds are in 0–999999999).  A `datetime` is a wall clock
  and is not an instant, so no operation converts one to a count of seconds;
  `datetime->zoned` supplies the missing offset and `date->datetime` lifts a date to
  a time.  No operation accepts two of these types, so each name carries the type it
  takes — `date-add-months`, `zoned-between`, `datetime-truncate` — while a name
  whose subject is unambiguous stays bare (`year`, `offset`, `leap-year?`,
  `days-in-month`), and a value conversion is named `source->target` (`zoned->date`,
  `unix-seconds->zoned`).  The text conversions are `date-from-string`,
  `date-to-string` and their `datetime-`, `zoned-` and `duration-` counterparts,
  since the text type is not one of the module's own.  Dates are proleptic Gregorian
  for every year including before 1582; leap seconds are not represented (`second`
  is 0–59); offsets are whole minutes; a text form requires a year in 0000–9999.  A
  constructor validates and raises, naming the component that is wrong, while
  `make-duration` normalizes whatever it is given; a parser returns
  `#none` for any text that is not a valid value of its type, whether the shape is
  wrong or the components are impossible.  `date-add-months` and `date-add-years`
  clamp to the last valid day, and `zoned-compare` compares instants rather than
  readings.  The module works in fixed offsets only: there is no time-zone database
  and no clock, so a named zone is resolved outside the language and the current
  instant is supplied by the host
- `deflate-compress.menai` — compresses a bytes value to a raw DEFLATE stream
  (RFC 1951); the optional second argument is a `mode` enum value selecting the
  block encoding (`(mode 'auto)`, `(mode 'stored)`, `(mode 'fixed)`, or
  `(mode 'dynamic)`), with `(mode 'auto)` choosing the smallest of the three.
  Exports the `mode` enum and `compress`
- `deflate-decompress.menai` — decompresses a raw DEFLATE stream (RFC 1951) to
  bytes; supports stored, fixed Huffman, and dynamic Huffman blocks
  (`decompress`)
- `deflate-tables.menai` — the constant tables defined by RFC 1951, shared by
  `deflate-compress` and `deflate-decompress`.  Not an operation module; it
  exports specification data
- `docx-decode.menai` — decodes a DOCX package (as bytes) into a value tree that
  faithfully captures the package's parts, without interpreting the
  wordprocessingML semantics.  The result is a dict with `"document"` (the
  `xml-decode` element tree of `word/document.xml`), `"styles"` and
  `"numbering"` (the element trees of `word/styles.xml` and `word/numbering.xml`,
  or `#none`), `"relationships"` (a dict mapping each relationship id to a dict
  of `"type"`, `"target"`, and `"mode"`), and `"media"` (a dict mapping each part
  name under `word/media/` to its bytes, or `#none`).  Namespace prefixes are
  kept verbatim.  A semantic document model is a separate, higher layer (`decode`)
- `docx-encode.menai` — encodes a DOCX value tree (the shape `docx-decode`
  produces) as a DOCX package; the inverse of `docx-decode`, so
  `(decode (encode v))` reproduces `v` for every value tree `v` that `encode`
  accepts.  The package's structural parts, `[Content_Types].xml` and
  `_rels/.rels`, are generated from the parts present, so this is a value
  round-trip rather than a byte round-trip (`encode`)
- `gif-decode.menai` — decodes GIF files (as bytes) to a dict containing the
  logical screen descriptor, the global colour table, the comments and
  application extensions the file carries, and every frame.  A frame is a dict
  of its screen position, its own colour table (or `#none`), delay, disposal
  method, transparent index and pixel grid, the grid being rows of palette
  indices in raster order even when the image is stored interlaced.  A pixel is
  an index into a colour table rather than a colour, so a palette entry's colour
  is `(vector-nth palette index)`; that keeps the shared table and the two
  indices that name one colour, which normalising to RGB would destroy (`decode`)
- `gif-encode.menai` — encodes a decoded GIF description (as a dict) to a GIF
  file, writing the indices, colour tables, comments, application extensions,
  frame positions, delays, disposal methods and transparent indices the value
  describes, with the image data LZW compressed and a frame's pixels stored in
  the order its `"interlaced"` flag asks for.  The inverse of `gif-decode`, so
  `(decode (encode v))` reproduces `v` for every value `v` that `encode` accepts;
  the one field it does not preserve is the format version, which is always
  written as `GIF89a` (`encode`)
- `gzip-compress.menai` — compresses bytes to a gzip stream (RFC 1952), writing
  the fixed 10-byte header, delegating the DEFLATE data to `deflate-compress`,
  and appending the CRC-32 and ISIZE trailer; the optional second argument
  selects the DEFLATE block encoding as a `mode` enum value.  Exports the `mode`
  enum and `compress`
- `gzip-decompress.menai` — decompresses a gzip stream (RFC 1952), verifying the
  magic number and compression method, parsing and skipping the optional header
  fields, delegating the DEFLATE data to `deflate-decompress`, and verifying the
  CRC-32 and ISIZE trailer.  Only the first member of a concatenated stream is
  decompressed (`decompress`)
- `html-decode.menai` — parses an HTML document (as a string) into a list of its
  top-level nodes, in the element shape `xml-decode` produces.  A doctype and a
  comment are carried as element dicts with the reserved tags `!doctype` and
  `!--`.  Decoding is lenient and raises only on a non-string argument: void
  elements, raw-text script and style content, omitted end tags, unquoted and
  valueless attributes, and unknown character references are recovered from
  rather than rejected.  It is a capture layer and does not build the HTML5 tree
  (`decode`)
- `html-encode.menai` — serialises an HTML value tree (the shape `html-decode`
  produces) to a string of HTML; the inverse of `html-decode`, so
  `(decode (encode v))` reproduces `v` for every value tree `v` that `encode`
  accepts.  Every element is written with an explicit end tag, so this is a value
  round-trip rather than a byte round-trip (`encode`)
- `html-entities.menai` — the named character references HTML documents use, as a
  dict mapping each reference's name to its character.  Not an operation module;
  it exports specification data
- `jpeg-decode.menai` — decodes baseline sequential JPEG files (as bytes) to a dict
  containing the frame header, a top-down pixel grid, and metadata.  Greyscale and
  three-component YCbCr files are supported, with any sampling factor, normalised to
  RGB pixels; chrominance is upsampled by sample replication and the colour transform
  is the JFIF one.  Progressive, extended sequential, arithmetic-coded and lossless
  files, and precisions other than 8 bits, raise rather than decode (`decode`)
- `jpeg-encode.menai` — encodes a pixel dict (the shape `jpeg-decode` produces) as a
  baseline sequential JPEG file, at a fixed high quality and with the standard Annex K
  tables.  It always emits three components with no chrominance subsampling, so a
  file's original sampling factors are not recovered.  JPEG is lossy, so
  `(decode (encode v))` is not `v`: it has the same dimensions and channel count and
  is within a small tolerance, which the round-trip suite asserts (`encode`)
- `json-decode.menai` — decodes a JSON string to the equivalent Menai value
  (`decode`)
- `json-encode.menai` — encodes a Menai value as a JSON string; the inverse of
  `json-decode`, so `(decode (encode v))` reproduces `v` for every value
  `encode` accepts (`encode`)
- `png-decode.menai` — decodes non-interlaced 8-bit PNG files (as bytes) to a
  dict containing the decoded header, a top-down pixel grid, and metadata.  All
  colour types are supported (greyscale, truecolour, palette, and the alpha
  variants), normalised to RGB or RGBA pixels (`decode`)
- `png-encode.menai` — encodes a decoded PNG description (as a dict) to a
  non-interlaced 8-bit PNG file.  It emits truecolour (type 2) or truecolour
  with alpha (type 6) according to the channel count; the decoder normalises
  every source colour type to RGB or RGBA, so the other colour types cannot be
  reconstructed.  The inverse of `png-decode` for truecolour images (`encode`)
- `pptx-decode.menai` — decodes a PPTX package (as bytes) into a value tree that
  faithfully captures the package's parts, without interpreting the
  presentationML semantics.  The result is a dict with `"presentation"` (the
  `xml-decode` element tree of `ppt/presentation.xml`), `"slides"` (the slides in
  presentation order, each a dict of `"part"`, `"element"`, and its own
  `"relationships"`), `"slide-masters"` and `"slide-layouts"` (the element trees
  of `ppt/slideMasters/*.xml` and `ppt/slideLayouts/*.xml`), `"theme"` (the
  element tree of `ppt/theme/theme1.xml`, or `#none`), `"relationships"` (a dict
  mapping each presentation relationship id to a dict of `"type"`, `"target"`,
  and `"mode"`), and `"media"` (a dict mapping each part name under `ppt/media/`
  to its bytes, or `#none`).  A slide's order is resolved from the presentation's
  `<p:sldIdLst>` and its relationships, not from the slide part names.  Namespace
  prefixes are kept verbatim.  A semantic presentation model is a separate,
  higher layer (`decode`)
- `pptx-encode.menai` — encodes a PPTX value tree (the shape `pptx-decode`
  produces) as a PPTX package; the inverse of `pptx-decode`, so
  `(decode (encode v))` reproduces `v` for every value tree `v` that `encode`
  accepts.  The presentation part and its relationships are written verbatim, so
  the caller is responsible for their slide list and slide relationships agreeing
  with `"slides"`.  The package's structural parts, `[Content_Types].xml` and
  `_rels/.rels`, are generated from the parts present, so this is a value
  round-trip rather than a byte round-trip (`encode`)
- `regexp.menai` — compiles a regular-expression pattern and searches, splits,
  or replaces within strings.  Exports the compiled-regexp type `regexp` and the
  operations `compile`, `search`, `search-groups`, `search?`, `search-all`,
  `search-all-groups`, `split`, and `replace`.  A match is reported as a
  half-open `(start end)` index pair, so `(string-slice s start end)` is the
  matched text; `search-groups` and `search-all-groups` report each capturing
  group's extent as well, or `#none` for a group that did not participate, and
  `replace` expands `$0`..`$n` in its replacement.  The pattern dialect is
  documented in [ADR-0052](adr/0052-regular-expression-captures.md), which
  supersedes [ADR-0042](adr/0042-regular-expression-matching.md)
- `stats.menai` — descriptive statistics over a flat column of floats, taken
  either as a vector or as a list.  Every operation has both a `vector-` and a
  `list-` form, and the container named in the export is the one it returns as
  well as the one it takes.  Exports `vector->floats` and `list->floats`, which
  convert a column that may contain integers and reject NaN and infinity; the
  central-tendency operations `vector-mean`, `vector-median`,
  `vector-median-sorted`, and `vector-mode`; the dispersion operations
  `vector-variance` and `vector-variance-population`, `vector-stdev` and
  `vector-stdev-population`, `vector-sum`, and `vector-mean-absolute-deviation`
  (the sample versions divide by n-1, the population versions by n, and the two
  are separate names rather than a flag); the quantile operations
  `vector-quantile`, `vector-quantile-sorted`, `vector-percentile`, and
  `vector-iqr`, which interpolate linearly at position `q * (n - 1)` between
  order statistics (the "type 7" definition, which agrees with the median for
  every n); the shape operations `vector-histogram`, `vector-histogram-edges`,
  and `vector-frequency`; the relationship operations `vector-correlate`,
  `vector-covariance`, and `vector-linear-fit`; the normalisation operations
  `vector-z-scores` and `vector-normalise`; and `vector-summary`, which returns
  the five-number summary plus the mean and standard deviation in a single
  sort.  Each has a `list-` counterpart.  Where a sample has no defined answer
  the result is `#none` rather than an error; a quantile outside [0, 1] raises.
  Variance is computed by Welford's algorithm to avoid catastrophic
  cancellation.  The module does not read tables: extracting a column from
  `csv-decode` output is the caller's job
- `tar-entries.menai` — reads a tar archive (as bytes) and returns a dict with an
  `"entries"` list of entry dicts and a `"meta"` dict, without returning entry
  contents.  Both POSIX ustar and GNU tar are accepted, including GNU long names
  and PAX extended headers; entry checksums are verified (`entries`)
- `tar-extract.menai` — reads a tar archive and returns the same entry dicts with
  each entry's `"content"` filled in.  Exports three operations: `extract` (all
  entries), `extract-entry` (the single entry with a given name, raising if it is
  missing or ambiguous), and `extract-matching` (every entry with a given name,
  as a list, empty when none match)
- `tar-create.menai` — builds a POSIX ustar archive (as bytes) from a container
  dict of the shape `tar-entries` and `tar-extract` produce; the write side of
  the tar readers.  Supported entry types are regular files, directories, and
  symbolic links (`create`)
- `xml-decode.menai` — parses an XML document (as a string) into a value tree.
  An element is a dict with `"tag"` (the qualified name, kept verbatim),
  `"attrs"` (a dict of attribute name to string value), and `"children"` (an
  ordered list of nodes, each a string text node or a child element dict), so
  mixed content survives.  The five predefined entities, numeric character
  references, and CDATA are decoded; the XML declaration, comments, and
  processing instructions are discarded.  DTDs and non-UTF-8 encodings are not
  supported (`decode`)
- `xml-encode.menai` — serialises an XML value tree (the shape `xml-decode`
  produces) to a string of XML; the inverse of `xml-decode`, so
  `(decode (encode v))` reproduces `v` for every value tree `v` that `encode`
  accepts.  Text and attribute values are escaped minimally, and the output is a
  single unbroken document, so it is a value round-trip rather than a byte
  round-trip (`encode`)
- `xlsx-decode.menai` — decodes an XLSX package (as bytes) into a value tree that
  faithfully captures the package's parts, without interpreting the
  spreadsheetML semantics.  The result is a dict with `"workbook"` (the
  `xml-decode` element tree of `xl/workbook.xml`), `"relationships"` (a dict
  mapping each workbook relationship id to a dict of `"type"`, `"target"`, and
  `"mode"`), `"shared-strings"` (the decoded `<si>` elements of
  `xl/sharedStrings.xml`, or `#none`), `"styles"` and `"theme"` (the element
  trees of `xl/styles.xml` and `xl/theme/theme1.xml`, or `#none`), `"sheets"`
  (the sheets in workbook order, each a dict of `"name"`, `"part"`, `"element"`,
  and its own `"relationships"`), and `"media"` (a dict mapping each part name
  under `xl/media/` to its bytes, or `#none`).  A sheet's order and name are
  resolved from the workbook's `<sheets>` and its relationships, not from the
  worksheet part names, and a cell's `"s"`-typed value is not resolved against
  the shared string table.  Namespace prefixes are kept verbatim.  A semantic
  workbook model is a separate, higher layer (`decode`)
- `xlsx-encode.menai` — encodes an XLSX value tree (the shape `xlsx-decode`
  produces) as an XLSX package; the inverse of `xlsx-decode`, so
  `(decode (encode v))` reproduces `v` for every value tree `v` that `encode`
  accepts.  The workbook part and its relationships are written verbatim, so the
  caller is responsible for their sheet list and sheet relationships agreeing
  with `"sheets"`.  The package's structural parts, `[Content_Types].xml` and
  `_rels/.rels`, are generated from the parts present, so this is a value
  round-trip rather than a byte round-trip (`encode`)
- `zip-entries.menai` — reads a ZIP file (as bytes) and returns its central
  directory as a list of entry dicts, without decompressing the contents
  (`entries`)
- `zip-extract.menai` — reads a ZIP file and returns the same entry dicts with
  each entry's contents decompressed and its CRC-32 verified (`extract`)
- `zip-create.menai` — builds a ZIP file (as bytes) from a container dict of
  the shape `zip-entries` and `zip-extract` produce, with stored or deflate
  entries; the write side of the ZIP readers (`create`)
- `zlib-compress.menai` — compresses bytes to a zlib stream (RFC 1950), writing
  the 2-byte header, delegating the DEFLATE data to `deflate-compress`, and
  appending the Adler-32 trailer; the optional second argument selects the
  DEFLATE block encoding as a `mode` enum value.  Exports the `mode` enum and
  `compress`
- `zlib-decompress.menai` — decompresses a zlib stream (RFC 1950), stripping the
  2-byte header, delegating the DEFLATE data to `deflate-decompress`, and
  verifying the Adler-32 trailer (`decompress`)

A standard library module is one of three kinds.  An **operation module** does
one thing and is named `<format>-<operation>`: the format names the thing the
module operates on, and the operation names what it does.  It exports its
operation under the same name as the operation in its module name, so
`json-decode` exports `decode`.  Operations that are inverses use a symmetric
pair of names (`decode`/`encode`, `compress`/`decompress`); operations that are
not inverses are named individually (`entries`, `extract`, `create`).  A
**shared-data module** holds constant data several operation modules need and is
named for what it holds (`deflate-tables`).  A **capability module** provides a
whole capability that is not a single operation; it is named for the capability
and exports its members under their bare operation names, so `regexp` exports
`compile`, `search`, and `split`.  A capability whose members operate on more than
one of its own types names the subject instead of dispatching on it, so
`datetime` exports `date-add-months` and `zoned-between` beside the bare `year`
and `offset`.  See
[ADR-0087](adr/0087-datetime-is-a-standard-library-capability.md) for that rule
and
[ADR-0041](adr/0041-standard-library-module-taxonomy.md) for the full taxonomy.

See [Examples](examples.md) for a walkthrough of the JSON decoder.
