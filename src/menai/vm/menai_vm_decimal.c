/*
 * menai_vm_decimal.c — the VM's own decimal/binary conversion for float.
 *
 * float->string and string->float are language semantics, and ADR-0082 D2
 * forbids delegating either to the host's printf or strtod: the C standard does
 * not pin their results to the last bit, and both read the process locale and
 * accept grammar the language does not document.  Both directions are exact
 * here — a fixed-size big integer in base 10^9, no allocation, no locale, no
 * floating-point arithmetic beyond the bit pattern — and both agree with
 * Python's repr(float) and float(str), which is what the compiler's constant
 * folder does.
 *
 * menai_double_to_text produces the shortest decimal string that reads back as
 * the value: the Dragon4 digit generation over the interval of decimals that
 * round to it, with ties to even, then Python's fixed-or-scientific layout
 * (fixed for decimal points in (-4, 16], scientific otherwise).
 *
 * menai_double_from_text is correctly rounded: the decimal is held exactly as a
 * rational and compared with the midpoints between the binary floats, so no
 * intermediate rounding can occur.  The grammar is an optional sign, digits
 * with an optional point and exponent, or "inf"/"infinity"/"nan" in any case,
 * with the entire string consumed.
 */
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "menai_vm_c.h"

/*
 * The big integer is fixed-size and lives on the stack.  Its base is 10^9 so
 * that decimal digits come out directly, and the limbs are 32 bits so that a
 * product of two limbs plus a carry fits a uint64_t.
 *
 * 96 limbs is 864 decimal digits.  The widest intermediate either routine
 * needs is bounded by the digit limit below (80 significant input digits, a
 * decimal exponent in [-403, 309]) plus the 1074-bit scale of the smallest
 * subnormal, which is 726 digits.
 */
#define DEC_LIMBS 96
#define DEC_BASE 1000000000u
#define DEC_MAX_INPUT_DIGITS 80

typedef struct {
    uint32_t limb[DEC_LIMBS];
    int n;                     /* limbs in use; 0 means the value is zero */
} DecBig;

static const uint32_t dec_pow10[10] = {
    1u, 10u, 100u, 1000u, 10000u, 100000u, 1000000u, 10000000u, 100000000u, 1000000000u,
};

static void
dec_big_set(DecBig *a, uint64_t v)
{
    a->n = 0;
    while (v != 0) {
        a->limb[a->n++] = (uint32_t)(v % DEC_BASE);
        v /= DEC_BASE;
    }
}

static void
dec_big_mul_small(DecBig *a, uint32_t m)
{
    uint64_t carry = 0;
    for (int i = 0; i < a->n; i++) {
        uint64_t product = (uint64_t)a->limb[i] * m + carry;
        a->limb[i] = (uint32_t)(product % DEC_BASE);
        carry = product / DEC_BASE;
    }

    while (carry != 0 && a->n < DEC_LIMBS) {
        a->limb[a->n++] = (uint32_t)(carry % DEC_BASE);
        carry /= DEC_BASE;
    }
}

static void
dec_big_add_small(DecBig *a, uint32_t v)
{
    uint32_t carry = v;
    int i = 0;
    while (carry != 0 && i < DEC_LIMBS) {
        if (i >= a->n) {
            a->limb[i] = 0;
            a->n = i + 1;
        }

        uint64_t sum = (uint64_t)a->limb[i] + carry;
        a->limb[i] = (uint32_t)(sum % DEC_BASE);
        carry = (uint32_t)(sum / DEC_BASE);
        i++;
    }
}

static void
dec_big_add(DecBig *a, const DecBig *b)
{
    uint32_t carry = 0;
    int n = a->n > b->n ? a->n : b->n;
    for (int i = 0; i < n; i++) {
        uint32_t x = i < a->n ? a->limb[i] : 0;
        uint32_t y = i < b->n ? b->limb[i] : 0;
        uint64_t sum = (uint64_t)x + y + carry;
        a->limb[i] = (uint32_t)(sum % DEC_BASE);
        carry = (uint32_t)(sum / DEC_BASE);
    }

    a->n = n;
    if (carry != 0 && a->n < DEC_LIMBS) {
        a->limb[a->n++] = carry;
    }
}

