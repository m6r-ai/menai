"""Differential tests for the language's own transcendentals (ADR-0093).

Each operation is defined by the VM's implementation and documented with an
error bound, not by the host's math library (ADR-0082 D2).  These tests check
the bound against an independent high-precision oracle — Python's `decimal`,
which is correctly rounded and is not libm — and check that a folded constant
and the run-time instruction agree exactly.
"""

import math
import random
import struct
from decimal import Decimal, localcontext

from menai import Menai

_CHUNK = 200
_SEED = 20261223

# The stated bound: one unit in the last place.
_BOUND_ULPS = 1


def _ulps(a: float, b: float) -> int:
    """Distance between two doubles in units in the last place."""
    if math.isnan(a) and math.isnan(b):
        return 0

    if math.isnan(a) or math.isnan(b):
        return 10**9

    if math.isinf(a) or math.isinf(b):
        return 0 if a == b else 10**9

    if a == b:
        return 0

    ia = struct.unpack("<q", struct.pack("<d", a))[0]
    ib = struct.unpack("<q", struct.pack("<d", b))[0]
    if ia < 0:
        ia = -(ia & 0x7FFFFFFFFFFFFFFF)

    if ib < 0:
        ib = -(ib & 0x7FFFFFFFFFFFFFFF)

    return abs(ia - ib)


def _oracle_exp(x: float) -> float:
    """e^x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float(Decimal(x).exp())


def _oracle_log(x: float) -> float:
    """ln x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float(Decimal(x).ln())


def _oracle_log2(x: float) -> float:
    """log2 x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float(Decimal(x).ln() / Decimal(2).ln())


def _oracle_log10(x: float) -> float:
    """log10 x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float(Decimal(x).log10())


def _oracle_log1p(x: float) -> float:
    """ln(1 + x) to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 130
        return float((Decimal(1) + Decimal(x)).ln())


def _oracle_logn(a: float, b: float) -> float:
    """log base b of a to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float(Decimal(a).ln() / Decimal(b).ln())


def _oracle_exp2(x: float) -> float:
    """2^x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float((Decimal(x) * Decimal(2).ln()).exp())


def _oracle_expm1(x: float) -> float:
    """e^x - 1 to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 130
        return float(Decimal(x).exp() - Decimal(1))


def _oracle_pow(x: float, y: float) -> float:
    """x^y to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        if x < 0.0:
            magnitude = float(Decimal(-x) ** Decimal(y))
            return -magnitude if int(y) % 2 != 0 else magnitude
        return float(Decimal(x) ** Decimal(y))


def _oracle_sinh(x: float) -> float:
    """sinh x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float((Decimal(x).exp() - (-Decimal(x)).exp()) / 2)


def _oracle_cosh(x: float) -> float:
    """cosh x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float((Decimal(x).exp() + (-Decimal(x)).exp()) / 2)


def _oracle_tanh(x: float) -> float:
    """tanh x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        e = Decimal(x).exp()
        inv = (-Decimal(x)).exp()
        return float((e - inv) / (e + inv))


def _oracle_hypot(x: float, y: float) -> float:
    """sqrt(x^2 + y^2) to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        return float((Decimal(x) * Decimal(x) + Decimal(y) * Decimal(y)).sqrt())


def _oracle_cbrt(x: float) -> float:
    """The cube root of x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 60
        magnitude = float((Decimal(abs(x)).ln() / Decimal(3)).exp())
        return -magnitude if x < 0.0 else magnitude


def _decimal_pi() -> Decimal:
    """pi to the current context precision, by Machin's formula."""
    def atan_inv(n: int) -> Decimal:
        x = Decimal(1) / Decimal(n)
        total = x
        term = x
        x2 = x * x
        k = 1
        while True:
            term = -term * x2
            add = term / Decimal(2 * k + 1)
            if add == 0:
                break
            total += add
            k += 1
        return total

    return 16 * atan_inv(5) - 4 * atan_inv(239)


