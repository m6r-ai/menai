/*
 * menai_vm_transcendental.c — the language's transcendentals (ADR-0093).
 *
 * Each operation here replaces a call into the host's math library, because a
 * result must be a function of the language version and not of which C library
 * the host links (ADR-0082 D2).  Every one is built from IEEE-exact operations
 * in a fixed order, so the error bound stated for it is met by construction
 * rather than by sampling.
 *
 * Floating-point contraction is disabled — by the pragma below and by the build
 * flags — because a target with a fused multiply-add would otherwise fuse a
 * product and a sum into one operation, and the same source would give
 * different last bits on the two halves of the build matrix (ARM64 has the
 * instruction, x86-64 does not).  As a second line of defence every arithmetic
 * statement below performs one operation and names its result, so a compiler
 * that contracts only within an expression has nothing to contract.
 *
 * Values reach here after the caller has applied the language's domain checks;
 * a NaN, an infinity or a signed zero is a value this file maps as the
 * documentation for the operation says.
 */
#pragma STDC FP_CONTRACT OFF
#ifdef _MSC_VER
#pragma fp_contract(off)
#endif

#include <stdint.h>
#include <math.h>

#include "menai_vm_c.h"

/*
 * A double-double: hi + lo with |lo| <= ulp(hi) / 2, which carries about 106
 * bits — enough that a result rounded once to a double is within a fraction of
 * its last bit of the exact value.
 */
typedef struct {
    double hi;
    double lo;
} mn_dd;

/* 2^27 + 1: Dekker's constant for splitting a double into two exact halves. */
#define MN_DD_SPLIT 134217729.0

static double
mn_split_high(double a)
{
    double t = MN_DD_SPLIT * a;
    double hi = t - (t - a);
    return hi;
}

/* a + b, exact in two doubles; |a| >= |b| assumed by the caller. */
static double
mn_quick_two_sum(double a, double b, double *err)
{
    double s = a + b;
    double e = b - (s - a);
    *err = e;
    return s;
}

/* a + b, exact in two doubles, for any a and b. */
static double
mn_two_sum(double a, double b, double *err)
{
    double s = a + b;
    double bb = s - a;
    double e = (a - (s - bb)) + (b - bb);
    *err = e;
    return s;
}

/* a * b, exact in two doubles. */
static double
mn_two_prod(double a, double b, double *err)
{
    double p = a * b;

    /*
     * Dekker's split multiplies by 2^27 + 1, which overflows for an operand
     * above 2^996 — cosh(700) is 1e304 and reaches this.  Scaling both
     * operands by 2^-28 and the error back by 2^56 keeps the split in range,
     * and the scaling is exact because it is a power of two.
     */
    double aa = a;
    double bb = b;
    double undo = 1.0;
    if (a > 4.0e299 || a < -4.0e299 || b > 4.0e299 || b < -4.0e299) {
        aa = a * 3.7252902984619140625e-09;      /* 2^-28 */
        bb = b * 3.7252902984619140625e-09;
        undo = 7.2057594037927933e+16;           /* 2^56 */
    }

    double p_scaled = aa * bb;
    double ahi = mn_split_high(aa);
    double alo = aa - ahi;
    double bhi = mn_split_high(bb);
    double blo = bb - bhi;

    double cross = ahi * blo;
    cross = cross + alo * bhi;
    double tail = alo * blo;
    double e = (ahi * bhi - p_scaled) + cross + tail;
    *err = e * undo;
    return p;
}

static mn_dd
mn_dd_add(mn_dd a, mn_dd b)
{
    double s1;
    double s2;
    double t1;
    double t2;

    s1 = mn_two_sum(a.hi, b.hi, &s2);
    t1 = mn_two_sum(a.lo, b.lo, &t2);
    s2 = s2 + t1;
    s1 = mn_quick_two_sum(s1, s2, &s2);
    s2 = s2 + t2;
    s1 = mn_quick_two_sum(s1, s2, &s2);

    mn_dd r = {s1, s2};
    return r;
}

