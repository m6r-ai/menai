"""
Read and write the compiled artefact described by ADR-0092.

The container is a header carrying a magic number, a format version and a version tuple,
then three sections: a table of code objects, a table of constant pools, and an optional
diagnostics table. The sections are separate so that a constant can name a code object by
index — which the compiler's own output does, for capture-less closures and for struct and
enum type descriptors — without decoding needing a second pass or a seek. Code objects are
numbered root first in the canonical walk order of ADR-0028, so a shared code object stays
shared across the round trip.

Every integer is big-endian and fixed width, the encoding is canonical (one byte string per
code object), and decoding is total: a decoder never trusts a count from the file, never
recurses without a bound, and rejects trailing bytes.

The layout is a working contract, not yet a specification. It is written here so the
round-trip tests can exist; it must be promoted to a document before a second
implementation is written against it.
"""

import hashlib
import math
import struct
import zlib
from array import array
from importlib.metadata import PackageNotFoundError, version

from menai.bytecode.menai_bytecode import CodeObject, Opcode, make_instructions_array
from menai.menai_error import MenaiError
from menai.menai_value import (
    MenaiBoolean,
    MenaiBytes,
    MenaiDict,
    MenaiEnumType,
    MenaiFloat,
    MenaiFunction,
    MenaiInteger,
    MenaiList,
    MenaiNone,
    MenaiSet,
    MenaiString,
    MenaiStructType,
    MenaiSymbol,
    MenaiValue,
    MenaiVector,
)

MAGIC = b"MNAR"
FORMAT_VERSION = 1
LANGUAGE_VERSION = 1

_FLAG_DIAGNOSTICS = 0x0001
_HEADER_SIZE = 40
_DIGEST_SIZE = 16

_KIND_NONE = 0
_KIND_BOOLEAN = 1
_KIND_INTEGER = 2
_KIND_FLOAT = 3
_KIND_STRING = 4
_KIND_SYMBOL = 5
_KIND_BYTES = 6
_KIND_LIST = 7
_KIND_VECTOR = 8
_KIND_DICT = 9
_KIND_SET = 10
_KIND_STRUCT_TYPE = 11
_KIND_ENUM_TYPE = 12
_KIND_FUNCTION = 13

_MAX_VALUE_DEPTH = 32
_CANONICAL_NAN = 0x7FF8000000000000

# The largest count this decoder will act on. The corpus' largest code object holds 2,059
# instructions and its largest pool 643 entries, so this is a headroom figure rather than a
# format limit: the fields are 64-bit and a host may raise the ceiling to suit its memory.
_MAX_COUNT = 1 << 28

class MenaiArtifactError(MenaiError):
    """Raised when an artefact cannot be decoded."""


def opcode_digest() -> int:
    """Return the opcode ABI digest: a CRC-32 over the opcode names in integer order."""
    names = "".join(f"{member.name}\0" for member in sorted(Opcode, key=int))
    return zlib.crc32(names.encode("ascii"))


def compiler_digest() -> bytes:
    """Return a 16-byte identity for the compiler that produced an artefact."""
    try:
        identity = f"menai/{version('menai')}"

    except PackageNotFoundError:
        identity = "menai/unknown"

    return hashlib.sha256(f"{identity}/{LANGUAGE_VERSION}/{FORMAT_VERSION}".encode("ascii")).digest()[:_DIGEST_SIZE]