def _atan_series_decimal(u: Decimal) -> Decimal:
    """atan(u) for |u| <= 0.42 by the alternating series."""
    term = u
    total = u
    k = 1
    while True:
        term = -term * u * u
        add = term / Decimal(2 * k + 1)
        if add == 0:
            break
        total += add
        k += 1
    return total


def _atan_of_decimal(q: Decimal) -> Decimal:
    """atan of a Decimal argument, to the context precision."""
    pi = _decimal_pi()
    sign = q < 0
    a = abs(q)
    invert = a > 1
    if invert:
        a = 1 / a
    if a > Decimal("0.41421356237309504880168872420969807856967187537"):
        s = pi / 4 - _atan_series_decimal((1 - a) / (1 + a))
    else:
        s = _atan_series_decimal(a)
    if invert:
        s = pi / 2 - s
    return -s if sign else s


def _oracle_sin(x: float) -> float:
    """sin x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        pi = _decimal_pi()
        t = Decimal(x)
        turns = int((t / (2 * pi)).to_integral_value())
        t = t - turns * 2 * pi
        term = t
        total = t
        k = 1
        while True:
            term = -term * t * t / Decimal((2 * k) * (2 * k + 1))
            if term == 0:
                break
            total += term
            k += 1
        return float(total)


def _oracle_cos(x: float) -> float:
    """cos x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        pi = _decimal_pi()
        t = Decimal(x)
        turns = int((t / (2 * pi)).to_integral_value())
        t = t - turns * 2 * pi
        term = Decimal(1)
        total = Decimal(1)
        k = 1
        while True:
            term = -term * t * t / Decimal((2 * k - 1) * (2 * k))
            if term == 0:
                break
            total += term
            k += 1
        return float(total)


def _oracle_atan(x: float) -> float:
    """atan x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        return float(_atan_of_decimal(Decimal(x)))


def _oracle_asin(x: float) -> float:
    """asin x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        pi = _decimal_pi()
        a = Decimal(x)
        if abs(a) >= 1:
            return float(pi / 2 if a > 0 else -pi / 2)
        return float(_atan_of_decimal(a / (1 - a * a).sqrt()))


def _oracle_acos(x: float) -> float:
    """acos x to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        pi = _decimal_pi()
        a = Decimal(x)
        if abs(a) >= 1:
            return float(0.0 if a > 0 else pi)
        return float(pi / 2 - _atan_of_decimal(a / (1 - a * a).sqrt()))


def _oracle_atan2(y: float, x: float) -> float:
    """atan2(y, x) to the nearest double, computed in decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = 90
        pi = _decimal_pi()
        dy = Decimal(y)
        dx = Decimal(x)
        if dx > 0:
            return float(_atan_of_decimal(dy / dx))
        if dx < 0:
            if dy >= 0:
                return float(_atan_of_decimal(dy / dx) + pi)
            return float(_atan_of_decimal(dy / dx) - pi)
        if dy > 0:
            return float(pi / 2)
        if dy < 0:
            return float(-pi / 2)
        return 0.0


def _runtime_list(literals: list[str], body: str) -> str:
    """
    Apply `body` to every literal at run time.

    The literals are the field values of one struct and the body reads each back
    through its field, so no operand is a constant the compiler folds: the
    operation under test is the VM's instruction and not the folder's answer.
    """
    fields = " ".join(f"f{index}" for index in range(len(literals)))
    args = " ".join(literals)
    terms = " ".join(body.format(index=index) for index in range(len(literals)))
    return f"(let ((Record (struct ({fields})))) (let ((box (Record {args}))) (list {terms})))"


def _chunks(values: list) -> list[list]:
    """Split `values` into chunks small enough to compile as one expression."""
    return [values[start:start + _CHUNK] for start in range(0, len(values), _CHUNK)]


def _random_inputs(count: int) -> list[float]:
    """Finite doubles across exp's domain, drawn from several shapes."""
    rng = random.Random(_SEED)
    values: list[float] = []
    while len(values) < count:
        shape = rng.randrange(3)
        if shape == 0:
            value = rng.uniform(-745.0, 709.0)
        elif shape == 1:
            value = rng.uniform(-20.0, 20.0)
        else:
            value = rng.uniform(-1.0, 1.0)
        values.append(value)

    return values