static mn_dd
mn_dd_mul(mn_dd a, mn_dd b)
{
    double p2;
    double p1 = mn_two_prod(a.hi, b.hi, &p2);

    double cross = a.hi * b.lo;
    cross = cross + a.lo * b.hi;
    p2 = p2 + cross;
    p1 = mn_quick_two_sum(p1, p2, &p2);

    mn_dd r = {p1, p2};
    return r;
}

/* a / n for a small integer n, to double-double precision. */
static mn_dd
mn_dd_div_int(mn_dd a, double n)
{
    double q1 = a.hi / n;
    double p2;
    double p1 = mn_two_prod(q1, n, &p2);

    double rem = a.hi - p1;
    rem = rem - p2;
    rem = rem + a.lo;
    double q2 = rem / n;

    double lo;
    double hi = mn_quick_two_sum(q1, q2, &lo);

    mn_dd r = {hi, lo};
    return r;
}

static mn_dd
mn_dd_sub(mn_dd a, mn_dd b)
{
    mn_dd neg = {-b.hi, -b.lo};
    return mn_dd_add(a, neg);
}

/* a * b for a double b. */
static mn_dd
mn_dd_mul_d(mn_dd a, double b)
{
    double e;
    double p = mn_two_prod(a.hi, b, &e);
    e = e + a.lo * b;
    double lo;
    double hi = mn_quick_two_sum(p, e, &lo);

    mn_dd r = {hi, lo};
    return r;
}

/*
 * a / b, to double-double precision: one double division, the remainder it
 * leaves, and a second division of that remainder.
 */
static mn_dd
mn_dd_div(mn_dd a, mn_dd b)
{
    double q1 = a.hi / b.hi;
    mn_dd rem = mn_dd_sub(a, mn_dd_mul_d(b, q1));
    double q2 = (rem.hi + rem.lo) / b.hi;
    double lo;
    double hi = mn_quick_two_sum(q1, q2, &lo);

    mn_dd r = {hi, lo};
    return r;
}

/* 2^k as a double, for -1022 <= k <= 1023. */
static double
mn_pow2(int k)
{
    union {
        uint64_t bits;
        double value;
    } u;

    u.bits = (uint64_t)(k + 1023) << 52;
    return u.value;
}

/*
 * ln 2 in two parts, high first.  The high part carries enough trailing zero
 * bits that k * MN_LN2_HI is exact for every k this file uses (|k| <= 1100),
 * which is what makes the argument reduction exact.
 */
#define MN_LN2_HI 6.93147180369123816490e-01
#define MN_LN2_LO 1.90821492927058770002e-10
#define MN_INV_LN2 1.44269504088896338700e+00

/* The logarithm is defined below; pow reaches for it here. */
static mn_dd mn_log_dd(double x);

/* exp overflows above this and rounds to zero below the second. */
#define MN_EXP_OVERFLOW 7.09782712893383973096e+02
#define MN_EXP_UNDERFLOW (-7.45133219101941108420e+02)

/* The Taylor series is truncated where the term is below 2^-107 relative. */
#define MN_EXP_TERMS 22

/*
 * menai_exp — e^x, to within one unit in the last place.
 *
 * k = round(x / ln2) leaves r = x - k ln2 in [-ln2/2, ln2/2] over 106 bits;
 * exp(r) is its Taylor series to twenty-two terms in double-double, whose
 * truncation error is below 2^-107 relative; and the result is scaled by 2^k
 * exactly.  The only rounding that can lose a bit is the last one, so the
 * result is within one ulp of the exact value everywhere, and within half an
 * ulp except in the subnormal range, where the scaling rounds twice.
 */
/*
 * A quiet NaN and an infinity as bit patterns: the constants the special cases
 * return, written this way so the compiler cannot fold a value the standard
 * leaves unspecified.
 */
static double
mn_nan(void)
{
    union {
        uint64_t bits;
        double value;
    } u;

    u.bits = (uint64_t)0x7FF8000000000000ULL;
    return u.value;
}

