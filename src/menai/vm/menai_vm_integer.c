/*
 * menai_vm_integer.c — MenaiInteger type implementation.
 *
 * Integers have two representations: an inline integer when the value is in
 * [MENAI_INLINE_INTEGER_MIN, MENAI_INLINE_INTEGER_MAX], and a boxed MenaiInteger
 * holding a MenaiBigInt otherwise.  A caller that knows its value is in the inline
 * range builds it with menai_make_inline_integer, which is most of them; the
 * constructors below are for a value that may not be one.  Both decide from the
 * value alone, so a given value is always represented the same way and the inline
 * and boxed paths for hashing and equality cannot disagree.  A hot path tests
 * menai_integer_fits_inline itself and reaches a constructor only for the value that
 * does not fit.
 */
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"

MenaiValue *
alloc_menai_integer_from_int64(MenaiVMState *vs, int64_t n)
{
    /*
     * The caller may or may not have tested the range, so this does not assume
     * either: an in-range value leaves through menai_make_inline_integer, and only a
     * value outside the range is boxed.  It goes through alloc_menai_integer_from_bigint
     * rather than filling a MenaiInteger directly for that reason: a call site that
     * forgets its range test then produces a canonical value rather than a second
     * representation of one, and hashing and equality stay consistent.
     */
    if (menai_integer_fits_inline(n)) {
        return menai_make_inline_integer(n);
    }

    MenaiBigInt big;
    menai_bigint_init(&big);
    if (menai_bigint_from_int64(vs, n, &big) < 0) {
        return NULL;
    }

    return alloc_menai_integer_from_bigint(vs, big);
}

MenaiValue *
alloc_menai_integer_from_bigint(MenaiVMState *vs, MenaiBigInt src)
{
    /*
     * A bignum that happens to be in the inline range becomes an inline integer.
     * Arithmetic that grows past the range and then shrinks back must land on the same
     * representation as a value that never left it, or equality and hashing would
     * depend on how a value was computed.
     *
     * The test is specifically the inline range, not whether the value fits a C long:
     * those differ, and demoting to a long would hand the value back to a constructor
     * that re-promotes anything outside the range.
     */
    if (src.length <= 2) {
        int64_t v;
        if (menai_bigint_to_int64(&src, &v) == 0 && menai_integer_fits_inline(v)) {
            menai_bigint_final(vs, &src);
            return menai_make_inline_integer(v);
        }
    }

    MenaiInteger *r = (MenaiInteger *)menai_value_alloc(vs, MENAITYPE_INTEGER, sizeof(MenaiInteger));
    if (r == NULL) {
        menai_bigint_final(vs, &src);
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)r);
    r->big = src; /* transfer ownership */

    return (MenaiValue *)r;
}