_FIXED_EXP_INPUTS = [
    0.0,
    -0.0,
    1.0,
    -1.0,
    0.5,
    -0.5,
    0.6931471805599453,
    -0.6931471805599453,
    2.0,
    10.0,
    -10.0,
    22.0,
    -22.0,
    700.0,
    -700.0,
    709.0,
    -709.0,
    1e-10,
    -1e-10,
    1e-300,
    -744.0,
    -745.0,
]


class TestExp:
    """float-exp is e^x to within one ulp, folded or not."""

    def test_fixed_values(self, menai):
        """A fixed set of inputs is within the bound of the high-precision oracle."""
        body = "(float-exp (struct-get box 'f{index}))"
        for chunk in _chunks(_FIXED_EXP_INPUTS):
            got = menai.evaluate(_runtime_list([repr(x) for x in chunk], body))
            for x, value in zip(chunk, got):
                assert _ulps(value, _oracle_exp(x)) <= _BOUND_ULPS, (x, value)

    def test_random_values(self, menai):
        """Random inputs across the domain are within the bound."""
        values = _random_inputs(300)
        body = "(float-exp (struct-get box 'f{index}))"
        got: list[float] = []
        for chunk in _chunks(values):
            got.extend(menai.evaluate(_runtime_list([repr(x) for x in chunk], body)))

        for x, value in zip(values, got):
            assert _ulps(value, _oracle_exp(x)) <= _BOUND_ULPS, (x, value)

    def test_folded_and_runtime_agree(self, menai):
        """A folded constant and the run-time instruction are the same double."""
        for x in [0.0, 1.0, -1.0, 0.5, 22.0, -700.0, 709.0]:
            folded = menai.evaluate(f"(float-exp {x!r})")
            runtime = menai.evaluate(
                _runtime_list([repr(x)], "(float-exp (struct-get box 'f{index}))")
            )[0]
            assert folded == runtime, x

    def test_special_cases(self, menai):
        """Infinity, NaN and the ends of the range map as documented."""
        assert menai.evaluate("(float-exp 0.0)") == 1.0
        assert menai.evaluate("(float-exp -0.0)") == 1.0
        assert math.isinf(menai.evaluate("(float-exp (float-neg (float-log 0.0)))"))
        assert menai.evaluate("(float-exp (float-log 0.0))") == 0.0
        assert math.isnan(menai.evaluate("(float-exp (float- (float-log 0.0) (float-log 0.0)))"))
        assert math.isinf(menai.evaluate("(float-exp 710.0)"))
        assert menai.evaluate("(float-exp -746.0)") == 0.0


_FIXED_LOG_INPUTS = [
    1.0,
    2.0,
    0.5,
    0.25,
    10.0,
    100.0,
    1e-10,
    1e10,
    1e-300,
    1e300,
    5e-324,
    1.7976931348623157e308,
    1.0000000000000002,
    0.9999999999999999,
    1.4142135623730951,
    0.7071067811865476,
    3.0,
    7.0,
]


def _random_log_inputs(count: int) -> list[float]:
    """Positive doubles across log's domain, from several shapes."""
    rng = random.Random(_SEED + 7)
    values: list[float] = []
    while len(values) < count:
        shape = rng.randrange(3)
        if shape == 0:
            value = rng.uniform(1.0, 2.0)
        elif shape == 1:
            value = 10.0 ** rng.uniform(-300.0, 300.0)
        else:
            value = rng.uniform(1e-30, 1e30)
        if math.isfinite(value) and value > 0.0:
            values.append(value)

    return values