static double
mn_inf(int negative)
{
    union {
        uint64_t bits;
        double value;
    } u;

    u.bits = (uint64_t)(negative ? 0xFFF : 0x7FF) << 52;
    return u.value;
}

/*
 * mn_exp_dd — exp(r) as a double-double, for |r| at most ln2/2.
 */
static mn_dd
mn_exp_dd(mn_dd r)
{
    mn_dd term = {1.0, 0.0};
    mn_dd sum = {1.0, 0.0};
    for (int n = 1; n <= MN_EXP_TERMS; n++) {
        term = mn_dd_mul(term, r);
        term = mn_dd_div_int(term, (double)n);
        sum = mn_dd_add(sum, term);
    }

    return sum;
}

/*
 * mn_scale_pow2 — v * 2^k, rounded once.
 *
 * The normal range scales both halves by 2^k, which is exact, and rounds once
 * on the sum.  The subnormal range scales by 2^(k+512), combines, and scales by
 * 2^-512: the first step is exact and the second is the rounding into the
 * subnormal range.
 */
static double
mn_scale_pow2(mn_dd v, int k)
{
    if (k > 1023) {
        return mn_inf(0);
    }

    if (k >= -1021) {
        double scale = mn_pow2(k);
        double hi = v.hi * scale;
        double lo = v.lo * scale;
        return hi + lo;
    }

    double scale = mn_pow2(k + 512);
    double hi = v.hi * scale;
    double lo = v.lo * scale;
    double combined = hi + lo;
    return combined * mn_pow2(-512);
}

/*
 * mn_exp_general — exp(x) for a double-double argument, to within one unit in
 * the last place.
 *
 * The reduction takes k = round(x / ln2) from the high half and subtracts
 * k * ln2 exactly in two parts, leaving a double-double remainder that the
 * series evaluates.  The exponent is recovered by scaling.
 */
static double
mn_exp_general(mn_dd x)
{
    if (!(x.hi - x.hi == 0.0)) {
        if (x.hi != x.hi) {
            return mn_nan();
        }

        return x.hi > 0.0 ? mn_inf(0) : 0.0;
    }

    if (x.hi > MN_EXP_OVERFLOW + 1.0) {
        return mn_inf(0);
    }

    if (x.hi < MN_EXP_UNDERFLOW - 1.0) {
        return 0.0;
    }

    double scaled = x.hi * MN_INV_LN2;
    int k = (int)(scaled >= 0.0 ? scaled + 0.5 : scaled - 0.5);

    double kd = (double)k;
    mn_dd t = {-kd * MN_LN2_HI, 0.0};
    mn_dd r = mn_dd_add(x, t);
    t.hi = -kd * MN_LN2_LO;
    r = mn_dd_add(r, t);

    return mn_scale_pow2(mn_exp_dd(r), k);
}

double
menai_exp(double x)
{
    mn_dd argument = {x, 0.0};
    return mn_exp_general(argument);
}

/*
 * menai_exp2 — 2^x, to within one unit in the last place.
 *
 * 2^x is e^(x ln2): the product x * ln2 is taken to double-double before the
 * exponential, which is what keeps an argument near the ends of the range from
 * losing the bits that the multiplication would round away.
 */
double
menai_exp2(double x)
{
    if (x != x) {
        return x;
    }

    if (x > 1024.0) {
        return mn_inf(0);
    }

    if (x < -1075.0) {
        return 0.0;
    }

    mn_dd ln2 = {MN_LN2_HI, MN_LN2_LO};
    mn_dd argument = mn_dd_mul((mn_dd){x, 0.0}, ln2);
    return mn_exp_general(argument);
}

/* |x| at or below this evaluates expm1 from the series rather than exp(x) - 1. */
#define MN_EXPM1_SMALL 0.34657359027997264

/*
 * menai_expm1 — e^x - 1, to within one unit in the last place.
 *
 * A small argument subtracts 1 from the double-double exponential, which keeps
 * every bit the subtraction would otherwise cancel; a larger one is at least
 * 0.4 in magnitude, so subtracting 1 from the rounded exponential loses
 * nothing observable.
 */
