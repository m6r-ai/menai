/*
 * menai_vm_struct.c — MenaiStruct type implementations.
 *
 * MenaiStruct: field values are stored in an inline C array (nfields entries),
 * eliminating the Python tuple previously heap-allocated on every struct
 * construction.
 */
#include <stdlib.h>

#include "menai_vm_c.h"

/*
 * alloc_menai_struct — allocate an empty MenaiStruct of nfields fields.
 *
 * The field slots come back uninitialised and the caller fills them, which is
 * what alloc_menai_vector and alloc_menai_list do: whoever holds the values is
 * the one that knows whether their references can be transferred or have to be
 * retained, so it stores them and the constructor does not touch them.  Taking
 * an array instead would make every caller traverse the fields twice, once for
 * the ownership rule and once inside here for the copy.
 *
 * Each field must receive an owned reference, so the caller either transfers
 * the staged value or retains one for the purpose.
 *
 * struct_type is the exception and is retained here, because it is not a staged
 * value: it is the constructor's identity, passed borrowed from a register or
 * the constant pool at every call site, and the instance has to own it.
 *
 * Returns a new reference, or NULL on allocation failure.
 */
MenaiStruct *
alloc_menai_struct(MenaiVMState *vs, MenaiStructType *struct_type, ssize_t nfields)
{
    size_t sz = sizeof(MenaiStruct) + (size_t)nfields * sizeof(MenaiValue *);
    MenaiStruct *self = (MenaiStruct *)menai_value_alloc(vs, MENAITYPE_STRUCT, sz);
    if (!self) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)self);
    self->nfields = (int)nfields;
    menai_value_retain((MenaiValue *)struct_type);
    self->struct_type = struct_type;

    return self;
}

/*
 * alloc_menai_struct_from_set_operation — copy src with one field replaced.
 *
 * Unlike alloc_menai_struct, this retains the field values it is given: its
 * operands are a live source struct and a value still held by a register, not
 * staged values whose slots are dead, so it takes a reference of its own rather
 * than owning what it was passed.  It is the copying fallback for an update
 * whose fast path (menai_struct_set_exclusive) did not apply.
 */
MenaiStruct *
alloc_menai_struct_from_set_operation(MenaiVMState *vs, MenaiStruct *src, ssize_t field_index, MenaiValue *new_val)
{
    ssize_t nf = src->nfields;
    size_t sz = sizeof(MenaiStruct) + (size_t)nf * sizeof(MenaiValue *);
    MenaiStruct *self = (MenaiStruct *)menai_value_alloc(vs, MENAITYPE_STRUCT, sz);
    if (!self) {
        return NULL;
    }

    MenaiStructType *struct_type = src->struct_type;
    MENAI_SET_MAGIC((MenaiValue *)self);
    self->nfields = (int)nf;
    menai_value_retain((MenaiValue *)struct_type);
    self->struct_type = struct_type;

    for (ssize_t i = 0; i < nf; i++) {
        MenaiValue *fv = (i == field_index) ? new_val : src->items[i];
        menai_value_retain(fv);
        self->items[i] = fv;
    }

    return self;
}
