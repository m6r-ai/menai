"""Differential tests for the VM's own decimal conversion.

`float->string` must print the same text Python's `repr` does for the same
double, and `string->float` must produce the same double Python's `float` does
for the same text.  The VM converts in both directions itself rather than
delegating to the host's strtod or printf, so that a result is a function of
the language and not of the C library a host happens to have (ADR-0082 D2).
These tests are that implementation's agreement with a second, independent one.

The values are converted in chunks: a Menai program's register file holds 4096
slots and a list of n terms occupies a slot per term.  The chunk size is a
property of how the test is written, not of the conversion — a chunk too large
to compile fails loudly rather than converting wrongly.
"""

import math
import random
import struct

from menai import Menai

_CHUNK = 200

_SEED = 20261222

_FIXED_DOUBLES = [
    0.0,
    -0.0,
    1.0,
    -1.0,
    0.1,
    0.2,
    0.3,
    0.5,
    3.141592653589793,
    2.718281828459045,
    1e16,
    1e17,
    1e22,
    1e23,
    1e-4,
    1e-5,
    1e-6,
    5e-324,
    2.2250738585072014e-308,
    1.7976931348623157e308,
    9007199254740992.0,
    9007199254740993.0,
    4503599627370496.5,
]

# Texts whose value both parsers must agree on, including the ends of the range
# where the nearest double is no longer finite: overflow to infinity and
# underflow to zero.
_FIXED_TEXTS = [
    "0",
    "-0",
    "0.0",
    "-0.0",
    "+0.0",
    "1",
    "1.",
    ".5",
    "+.5",
    "-.5",
    "00012.5",
    "1e0",
    "1E5",
    "1e+5",
    "1e-5",
    "1e400",
    "-1e400",
    "1e-400",
    "4.9406564584124654e-324",
    "2.4703282292062328e-324",
    "1.7976931348623157e308",
    "1.7976931348623159e308",
    "9007199254740993",
    "0.1",
    "0.3",
    " 42 ",
    "\t1.5\n",
    "  -2.5e-3  ",
    "inf",
    "+inf",
    "-inf",
    "INF",
    "Infinity",
    "-infinity",
    "nan",
    "NaN",
]


def _menai_string(text: str) -> str:
    """Render `text` as a Menai string literal."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{escaped}"'


def _random_double(rng: random.Random) -> float:
    """Return one finite double drawn from one of several shapes."""
    while True:
        shape = rng.randrange(4)

        if shape == 0:
            value = struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))[0]
        elif shape == 1:
            value = rng.uniform(-1.0, 1.0)
        elif shape == 2:
            value = float(rng.randrange(-10**17, 10**17))
        else:
            # A decimal that is not exact in binary at a random scale, which is
            # where a printer's exponent threshold and a parser's rounding bite.
            value = float(f"{rng.randrange(1, 10**9)}e{rng.randrange(-320, 300)}")

        if math.isfinite(value):
            return value


def _random_text(rng: random.Random) -> str:
    """Return a decimal string in the grammar both parsers accept."""
    digits = "".join(rng.choice("0123456789") for _ in range(rng.randrange(1, 20)))
    point = ""
    if rng.random() < 0.6:
        fraction = "".join(rng.choice("0123456789") for _ in range(rng.randrange(0, 20)))
        point = "." + fraction

    exponent = ""
    if rng.random() < 0.5:
        exponent = rng.choice("eE") + rng.choice(["", "+", "-"]) + str(rng.randrange(0, 400))

    text = f"{rng.choice(['', '-', '+'])}{digits}{point}{exponent}"
    if rng.random() < 0.2:
        text = " " * rng.randrange(1, 3) + text + " " * rng.randrange(1, 3)

    return text


def _runtime_list(literals: list[str], body: str) -> str:
    """
    Build an expression applying `body` to every literal, at run time.

    The literals are the field values of one struct and the body reads each
    back through its field, so no operand is a compile-time constant and the
    conversion is the VM's instruction rather than the constant folder's
    evaluation of it.  `body` names the field read as `(struct-get box 'f{index})`.
    """
    fields = " ".join(f"f{index}" for index in range(len(literals)))
    args = " ".join(literals)
    terms = " ".join(body.format(index=index) for index in range(len(literals)))
    return f"(let ((Record (struct ({fields})))) (let ((box (Record {args}))) (list {terms})))"


def _chunks(values: list) -> list[list]:
    """Split `values` into chunks small enough to compile as one expression."""
    return [values[start:start + _CHUNK] for start in range(0, len(values), _CHUNK)]


def _float_to_string(menai: Menai, values: list[float]) -> list[str]:
    """Convert every double through the VM's float->string instruction."""
    body = "(float->string (struct-get box 'f{index}))"
    converted: list[str] = []
    for chunk in _chunks(values):
        converted.extend(menai.evaluate(_runtime_list([repr(value) for value in chunk], body)))
    return converted


def _string_to_float(menai: Menai, texts: list[str]) -> list[float]:
    """Convert every text through the VM's string->float instruction."""
    body = "(string->float (struct-get box 'f{index}))"
    converted: list[float] = []
    for chunk in _chunks(texts):
        converted.extend(menai.evaluate(_runtime_list([_menai_string(text) for text in chunk], body)))
    return converted


class TestFloatToString:
    """float->string prints the text Python's repr prints."""

    def test_fixed_values(self, menai):
        """A double prints as repr prints it, including -0.0 and the subnormals."""
        assert _float_to_string(menai, _FIXED_DOUBLES) == [repr(value) for value in _FIXED_DOUBLES]

    def test_random_values(self, menai):
        """Arbitrary doubles print as repr prints them."""
        rng = random.Random(_SEED)
        values = [_random_double(rng) for _ in range(600)]
        assert _float_to_string(menai, values) == [repr(value) for value in values]

    def test_non_finite(self, menai):
        """Infinity and NaN print as repr prints them."""
        expression = (
            "(list (float->string (float-log 0.0))"
            " (float->string (float-neg (float-log 0.0)))"
            " (float->string (float- (float-log 0.0) (float-log 0.0))))"
        )
        assert menai.evaluate(expression) == [repr(float("-inf")), repr(float("inf")), repr(float("nan"))]


class TestStringToFloat:
    """string->float produces the double Python's float produces."""

    def test_fixed_texts(self, menai):
        """A fixed corpus of decimal texts parses as float parses it."""
        expected = [repr(float(text)) for text in _FIXED_TEXTS]
        assert [repr(value) for value in _string_to_float(menai, _FIXED_TEXTS)] == expected

    def test_random_texts(self, menai):
        """Random decimal texts parse as float parses them."""
        rng = random.Random(_SEED + 1)
        texts = [_random_text(rng) for _ in range(600)]
        expected = [repr(float(text)) for text in texts]
        assert [repr(value) for value in _string_to_float(menai, texts)] == expected

    def test_folded_and_runtime_agree(self, menai):
        """A folded constant and the run-time instruction produce the same double."""
        texts = [
            "1.5",
            "0.1",
            "1e400",
            "1e-400",
            "4.9406564584124654e-324",
            "2.4703282292062328e-324",
            "1.7976931348623159e308",
            " -2.5e-3 ",
            "inf",
            "nan",
        ]
        folded = [menai.evaluate(f"(string->float {_menai_string(text)})") for text in texts]
        runtime = _string_to_float(menai, texts)
        assert [repr(value) for value in folded] == [repr(value) for value in runtime]