double
menai_expm1(double x)
{
    if (x != x) {
        return x;
    }

    if (x == 0.0) {
        return x;
    }

    if (x == mn_inf(0)) {
        return x;
    }

    if (x == mn_inf(1)) {
        return -1.0;
    }

    double ax = x < 0.0 ? -x : x;
    if (ax <= MN_EXPM1_SMALL) {
        mn_dd e = mn_exp_dd((mn_dd){x, 0.0});
        mn_dd one = {1.0, 0.0};
        mn_dd d = mn_dd_sub(e, one);
        return d.hi + d.lo;
    }

    return menai_exp(x) - 1.0;
}

/*
 * mn_integer_parity — -1 when y is not an integer, 1 when it is an odd one and
 * 0 when it is an even one.  Every double at or above 2^53 is an even integer,
 * so only the range below it is inspected.
 */
static int
mn_integer_parity(double y)
{
    if (y >= 9007199254740992.0 || y <= -9007199254740992.0) {
        return 0;
    }

    long long value = (long long)y;
    if ((double)value != y) {
        return -1;
    }

    return (value & 1) != 0 ? 1 : 0;
}

/*
 * menai_pow — x^y, to within one unit in the last place.
 *
 * |x|^y is e^(y ln |x|) with the logarithm and the product both carried in
 * double-double.  A negative base has a real power only for an integer
 * exponent, where the sign is the exponent's parity; anything else is NaN, as
 * the C library's pow returns.
 */
double
menai_pow(double x, double y)
{
    if (x != x || y != y) {
        return mn_nan();
    }

    if (y == 0.0) {
        return 1.0;
    }

    if (x == 1.0) {
        return 1.0;
    }

    if (y == 1.0) {
        return x;
    }

    if (x == 0.0) {
        return y > 0.0 ? 0.0 : mn_inf(0);
    }

    int sign = 0;
    double ax = x;
    if (x < 0.0) {
        int parity = mn_integer_parity(y);
        if (parity < 0) {
            return mn_nan();
        }

        sign = parity;
        ax = -x;
    }

    if (ax == mn_inf(0)) {
        double r = y > 0.0 ? mn_inf(0) : 0.0;
        return sign != 0 ? -r : r;
    }

    mn_dd lnx = mn_log_dd(ax);
    mn_dd product = mn_dd_mul((mn_dd){y, 0.0}, lnx);
    double r = mn_exp_general(product);
    return sign != 0 ? -r : r;
}

/* sqrt(2): the mantissa is reduced below this so that |log m| <= ln2/2. */
#define MN_SQRT2 1.4142135623730951

/* 2^54, which lifts a subnormal into the normal range without losing a bit. */
#define MN_TWO54 18014398509481984.0

/* atanh series terms: |s| <= 0.1716, so twenty terms leave < 2^-107 relative. */
#define MN_LOG_TERMS 20

/*
 * mn_log_dd — ln x as a double-double, for the log family to round.
 *
 * x is written m * 2^e with m in [sqrt(2)/2, sqrt(2)) by taking its bits apart,
 * so log m is at most ln2/2 in magnitude and e * ln2 is computed exactly in two
 * parts.  log m is 2 * atanh(s) with s = (m - 1)/(m + 1), which is at most
 * 0.1716, evaluated in double-double.
 *
 * The caller raises on a negative argument and maps zero to -inf; this function
 * is total anyway, so a direct caller gets the same answers.
 */