/* a -= b, with a >= b. */
static void
dec_big_sub(DecBig *a, const DecBig *b)
{
    int32_t borrow = 0;
    for (int i = 0; i < a->n; i++) {
        int64_t x = (int64_t)a->limb[i] - (i < b->n ? b->limb[i] : 0) - borrow;
        if (x < 0) {
            x += DEC_BASE;
            borrow = 1;
        } else {
            borrow = 0;
        }

        a->limb[i] = (uint32_t)x;
    }

    while (a->n > 0 && a->limb[a->n - 1] == 0) {
        a->n--;
    }
}

static int
dec_big_cmp(const DecBig *a, const DecBig *b)
{
    if (a->n != b->n) {
        return a->n < b->n ? -1 : 1;
    }

    for (int i = a->n - 1; i >= 0; i--) {
        if (a->limb[i] != b->limb[i]) {
            return a->limb[i] < b->limb[i] ? -1 : 1;
        }
    }

    return 0;
}

/* a *= 2^bits, bits >= 0. */
static void
dec_big_shl(DecBig *a, int bits)
{
    while (bits >= 29) {
        dec_big_mul_small(a, 1u << 29);
        bits -= 29;
    }

    if (bits > 0) {
        dec_big_mul_small(a, 1u << bits);
    }
}

/* a *= 10^k, k >= 0. */
static void
dec_big_mul_pow10(DecBig *a, int k)
{
    while (k >= 9) {
        dec_big_mul_small(a, DEC_BASE);
        k -= 9;
    }

    if (k > 0) {
        dec_big_mul_small(a, dec_pow10[k]);
    }
}

static int
dec_big_digits(const DecBig *a)
{
    if (a->n == 0) {
        return 0;
    }

    int digits = (a->n - 1) * 9;
    uint32_t top = a->limb[a->n - 1];
    while (top != 0) {
        digits++;
        top /= 10;
    }

    return digits;
}

static int
dec_big_bitlen(const DecBig *a)
{
    DecBig tmp = *a;
    int bits = 0;
    while (tmp.n > 0) {
        uint32_t rem = 0;
        for (int i = tmp.n - 1; i >= 0; i--) {
            uint64_t cur = (uint64_t)rem * DEC_BASE + tmp.limb[i];
            tmp.limb[i] = (uint32_t)(cur >> 1);
            rem = (uint32_t)(cur & 1);
        }

        while (tmp.n > 0 && tmp.limb[tmp.n - 1] == 0) {
            tmp.n--;
        }

        bits++;
    }

    return bits;
}

/*
 * dec_ratio_floor — q = floor(N/D) for N = num * 2^shift and D = den (or
 * num and den * 2^-shift when shift is negative), with the remainder left in
 * *rem and the divisor left in *divisor.  The quotient is at most 2^55, so it
 * is built a bit at a time rather than by a general division.
 */
static uint64_t
dec_ratio_floor(const DecBig *num, const DecBig *den, int shift,
                DecBig *rem, DecBig *divisor)
{
    DecBig n = *num;
    DecBig d = *den;
    if (shift >= 0) {
        dec_big_shl(&n, shift);
    } else {
        dec_big_shl(&d, -shift);
    }

    uint64_t q = 0;
    for (int i = 54; i >= 0; i--) {
        DecBig shifted = d;
        dec_big_shl(&shifted, i);
        if (dec_big_cmp(&n, &shifted) >= 0) {
            dec_big_sub(&n, &shifted);
            q |= (uint64_t)1 << i;
        }
    }

    *rem = n;
    *divisor = d;
    return q;
}

/*
 * dec_round_half_even — round q up when the remainder is more than half the
 * divisor, or exactly half and q is odd.
 */
