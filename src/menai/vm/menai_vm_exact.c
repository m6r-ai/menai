/*
 * menai_vm_exact.c — the IEEE-754-pinned float operations (ADR-0093 D1).
 *
 * ADR-0082 D2 allows an operation the standard pins exactly to be delegated to
 * the platform.  These are those operations — fabs, copysign, trunc, floor,
 * ceil, round, fmod, modf, frexp, ldexp and sqrt — and they are implemented
 * here anyway, in bit manipulation and exact arithmetic, because a host with no
 * C library at all (a kernel, which is what the freestanding target is for) has
 * no math library to delegate to.  With these the core has no undefined symbol
 * beyond the mem* family a freestanding environment supplies.
 *
 * Every function is exact: the result is the one the standard specifies for
 * every input, bit for bit.
 */
#include <stdint.h>

#include "menai_vm_c.h"

/* The IEEE-754 double bit layout this file works on. */
#define MN_SIGN_BIT (1ULL << 63)
#define MN_MANTISSA_MASK 0x000FFFFFFFFFFFFFULL
#define MN_EXPONENT_MASK 0x7FF0000000000000ULL

static uint64_t
mn_bits_of(double x)
{
    union {
        uint64_t bits;
        double value;
    } u;

    u.value = x;
    return u.bits;
}

static double
mn_double_of(uint64_t bits)
{
    union {
        uint64_t bits;
        double value;
    } u;

    u.bits = bits;
    return u.value;
}

static int
mn_exponent_field(double x)
{
    return (int)((mn_bits_of(x) >> 52) & 0x7FF);
}

static int
mn_is_nan(double x)
{
    uint64_t bits = mn_bits_of(x);
    return (bits & MN_EXPONENT_MASK) == MN_EXPONENT_MASK && (bits & MN_MANTISSA_MASK) != 0;
}

static int
mn_is_infinite(double x)
{
    return (mn_bits_of(x) & ~MN_SIGN_BIT) == MN_EXPONENT_MASK;
}

double
menai_fabs(double x)
{
    return mn_double_of(mn_bits_of(x) & ~MN_SIGN_BIT);
}

/*
 * The classification predicates and the infinity constant, which the standard
 * gives as macros over the representation: here they are written over it too.
 */
int
menai_float_is_nan(double x)
{
    return mn_is_nan(x);
}

int
menai_float_is_inf(double x)
{
    return mn_is_infinite(x);
}

int
menai_float_is_finite(double x)
{
    return !mn_is_nan(x) && !mn_is_infinite(x);
}

double
menai_infinite(void)
{
    return mn_double_of(MN_EXPONENT_MASK);
}

double
menai_copysign(double x, double y)
{
    uint64_t magnitude = mn_bits_of(x) & ~MN_SIGN_BIT;
    uint64_t sign = mn_bits_of(y) & MN_SIGN_BIT;
    return mn_double_of(magnitude | sign);
}

/*
 * menai_trunc — toward zero.
 *
 * The fractional bits are the low bits of the mantissa below the exponent: a
 * value whose exponent is below 0 has no integral part at all, and one at or
 * above 52 has no fractional bits to clear.
 */
double
menai_trunc(double x)
{
    uint64_t bits = mn_bits_of(x);
    int exponent = mn_exponent_field(x) - 1023;

    if (exponent >= 52 || mn_is_nan(x) || mn_is_infinite(x)) {
        return x;
    }

    if (exponent < 0) {
        return mn_double_of(bits & MN_SIGN_BIT);       /* +-0 */
    }

    uint64_t fractional = (1ULL << (52 - exponent)) - 1;
    return mn_double_of(bits & ~fractional);
}

double
menai_floor(double x)
{
    double t = menai_trunc(x);
    if (t == x) {
        return t;
    }

    return x < 0.0 ? t - 1.0 : t;
}

double
menai_ceil(double x)
{
    double t = menai_trunc(x);
    if (t == x) {
        return t;
    }

    return x > 0.0 ? t + 1.0 : t;
}

/*
 * menai_round — to the nearest integer, ties away from zero, as C99 specifies.
 * The difference of a truncated value from its source is exact.
 */
double
menai_round(double x)
{
    double t = menai_trunc(x);
    double frac = x - t;

    if (frac >= 0.5) {
        return t + 1.0;
    }

    if (frac <= -0.5) {
        return t - 1.0;
    }

    return t;
}

/*
 * menai_modf — the fractional part of x, with the integral part stored through
 * `integral`.  Both parts are exact: trunc is exact and the subtraction of
 * values that agree in their integral bits cannot round.
 */
double
menai_modf(double x, double *integral)
{
    if (mn_is_nan(x) || mn_is_infinite(x)) {
        *integral = x;
        return mn_double_of(mn_bits_of(x) & MN_SIGN_BIT);
    }

    double t = menai_trunc(x);
    *integral = t;
    return x - t;
}

/*
 * menai_frexp — x = m * 2^e with |m| in [0.5, 1).  A subnormal is scaled into
 * the normal range first, which costs 54 in the exponent.
 */