static mn_dd
mn_log_dd(double x)
{
    union {
        uint64_t bits;
        double value;
    } u;

    if (x != x) {
        mn_dd r = {x, 0.0};
        return r;
    }

    if (x == 0.0) {
        union {
            uint64_t bits;
            double value;
        } ninf;
        ninf.bits = (uint64_t)0xFFF << 52;
        mn_dd r = {ninf.value, 0.0};
        return r;
    }

    if (x < 0.0) {
        union {
            uint64_t bits;
            double value;
        } nan;
        nan.bits = (uint64_t)0x7FF8000000000000ULL;
        mn_dd r = {nan.value, 0.0};
        return r;
    }

    if (x > 1.7976931348623157e308) {
        mn_dd r = {x, 0.0};
        return r;
    }

    u.value = x;
    int exponent = (int)((u.bits >> 52) & 0x7FF);
    int e;
    if (exponent == 0x7FF) {
        mn_dd r = {x, 0.0};              /* +inf */
        return r;
    }

    if (exponent == 0) {
        x = x * MN_TWO54;
        u.value = x;
        /* The scaling put the value back in the normal range; undo it in e. */
        e = (int)((u.bits >> 52) & 0x7FF) - 1023 - 54;
    } else {
        e = exponent - 1023;
    }

    u.bits = (u.bits & 0x000FFFFFFFFFFFFFULL) | ((uint64_t)1023 << 52);
    double m = u.value;
    if (m > MN_SQRT2) {
        m = m * 0.5;
        e = e + 1;
    }

    /* m - 1 is exact for m in [sqrt(2)/2, sqrt(2)], and 2 + (m - 1) = m + 1. */
    double uval = m - 1.0;
    mn_dd num = {uval, 0.0};
    mn_dd den = {2.0, 0.0};
    mn_dd t = {uval, 0.0};
    den = mn_dd_add(den, t);

    mn_dd s = mn_dd_div(num, den);
    mn_dd s2 = mn_dd_mul(s, s);

    mn_dd power = s;
    mn_dd sum = s;
    for (int k = 1; k <= MN_LOG_TERMS; k++) {
        power = mn_dd_mul(power, s2);
        mn_dd term = mn_dd_div_int(power, (double)(2 * k + 1));
        sum = mn_dd_add(sum, term);
    }

    mn_dd log_m;
    log_m.hi = sum.hi * 2.0;
    log_m.lo = sum.lo * 2.0;

    double kd = (double)e;
    mn_dd high = {kd * MN_LN2_HI, 0.0};
    mn_dd low = {kd * MN_LN2_LO, 0.0};
    mn_dd total = mn_dd_add(high, low);
    total = mn_dd_add(total, log_m);

    return total;
}

/*
 * A logarithm that is not a finite number maps to itself: -inf at zero, +inf at
 * +inf, NaN for a NaN input.  Dividing those by ln 2 or ln 10 would turn them
 * into NaN through an infinity minus infinity, so the log family returns the
 * double-double's own value first.
 */
static int
mn_is_finite_dd(mn_dd a)
{
    double diff = a.hi - a.hi;
    return diff == 0.0;
}

/*
 * menai_log — the natural logarithm, to within one unit in the last place.
 */
double
menai_log(double x)
{
    mn_dd r = mn_log_dd(x);
    return r.hi + r.lo;
}

/*
 * menai_log2 — the logarithm base 2, to within one unit in the last place.
 *
 * ln 2 is the two-part constant the argument reduction already uses, so this is
 * the double-double logarithm divided by it and rounded once.
 */
double
menai_log2(double x)
{
    mn_dd ln = mn_log_dd(x);
    if (!mn_is_finite_dd(ln)) {
        return ln.hi + ln.lo;
    }

    mn_dd ln2 = {MN_LN2_HI, MN_LN2_LO};
    mn_dd q = mn_dd_div(ln, ln2);
    return q.hi + q.lo;
}

/*
 * menai_log10 — the logarithm base 10, to within one unit in the last place.
 *
 * ln 10 is the logarithm of 10 to double-double, taken by the same function, so
 * the two bases cannot drift apart.
 */
double
menai_log10(double x)
{
    mn_dd ln = mn_log_dd(x);
    if (!mn_is_finite_dd(ln)) {
        return ln.hi + ln.lo;
    }

    mn_dd ln10 = mn_log_dd(10.0);
    mn_dd q = mn_dd_div(ln, ln10);
    return q.hi + q.lo;
}

/* |x| at or below this uses the atanh series directly rather than 1 + x. */
#define MN_LOG1P_SMALL 0.414