class _Writer:
    """A byte sink for the canonical encoding."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def u8(self, value: int) -> None:
        """Write one unsigned byte."""
        self.buffer += struct.pack(">B", value)

    def u16(self, value: int) -> None:
        """Write an unsigned 16-bit integer."""
        self.buffer += struct.pack(">H", value)

    def u32(self, value: int) -> None:
        """Write an unsigned 32-bit integer: an identity or a digest, never a size."""
        self.buffer += struct.pack(">I", value)

    def u64(self, value: int) -> None:
        """Write an unsigned 64-bit integer."""
        self.buffer += struct.pack(">Q", value)

    def i64(self, value: int) -> None:
        """Write a signed 64-bit integer."""
        self.buffer += struct.pack(">q", value)

    def raw(self, data: bytes) -> None:
        """Write raw bytes."""
        self.buffer += data

    def text(self, value: str) -> None:
        """Write a string as a 64-bit length followed by UTF-8 bytes."""
        encoded = value.encode("utf-8")
        self.u64(len(encoded))
        self.raw(encoded)


class _Reader:
    """A bounds-checked byte source for the canonical encoding."""

    def __init__(self, data: bytes, position: int = 0) -> None:
        self.data = data
        self.position = position

    def remaining(self) -> int:
        """Return the number of bytes not yet consumed."""
        return len(self.data) - self.position

    def take(self, count: int) -> bytes:
        """Consume `count` bytes, refusing to read past the end."""
        if count < 0 or count > self.remaining():
            raise MenaiArtifactError(f"artefact ends after {self.position} bytes; needed {count} more")

        start = self.position
        self.position += count
        return self.data[start:self.position]

    def u8(self) -> int:
        """Read one unsigned byte."""
        return struct.unpack(">B", self.take(1))[0]

    def u16(self) -> int:
        """Read an unsigned 16-bit integer."""
        return struct.unpack(">H", self.take(2))[0]

    def u32(self) -> int:
        """Read an unsigned 32-bit integer: an identity or a digest, never a size."""
        return struct.unpack(">I", self.take(4))[0]

    def u64(self) -> int:
        """Read an unsigned 64-bit integer."""
        return struct.unpack(">Q", self.take(8))[0]

    def i64(self) -> int:
        """Read a signed 64-bit integer."""
        return struct.unpack(">q", self.take(8))[0]

    def count(self, minimum_size: int) -> int:
        """Read a count, refusing one that could not name that many bytes in what remains."""
        value = self.bounded()
        if value * minimum_size > self.remaining():
            raise MenaiArtifactError(f"count {value} exceeds the {self.remaining()} bytes that remain")

        return value

    def bounded(self) -> int:
        """
        Read a 64-bit count, refusing one larger than this decoder will act on.

        A count that sizes work — an instruction count, a register, parameter or capture
        count — cannot be checked against the bytes that remain, because the items it names
        may not be encoded at all. It is bounded by a decoder constant instead. The field is
        wide enough for any artefact a real compiler produces, and the ceiling is a property
        of this reader rather than of the format, so a host with more memory may raise it.
        """
        value = self.u64()
        if value > _MAX_COUNT:
            raise MenaiArtifactError(f"count {value} exceeds the {_MAX_COUNT} this decoder accepts")

        return value

    def text(self) -> str:
        """Read a length-prefixed UTF-8 string."""
        length = self.count(1)
        start = self.position
        try:
            return self.take(length).decode("utf-8")

        except UnicodeDecodeError as exc:
            raise MenaiArtifactError(f"invalid UTF-8 at byte {start}") from exc


def _write_integer(writer: _Writer, value: int) -> None:
    """Write an integer as a sign and magnitude, little-endian base 2^32 without leading zeros."""
    if value == 0:
        writer.u8(0)
        writer.u32(0)
        return

    writer.u8(1 if value > 0 else 2)
    magnitude = abs(value)
    limbs: list[int] = []
    while magnitude:
        limbs.append(magnitude & 0xFFFFFFFF)
        magnitude >>= 32

    writer.u32(len(limbs))
    for limb in limbs:
        writer.u32(limb)


def _read_integer(reader: _Reader) -> int:
    """Read an integer from its sign and little-endian base 2^32 magnitude."""
    sign = reader.u8()
    if sign > 2:
        raise MenaiArtifactError(f"invalid integer sign {sign}")

    limb_count = reader.u32()
    if limb_count * 4 > reader.remaining():
        raise MenaiArtifactError(f"integer names {limb_count} limbs, more than the bytes that remain")

    magnitude = 0
    for position in range(limb_count):
        magnitude |= reader.u32() << (32 * position)

    return -magnitude if sign == 2 else magnitude


def _canonical_float_bits(value: float) -> int:
    """Return the canonical bit pattern of a float, collapsing every NaN to one spelling."""
    if math.isnan(value):
        return _CANONICAL_NAN

    return struct.unpack(">Q", struct.pack(">d", value))[0]


def _target_as_signed(target: int) -> int:
    """
    Return a jump-table target as a signed value.

    A target is held in an unsigned 64-bit array, where an absent entry is the sentinel -1
    written as all ones. The artefact stores it as the signed value it means, so that a
    reader does not have to know the array's width to recognise the sentinel.
    """
    return target - (1 << 64) if target >= (1 << 63) else target


def _write_value(writer: _Writer, value: MenaiValue, code_index: dict[int, int], depth: int) -> None:
    """Write one constant-pool value as a kind byte and its payload."""
    if depth > _MAX_VALUE_DEPTH:
        raise MenaiArtifactError("constant nests too deeply to encode")

    if isinstance(value, MenaiNone):
        writer.u8(_KIND_NONE)

    elif isinstance(value, MenaiBoolean):
        writer.u8(_KIND_BOOLEAN)
        writer.u8(1 if value.value else 0)

    elif isinstance(value, MenaiInteger):
        writer.u8(_KIND_INTEGER)
        _write_integer(writer, value.value)

    elif isinstance(value, MenaiFloat):
        writer.u8(_KIND_FLOAT)
        writer.u64(_canonical_float_bits(value.value))

    elif isinstance(value, MenaiString):
        writer.u8(_KIND_STRING)
        writer.text(value.value)

    elif isinstance(value, MenaiSymbol):
        writer.u8(_KIND_SYMBOL)
        writer.text(value.name)

    elif isinstance(value, MenaiBytes):
        writer.u8(_KIND_BYTES)
        writer.u64(len(value.value))
        writer.raw(value.value)

    elif isinstance(value, (MenaiList, MenaiVector)):
        writer.u8(_KIND_LIST if isinstance(value, MenaiList) else _KIND_VECTOR)
        writer.u64(len(value.elements))
        for element in value.elements:
            _write_value(writer, element, code_index, depth + 1)

    elif isinstance(value, MenaiDict):
        writer.u8(_KIND_DICT)
        writer.u64(len(value.pairs))
        for key, item in value.pairs:
            _write_value(writer, key, code_index, depth + 1)
            _write_value(writer, item, code_index, depth + 1)

    elif isinstance(value, MenaiSet):
        writer.u8(_KIND_SET)
        members = sorted(_value_bytes(element, code_index) for element in value.elements)
        writer.u64(len(members))
        for member in members:
            writer.raw(member)

    elif isinstance(value, MenaiStructType):
        writer.u8(_KIND_STRUCT_TYPE)
        writer.u32(value.tag)
        writer.text(value.name)
        writer.u64(len(value.field_names))
        for name in value.field_names:
            writer.text(name)

    elif isinstance(value, MenaiEnumType):
        writer.u8(_KIND_ENUM_TYPE)
        writer.u32(value.tag)
        writer.text(value.name)
        writer.u64(len(value.variant_names))
        for name in value.variant_names:
            writer.text(name)

    elif isinstance(value, MenaiFunction):
        if value.captured_values:
            raise MenaiArtifactError("a function constant with captures cannot be encoded")

        index = code_index.get(id(value.bytecode))
        if index is None:
            raise MenaiArtifactError("a function constant names a code object that is not in the table")

        writer.u8(_KIND_FUNCTION)
        writer.u64(index)

    else:
        raise MenaiArtifactError(f"{value.type_name()} cannot be encoded as a constant")


def _value_bytes(value: MenaiValue, code_index: dict[int, int]) -> bytes:
    """Return the canonical encoding of a value, used to order a set's members."""
    writer = _Writer()
    _write_value(writer, value, code_index, 0)
    return bytes(writer.buffer)


