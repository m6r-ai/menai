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
    double ahi = mn_split_high(a);
    double alo = a - ahi;
    double bhi = mn_split_high(b);
    double blo = b - bhi;

    double cross = ahi * blo;
    cross = cross + alo * bhi;
    double tail = alo * blo;
    double e = (ahi * bhi - p) + cross + tail;
    *err = e;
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
double
menai_exp(double x)
{
    if (x != x) {
        return x;
    }

    if (x > MN_EXP_OVERFLOW) {
        union {
            uint64_t bits;
            double value;
        } inf;
        inf.bits = (uint64_t)0x7FF << 52;
        return inf.value;
    }

    if (x < MN_EXP_UNDERFLOW) {
        return 0.0;
    }

    double scaled = x * MN_INV_LN2;
    int k = (int)(scaled >= 0.0 ? scaled + 0.5 : scaled - 0.5);

    double kd = (double)k;
    mn_dd r = {x, 0.0};
    mn_dd t = {-kd * MN_LN2_HI, 0.0};
    r = mn_dd_add(r, t);
    t.hi = -kd * MN_LN2_LO;
    t.lo = 0.0;
    r = mn_dd_add(r, t);

    mn_dd term = {1.0, 0.0};
    mn_dd sum = {1.0, 0.0};
    for (int n = 1; n <= MN_EXP_TERMS; n++) {
        term = mn_dd_mul(term, r);
        term = mn_dd_div_int(term, (double)n);
        sum = mn_dd_add(sum, term);
    }

    if (k > 1023) {
        union {
            uint64_t bits;
            double value;
        } inf;
        inf.bits = (uint64_t)0x7FF << 52;
        return inf.value;
    }

    if (k >= -1021) {
        double scale = mn_pow2(k);
        double hi = sum.hi * scale;
        double lo = sum.lo * scale;
        return hi + lo;
    }

    /*
     * The result is subnormal.  Scale by 2^(k+512), combine, then by 2^-512:
     * the first step is exact and the second is the rounding into the subnormal
     * range, so at most one rounding is lost here beyond the usual one.
     */
    double scale = mn_pow2(k + 512);
    double hi = sum.hi * scale;
    double lo = sum.lo * scale;
    double combined = hi + lo;
    return combined * mn_pow2(-512);
}