double
menai_frexp(double x, int *exponent)
{
    uint64_t bits = mn_bits_of(x);
    int field = mn_exponent_field(x);

    if (field == 0x7FF || (bits & ~MN_SIGN_BIT) == 0) {
        *exponent = 0;                                  /* inf, NaN and +-0 */
        return x;
    }

    if (field == 0) {
        double scaled = x * mn_double_of((uint64_t)(1023 + 54) << 52);
        int inner = 0;
        double mantissa = menai_frexp(scaled, &inner);
        *exponent = inner - 54;
        return mantissa;
    }

    *exponent = field - 1022;
    uint64_t mantissa_bits = (bits & MN_MANTISSA_MASK) | ((uint64_t)1022 << 52);
    return mn_double_of(mantissa_bits | (bits & MN_SIGN_BIT));
}

/* 2^k as a double, for -1022 <= k <= 1023. */
static double
mn_exact_pow2(int k)
{
    return mn_double_of((uint64_t)(k + 1023) << 52);
}

/*
 * menai_ldexp — x * 2^e, rounded once.  The scaling is exact in the normal
 * range; a result that lands in the subnormal range is scaled in two steps so
 * that only the second rounds.
 */
double
menai_ldexp(double x, int exponent)
{
    uint64_t sign = mn_bits_of(x) & MN_SIGN_BIT;

    if (mn_is_nan(x) || mn_is_infinite(x) || (mn_bits_of(x) & ~MN_SIGN_BIT) == 0) {
        return x;
    }

    int own = 0;
    double mantissa = menai_frexp(x, &own);
    long long total = (long long)own + (long long)exponent;

    if (total > 1023) {
        return mn_double_of(sign | MN_EXPONENT_MASK);    /* overflow to infinity */
    }

    if (total < -1075) {
        return mn_double_of(sign);                       /* underflow to zero */
    }

    if (total >= -1021) {
        return mantissa * mn_exact_pow2((int)total);
    }

    double scaled = mantissa * mn_exact_pow2((int)(total + 54));
    return scaled * mn_exact_pow2(-54);
}

/*
 * menai_fmod — the exact remainder of x / y with the sign of x.
 *
 * Both magnitudes are reduced to integers scaled alike, and the remainder is
 * taken by shifting and subtracting one bit at a time — the shift never
 * overflows because the remainder is kept below the divisor before each shift.
 */
double
menai_fmod(double x, double y)
{
    if (mn_is_nan(x) || mn_is_nan(y) || mn_is_infinite(x) || y == 0.0) {
        return mn_double_of(0x7FF8000000000000ULL);
    }

    if (mn_is_infinite(y)) {
        return x;
    }

    if (x == 0.0) {
        return x;
    }

    uint64_t sign = mn_bits_of(x) & MN_SIGN_BIT;
    double ax = menai_fabs(x);
    double ay = menai_fabs(y);
    if (ax < ay) {
        return x;
    }

    int ex = 0;
    int ey = 0;
    double mx = menai_frexp(ax, &ex);
    double my = menai_frexp(ay, &ey);

    uint64_t ux = (mn_bits_of(mx) & MN_MANTISSA_MASK) | (1ULL << 52);
    uint64_t uy = (mn_bits_of(my) & MN_MANTISSA_MASK) | (1ULL << 52);

    int difference = ex - ey;
    for (int i = 0; i < difference; i++) {
        if (ux >= uy) {
            ux -= uy;
        }

        ux <<= 1;
    }

    if (ux >= uy) {
        ux -= uy;
    }

    if (ux == 0) {
        return mn_double_of(sign);
    }

    double remainder = menai_ldexp((double)ux, ey - 53);
    return mn_double_of(mn_bits_of(remainder) | sign);
}

/*
 * menai_sqrt — the IEEE correctly rounded square root.
 *
 * The exponent is halved while the mantissa is kept in [0.5, 2), so every
 * intermediate is in the range where nothing overflows or underflows and the
 * Newton iteration is exact in double precision.  One correction over the
 * error of y * y decides the last bit: the exact square root of a double is
 * either representable or irrational, so it is never a midpoint between two
 * doubles.
 */
double
menai_sqrt(double x)
{
    if (mn_is_nan(x)) {
        return x;
    }

    if (x == 0.0 || mn_is_infinite(x)) {
        return x;
    }

    if (x < 0.0) {
        return mn_double_of(0x7FF8000000000000ULL);
    }

    int exponent = 0;
    double mantissa = menai_frexp(x, &exponent);
    if ((exponent & 1) != 0) {
        mantissa = mantissa * 2.0;
        exponent = exponent - 1;                        /* now even */
    }

    double y = 0.5 * (mantissa + 1.0);
    for (int i = 0; i < 5; i++) {
        y = 0.5 * (y + mantissa / y);
    }

    /* The residual mantissa - y*y over two doubles, then one correction. */
    double product = y * y;
    double split = 134217729.0 * y;
    double yhi = split - (split - y);
    double ylo = y - yhi;
    double error = ((yhi * yhi - product) + 2.0 * yhi * ylo + ylo * ylo);
    double residual = (mantissa - product) - error;
    y = y + residual / (2.0 * y);

    return menai_ldexp(y, exponent / 2);
}