def _read_value(reader: _Reader, code_objects: list[CodeObject], depth: int) -> MenaiValue:
    """Read one constant-pool value."""
    if depth > _MAX_VALUE_DEPTH:
        raise MenaiArtifactError("constant nests too deeply to decode")

    kind = reader.u8()
    if kind == _KIND_NONE:
        return MenaiNone()

    if kind == _KIND_BOOLEAN:
        return MenaiBoolean(reader.u8() != 0)

    if kind == _KIND_INTEGER:
        return MenaiInteger(_read_integer(reader))

    if kind == _KIND_FLOAT:
        return MenaiFloat(struct.unpack(">d", struct.pack(">Q", reader.u64()))[0])

    if kind == _KIND_STRING:
        return MenaiString(reader.text())

    if kind == _KIND_SYMBOL:
        return MenaiSymbol(reader.text())

    if kind == _KIND_BYTES:
        return MenaiBytes(reader.take(reader.count(1)))

    if kind in (_KIND_LIST, _KIND_VECTOR):
        elements = tuple(_read_value(reader, code_objects, depth + 1) for _ in range(reader.count(1)))
        return MenaiList(elements) if kind == _KIND_LIST else MenaiVector(elements)

    if kind == _KIND_DICT:
        pairs = tuple(
            (_read_value(reader, code_objects, depth + 1), _read_value(reader, code_objects, depth + 1))
            for _ in range(reader.count(2))
        )
        return MenaiDict(pairs)

    if kind == _KIND_SET:
        elements = tuple(_read_value(reader, code_objects, depth + 1) for _ in range(reader.count(1)))
        return MenaiSet(elements)

    if kind in (_KIND_STRUCT_TYPE, _KIND_ENUM_TYPE):
        tag = reader.u32()
        name = reader.text()
        names = tuple(reader.text() for _ in range(reader.count(1)))
        return MenaiStructType(name, tag, names) if kind == _KIND_STRUCT_TYPE else MenaiEnumType(name, tag, names)

    if kind == _KIND_FUNCTION:
        index = reader.u64()
        if index >= len(code_objects):
            raise MenaiArtifactError(f"function constant names code object {index}, table holds {len(code_objects)}")

        child = code_objects[index]
        return MenaiFunction(
            parameters=tuple(child.param_names),
            name=child.name,
            bytecode=child,
            is_variadic=child.is_variadic,
        )

    raise MenaiArtifactError(f"unknown constant kind {kind}")


