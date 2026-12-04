from __future__ import annotations

from dataclasses import dataclass

from menai_benchmark import BenchmarkCase, BenchmarkSuite, MenaiProgram

_ITERATIONS = 5

# Each case encodes the value `gif-decode` produces for the fixture of the same
# name in the `gif-decode` suite, so the write and read directions describe the
# same six files and can be compared.  The value is built as a Menai expression
# rather than decoded from bytes, which keeps the timed section to encoding
# alone; the vector literals fold to constants, so only the encoder's work is
# measured.
#
# `animation-16-frames-48x48` holds exactly the pixels of `still-192x192`,
# divided into sixteen frames rather than one, so the pair measures the
# per-frame cost against the per-pixel cost.
#
# `still-256x256` is the largest case and the most expensive: noise in 256
# colours is close to incompressible, so the encoder emits an output byte for
# almost every input pixel, which is the path whose cost grows with the output.

_LONG_COMMENT = "gif benchmark comment " * 20


@dataclass(frozen=True)
class _Frame:
    """One frame of a fixture value, as the decoder reports it."""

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
    """A fixture value: its screen, colour tables, extensions and frames."""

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


def _palette(count: int) -> list[tuple[int, int, int]]:
    """Return a deterministic colour table of `count` entries."""
    return [((i * 7) % 256, (i * 29 + 40) % 256, (255 - i * 3) % 256) for i in range(count)]


def _palette_expr(count: int | None) -> str:
    """Return a Menai expression constructing a colour table, or the value #none."""
    if count is None:
        return "#none"

    entries = " ".join(f"(vector {red} {green} {blue})" for red, green, blue in _palette(count))
    return f"(vector {entries})"


def _index(pattern: str, x: int, y: int, count: int) -> int:
    """Return the palette index a pattern gives the pixel at screen position (x, y)."""
    if pattern == "noise":
        return (x * 71 + y * 137 + (x * y) % 251) % count

    if pattern == "gradient":
        return (x + y) % count

    return ((x // 4) + (y // 4) * 3) % count


def _pixels_expr(frame: _Frame, count: int) -> str:
    """Return a Menai expression constructing a frame's pixel grid in raster order."""
    rows = " ".join(
        "(vector " + " ".join(str(_index(frame.pattern, frame.left + x, frame.top + y, count))
                              for x in range(frame.width)) + ")"
        for y in range(frame.height)
    )
    return f"(vector {rows})"


def _frame_expr(frame: _Frame, count: int) -> str:
    """Return a Menai expression constructing one frame dict."""
    interlaced = "#t" if frame.interlaced else "#f"
    transparent = "#none" if frame.transparent_index is None else str(frame.transparent_index)
    return (
        f'(dict "left" {frame.left}'
        f' "top" {frame.top}'
        f' "width" {frame.width}'
        f' "height" {frame.height}'
        f' "interlaced" {interlaced}'
        f' "palette" {_palette_expr(frame.palette_size)}'
        f' "delay" {frame.delay}'
        f' "disposal" {frame.disposal}'
        f' "transparent-index" {transparent}'
        f' "pixels" {_pixels_expr(frame, count)})'
    )


def _applications_expr(fixture: _Fixture) -> str:
    """Return a Menai expression constructing the application extensions."""
    if not fixture.loop:
        return "(vector)"

    return '(vector (dict "identifier" "NETSCAPE2.0" "data" (string-hex->bytes "010000")))'


def _comments_expr(fixture: _Fixture) -> str:
    """Return a Menai expression constructing the comments."""
    if not fixture.comments:
        return "(vector)"

    return "(vector " + " ".join(f'"{comment}"' for comment in fixture.comments) + ")"


def _frame_count(fixture: _Fixture, frame: _Frame) -> int:
    """Return the size of the colour table a frame's indices address."""
    count = frame.palette_size if frame.palette_size is not None else fixture.palette_size
    if count is None:
        raise ValueError(f"a frame of fixture '{fixture.name}' addresses no colour table")

    return count


def _container_expr(fixture: _Fixture) -> str:
    """Return a Menai expression constructing the file's value tree."""
    header = (
        f'(dict "version" "GIF89a"'
        f' "width" {fixture.width}'
        f' "height" {fixture.height}'
        f' "colour-resolution" 7'
        f' "sorted" #f'
        f' "background-index" 0'
        f' "aspect-ratio" 0)'
    )

    frames = " ".join(
        _frame_expr(frame, _frame_count(fixture, frame))
        for frame in fixture.frames
    )
    meta = f'(dict "format" "gif" "frames" {len(fixture.frames)})'
    return (
        f'(dict "header" {header}'
        f' "palette" {_palette_expr(fixture.palette_size)}'
        f' "applications" {_applications_expr(fixture)}'
        f' "comments" {_comments_expr(fixture)}'
        f' "frames" (vector {frames})'
        f' "meta" {meta})'
    )


def _to_menai_expr(container_expr: str) -> str:
    """Wrap a container expression in an encode call."""
    return f'(let ((gif (import "gif-encode"))) ((:: gif encode) {container_expr}))'


class Suite(BenchmarkSuite):
    """Benchmark suite for the Menai GIF encoder."""

    name = "gif-encode"
    description = "Encode GIF values: still, interlaced, animated and local-palette cases."

    def cases(self) -> list[BenchmarkCase]:
        """Return one case per value to encode."""
        return [
            BenchmarkCase(
                name=fixture.name,
                input=_container_expr(fixture),
                iterations=_ITERATIONS,
            )
            for fixture in _FIXTURES
        ]

    def menai_program(self) -> MenaiProgram:
        """Return the GIF encode expression, built from the case's value tree."""
        return MenaiProgram(expression=_to_menai_expr)