static uint64_t
dec_round_half_even(uint64_t q, const DecBig *rem, const DecBig *divisor)
{
    DecBig twice = *rem;
    dec_big_add(&twice, rem);

    int c = dec_big_cmp(&twice, divisor);
    if (c > 0 || (c == 0 && (q & 1) != 0)) {
        q++;
    }

    return q;
}

/*
 * dec_setup — lay out r/s = v * 10^-decpt with mp/s the half-gap above v and
 * mm/s the half-gap below it, all as exact integers.
 */
static void
dec_setup(DecBig *r, DecBig *s, DecBig *mp, DecBig *mm,
          uint64_t m, int e, int decpt)
{
    int low_half = (m == ((uint64_t)1 << 52)) ? e - 2 : e - 1;
    int shift = low_half < 0 ? -low_half : 0;

    dec_big_set(r, m);
    dec_big_set(s, 1);
    dec_big_set(mp, 1);
    dec_big_set(mm, 1);

    dec_big_shl(r, e + shift);
    dec_big_shl(s, shift);
    dec_big_shl(mp, e - 1 + shift);
    dec_big_shl(mm, low_half + shift);

    if (decpt <= 0) {
        dec_big_mul_pow10(r, -decpt);
        dec_big_mul_pow10(mp, -decpt);
        dec_big_mul_pow10(mm, -decpt);
    } else {
        dec_big_mul_pow10(s, decpt);
    }
}

static int
dec_put_text(char *buf, size_t bufsz, const char *text, size_t length)
{
    if (length + 1 > bufsz) {
        return -1;
    }

    memcpy(buf, text, length);
    buf[length] = '\0';
    return (int)length;
}

/*
 * menai_double_to_text — format v as Python's repr(float) does.
 *
 * Returns the length (excluding the NUL), or -1 when bufsz is too small; 32
 * bytes always suffice for a double.
 */