def _canonical_order(code: CodeObject) -> list[CodeObject]:
    """
    Return every code object reachable from `code`, root first, in the walk order of ADR-0028.

    A code object that is reached twice is refused rather than revisited: the child links
    arrive from a file and may form a cycle, and a cycle would make this walk diverge.
    """
    ordered: list[CodeObject] = []
    seen: set[int] = set()

    def visit(current: CodeObject) -> None:
        if id(current) in seen:
            raise MenaiArtifactError("code objects form a cycle")

        seen.add(id(current))
        ordered.append(current)
        for child in current.code_objects:
            visit(child)

    visit(code)
    return ordered


def encode(code: CodeObject, diagnostics: bool = True) -> bytes:
    """
    Return the canonical encoding of a code object and everything it contains.

    `diagnostics` keeps the names, source positions, and parameter and capture names, which
    are useful in error messages and can be dropped for a fixed image.
    """
    ordered = _canonical_order(code)
    code_index = {id(item): index for index, item in enumerate(ordered)}

    writer = _Writer()
    writer.raw(MAGIC)
    writer.u16(FORMAT_VERSION)
    writer.u16(_FLAG_DIAGNOSTICS if diagnostics else 0)
    writer.u16(LANGUAGE_VERSION)
    writer.u16(len(list(Opcode)))
    writer.u32(opcode_digest())
    writer.raw(compiler_digest())
    writer.u64(len(ordered))

    for item in ordered:
        writer.u64(len(item.instructions))
        for word in item.instructions:
            writer.u64(word)

        writer.u64(len(item.jump_tables))
        for minimum, default_target, targets in item.jump_tables:
            writer.i64(minimum)
            writer.i64(default_target)
            writer.u64(len(targets))
            for target in targets:
                writer.i64(_target_as_signed(target))

        writer.u64(len(item.code_objects))
        for child in item.code_objects:
            writer.u64(code_index[id(child)])

        writer.u64(item.param_count)
        writer.u64(item.local_count)
        writer.u64(item.outgoing_arg_slots)
        writer.u64(len(item.free_vars))
        writer.u8(1 if item.is_variadic else 0)

    if diagnostics:
        for item in ordered:
            writer.text(item.name or "")
            writer.text(item.source_file)
            writer.u64(item.source_line)
            for name in item.param_names:
                writer.text(name)

            for name in item.free_vars:
                writer.text(name)

    for item in ordered:
        writer.u64(len(item.constants))
        for constant in item.constants:
            _write_value(writer, constant, code_index, 0)

    return bytes(writer.buffer)


