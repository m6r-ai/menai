/*
 * menai_vm_float.c — MenaiFloat type implementation.
 *
 * A float is an inline immediate when its exponent falls in the window described by
 * MENAI_FLOAT_EXP_BASE, and a boxed MenaiFloat otherwise.  alloc_menai_float decides
 * from the value alone, so a given value always has the same representation and the
 * two paths for hashing and equality cannot disagree.  An opcode's hot path tests
 * menai_float_fits_inline itself and builds the immediate with menai_make_inline_float,
 * reaching this only for the value that does not fit.
 */
#include <stdlib.h>

#include "menai_vm_c.h"

MenaiValue *
alloc_menai_float(MenaiVMState *vs, double value)
{
    /*
     * A caller may or may not have tested the window, so this does not assume either:
     * an in-window value leaves through menai_make_inline_float.  A caller that has
     * not tested still gets the canonical form, because boxing a value that fits
     * would give one value two representations, and equality, hashing and every dict
     * keyed on a float rely on that never happening.
     */
    if (menai_float_fits_inline(value)) {
        return menai_make_inline_float(value);
    }

    MenaiFloat *self = (MenaiFloat *)menai_value_alloc(vs, MENAITYPE_FLOAT, sizeof(MenaiFloat));
    if (self == NULL) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)self);
    self->value = value;
    return (MenaiValue *)self;
}
