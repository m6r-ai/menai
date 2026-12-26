# ADR-0087: Date and time are a standard library capability, and an operation names its subject

Date: 2026-12-12  
Status: Accepted

## Context

Civil dates and times appear throughout the standard library's own subject matter. The
JPEG decoder already carries EXIF fields as bytes it does not interpret. The OOXML and
ODF property types, iCalendar, vCard, message `Date` headers, MP4 headers and subtitle
timestamps all carry one. Every one of those formats will otherwise re-derive the same
arithmetic — days from a civil date, a civil date from days, leap years, month lengths,
day of week, ISO week numbering — and re-derive it differently, because the off-by-one
conventions are not self-evident.

The language provides nothing here, and cannot. A pure language has no clock, so it can
never supply "now"; the host supplies a value and the language transforms it. There is no
builtin, no prelude binding, and no standard library module for date or time arithmetic
today.

Two constraints shape the design before any operation is chosen.

**A pure module cannot hold a time-zone database.** The IANA database changes over time
and is data about the world, not about computation. Shipping it would make results depend
on the library version rather than on the program and its arguments, which is what
[ADR-0082](0082-determinism-is-a-language-property.md) exists to prevent, and it would be
stale the moment it shipped. A named zone would also have to answer what an ambiguous or
skipped local time means during a DST transition, which is a political question, not a
computational one. So the module works in fixed UTC offsets and nothing else.

**Three of the types a caller would naturally want are not interchangeable, and the
tempting design has one function serve all three.** A calendar date, a wall-clock time,
and an absolute instant are different things: a wall-clock value has no offset, so it
cannot be converted to a count of seconds; an absolute value's year depends on which
offset it is read in. The convenient shape is a single operation that inspects its
argument and does the right thing per type. That shape is refused here for the reason
[ADR-0084](0084-the-signature-table-describes-what-the-vm-checks.md) makes concrete: a
call whose meaning depends on the runtime type of an argument carries no static
information, so every misuse is a raise at run time instead of a fact at compile time,
and the caller cannot tell what a result denotes. It also leaves the question that
prompted this ADR unanswered — what `(add a-date a-zoned)` means has no defensible
answer, and a design in which the question can be asked is the wrong design.

Placement follows [ADR-0074](0074-complex-is-a-standard-library-capability.md)'s test.
The specification is not Menai's — it is ISO 8601, RFC 3339 and the proleptic Gregorian
calendar — nothing measures it, and it is not unrepresentable at a lower level. It is
therefore a standard library capability, not a core type and not a prelude binding.

## Decision

The standard library provides a capability module named `datetime`, shaped as
[ADR-0041](0041-standard-library-module-taxonomy.md) prescribes for a capability: the
module name supplies the capability, and its members are named so that
`(:: datetime zoned->date z)` reads as what it is.

### Four value types, all flat structs of scalars

| Type | Fields |
|---|---|
| `date` | `year` `month` `day` |
| `datetime` | `year` `month` `day` `hour` `minute` `second` `nanosecond` |
| `zoned` | `datetime`'s fields plus `offset`, the whole-minute offset east of UTC |
| `duration` | `seconds` `nanoseconds`, normalized so `0 <= nanoseconds < 1000000000` |

All fields are integers and all four are ordinary structs, so equality, hashing, set and
dict membership and pattern destructuring come from the struct rules rather than from
support of their own — the same reasoning as ADR-0074. Values must remain hashable, which
is why the fields are flat: a struct is hashable only when all its fields are hashable
scalars, so nesting a `date` inside a `datetime` would cost the outer type its
hashability. Grouping events by day with a dict keyed on a date is a primary use, so that
cost would defeat the purpose.

**Wall clock and absolute are separate types.** There is no `#none`-valued offset field
marking a value as zoneless. Absence in a field is a marker read at run time, which is the
implicit dispatch this ADR refuses; and a struct whose field is `#none` is not hashable,
so the two kinds of value would differ in a property callers rely on, with a failure
located far from its cause. A `datetime` cannot be converted to an instant at all, so
"assume UTC" and "assume local time" are not available to be got wrong.

### An operation names its subject type when more than one type could be the subject

This is the rule that replaces runtime dispatch:

- **Where exactly one of the module's types can be the subject, the operation takes a bare
  name**: `year`, `offset`, `leap-year?`, `days-in-month`.
- **Where more than one type could be the subject, the name carries the subject**:
  `date-add-days`, `zoned-add`, `datetime-truncate`, `date-compare`.
- **A value conversion is named `source->target`**: `date->datetime`, `zoned->date`,
  `datetime->zoned`, `zoned->unix-seconds`.
- **A text conversion is named `type-from-string` and `type-to-string`**, since the text
  type is not one of the module's types and `->` has nothing to point at.