int
menai_double_to_text(double v, char *buf, size_t bufsz)
{
    uint64_t bits;
    memcpy(&bits, &v, sizeof bits);

    int negative = (int)(bits >> 63);
    int biased = (int)((bits >> 52) & 0x7FF);
    uint64_t frac = bits & (((uint64_t)1 << 52) - 1);

    if (biased == 0x7FF) {
        if (frac != 0) {
            return dec_put_text(buf, bufsz, "nan", 3);
        }

        return negative ? dec_put_text(buf, bufsz, "-inf", 4)
                        : dec_put_text(buf, bufsz, "inf", 3);
    }

    if (biased == 0 && frac == 0) {
        return negative ? dec_put_text(buf, bufsz, "-0.0", 4)
                        : dec_put_text(buf, bufsz, "0.0", 3);
    }

    uint64_t m;
    int e;
    if (biased == 0) {
        m = frac;
        e = -1074;
    } else {
        m = frac | ((uint64_t)1 << 52);
        e = biased - 1075;
    }

    int low_ok = (m & 1) == 0;
    int high_ok = low_ok;

    /*
     * The decimal point position is estimated from the binary exponent and
     * then corrected by generating the first digit until it is in 1..9.
     */
    int decpt = (int)(((double)(e + 52) * 0.30102999566398114)) + 1;

    DecBig r, s, mp, mm, tmp;
    for (;;) {
        dec_setup(&r, &s, &mp, &mm, m, e, decpt);
        dec_big_mul_small(&r, 10);
        dec_big_mul_small(&mp, 10);
        dec_big_mul_small(&mm, 10);

        if (dec_big_cmp(&r, &s) < 0) {
            decpt--;
            continue;
        }

        tmp = s;
        dec_big_mul_small(&tmp, 10);
        if (dec_big_cmp(&r, &tmp) >= 0) {
            decpt++;
            continue;
        }

        break;
    }

    char digits[24];
    int nd = 0;
    for (;;) {
        int digit = 0;
        while (dec_big_cmp(&r, &s) >= 0) {
            dec_big_sub(&r, &s);
            digit++;
        }

        int cmp_mm = dec_big_cmp(&r, &mm);
        int low = cmp_mm < 0 || (low_ok && cmp_mm == 0);
        tmp = r;
        dec_big_add(&tmp, &mp);
        int cmp_s = dec_big_cmp(&tmp, &s);
        int high = cmp_s > 0 || (high_ok && cmp_s == 0);

        int round_up = 0;
        int stop = 1;
        if (!low && !high) {
            stop = 0;
        } else if (low && high) {
            tmp = r;
            dec_big_add(&tmp, &r);
            int c = dec_big_cmp(&tmp, &s);
            round_up = c > 0 ? 1 : (c == 0 ? (digit & 1) : 0);
        } else {
            round_up = high ? 1 : 0;
        }

        digits[nd++] = (char)('0' + digit);
        if (stop) {
            if (round_up) {
                int i = nd - 1;
                while (i >= 0 && digits[i] == '9') {
                    digits[i] = '0';
                    i--;
                }

                if (i >= 0) {
                    digits[i]++;
                } else {
                    digits[0] = '1';
                    for (int j = 1; j < nd; j++) {
                        digits[j] = '0';
                    }

                    decpt++;
                }
            }

            break;
        }

        if (nd >= 20) {
            break;
        }

        dec_big_mul_small(&r, 10);
        dec_big_mul_small(&mp, 10);
        dec_big_mul_small(&mm, 10);
    }

    while (nd > 1 && digits[nd - 1] == '0') {
        nd--;
    }

    char text[40];
    size_t len = 0;
    if (negative) {
        text[len++] = '-';
    }

    if (decpt <= -4 || decpt > 16) {
        text[len++] = digits[0];
        if (nd > 1) {
            text[len++] = '.';
            for (int i = 1; i < nd; i++) {
                text[len++] = digits[i];
            }
        }

        text[len++] = 'e';
        int exponent = decpt - 1;
        if (exponent < 0) {
            text[len++] = '-';
            exponent = -exponent;
        } else {
            text[len++] = '+';
        }

        if (exponent >= 100) {
            text[len++] = (char)('0' + exponent / 100);
            exponent %= 100;
        }

        text[len++] = (char)('0' + (exponent / 10) % 10);
        text[len++] = (char)('0' + exponent % 10);
    } else if (decpt <= 0) {
        text[len++] = '0';
        text[len++] = '.';
        for (int i = 0; i < -decpt; i++) {
            text[len++] = '0';
        }

        for (int i = 0; i < nd; i++) {
            text[len++] = digits[i];
        }
    } else if (decpt >= nd) {
        for (int i = 0; i < nd; i++) {
            text[len++] = digits[i];
        }

        for (int i = nd; i < decpt; i++) {
            text[len++] = '0';
        }

        text[len++] = '.';
        text[len++] = '0';
    } else {
        for (int i = 0; i < decpt; i++) {
            text[len++] = digits[i];
        }

        text[len++] = '.';
        for (int i = decpt; i < nd; i++) {
            text[len++] = digits[i];
        }
    }

    return dec_put_text(buf, bufsz, text, len);
}

static int
ci_equal(const char *p, const char *word)
{
    while (*word != '\0') {
        char c = *p;
        if (c >= 'A' && c <= 'Z') {
            c = (char)(c + ('a' - 'A'));
        }

        if (c != *word) {
            return 0;
        }

        p++;
        word++;
    }

    return *p == '\0';
}

/*
 * menai_double_from_text — parse a decimal string to the nearest double.
 *
 * Returns 1 with *out set, or 0 when the string is not a number.  Rounding is
 * correct: the exact decimal value is compared with the midpoints between
 * adjacent binary floats and ties go to even, so the result does not depend on
 * any intermediate precision.
 */