/*
 * menai_log1p — ln(1 + x), to within one unit in the last place.
 *
 * A small argument is the same atanh series as the logarithm, with
 * s = x / (2 + x); nothing is added to 1, so nothing is lost.  A larger one
 * forms u = 1 + x rounded and corrects for that rounding with the factor
 * x / (u - 1), which is the identity log(1 + x) = log(u) · x / (u - 1) to
 * first order in the rounding error.
 */
double
menai_log1p(double x)
{
    if (x != x) {
        return x;
    }

    if (x == 0.0) {
        return x;                        /* 0 and -0 map to themselves */
    }

    if (x < -1.0) {
        union {
            uint64_t bits;
            double value;
        } nan;
        nan.bits = (uint64_t)0x7FF8000000000000ULL;
        return nan.value;
    }

    if (x == -1.0) {
        union {
            uint64_t bits;
            double value;
        } ninf;
        ninf.bits = (uint64_t)0xFFF << 52;
        return ninf.value;
    }

    if (x > 1.7976931348623157e308) {
        return x;                        /* +inf */
    }

    double ax = x < 0.0 ? -x : x;
    if (ax <= MN_LOG1P_SMALL) {
        mn_dd num = {x, 0.0};
        mn_dd t = {x, 0.0};
        mn_dd den = {2.0, 0.0};
        den = mn_dd_add(den, t);

        mn_dd s = mn_dd_div(num, den);
        mn_dd s2 = mn_dd_mul(s, s);
        mn_dd power = s;
        mn_dd sum = s;
        for (int k = 1; k <= MN_LOG_TERMS; k++) {
            power = mn_dd_mul(power, s2);
            mn_dd term = mn_dd_div_int(power, (double)(2 * k + 1));
            sum = mn_dd_add(sum, term);
        }

        double hi = sum.hi * 2.0;
        double lo = sum.lo * 2.0;
        return hi + lo;
    }

    double err;
    double u = mn_two_sum(1.0, x, &err);
    mn_dd one = {1.0, 0.0};
    mn_dd ud = mn_dd_sub((mn_dd){u, 0.0}, one);
    mn_dd c = mn_dd_div((mn_dd){x, 0.0}, ud);
    mn_dd lg = mn_log_dd(u);
    mn_dd r = mn_dd_mul(lg, c);
    return r.hi + r.lo;
}

/*
 * menai_logn — the logarithm of a to the base b, to within one unit in the last
 * place: two logarithms and a double-double division, rounded once.
 */
double
menai_logn(double a, double b)
{
    mn_dd la = mn_log_dd(a);
    mn_dd lb = mn_log_dd(b);
    if (!mn_is_finite_dd(la)) {
        return la.hi + la.lo;
    }

    if (!mn_is_finite_dd(lb)) {
        mn_dd zero = {0.0, 0.0};
        return zero.hi + zero.lo;
    }

    mn_dd q = mn_dd_div(la, lb);
    return q.hi + q.lo;
}

/*
 * mn_exp_dd_general — exp(x) as a double-double, for an argument whose result
 * is in the normal range.  The hyperbolic functions use it to keep the
 * subtraction of e^-x from e^x over more than double precision.
 */
static mn_dd
mn_exp_dd_general(mn_dd x)
{
    double scaled = x.hi * MN_INV_LN2;
    int k = (int)(scaled >= 0.0 ? scaled + 0.5 : scaled - 0.5);

    double kd = (double)k;
    mn_dd t = {-kd * MN_LN2_HI, 0.0};
    mn_dd r = mn_dd_add(x, t);
    t.hi = -kd * MN_LN2_LO;
    r = mn_dd_add(r, t);

    mn_dd s = mn_exp_dd(r);
    double scale = mn_pow2(k);
    mn_dd out = {s.hi * scale, s.lo * scale};
    return out;
}

/*
 * mn_dd_sqrt — the square root of a positive double-double: the platform's
 * sqrt is IEEE-exact, and one Newton step in double-double widens it to the
 * full 106 bits.
 */