No operation accepts two different subject types, and none lifts one to another. A
conversion that is a judgement — a date to a datetime, a datetime to an instant — is an
explicit call whose name says so.

### Constructors, updaters and granularity

A type's own name is its struct type, so calling it builds the record from its components
with no check, exactly as any struct type does. The validating constructors are
`make-date`, `make-datetime` and `make-zoned`; `make-duration` normalizes rather than
refusing, so that `0 <= nanoseconds < 1000000000` holds of every duration it builds. An
update is named `type-with` and takes a dict of the field names to replace — `(date-with d
(dict "day" 1))` — so that a field is named as it is in the record and a key the type does
not hold raises. An operation that needs a granularity takes a `unit` enum value —
`(unit 'second)`, `'minute`, `'hour`, `'day` — rather than a string or a number, so that
the granularities are a closed set the type system knows: a truncation matches on the
enum, and a variant the module does not define is a compile-time fact rather than a raise.

### Field ownership keeps the accessors bare

Each field is read by the one type that owns it, so the bare accessors need no dispatch:

| Type | Bare accessors |
|---|---|
| `date` | `year` `month` `day` |
| `datetime` | `hour` `minute` `second` `nanosecond` |
| `zoned` | `offset` |
| `duration` | `seconds` `nanoseconds` |

Reading a field a type does not own raises, and the message names the type the accessor
takes. Calendar facts that need only integers take integers (`leap-year?`, `days-in-month`,
`days-in-year`); those that need a calendar date take a `date`
(`day-of-week`, `day-of-year`, `iso-week`, `iso-week-year`).

### Durations carry no calendar units

`duration` is a count of seconds and nanoseconds, and nothing else. A month has no fixed
length, so a duration that contained one would have to answer what adding it to 31 January
means; `date-add-months` and `date-add-years` are separate operations on a `date` instead.
This follows [ADR-0041](0041-standard-library-module-taxonomy.md)'s treatment of two
statistical definitions as two names rather than one flag.

### Semantics the module fixes

- **Proleptic Gregorian, for every date, including before 1582**, which is what Unix time,
  ISO 8601 and iCalendar use. Historical local calendars are not represented.
- **No leap seconds.** `second` is 0–59 and parsing `:60` raises. Leap-second tables are
  data about the world, and Unix time already discards them.
- **Nanosecond precision**, carried as a separate field from whole seconds. The
  constructor normalizes, so a duration's `nanoseconds` is always in [0, 1000000000)
  whatever it is given, and two durations that denote the same length are equal.
- **Whole-minute offsets.** Sub-minute local-mean-time offsets before roughly 1900 are not
  representable.
- **A four-digit year for the text form.** `to-string` writes years 0000–9999 and raises
  outside that range; arithmetic is unbounded internally.
- **A constructor raises on invalid components; a parser returns `#none`.** `make-date`
  with 30 February, `make-datetime` with hour 24, or a minute of 60 is a caller's bug and
  raises. A `from-string` returns `#none` for any text that is not a valid value of its
  type, whether the shape is wrong or the components are impossible, because the language
  has no exception handling and a parser's purpose is reading text produced elsewhere: one
  malformed record must not abort a read. `string->number` sets the precedent, and the
  distinction is that a raise is for a value a program built and a `#none` is for text a
  program received.
- **`from-string` accepts 0, 3, 6 or 9 fractional digits** and rejects any other count
  rather than silently truncating. `to-string` writes them only when non-zero, so
  `(type-from-string (type-to-string v))` is exactly `v` — the property its tests assert.
- **`date-add-months` and `date-add-years` clamp** to the last valid day, so one month
  after 31 January is 28 or 29 February. Raising instead would make iterating over months
  impossible.
- **`zoned-compare` compares instants**, so two values with different offsets but the same
  instant are equal, which is what an absolute type is for.

### Scope

Not in the module: named zones and DST, `now` or any other clock read, localized month and
day names, `strftime`-style pattern dialects, parsing of human time expressions, leap
seconds, and non-Gregorian calendars.

## Alternatives considered

### One type, with a `#none` offset marking a wall-clock value

Rejected. It makes every operation inspect a field to decide its own meaning, which is the
runtime dispatch above; it makes the value's hashability depend on its data; and it makes
"convert this to an instant" a question the type system cannot answer. Python's naive/aware
`datetime` shows the cost directly: `timestamp()` on a naive value silently means local
time, and that mistake is common enough to have its own folklore.

### One absolute type only, always carrying an offset

Rejected. A wall-clock value is a real thing: EXIF's `DateTimeOriginal` and a floating
iCalendar time both record a local time with no zone, and assigning an offset at the parse
boundary invents information. It also makes an all-day event indistinguishable from an
event at midnight.

### Nested structs — `datetime` holding a `date`