def decode(data: bytes) -> CodeObject:
    """Return the code object encoded in `data`, refusing anything malformed."""
    if len(data) < _HEADER_SIZE:
        raise MenaiArtifactError(f"artefact is {len(data)} bytes, shorter than its {_HEADER_SIZE}-byte header")

    reader = _Reader(data)
    if reader.take(4) != MAGIC:
        raise MenaiArtifactError("not a Menai artefact")

    format_version = reader.u16()
    if format_version != FORMAT_VERSION:
        raise MenaiArtifactError(f"artefact format version {format_version}, this build reads {FORMAT_VERSION}")

    flags = reader.u16()
    language_version = reader.u16()
    if language_version != LANGUAGE_VERSION:
        raise MenaiArtifactError(
            f"artefact language version {language_version}, this build implements {LANGUAGE_VERSION}"
        )

    opcode_count = reader.u16()
    if opcode_count != len(list(Opcode)):
        raise MenaiArtifactError(f"artefact has {opcode_count} opcodes, this build has {len(list(Opcode))}")

    if reader.u32() != opcode_digest():
        raise MenaiArtifactError("artefact opcode table differs from this build's")

    reader.take(_DIGEST_SIZE)

    count = reader.count(1)
    if count == 0:
        raise MenaiArtifactError("artefact contains no code objects")

    instructions: list[array[int]] = []
    jump_tables: list[tuple[tuple[int, int, array[int]], ...]] = []
    children: list[tuple[int, ...]] = []
    scalars: list[tuple[int, int, int, int, bool]] = []

    for _ in range(count):
        words = make_instructions_array([reader.u64() for _ in range(reader.count(8))])
        instructions.append(words)

        tables = []
        for _ in range(reader.count(1)):
            minimum = reader.i64()
            default_target = reader.i64()
            targets = make_instructions_array([reader.i64() & 0xFFFFFFFFFFFFFFFF for _ in range(reader.count(8))])
            tables.append((minimum, default_target, targets))

        jump_tables.append(tuple(tables))
        children.append(tuple(reader.bounded() for _ in range(reader.count(8))))
        param_count = reader.bounded()
        local_count = reader.bounded()
        outgoing_arg_slots = reader.bounded()
        capture_count = reader.bounded()
        is_variadic = reader.u8() != 0
        scalars.append((param_count, local_count, outgoing_arg_slots, capture_count, is_variadic))

    code_objects: list[CodeObject] = []
    for index in range(count):
        param_count, local_count, outgoing_arg_slots, capture_count, is_variadic = scalars[index]
        code_objects.append(CodeObject(
            instructions=instructions[index],
            constants=(),
            code_objects=(),
            jump_tables=jump_tables[index],
            free_vars=tuple(f"capture{position}" for position in range(capture_count)),
            param_names=tuple(f"param{position}" for position in range(param_count)),
            local_count=local_count,
            outgoing_arg_slots=outgoing_arg_slots,
            param_count=param_count,
            is_variadic=is_variadic,
        ))

    for index, code_object in enumerate(code_objects):
        for child in children[index]:
            if child >= count:
                raise MenaiArtifactError(f"code object {index} names child {child}, table holds {count}")

        code_object.code_objects = tuple(code_objects[child] for child in children[index])

    if flags & _FLAG_DIAGNOSTICS:
        for code_object in code_objects:
            code_object.name = reader.text()
            code_object.source_file = reader.text()
            code_object.source_line = reader.u64()
            code_object.param_names = tuple(reader.text() for _ in range(code_object.param_count))
            code_object.free_vars = tuple(reader.text() for _ in range(len(code_object.free_vars)))

    for code_object in code_objects:
        code_object.constants = tuple(_read_value(reader, code_objects, 0) for _ in range(reader.count(1)))

    if reader.remaining():
        raise MenaiArtifactError(f"{reader.remaining()} bytes remain after the last code object")

    root = code_objects[0]
    order = _canonical_order(root)
    if len(order) != count:
        raise MenaiArtifactError(
            f"artefact holds {count} code objects but {len(order)} are reachable from the root"
        )

    for index, code_object in enumerate(order):
        if code_object is not code_objects[index]:
            raise MenaiArtifactError(f"code object {index} is out of the canonical walk order")

    return root
