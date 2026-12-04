from __future__ import annotations

import struct
from dataclasses import dataclass

from menai_benchmark import BenchmarkCase, BenchmarkSuite, MenaiProgram

_ITERATIONS = 5

_EXPR = '(let ((gif (import "gif-decode"))) ((:: gif decode) (dict-get inputs "input-data")))'

# The fixtures are GIF files written by the small encoder at the end of this
# module from the frame spec each case declares.  Writing them from fixed
# constants keeps every fixture a pure function of them, so every machine and
# every run produces byte-identical input and no binary file is committed.  It
# also lets a case choose the pixel pattern that exercises the path it exists
# for: `noise` is high-entropy and fills the LZW dictionary until it restarts,
# `gradient` compresses into long runs and so builds deep dictionary entries,
# and `tiles` sits between them.
#
# LZW decompression is where the decoder's cost is, so the cases differ mainly in
# how many codes the stream holds: a long run costs one code per phrase, noise
# costs close to one code per pixel.
#
# `still-256x256` is the largest case and the most expensive: noise in 256
# colours makes close to one code per pixel and fills the LZW dictionary until it
# restarts, so it is the case that measures the per-code path at scale.
# `animation-16-frames-48x48` holds exactly the pixels of `still-192x192`, drawn
# with the same pattern and divided into sixteen frames rather than one, so the
# pair measures the per-frame cost against the per-pixel cost.

_LONG_COMMENT = "gif benchmark comment " * 20


@dataclass(frozen=True)
class _Frame:
    """One frame of a fixture file, as its image descriptor and extensions describe it."""

    left: int
    top: int
    width: int
    height: int
    interlaced: bool
    palette_size: int | None
    pattern: str
    delay: int
    disposal: int
    transparent_index: int | None


@dataclass(frozen=True)
class _Fixture:
    """A fixture GIF file: its screen, colour tables, extensions and frames."""

    name: str
    width: int
    height: int
    palette_size: int | None
    loop: bool
    comments: tuple[str, ...]
    frames: tuple[_Frame, ...]