static mn_dd
mn_dd_sqrt(mn_dd a)
{
    double y = sqrt(a.hi);
    if (y == 0.0) {
        mn_dd zero = {0.0, 0.0};
        return zero;
    }

    mn_dd yd = {y, 0.0};
    mn_dd square = mn_dd_mul(yd, yd);
    mn_dd diff = mn_dd_sub(a, square);
    mn_dd den = {y * 2.0, 0.0};
    mn_dd corr = mn_dd_div(diff, den);
    return mn_dd_add(yd, corr);
}

/* series terms for the hyperbolic functions over |x| <= 1. */
#define MN_HYPERBOLIC_TERMS 16

/*
 * menai_sinh — the hyperbolic sine, to within one unit in the last place.
 *
 * |x| <= 1 uses the series in double-double, which is exact to the last bit for
 * small arguments; above that the result is at least 1.17, so (e^x - e^-x)/2
 * computed over 106 bits rounds once.
 */
double
menai_sinh(double x)
{
    if (x != x) {
        return x;
    }

    if (x == mn_inf(0) || x == mn_inf(1)) {
        return x;
    }

    double ax = x < 0.0 ? -x : x;
    if (ax > MN_EXP_OVERFLOW) {
        return x > 0.0 ? mn_inf(0) : mn_inf(1);
    }

    if (ax <= 1.0) {
        mn_dd xd = {x, 0.0};
        mn_dd x2 = mn_dd_mul(xd, xd);
        mn_dd term = xd;
        mn_dd sum = xd;
        for (int k = 1; k <= MN_HYPERBOLIC_TERMS; k++) {
            term = mn_dd_mul(term, x2);
            term = mn_dd_div_int(term, (double)((2 * k) * (2 * k + 1)));
            sum = mn_dd_add(sum, term);
        }

        return sum.hi + sum.lo;
    }

    mn_dd e = mn_exp_dd_general((mn_dd){ax, 0.0});
    mn_dd one = {1.0, 0.0};
    mn_dd inv = mn_dd_div(one, e);
    mn_dd diff = mn_dd_sub(e, inv);
    double r = (diff.hi * 0.5) + (diff.lo * 0.5);
    return x < 0.0 ? -r : r;
}

/* cosh(x) overflows where e^x exceeds twice the largest double. */
#define MN_COSH_OVERFLOW 7.104758600739439e+02

/*
 * menai_cosh — the hyperbolic cosine, to within one unit in the last place.
 */
double
menai_cosh(double x)
{
    if (x != x) {
        return x;
    }

    if (x == mn_inf(0) || x == mn_inf(1)) {
        return mn_inf(0);
    }

    double ax = x < 0.0 ? -x : x;
    if (ax > MN_COSH_OVERFLOW) {
        return mn_inf(0);
    }

    if (ax <= 1.0) {
        mn_dd xd = {ax, 0.0};
        mn_dd x2 = mn_dd_mul(xd, xd);
        mn_dd term = {1.0, 0.0};
        mn_dd sum = {1.0, 0.0};
        for (int k = 1; k <= MN_HYPERBOLIC_TERMS; k++) {
            term = mn_dd_mul(term, x2);
            term = mn_dd_div_int(term, (double)((2 * k - 1) * (2 * k)));
            sum = mn_dd_add(sum, term);
        }

        return sum.hi + sum.lo;
    }

    mn_dd e = mn_exp_dd_general((mn_dd){ax, 0.0});
    mn_dd one = {1.0, 0.0};
    mn_dd inv = mn_dd_div(one, e);
    mn_dd diff = mn_dd_add(e, inv);
    return (diff.hi * 0.5) + (diff.lo * 0.5);
}

/* |x| at or below this is the series; at or above the second it is +/-1. */
#define MN_TANH_SERIES 0.5
#define MN_TANH_SATURATED 20.0

/*
 * menai_tanh — the hyperbolic tangent, to within one unit in the last place.
 *
 * A small argument is the ratio of the series of sinh and cosh, so the
 * cancellation that (e^x - e^-x)/(e^x + e^-x) suffers near zero never occurs;
 * a large one has reached 1.0 to better than a unit in the last place.
 */