Rejected. It reads better in the type declaration and worse everywhere else: it costs
hashability, since a struct field must be a scalar for the outer struct to be hashable, and
it doubles the destructuring depth for every caller. ADR-0074's flat two-field `complex`
is the precedent.

### One `add` that dispatches over the module's types

Rejected. `(add a-date a-zoned)` has no defensible meaning, and a design in which the
question can be asked is the wrong design. See Context.

### Months and years inside `duration`

Rejected. It imports a calendar dependency into an arithmetic type, and forces a stated
answer for "one month after 31 January" into an operation that has no date to apply it to.

### A prelude or core placement

Rejected on ADR-0074's test. Being useful is not a criterion for the core; being
unrepresentable at a lower level is. Nothing about dates needs a VM value type or an
opcode, and a capability in the prelude would be in scope for every program that never
touches a date.

### Named zones with a bundled tz database

Rejected for the reasons in Context: it makes results depend on library version, and it
requires deciding what an ambiguous local time means. A fixed offset covers every format
this library serves. If named zones are ever wanted, they are a separate capability whose
data is a shared-data module and whose operations resolve a zone name and an instant to an
offset — the four types here do not change.

### `source-to-target` naming instead of `source->target`

Rejected in favour of `->`, which is the language's existing idiom for a conversion
(`string->bytes`, `vector->floats`, `bytes->string-hex`). Text conversions use
`-from-string`/`-to-string` because there is no text type to point `->` at.

## Consequences

### Positive

- Every format that carries a timestamp gets one implementation of the civil-calendar
  arithmetic instead of its own, and the conventions that are easy to get subtly wrong —
  leap years, month lengths, day-of-week, ISO week numbering — are specified once and
  tested once.
- Because no operation accepts two subject types, every call site is statically
  typeable. A misuse is a compile-time fact or a raise that names the type it takes,
  never a silently different calculation.
- The wall-clock/absolute split makes the classic timestamp bug — treating a local time as
  an instant — inexpressible rather than merely discouraged.
- All four types are hashable structs, so they can key a dict or join a set with no
  special support.
- Nothing about dates is in scope for a program that does not import the module.
- The module is pure and total over its value domain, so it needs no approval to run and
  no sandbox.

### Negative

- **The export surface is large** — roughly seventy names, against the eight or so a
  single-subject module needs — because the naming rule converts what would have been
  dispatch into distinct names. The surface is decidable without opening the file, which
  is ADR-0041's premise, but it is more to learn.
- **Reading a `zoned`'s calendar fields takes a projection**: `(year (zoned->date z))`
  rather than `(year z)`. The expression says which calendar the answer is in, which is the
  point, but it is longer at every call site.
- **The standard library acquires a second capability module that is not about
  serialisation**, after `complex`, so the capability kind is no longer a single
  precedent. Its naming rule is new and is recorded here rather than in ADR-0041, which
  this ADR cites rather than amends; a later capability that needs its own refinement will
  have two precedents to reconcile.
- **Fixed offsets only** means a caller holding a zone name must resolve it outside the
  language and pass an offset. For a program that must answer "what time is it in
  Auckland in March", this module is not enough.
- **No localized text.** Month and day names, and any output format other than the ISO
  forms, are the caller's to write.

## Open questions

### Is `time-of-day` a fifth type?

Not settled. A bare time with no date — `xs:time`, an ODS or XLSX time-formatted cell —
is representable only as a `duration` since midnight, which is the same kind of lie the
`date` type exists to avoid. It is deferred because none of the formats this library
currently serves needs it and a `duration` covers the arithmetic. Adding it is a routine
change under ADR-0041: one more struct, and the subject-qualified names it needs already
follow the rule above.

### Do the accessors over-apply the rule?

Settled in favour of the rule as written. `year` on a `date`, a `datetime` and a `zoned`
would return an integer in every case, so the return type is unambiguous even though the
receiver is not, and the argument against the rule is that `(year (zoned->date z))` is
noise for a read whose meaning does not depend on the receiver. The argument for it —
consistency and static typeability, one rule with no exceptions for a reader to hold — is
what the module implements: `year` takes a `date`, and an instant is read by projecting.
If the projections prove noisy in use, the change is to widen the accessor to the types
that carry the field, which is a module change and not a language change.

### Does the text form preserve the offset's spelling?

Not settled, and it cannot: `Z`, `+00:00` and `-00:00` all denote offset zero after parsing,
and `-00:00` means "offset unknown" in RFC 5322 and RFC 3339, which this value model cannot
express. `to-string` writes a canonical spelling. A caller that must preserve the original
spelling preserves the text, not the value.

### Do `before?` and `after?` earn their place?

Not settled. They are `(integer<? (type-compare a b) 0)` and are omitted from the initial
module as trivial wrappers. If call sites read badly without them they can be added under
ADR-0041 as a routine change.