_FIXTURES: tuple[_Fixture, ...] = (
    _Fixture(
        name="still-64x64",
        width=64,
        height=64,
        palette_size=16,
        loop=False,
        comments=(),
        frames=(
            _Frame(
                left=0,
                top=0,
                width=64,
                height=64,
                interlaced=False,
                palette_size=None,
                pattern="tiles",
                delay=0,
                disposal=0,
                transparent_index=None,
            ),
        ),
    ),
    _Fixture(
        name="still-128x128",
        width=128,
        height=128,
        palette_size=256,
        loop=False,
        comments=(),
        frames=(
            _Frame(
                left=0,
                top=0,
                width=128,
                height=128,
                interlaced=False,
                palette_size=None,
                pattern="noise",
                delay=0,
                disposal=0,
                transparent_index=None,
            ),
        ),
    ),
    _Fixture(
        name="still-192x192",
        width=192,
        height=192,
        palette_size=64,
        loop=False,
        comments=(),
        frames=(
            _Frame(
                left=0,
                top=0,
                width=192,
                height=192,
                interlaced=False,
                palette_size=None,
                pattern="gradient",
                delay=0,
                disposal=0,
                transparent_index=None,
            ),
        ),
    ),
    _Fixture(
        name="still-256x256",
        width=256,
        height=256,
        palette_size=256,
        loop=False,
        comments=(),
        frames=(
            _Frame(
                left=0,
                top=0,
                width=256,
                height=256,
                interlaced=False,
                palette_size=None,
                pattern="noise",
                delay=0,
                disposal=0,
                transparent_index=None,
            ),
        ),
    ),
    _Fixture(
        name="interlaced-128x96",
        width=128,
        height=96,
        palette_size=32,
        loop=False,
        comments=(),
        frames=(
            _Frame(
                left=0,
                top=0,
                width=128,
                height=96,
                interlaced=True,
                palette_size=None,
                pattern="gradient",
                delay=0,
                disposal=0,
                transparent_index=None,
            ),
        ),
    ),
    _Fixture(
        name="animation-16-frames-48x48",
        width=192,
        height=192,
        palette_size=128,
        loop=True,
        comments=(),
        frames=tuple(
            _Frame(
                left=(index % 4) * 48,
                top=(index // 4) * 48,
                width=48,
                height=48,
                interlaced=False,
                palette_size=None,
                pattern="gradient",
                delay=4 + index,
                disposal=index % 3,
                transparent_index=0 if index % 4 == 0 else None,
            )
            for index in range(16)
        ),
    ),
    _Fixture(
        name="local-palettes-3-frames-64x64",
        width=64,
        height=192,
        palette_size=None,
        loop=False,
        comments=("gif benchmark fixture", _LONG_COMMENT),
        frames=tuple(
            _Frame(
                left=0,
                top=64 * index,
                width=64,
                height=64,
                interlaced=False,
                palette_size=(8, 16, 32)[index],
                pattern=("tiles", "gradient", "noise")[index],
                delay=0,
                disposal=0,
                transparent_index=None,
            )
            for index in range(3)
        ),
    ),
)

_cache: dict[str, bytes] = {}


def _palette(count: int) -> list[tuple[int, int, int]]:
    """Return a deterministic colour table of `count` entries."""
    return [((i * 7) % 256, (i * 29 + 40) % 256, (255 - i * 3) % 256) for i in range(count)]


def _palette_bytes(palette: list[tuple[int, int, int]]) -> bytes:
    """Return a colour table's bytes, three per entry."""
    return b"".join(bytes(entry) for entry in palette)


def _table_size_field(count: int) -> int:
    """Return a colour table's packed size field, which is one less than its exponent."""
    return count.bit_length() - 2


def _min_code_size(count: int) -> int:
    """Return the LZW minimum code size an encoder derives from a colour table."""
    bits = 1
    while (1 << bits) < count:
        bits += 1

    return max(bits, 2)


def _index(pattern: str, x: int, y: int, count: int) -> int:
    """Return the palette index a pattern gives the pixel at screen position (x, y)."""
    if pattern == "noise":
        return (x * 71 + y * 137 + (x * y) % 251) % count

    if pattern == "gradient":
        return (x + y) % count

    return ((x // 4) + (y // 4) * 3) % count


def _grid(frame: _Frame, count: int) -> list[list[int]]:
    """Return a frame's palette indices in raster order, row by row."""
    return [
        [_index(frame.pattern, frame.left + x, frame.top + y, count) for x in range(frame.width)]
        for y in range(frame.height)
    ]


def _interlace_order(height: int) -> list[int]:
    """Return the row indices of an interlaced image in the order a file stores them."""
    order: list[int] = []
    for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)):
        order.extend(range(start, height, step))

    return order


class _BitWriter:
    """Packs LZW codes least-significant bit first, which is how a GIF file stores them."""

    def __init__(self) -> None:
        """Start an empty output with no pending bits."""
        self._out = bytearray()
        self._bits = 0
        self._count = 0

    def write(self, code: int, width: int) -> None:
        """Append the low `width` bits of a code."""
        self._bits |= code << self._count
        self._count += width
        while self._count >= 8:
            self._out.append(self._bits & 0xFF)
            self._bits >>= 8
            self._count -= 8

    def flush(self) -> bytes:
        """Pad the final byte with zero bits and return the written bytes."""
        if self._count > 0:
            self._out.append(self._bits & 0xFF)
            self._bits = 0
            self._count = 0

        return bytes(self._out)


def _lzw_compress(indices: bytes, min_code_size: int) -> bytes:
    """
    Compress palette indices to an LZW code stream.

    The dictionary and the code-size growth mirror `gif-encode`'s compressor, so
    a fixture's image data is exactly the stream that module writes for the same
    indices.
    """
    clear_code = 1 << min_code_size
    end_code = clear_code + 1
    width = min_code_size + 1
    next_code = end_code + 1
    table: dict[int, int] = {}

    writer = _BitWriter()
    writer.write(clear_code, width)

    prefix: int | None = None
    for index in indices:
        if prefix is None:
            prefix = index
            continue

        key = prefix * 256 + index
        known = table.get(key)
        if known is not None:
            prefix = known
            continue

        writer.write(prefix, width)
        if next_code == 4096:
            writer.write(clear_code, width)
            prefix = index
            width = min_code_size + 1
            next_code = end_code + 1
            table = {}

        else:
            table[key] = next_code
            if next_code == (1 << width) and width < 12:
                width += 1

            next_code += 1
            prefix = index

    if prefix is not None:
        writer.write(prefix, width)

    writer.write(end_code, width)
    return writer.flush()


def _sub_blocks(data: bytes) -> bytes:
    """Return `data` as a chain of length-prefixed sub-blocks, ended by an empty one."""
    out = bytearray()
    for start in range(0, len(data), 255):
        chunk = data[start:start + 255]
        out.append(len(chunk))
        out += chunk

    out.append(0)
    return bytes(out)


def _control_bytes(frame: _Frame) -> bytes:
    """Return a frame's graphic control extension, or nothing when it carries none."""
    if frame.delay == 0 and frame.disposal == 0 and frame.transparent_index is None:
        return b""

    transparent = 0 if frame.transparent_index is None else frame.transparent_index
    packed = (frame.disposal << 2) | (0 if frame.transparent_index is None else 1)
    return b"\x21\xf9\x04" + bytes((packed,)) + struct.pack("<H", frame.delay) + bytes((transparent, 0))


def _frame_bytes(frame: _Frame, count: int) -> bytes:
    """Return a frame's control extension, image descriptor, colour table and image data."""
    rows = _grid(frame, count)
    order = _interlace_order(frame.height) if frame.interlaced else list(range(frame.height))
    indices = bytes(index for y in order for index in rows[y])

    packed = 0x40 if frame.interlaced else 0
    local = b""
    if frame.palette_size is not None:
        packed |= 0x80 | _table_size_field(frame.palette_size)
        local = _palette_bytes(_palette(frame.palette_size))

    min_code_size = _min_code_size(count)
    return b"".join([
        _control_bytes(frame),
        b"\x2c",
        struct.pack("<HHHH", frame.left, frame.top, frame.width, frame.height),
        bytes((packed,)),
        local,
        bytes((min_code_size,)),
        _sub_blocks(_lzw_compress(indices, min_code_size)),
    ])


def _build(fixture: _Fixture) -> bytes:
    """Build a GIF file from a fixture spec."""
    packed = 7 << 4
    table = b""
    if fixture.palette_size is not None:
        packed |= 0x80 | _table_size_field(fixture.palette_size)
        table = _palette_bytes(_palette(fixture.palette_size))

    parts = [
        b"GIF89a",
        struct.pack("<HH", fixture.width, fixture.height),
        bytes((packed, 0, 0)),
        table,
    ]

    if fixture.loop:
        parts.append(b"\x21\xff\x0bNETSCAPE2.0" + b"\x03\x01\x00\x00\x00")

    for comment in fixture.comments:
        parts.append(b"\x21\xfe" + _sub_blocks(comment.encode("ascii")))

    for frame in fixture.frames:
        count = frame.palette_size if frame.palette_size is not None else fixture.palette_size
        if count is None:
            raise ValueError(f"a frame of fixture '{fixture.name}' addresses no colour table")

        parts.append(_frame_bytes(frame, count))

    parts.append(b"\x3b")
    return b"".join(parts)


def _fixture_bytes(name: str) -> bytes:
    """Return the fixture bytes for a name, generating them on first use."""
    cached = _cache.get(name)
    if cached is not None:
        return cached

    for fixture in _FIXTURES:
        if fixture.name == name:
            data = _build(fixture)
            _cache[name] = data
            return data

    raise KeyError(f"unknown GIF fixture: {name}")


class Suite(BenchmarkSuite):
    """Benchmark suite for the Menai GIF decoder."""

    name = "gif-decode"
    description = "Decode GIF files: still, interlaced, animated and local-palette cases."

    def cases(self) -> list[BenchmarkCase]:
        """Return one case per fixture file."""
        return [
            BenchmarkCase(
                name=fixture.name,
                input=fixture.name,
                iterations=_ITERATIONS,
            )
            for fixture in _FIXTURES
        ]

    def menai_program(self) -> MenaiProgram:
        """Return the GIF decode expression, reading fixture bytes as its input."""
        return MenaiProgram(
            expression=_EXPR,
            fixture=_fixture_bytes,
        )