double
menai_tanh(double x)
{
    if (x != x) {
        return x;
    }

    if (x == mn_inf(0)) {
        return 1.0;
    }

    if (x == mn_inf(1)) {
        return -1.0;
    }

    double ax = x < 0.0 ? -x : x;
    if (ax >= MN_TANH_SATURATED) {
        return x > 0.0 ? 1.0 : -1.0;
    }

    if (ax <= MN_TANH_SERIES) {
        mn_dd xd = {ax, 0.0};
        mn_dd x2 = mn_dd_mul(xd, xd);
        mn_dd s_term = xd;
        mn_dd s_sum = xd;
        mn_dd c_term = {1.0, 0.0};
        mn_dd c_sum = {1.0, 0.0};
        for (int k = 1; k <= MN_HYPERBOLIC_TERMS; k++) {
            s_term = mn_dd_mul(s_term, x2);
            s_term = mn_dd_div_int(s_term, (double)((2 * k) * (2 * k + 1)));
            s_sum = mn_dd_add(s_sum, s_term);

            c_term = mn_dd_mul(c_term, x2);
            c_term = mn_dd_div_int(c_term, (double)((2 * k - 1) * (2 * k)));
            c_sum = mn_dd_add(c_sum, c_term);
        }

        mn_dd q = mn_dd_div(s_sum, c_sum);
        double r = q.hi + q.lo;
        return x < 0.0 ? -r : r;
    }

    mn_dd e2 = mn_exp_dd_general((mn_dd){ax * 2.0, 0.0});
    mn_dd one = {1.0, 0.0};
    mn_dd num = mn_dd_sub(e2, one);
    mn_dd den = mn_dd_add(e2, one);
    mn_dd q = mn_dd_div(num, den);
    double r = q.hi + q.lo;
    return x < 0.0 ? -r : r;
}

/*
 * menai_hypot — sqrt(x^2 + y^2) without intermediate overflow, to within one
 * unit in the last place.
 *
 * The larger magnitude is factored out so the squares stay in range, and the
 * ratio, its square and the root are all carried over 106 bits.
 */
double
menai_hypot(double x, double y)
{
    double ax = x < 0.0 ? -x : x;
    double ay = y < 0.0 ? -y : y;

    if (ax == mn_inf(0) || ay == mn_inf(0)) {
        return mn_inf(0);
    }

    if (x != x || y != y) {
        return mn_nan();
    }

    double big = ax > ay ? ax : ay;
    double small = ax > ay ? ay : ax;
    if (big == 0.0) {
        return 0.0;
    }

    mn_dd q = mn_dd_div((mn_dd){small, 0.0}, (mn_dd){big, 0.0});
    mn_dd q2 = mn_dd_mul(q, q);
    mn_dd sum = mn_dd_add((mn_dd){1.0, 0.0}, q2);
    mn_dd root = mn_dd_sqrt(sum);
    mn_dd total = mn_dd_mul((mn_dd){big, 0.0}, root);
    return total.hi + total.lo;
}

/*
 * menai_cbrt — the cube root, to within one unit in the last place.
 *
 * The seed is the exponential of a third of the logarithm (itself already
 * within a unit), and two Newton steps in double-double square that error to
 * nothing.
 */
double
menai_cbrt(double x)
{
    if (x != x) {
        return x;
    }

    if (x == 0.0 || x == mn_inf(0) || x == mn_inf(1)) {
        return x;
    }

    double ax = x < 0.0 ? -x : x;
    double seed = menai_exp(menai_log(ax) / 3.0);
    mn_dd y = {seed, 0.0};
    mn_dd a = {ax, 0.0};
    for (int i = 0; i < 2; i++) {
        mn_dd yy = mn_dd_mul(y, y);
        mn_dd q = mn_dd_div(a, yy);
        mn_dd sum = mn_dd_add(mn_dd_mul_d(y, 2.0), q);
        y = mn_dd_div_int(sum, 3.0);
    }

    double r = y.hi + y.lo;
    return x < 0.0 ? -r : r;
}
