# Menai compiled artefact format, version 1

This document specifies the encoding in which a compiled Menai program crosses a host
boundary. It is the contract between a compiler and a VM, and it is normative: an
implementation that reads or writes this format is correct only if it agrees with what is
written here. The reasoning behind the format is in
[ADR-0092](adr/0092-the-compiled-artefact-format.md); the boundary it serves is in
[ADR-0091](adr/0091-the-vm-is-the-embedding-boundary.md).

Two things this format is **not**:

- It is not a unit of program meaning. A program's identity is the sealed source bundle
  it is compiled from, per ADR-0082 D5. Encoding, opcode numbering and guard placement may
  change between builds without changing what a program means.
- It is not a safety mechanism. Nothing in these bytes asserts that a program is sound, and
  no digest makes them safe to interpret — see [Trust](#trust) below.

## Relationship to the values the VM holds

The encoding is deliberately close to the VM's own representation, but it is not that
representation, and an implementation must not conflate the two.

- **Integers.** A magnitude is stored exactly as `MenaiBigInt` stores it: base-2³² limbs,
  least significant first. A C implementation copies the limb array. Whether a value is an
  inline integer is a property of the value, not of the encoding: a reader must *narrow* a
  decoded integer to the inline range when it fits there, and the tag it then carries is an
  implementation detail that the artefact never records. Storing every integer as a limb
  array and leaving it boxed would be a correct but wasteful reader; storing an inline
  integer's value in the record would be incorrect, because it would make the encoding depend
  on a width that differs between targets.
- **Strings.** Stored as UTF-8 and expanded on load. The VM's strings are sequences of
  code points, so the expansion is a conversion, not a memcpy, and a reader must refuse
  malformed UTF-8 rather than substituting.
- **Floats.** Stored as a bit pattern, so signed zero survives and every NaN has one
  spelling. The VM may hold a float inline or boxed; that is a width decision, and the
  artefact says nothing about it.
- **Field widths.** Every length and count is 64-bit, because the VM's are: `ssize_t` for
  string, byte-string and collection lengths, `int` for code-object metadata on a 32-bit
  target but a quantity with no fixed ceiling in the language. A narrower field would refuse
  programs the language permits, so the format does not impose one. The only 32-bit fields
  are identities and digests — the `opcode_digest`, and a struct or enum type's `tag` — and a
  bigint limb, which is `uint32_t` in the VM too. A reader may still impose its own ceiling
  on a count it must act on, as a property of that reader rather than of the format, and
  must state it.

## Conventions

- Every multi-byte integer is **big-endian**. `u8`, `u16`, `u32`, `u64` are unsigned of that
  width in bits; `i64` is signed two's complement.
- `string` is a `u32` byte length followed by that many bytes of UTF-8.
- There is no padding, no alignment and no optional field. A field is either present, because
  it is listed below, or absent from the format entirely.
- "Unit" means one code object: the root, or a child of one.

## Container

An artefact is a header, then a table of units, then an optional diagnostics table, then a
table of constant pools. The sections are separate so that a constant may name a unit by
index without the reader seeking forward.

### Header — 40 bytes

| Offset | Size | Field | Meaning |
|--------|------|-------|---------|
| 0 | 4 | `magic` | the ASCII bytes `MNAR` |
| 4 | 2 | `format_version` | `1` for this document |
| 6 | 2 | `flags` | bit 0: a diagnostics table is present |
| 8 | 2 | `language_version` | the language version the program was compiled against |
| 10 | 2 | `opcode_count` | the number of opcodes the producing VM defines |
| 12 | 4 | `opcode_digest` | CRC-32 of the opcode ABI, see below |
| 16 | 16 | `compiler_digest` | identifies the compiler that produced the artefact |
| 32 | 8 | `unit_count` | number of units, at least 1; unit 0 is the root |

`opcode_digest` is the CRC-32 (the usual reflected polynomial `0xEDB88320`, as in zlib) of the
concatenation, over every opcode in increasing numeric order, of the opcode's name encoded as
ASCII followed by a single `0x00` byte. It changes when an opcode is added, removed, renamed
or renumbered, which is exactly when a stored instruction word stops meaning what it meant.

`compiler_digest` is opaque: a reader records it and does not compare it. It exists so that a
failure can name the compiler that produced the artefact. An implementation must not use it
to decide whether to interpret the bytes; that is what the other header fields are for.

### Unit table — `unit_count` records, in order

Each record:

| Size | Field |
|------|-------|
| `u64` | `instruction_count` |
| `instruction_count` × `u64` | instruction words |
| `u64` | `jump_table_count` |
| each jump table | `i64 minimum`, `i64 default_target`, `u64 entry_count`, `entry_count` × `i64 target` |
| `u64` | `child_count` |
| `child_count` × `u64` | index of each child unit, in order |
| `u64` | `param_count` |
| `u64` | `local_count` |
| `u64` | `outgoing_arg_slots` |
| `u64` | `capture_count` |
| `u8` | `is_variadic`, `0` or `1` |

An instruction word is the packed form the dispatch loop decodes, in the same bit positions:
bits 63–61 the 3-bit source tag, bits 60–48 the opcode, then four 12-bit fields at bits 47–36
(`dest`), 35–24 (`src0`), 23–12 (`src1`) and 11–0 (`src2`). Bit *i* of the tag means source
position *i* holds a constant-pool index rather than a register.

A jump-table target is stored as a **signed** 64-bit value, because an entry with no target
is the sentinel `-1`. A reader whose internal representation is unsigned must convert it.

The frame size of a unit is `local_count + outgoing_arg_slots`; it is not stored separately,
because it is that sum. A host that runs without growth sizes its register file at the frame
depth limit times the largest frame size in the artefact.

### Diagnostics table — present only when flag bit 0 is set

One record per unit, in unit order:

| Size | Field |
|------|-------|
| `string` | `name` |
| `string` | `source_file` |
| `u64` | `source_line` |
| `param_count` × `string` | parameter names, using the unit's own `param_count` |
| `capture_count` × `string` | capture names, using the unit's own `capture_count` |

A host that omits this table loses nothing but the quality of its error messages. Error
**codes** are the contract between a VM and its host; rendered messages are the host's.

### Constant-pool table

One record per unit, in unit order:

| Size | Field |
|------|-------|
| `u64` | `constant_count` |
| `constant_count` × constant | the constants |

A constant is a one-byte kind followed by its payload:

| Kind | Name | Payload |
|------|------|---------|
| 0 | none | — |
| 1 | boolean | `u8`: `0` false, `1` true |
| 2 | integer | `u8 sign`, `u32 limb_count`, `limb_count` × `u32 limb` |
| 3 | float | `u64` IEEE-754 binary64 bit pattern |
| 4 | string | `string` |
| 5 | symbol | `string`, the symbol's name |
| 6 | bytes | `u64 length`, then that many octets |
| 7 | list | `u64 count`, then `count` constants |
| 8 | vector | `u64 count`, then `count` constants |
| 9 | dict | `u64 pair_count`, then that many key-then-value constants |
| 10 | set | `u64 member_count`, then `member_count` constants |
| 11 | struct type | `u32 tag`, `string name`, `u64 field_count`, then `field_count` field-name strings |
| 12 | enum type | `u32 tag`, `string name`, `u64 variant_count`, then `variant_count` variant-name strings |
| 13 | function | `u64 index` of a unit in the table |

Integer magnitude is stored as base-2³² limbs, **least significant limb first**, with no
leading zero limb: a value of zero has `sign` 0 and `limb_count` 0, and a non-zero value has
`limb_count` at least 1 with a non-zero final limb.

Floats are stored as their bit pattern so that signed zero survives, and every NaN is written
as the single pattern `0x7ff8000000000000`. A reader accepts that pattern as NaN; it must not
invent a second spelling when it re-encodes.

Lists and vectors are ordered and keep their order. A dict keeps insertion order. A set is
unordered by nature, so its members are written in ascending order of their **encoded bytes**,
which is what makes the encoding canonical.

A function constant names a single unit with no captures; a closure that captures values at
run time is built by an instruction, not held in the pool. Nominal struct and enum
*instances* are never constants. An encoder must refuse both rather than invent an encoding,
and a reader must refuse a kind it does not know rather than skip it.

## Canonical form

Two encoders agreeing with this document produce identical bytes for the same code object.
To make that true:

- Units are numbered in the canonical walk order of [ADR-0028](adr/0028-instruction-tracing-by-ordinal.md):
  root first, depth first, children in list order.
- Every unit in the table is reachable from the root exactly once. The table is *exactly* the
  walk: no unreachable entry, no repeated entry, no cycle.
- Every field is written in the form above, with no derived value stored twice (`param_count`
  and the names' count are the same number; the names are written only when diagnostics are
  present, and their count comes from the header-less field).
- Nothing is written that this document does not list. In particular there are no addresses,
  object sizes, timestamps, build strings, host identifiers or padding bytes.
- The artefact ends immediately after its last section.

## Version handshake

A reader compares `format_version`, `language_version`, `opcode_count` and `opcode_digest`
against its own and **refuses** on any difference, naming both values. It does not attempt to
adapt, migrate, or accept an artefact that merely looks close. The `flags` field is not part of
the handshake: a reader that cannot use a diagnostics table ignores it.

`compiler_digest` takes no part in the handshake.

## A reader must be total

Decoding is a function from an arbitrary byte string to either one code object or an error. A
reader must not return a partly built object, and must not crash, hang or allocate without
bound on malformed input. Concretely:

- **Bound every read.** A count is checked against the bytes that remain, in the smallest unit
  that count names, before it is used to read. A `u64` of four billion with three bytes left is
  an error, not a loop.
- **Bound the counts that size work.** Parameter, capture, local and outgoing-argument counts
  are not counts of encoded items, so a byte budget cannot bound them. They are bounded by a
  declared maximum instead. An implementation must choose one and state it.
- **Bound value nesting.** A constant nests; the Python implementation refuses beyond depth
  32, which is far above anything a compiler produces.
- **Refuse a cycle.** Child indices arrive from the file and may form one.
- **Refuse a table that is not the walk.** After decoding, a reader may compute the reachable
  set from the root and require it to equal the table, in order. This is cheap and it is what
  makes "no unreachable code" a property of the format rather than a hope.
- **Refuse trailing bytes.** An artefact that is longer than its contents is malformed.
- **Refuse unknown kinds, out-of-range unit indices and invalid integer signs.**

None of this makes an artefact *sound*. Decoding establishes that the bytes are a
well-formed tree of code; whether the instructions in it are meaningful is the job of the
bytecode validator (`menai_validate`), and whether they may be run unsandboxed is the
question [ADR-0091](adr/0091-the-vm-is-the-embedding-boundary.md) answers. A successful
decode is not a verdict.

## Trust

Bytecode is trusted by provenance. The release VM is memory-safe only for bytecode produced by
the matching compiler, so an artefact from elsewhere needs the checked configuration, which
verifies each operand at the point of use instead of trusting the compiler's analysis. A digest
says *which* bytes, not that they may be interpreted.

## Conformance

An implementation conforms to this document if:

1. It encodes every program in the repository's corpus to bytes that decode to a code object
   which encodes to the same bytes.
2. It refuses every truncation of a valid artefact, every artefact whose version tuple differs
   from its own, and every artefact with trailing bytes.
3. It never returns a partial object and never diverges on malformed input.

The reference implementation is `src/menai/bytecode/menai_artifact.py`; the corpus check is
`python -m tools.corpus_walk --round-trip`, which encodes, decodes and re-encodes all 124
programs in the repository — 5,089 code objects and 3.5 MB of artefacts — and requires
byte-identical output. A second implementation must be written from this document, not from
that module, and is then held to the same corpus.

The C implementation in `src/menai/vm/menai_vm_artifact.c` is checked by
`tools/artifact_check.c`, built against the VM core without the Python bridge: it decodes
each artefact, runs `menai_validate` over the result, re-encodes it and compares. One field
is excluded from the comparison: the `compiler_digest` is opaque provenance, not part of the
code object, so a reader does not retain it and a re-encode carries its own. Every other
byte must match.

## Worked example

`(let ((f (lambda (x) (integer+ x 1)))) (f 41))`, encoded with diagnostics. The header, the
single unit record and its diagnostics, and the pool:

```text
0000  4d 4e 41 52             magic "MNAR"
0004  00 01                   format_version 1
0006  00 01                   flags: diagnostics present
0008  00 01                   language_version 1
000a  01 58                   opcode_count 344
000c  ea e3 29 f9             opcode_digest
0010  7e cb 4c a5 91 b7 d4 fe ae 54 46 28 e3 ec 8e 69
                              compiler_digest
0020  00 00 00 00 00 00 00 01
                              unit_count 1
0028  00 00 00 00 00 00 00 01
                              instruction_count 1
0030  20 13 00 00 00 00 00 00
                              one instruction word
0038  00 00 00 00 00 00 00 00
                              jump_table_count 0
0040  00 00 00 00 00 00 00 00
                              child_count 0
0048  00 00 00 00 00 00 00 00
                              param_count 0
0050  00 00 00 00 00 00 00 00
                              local_count 0
0058  00 00 00 00 00 00 00 00
                              outgoing_arg_slots 0
0060  00 00 00 00 00 00 00 00
                              capture_count 0
0068  00                      is_variadic 0
0069  00 00 00 00 00 00 00 08
                              diagnostics: name length 8
0071  3c 6d 6f 64 75 6c 65 3e
                              name "<module>"
0079  00 00 00 00 00 00 00 00
                              source_file length 0
0081  00 00 00 00 00 00 00 00
                              source_line 0
0089  00 00 00 00 00 00 00 01
                              constant_count 1
0091  02                      kind 2, integer
0092  01                      sign: positive
0093  00 00 00 01             limb_count 1
0097  00 00 00 2a             limb 42
```

The program is a single `RETURN` of the constant 42: the compiler folded the call. The
artefact is 155 bytes, and 40 of those are header. Note that a bigint limb and the limb count
stay 32-bit — they are the VM's `uint32_t` digits and the width a magnitude is defined over —
while every count of encoded items is 64-bit.
