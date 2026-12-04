/*
 * menai_vm_vector.c — MenaiVector type implementation.
 *
 * MenaiVector stores its element pointers inline in the same allocation as
 * the struct, using a C99 flexible array member.  A single menai_value_alloc
 * call covers both the header and the MenaiValue* array for owning vectors.
 * Slice views allocate only the header (sizeof(MenaiVector)) and point their
 * data pointer into the owner's inline storage, exactly mirroring MenaiBytes.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"

/*
 * alloc_menai_vector — allocate an owning MenaiVector with room for n
 * elements.  length is set to n; data is uninitialised.  The caller must
 * retain each element before storing it into inline_data.
 * Returns a new reference, or NULL on allocation failure.
 */
MenaiVector *
alloc_menai_vector(MenaiVMState *vs, ssize_t n)
{
    size_t sz = sizeof(MenaiVector) + (size_t)n * sizeof(MenaiValue *);
    MenaiVector *obj = (MenaiVector *)menai_value_alloc(vs, MENAITYPE_VECTOR, sz);
    if (obj == NULL) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)obj);
    obj->length = n;
    obj->cap = n;
    obj->owner = NULL;
    obj->data = obj->inline_data;

    return obj;
}

/*
 * menai_vector_reserve — return a vector able to hold `extra` more elements.
 *
 * Returns v itself when it already has the room, otherwise a replacement with
 * cap = 2 * (length + extra) whose first length slots are a retained copy of v's.
 * The replacement is a new reference and v is left intact, so the caller must
 * release v when it swaps one for the other — this mirrors menai_bytes_reserve.
 *
 * Returns NULL on allocation failure.
 */
MenaiVector *
menai_vector_reserve(MenaiVMState *vs, MenaiVector *v, ssize_t extra)
{
    if (extra <= v->cap - v->length) {
        return v;
    }

    ssize_t length = v->length;
    ssize_t new_cap = (length + extra) * 2;
    MenaiVector *obj = alloc_menai_vector(vs, new_cap);
    if (obj == NULL) {
        return NULL;
    }

    for (ssize_t i = 0; i < length; i++) {
        menai_value_retain(v->data[i]);
        obj->inline_data[i] = v->data[i];
    }

    obj->length = length;

    return obj;
}

/*
 * menai_vector_append_slot — append the elements of b to the value in *slot.
 *
 * The caller must have established that the value is unobservable — the four
 * conditions at OP_VECTOR_CONCAT — because this grows the object the slot holds
 * and leaves the reference in the slot either way.  When the buffer is full the
 * replacement is installed in the slot and the old object released, so the
 * instruction that called this simply breaks.
 *
 * b is left untouched and its elements are retained once for the receiver.
 * A vector holds values that can retain, so unlike bytes there is no
 * self-reference case to consider here: the caller's `b != a` test has already
 * excluded a source aliasing the receiver.
 *
 * Returns 0 on success and -1 on allocation failure, having left *slot alone.
 */
int
menai_vector_append_slot(MenaiVMState *vs, MenaiValue **slot, MenaiVector *b)
{
    MenaiVector *v = (MenaiVector *)*slot;
    MenaiVector *grown = menai_vector_reserve(vs, v, b->length);
    if (grown == NULL) {
        return -1;
    }

    if (grown != v) {
        menai_value_release(vs, *slot);
        *slot = (MenaiValue *)grown;
    }

    ssize_t at = grown->length;
    for (ssize_t i = 0; i < b->length; i++) {
        MenaiValue *elem = b->data[i];
        menai_value_retain(elem);
        grown->data[at + i] = elem;
    }

    grown->length = at + b->length;

    return 0;
}

MenaiVector *
alloc_menai_vector_from_slice(MenaiVMState *vs, MenaiVector *v, ssize_t start, ssize_t end)
{
    /*
     * Resolve the owner: if v is itself a view, point at its owner so
     * all views are depth-1 from the root data owner.
     */
    MenaiVector *owner = (v->owner != NULL) ? v->owner : v;

    MenaiVector *view = (MenaiVector *)menai_value_alloc(vs, MENAITYPE_VECTOR, sizeof(MenaiVector));
    if (view == NULL) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)view);
    menai_value_retain((MenaiValue *)owner);
    view->owner = owner;
    view->data = v->data + start;
    view->length = end - start;
    view->cap = view->length;

    return view;
}

MenaiVector *
alloc_menai_vector_from_concat(MenaiVMState *vs, MenaiVector *a, MenaiVector *b)
{
    ssize_t la = a->length;
    ssize_t lb = b->length;
    MenaiVector *obj = alloc_menai_vector(vs, la + lb);
    if (!obj) {
        return NULL;
    }

    if (la > 0) {
        memcpy(obj->inline_data, a->data, (size_t)la * sizeof(MenaiValue *));
    }

    if (lb > 0) {
        memcpy(obj->inline_data + la, b->data, (size_t)lb * sizeof(MenaiValue *));
    }

    return obj;
}

MenaiVector *
alloc_menai_vector_from_set(MenaiVMState *vs, MenaiVector *v, ssize_t index, MenaiValue *val)
{
    ssize_t len = v->length;
    MenaiVector *obj = alloc_menai_vector(vs, len);
    if (!obj) {
        return NULL;
    }

    if (len > 0) {
        memcpy(obj->inline_data, v->data, (size_t)len * sizeof(MenaiValue *));
    }

    obj->inline_data[index] = val;

    return obj;
}