class TestLog:
    """float-log is ln x to within one ulp, folded or not."""

    def test_fixed_values(self, menai):
        """A fixed set of inputs is within the bound of the high-precision oracle."""
        body = "(float-log (struct-get box 'f{index}))"
        for chunk in _chunks(_FIXED_LOG_INPUTS):
            got = menai.evaluate(_runtime_list([repr(x) for x in chunk], body))
            for x, value in zip(chunk, got):
                assert _ulps(value, _oracle_log(x)) <= _BOUND_ULPS, (x, value)

    def test_random_values(self, menai):
        """Random inputs across the domain are within the bound."""
        values = _random_log_inputs(300)
        body = "(float-log (struct-get box 'f{index}))"
        got: list[float] = []
        for chunk in _chunks(values):
            got.extend(menai.evaluate(_runtime_list([repr(x) for x in chunk], body)))

        for x, value in zip(values, got):
            assert _ulps(value, _oracle_log(x)) <= _BOUND_ULPS, (x, value)

    def test_folded_and_runtime_agree(self, menai):
        """A folded constant and the run-time instruction are the same double."""
        for x in [1.0, 2.0, 0.5, 10.0, 1.0000000000000002, 1e300, 5e-324]:
            folded = menai.evaluate(f"(float-log {x!r})")
            runtime = menai.evaluate(
                _runtime_list([repr(x)], "(float-log (struct-get box 'f{index}))")
            )[0]
            assert folded == runtime, x

    def test_special_cases(self, menai):
        """Zero, one, infinity and NaN map as documented."""
        assert menai.evaluate("(float-log 1.0)") == 0.0
        assert menai.evaluate("(float-log 0.0)") == float("-inf")
        assert math.isinf(menai.evaluate("(float-log (float-neg (float-log 0.0)))"))
        assert math.isnan(menai.evaluate("(float-log (float- (float-log 0.0) (float-log 0.0)))"))


class TestLogFamily:
    """float-log2, float-log10, float-log1p and float-logn, each to one ulp."""

    def test_log2_fixed(self, menai):
        """log2 over a fixed set is within the bound of the oracle."""
        body = "(float-log2 (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in _FIXED_LOG_INPUTS], body))
        for x, value in zip(_FIXED_LOG_INPUTS, got):
            assert _ulps(value, _oracle_log2(x)) <= _BOUND_ULPS, (x, value)

    def test_log10_fixed(self, menai):
        """log10 over a fixed set is within the bound of the oracle."""
        body = "(float-log10 (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in _FIXED_LOG_INPUTS], body))
        for x, value in zip(_FIXED_LOG_INPUTS, got):
            assert _ulps(value, _oracle_log10(x)) <= _BOUND_ULPS, (x, value)

    def test_log1p_fixed(self, menai):
        """log1p over a fixed set is within the bound of the oracle."""
        inputs = [-0.9, -0.5, -0.25, -1e-5, 0.0, 1e-10, 0.25, 0.5, 1.0, 3.0, 1e5, 1e20]
        body = "(float-log1p (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_log1p(x)) <= _BOUND_ULPS, (x, value)

    def test_logn_fixed(self, menai):
        """logn over a fixed set is within the bound of the oracle."""
        pairs = [(8.0, 2.0), (100.0, 10.0), (2.0, 2.0), (1.0, 3.0), (1e10, 7.0), (0.5, 0.25)]
        expressions = " ".join(f"(float-logn {a!r} {b!r})" for a, b in pairs)
        got = menai.evaluate(f"(list {expressions})")
        for (a, b), value in zip(pairs, got):
            assert _ulps(value, _oracle_logn(a, b)) <= _BOUND_ULPS, (a, b, value)

    def test_folded_and_runtime_agree(self, menai):
        """Each folded constant and its run-time instruction are the same double."""
        for x in [0.5, 2.0, 10.0, 1e-10, 3.0]:
            for name in ["float-log2", "float-log10"]:
                folded = menai.evaluate(f"({name} {x!r})")
                runtime = menai.evaluate(
                    _runtime_list([repr(x)], f"({name} (struct-get box 'f{{index}}))")
                )[0]
                assert folded == runtime, (name, x)

    def test_special_cases(self, menai):
        """Zero and one map as documented for each base."""
        assert menai.evaluate("(float-log2 1.0)") == 0.0
        assert menai.evaluate("(float-log10 1.0)") == 0.0
        assert menai.evaluate("(float-log2 0.0)") == float("-inf")
        assert menai.evaluate("(float-log10 0.0)") == float("-inf")
        assert menai.evaluate("(float-log1p 0.0)") == 0.0
        assert menai.evaluate("(float-log1p -1.0)") == float("-inf")
        assert menai.evaluate("(float-log2 8.0)") == 3.0
        assert menai.evaluate("(float-log10 1000.0)") == 3.0


