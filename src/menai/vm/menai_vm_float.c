/*
 * menai_vm_float.c — MenaiFloat type implementation.
 *
 * A float is an inline immediate when its exponent falls in the window described by
 * MENAI_FLOAT_EXP_BASE, and a boxed MenaiFloat otherwise.  An opcode whose result is
 * in the window builds it with menai_make_inline_float at the point of use; this
 * constructor only boxes, and is for a value that may not be one, so a given value
 * always has the same representation and the two paths for hashing and equality
 * cannot disagree.
 */
#include <stdlib.h>

#include "menai_vm_c.h"

MenaiValue *
alloc_menai_float(MenaiVMState *vs, double value)
{
    /*
     * The caller has already established that value is outside the inline window, so
     * this only has to build the boxed form.  A caller that has not tested must build
     * the inline form itself: boxing a value that fits would give one value two
     * representations, and hashing, equality and every dict keyed on a float rely on
     * that never happening.
     */

    MenaiFloat *self = (MenaiFloat *)menai_value_alloc(vs, MENAITYPE_FLOAT, sizeof(MenaiFloat));
    if (self == NULL) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)self);
    self->value = value;
    return (MenaiValue *)self;
}