int
menai_double_from_text(const char *s, double *out)
{
    const char *p = s;
    int negative = 0;
    if (*p == '+' || *p == '-') {
        negative = *p == '-';
        p++;
    }

    uint64_t sign_bits = negative ? ((uint64_t)1 << 63) : 0;

    if ((p[0] == 'i' || p[0] == 'I') && (ci_equal(p, "inf") || ci_equal(p, "infinity"))) {
        uint64_t bits = sign_bits | ((uint64_t)0x7FF << 52);
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    if ((p[0] == 'n' || p[0] == 'N') && ci_equal(p, "nan")) {
        uint64_t bits = sign_bits | ((uint64_t)0x7FF << 52) | ((uint64_t)1 << 51);
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    DecBig mantissa;
    dec_big_set(&mantissa, 0);
    int digits = 0;
    int seen = 0;

    while (*p >= '0' && *p <= '9') {
        seen = 1;
        if (mantissa.n != 0 || *p != '0') {
            if (++digits > DEC_MAX_INPUT_DIGITS) {
                return 0;
            }
        }

        dec_big_mul_small(&mantissa, 10);
        dec_big_add_small(&mantissa, (uint32_t)(*p - '0'));
        p++;
    }

    int fraction_digits = 0;
    if (*p == '.') {
        p++;
        while (*p >= '0' && *p <= '9') {
            seen = 1;
            if (mantissa.n != 0 || *p != '0') {
                if (++digits > DEC_MAX_INPUT_DIGITS) {
                    return 0;
                }
            }

            fraction_digits++;
            dec_big_mul_small(&mantissa, 10);
            dec_big_add_small(&mantissa, (uint32_t)(*p - '0'));
            p++;
        }
    }

    if (!seen) {
        return 0;
    }

    long exponent = 0;
    if (*p == 'e' || *p == 'E') {
        p++;
        int exponent_negative = 0;
        if (*p == '+' || *p == '-') {
            exponent_negative = *p == '-';
            p++;
        }

        if (*p < '0' || *p > '9') {
            return 0;
        }

        while (*p >= '0' && *p <= '9') {
            if (exponent < 100000000) {
                exponent = exponent * 10 + (*p - '0');
            }

            p++;
        }

        if (exponent_negative) {
            exponent = -exponent;
        }
    }

    if (*p != '\0') {
        return 0;
    }

    if (mantissa.n == 0) {
        uint64_t bits = sign_bits;
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    long e10 = exponent - fraction_digits;
    long decpt = (long)dec_big_digits(&mantissa) + e10;

    if (decpt > 309) {
        uint64_t bits = sign_bits | ((uint64_t)0x7FF << 52);
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    if (decpt <= -324) {
        uint64_t bits = sign_bits;
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    DecBig num = mantissa;
    DecBig den;
    dec_big_set(&den, 1);
    if (e10 > 0) {
        dec_big_mul_pow10(&num, (int)e10);
    } else if (e10 < 0) {
        dec_big_mul_pow10(&den, (int)-e10);
    }

    DecBig rem, divisor;
    uint64_t q;

    int e2 = dec_big_bitlen(&num) - dec_big_bitlen(&den);

    if (e2 <= -1022) {
        /* Subnormal range: the quantum is 2^-1074 throughout. */
        q = dec_ratio_floor(&num, &den, 1074, &rem, &divisor);
        q = dec_round_half_even(q, &rem, &divisor);

        uint64_t bits = sign_bits | q;
        memcpy(out, &bits, sizeof bits);
        return 1;
    }

    int ex = e2;
    for (;;) {
        q = dec_ratio_floor(&num, &den, 52 - ex, &rem, &divisor);
        if (q < ((uint64_t)1 << 52)) {
            ex--;
            continue;
        }

        if (q >= ((uint64_t)1 << 53)) {
            ex++;
            continue;
        }

        break;
    }

    q = dec_round_half_even(q, &rem, &divisor);
    if (q == ((uint64_t)1 << 53)) {
        q = (uint64_t)1 << 52;
        ex++;
    }

    uint64_t bits;
    if (ex > 1023) {
        bits = sign_bits | ((uint64_t)0x7FF << 52);
    } else {
        bits = sign_bits | ((uint64_t)(ex + 1023) << 52) | (q & (((uint64_t)1 << 52) - 1));
    }

    memcpy(out, &bits, sizeof bits);
    return 1;
}