class TestExpFamily:
    """float-exp2, float-expm1 and float-expn (pow), each to one ulp."""

    def test_exp2_fixed(self, menai):
        """exp2 over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1.0, -1.0, 0.5, -0.5, 10.0, -10.0, 300.0, -300.0, 1023.0, -1074.0, 1e-10]
        body = "(float-exp2 (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_exp2(x)) <= _BOUND_ULPS, (x, value)

    def test_expm1_fixed(self, menai):
        """expm1 over a fixed set is within the bound of the oracle."""
        inputs = [1e-20, 1e-10, -1e-10, 0.1, -0.1, 0.5, -0.5, 1.0, -1.0, 20.0, -20.0, 700.0, -700.0]
        body = "(float-expm1 (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_expm1(x)) <= _BOUND_ULPS, (x, value)

    def test_pow_fixed(self, menai):
        """expn (pow) over a fixed set is within the bound of the oracle."""
        pairs = [
            (2.0, 10.0),
            (2.0, 0.5),
            (10.0, 3.0),
            (0.5, -2.0),
            (-2.0, 3.0),
            (-2.0, 2.0),
            (1.5, 100.0),
            (10.0, 0.0),
            (9.0, -0.5),
            (0.9, 1000.0),
            (7.0, -3.0),
        ]
        expressions = " ".join(f"(float-expn {a!r} {b!r})" for a, b in pairs)
        got = menai.evaluate(f"(list {expressions})")
        for (a, b), value in zip(pairs, got):
            assert _ulps(value, _oracle_pow(a, b)) <= _BOUND_ULPS, (a, b, value)

    def test_folded_and_runtime_agree(self, menai):
        """Folded constants match the run-time instructions."""
        cases = [
            ("(float-exp2 3.0)", ["3.0"], "(float-exp2 (struct-get box 'f{index}))"),
            ("(float-expm1 0.5)", ["0.5"], "(float-expm1 (struct-get box 'f{index}))"),
            ("(float-expn 2.0 10.0)", ["2.0"], "(float-expn (struct-get box 'f{index}) 10.0)"),
        ]
        for expression, literals, body in cases:
            folded = menai.evaluate(expression)
            runtime = menai.evaluate(_runtime_list(literals, body))[0]
            assert folded == runtime, expression

    def test_special_cases(self, menai):
        """The ends of the range and the degenerate powers."""
        assert menai.evaluate("(float-exp2 0.0)") == 1.0
        assert menai.evaluate("(float-exp2 10.0)") == 1024.0
        assert math.isinf(menai.evaluate("(float-exp2 1024.0)"))
        assert menai.evaluate("(float-exp2 -1075.0)") == 0.0
        assert menai.evaluate("(float-expm1 0.0)") == 0.0
        assert menai.evaluate("(float-expn 0.0 0.0)") == 1.0
        assert menai.evaluate("(float-expn 5.0 0.0)") == 1.0
        assert menai.evaluate("(float-expn 5.0 1.0)") == 5.0
        assert menai.evaluate("(float-expn 0.0 3.0)") == 0.0
        assert math.isnan(menai.evaluate("(float-expn -8.0 0.5)"))


class TestHyperbolicAndRoots:
    """float-sinh, float-cosh, float-tanh, float-hypot and float-cbrt."""

    def test_sinh_fixed(self, menai):
        """sinh over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1e-10, 0.1, 0.5, 1.0, 2.0, -2.0, 10.0, -10.0, 20.0, 700.0, -700.0]
        body = "(float-sinh (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_sinh(x)) <= _BOUND_ULPS, (x, value)

    def test_cosh_fixed(self, menai):
        """cosh over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1e-10, 0.1, 0.5, 1.0, 2.0, -2.0, 10.0, -10.0, 20.0, 700.0]
        body = "(float-cosh (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_cosh(x)) <= _BOUND_ULPS, (x, value)

    def test_tanh_fixed(self, menai):
        """tanh over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1e-10, 0.1, 0.25, 0.5, 1.0, 2.0, -2.0, 10.0, -10.0, 25.0]
        body = "(float-tanh (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_tanh(x)) <= _BOUND_ULPS, (x, value)

    def test_hypot_fixed(self, menai):
        """hypot over a fixed set is within the bound of the oracle."""
        pairs = [(3.0, 4.0), (0.0, 5.0), (5.0, 0.0), (1e200, 1e200), (1e-200, 1e-200), (-3.0, -4.0)]
        expressions = " ".join(f"(float-hypot {a!r} {b!r})" for a, b in pairs)
        got = menai.evaluate(f"(list {expressions})")
        for (a, b), value in zip(pairs, got):
            assert _ulps(value, _oracle_hypot(a, b)) <= _BOUND_ULPS, (a, b, value)

    def test_cbrt_fixed(self, menai):
        """cbrt over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1.0, 8.0, 27.0, -27.0, 2.0, 1e-30, 1e30, 0.5]
        body = "(float-cbrt (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_cbrt(x)) <= _BOUND_ULPS, (x, value)

    def test_folded_and_runtime_agree(self, menai):
        """Folded constants match the run-time instructions."""
        cases = [
            ("(float-sinh 1.5)", ["1.5"], "(float-sinh (struct-get box 'f{index}))"),
            ("(float-cosh 1.5)", ["1.5"], "(float-cosh (struct-get box 'f{index}))"),
            ("(float-tanh 0.5)", ["0.5"], "(float-tanh (struct-get box 'f{index}))"),
            ("(float-cbrt 27.0)", ["27.0"], "(float-cbrt (struct-get box 'f{index}))"),
            ("(float-hypot 3.0 4.0)", ["3.0"], "(float-hypot (struct-get box 'f{index}) 4.0)"),
        ]
        for expression, literals, body in cases:
            folded = menai.evaluate(expression)
            runtime = menai.evaluate(_runtime_list(literals, body))[0]
            assert folded == runtime, expression

    def test_special_cases(self, menai):
        """The ends of the range and the degenerate arguments."""
        assert menai.evaluate("(float-sinh 0.0)") == 0.0
        assert menai.evaluate("(float-cosh 0.0)") == 1.0
        assert menai.evaluate("(float-tanh 0.0)") == 0.0
        assert menai.evaluate("(float-tanh 100.0)") == 1.0
        assert menai.evaluate("(float-tanh -100.0)") == -1.0
        assert menai.evaluate("(float-hypot 0.0 0.0)") == 0.0
        assert math.isinf(menai.evaluate("(float-hypot (float-neg (float-log 0.0)) 1.0)"))
        assert menai.evaluate("(float-cbrt -8.0)") == -2.0
        assert menai.evaluate("(float-cbrt 0.0)") == 0.0


_TRIG_INPUTS = [
    0.0,
    1e-10,
    0.5,
    -0.5,
    1.0,
    -1.0,
    2.0,
    3.141592653589793,
    0.7853981633974483,
    100.0,
    -100.0,
    1048576.0,
]


class TestTrig:
    """float-sin, float-cos, float-tan, float-asin, float-acos, float-atan and
    float-atan2, each to one ulp."""

    def test_sin_fixed(self, menai):
        """sin over a fixed set is within the bound of the oracle."""
        body = "(float-sin (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in _TRIG_INPUTS], body))
        for x, value in zip(_TRIG_INPUTS, got):
            assert _ulps(value, _oracle_sin(x)) <= _BOUND_ULPS, (x, value)

    def test_cos_fixed(self, menai):
        """cos over a fixed set is within the bound of the oracle."""
        body = "(float-cos (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in _TRIG_INPUTS], body))
        for x, value in zip(_TRIG_INPUTS, got):
            assert _ulps(value, _oracle_cos(x)) <= _BOUND_ULPS, (x, value)

    def test_tan_fixed(self, menai):
        """tan over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 0.5, -0.5, 1.0, -1.0, 1.5, 1.5707963267948966, 2.0, -2.5707963267948966]
        body = "(float-tan (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_sin(x) / _oracle_cos(x)) <= _BOUND_ULPS, (x, value)

    def test_asin_fixed(self, menai):
        """asin over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1e-10, 0.25, 0.5, -0.5, 0.75, -0.75, 0.9999, 1.0, -1.0]
        body = "(float-asin (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_asin(x)) <= _BOUND_ULPS, (x, value)

    def test_acos_fixed(self, menai):
        """acos over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 0.25, 0.5, -0.5, 0.75, -0.75, 0.9999, -0.9999, 1.0, -1.0]
        body = "(float-acos (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_acos(x)) <= _BOUND_ULPS, (x, value)

    def test_atan_fixed(self, menai):
        """atan over a fixed set is within the bound of the oracle."""
        inputs = [0.0, 1e-10, 0.4142, 0.5, 1.0, -1.0, 2.0, 1e10, -1e10]
        body = "(float-atan (struct-get box 'f{index}))"
        got = menai.evaluate(_runtime_list([repr(x) for x in inputs], body))
        for x, value in zip(inputs, got):
            assert _ulps(value, _oracle_atan(x)) <= _BOUND_ULPS, (x, value)

    def test_atan2_fixed(self, menai):
        """atan2 over a fixed set is within the bound of the oracle."""
        pairs = [(1.0, 1.0), (1.0, -1.0), (-1.0, 1.0), (-1.0, -1.0), (0.0, 1.0),
                 (0.0, -1.0), (1.0, 0.0), (-1.0, 0.0), (3.0, 4.0), (-3.0, -4.0)]
        expressions = " ".join(f"(float-atan2 {a!r} {b!r})" for a, b in pairs)
        got = menai.evaluate(f"(list {expressions})")
        for (a, b), value in zip(pairs, got):
            assert _ulps(value, _oracle_atan2(a, b)) <= _BOUND_ULPS, (a, b, value)

    def test_folded_and_runtime_agree(self, menai):
        """Folded constants match the run-time instructions."""
        cases = [
            ("(float-sin 1.0)", ["1.0"], "(float-sin (struct-get box 'f{index}))"),
            ("(float-cos 1.0)", ["1.0"], "(float-cos (struct-get box 'f{index}))"),
            ("(float-tan 1.0)", ["1.0"], "(float-tan (struct-get box 'f{index}))"),
            ("(float-asin 0.5)", ["0.5"], "(float-asin (struct-get box 'f{index}))"),
            ("(float-acos 0.5)", ["0.5"], "(float-acos (struct-get box 'f{index}))"),
            ("(float-atan 1.0)", ["1.0"], "(float-atan (struct-get box 'f{index}))"),
            ("(float-atan2 1.0 1.0)", ["1.0"], "(float-atan2 (struct-get box 'f{index}) 1.0)"),
        ]
        for expression, literals, body in cases:
            folded = menai.evaluate(expression)
            runtime = menai.evaluate(_runtime_list(literals, body))[0]
            assert folded == runtime, expression

    def test_special_cases(self, menai):
        """Zero, the quadrants and the axes."""
        assert menai.evaluate("(float-sin 0.0)") == 0.0
        assert menai.evaluate("(float-cos 0.0)") == 1.0
        assert menai.evaluate("(float-tan 0.0)") == 0.0
        assert menai.evaluate("(float-atan 0.0)") == 0.0
        assert menai.evaluate("(float-atan2 0.0 1.0)") == 0.0
        assert menai.evaluate("(float-acos 1.0)") == 0.0
        assert menai.evaluate("(float-asin 0.0)") == 0.0
