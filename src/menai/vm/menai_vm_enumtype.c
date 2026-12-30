/*
 * menai_vm_enumtype.c — MenaiEnumType type implementations.
 *
 * MenaiEnumType: variant names are stored in an inline C array of
 * (MenaiString name, index) pairs.  A MenaiHashTable built at construction
 * time provides O(1) name-to-index lookup; its slots hold borrowed references
 * into variants[].  All string fields are native MenaiString * values
 * managed with menai_value_retain/menai_value_release.
 *
 * This file also holds the state's enum type registry: an enum value is an
 * immediate carrying its type's tag, so this is where the tag is resolved back
 * to the descriptor the tag names.
 */
#include <stdlib.h>

#include "menai_vm_c.h"

/*
 * menai_enumtype_register — record a descriptor in the state's type registry.
 *
 * The registry owns a reference to every descriptor it holds, so a type stays
 * resolvable while any value of it exists, whatever the constant pool that
 * built it does.  A descriptor whose tag is already registered replaces the
 * older one: every execute converts the program's constant pool afresh, which
 * builds a new descriptor for each tag the program declares.
 *
 * A tag below MENAI_ENUMTYPE_BY_TAG_LIMIT is stored in the dense array the
 * lookup indexes directly, which is where every compiler-assigned tag lands.
 * Any other tag is appended to the sparse list.
 *
 * Returns 0 on success, or -1 when the sparse list cannot grow.
 */
int
menai_enumtype_register(MenaiVMState *vs, MenaiEnumType *enum_type)
{
    int tag = enum_type->tag;
    if (tag >= 0 && tag < MENAI_ENUMTYPE_BY_TAG_LIMIT) {
        MenaiEnumType *previous = vs->_enumtype_by_tag[tag];
        menai_value_retain((MenaiValue *)enum_type);
        if (previous != NULL) {
            menai_value_release(vs, (MenaiValue *)previous);
        }

        vs->_enumtype_by_tag[tag] = enum_type;
        return 0;
    }

    for (ssize_t i = 0; i < vs->_enumtype_sparse_count; i++) {
        if (vs->_enumtype_sparse[i]->tag == tag) {
            menai_value_retain((MenaiValue *)enum_type);
            menai_value_release(vs, (MenaiValue *)vs->_enumtype_sparse[i]);
            vs->_enumtype_sparse[i] = enum_type;
            return 0;
        }
    }

    if (vs->_enumtype_sparse_count >= vs->_enumtype_sparse_capacity) {
        ssize_t capacity = vs->_enumtype_sparse_capacity * 2;
        if (capacity == 0) {
            capacity = 4;
        }

        MenaiEnumType **grown = (MenaiEnumType **)menai_vm_mem_resize(
            vs, vs->_enumtype_sparse, (size_t)capacity * sizeof(MenaiEnumType *));
        if (grown == NULL) {
            return -1;
        }

        vs->_enumtype_sparse = grown;
        vs->_enumtype_sparse_capacity = capacity;
    }

    menai_value_retain((MenaiValue *)enum_type);
    vs->_enumtype_sparse[vs->_enumtype_sparse_count++] = enum_type;
    return 0;
}

/*
 * menai_enumtype_lookup — the descriptor registered under `tag`, or NULL.
 *
 * NULL means no descriptor of the state has that tag, which for a value the
 * VM built cannot happen; a NULL result from an opcode body is a malformed
 * code object's forged immediate.
 */
MenaiEnumType *
menai_enumtype_lookup(MenaiVMState *vs, int tag)
{
    if (tag >= 0 && tag < MENAI_ENUMTYPE_BY_TAG_LIMIT) {
        return vs->_enumtype_by_tag[tag];
    }

    for (ssize_t i = 0; i < vs->_enumtype_sparse_count; i++) {
        MenaiEnumType *enum_type = vs->_enumtype_sparse[i];
        if (enum_type->tag == tag) {
            return enum_type;
        }
    }

    return NULL;
}

/*
 * menai_enumtype_registry_free — release every descriptor and the sparse list.
 *
 * Called at state teardown before the leak report, so the descriptors the
 * registry kept alive are freed and accounted for rather than reported.
 */
void
menai_enumtype_registry_free(MenaiVMState *vs)
{
    for (int tag = 0; tag < MENAI_ENUMTYPE_BY_TAG_LIMIT; tag++) {
        MenaiEnumType *enum_type = vs->_enumtype_by_tag[tag];
        if (enum_type != NULL) {
            menai_value_release(vs, (MenaiValue *)enum_type);
            vs->_enumtype_by_tag[tag] = NULL;
        }
    }

    for (ssize_t i = 0; i < vs->_enumtype_sparse_count; i++) {
        menai_value_release(vs, (MenaiValue *)vs->_enumtype_sparse[i]);
    }

    menai_vm_mem_free(vs, vs->_enumtype_sparse);
    vs->_enumtype_sparse = NULL;
    vs->_enumtype_sparse_count = 0;
    vs->_enumtype_sparse_capacity = 0;
}

/*
 * alloc_menai_enumtype — native constructor for MenaiEnumType.
 * name must be a MenaiString * (borrowed).  tag is a C int.
 * variant_names must be an array of MenaiString * values (borrowed).
 * Returns a new reference, or NULL on error.
 */
MenaiEnumType *
alloc_menai_enumtype(MenaiVMState *vs, MenaiString *name, int tag, MenaiString **variant_names, ssize_t nvariants)
{
    /*
     * A variant index is stored in the 12-bit field of an enum value, so a
     * type with more variants than that would have values it cannot encode.
     */
    if (nvariants < 0 || nvariants > MENAI_ENUM_VARIANT_LIMIT) {
        return NULL;
    }

    size_t sz = sizeof(MenaiEnumType) + (size_t)nvariants * sizeof(MenaiFieldEntry);
    MenaiEnumType *self = (MenaiEnumType *)menai_value_alloc(vs, MENAITYPE_ENUMTYPE, sz);
    if (!self) {
        return NULL;
    }

    MENAI_SET_MAGIC((MenaiValue *)self);
    menai_value_retain((MenaiValue *)name);
    self->name = name;
    self->tag = tag;
    self->nvariants = (int)nvariants;

    for (ssize_t i = 0; i < nvariants; i++) {
        menai_value_retain((MenaiValue *)variant_names[i]);
        self->variants[i].name = variant_names[i];
        self->variants[i].index = (int)i;
    }

    /*
     * menai_value_free runs menai_enumtype_final, which releases the name
     * and every variant name and finalises the variant table.  Do not release
     * them here as well: menai_ht_init leaves the table in a defined empty
     * state on failure, so the finalizer is safe.
     */
    if (menai_ht_init(vs, &self->variant_ht, nvariants) < 0) {
        menai_value_free(vs, (MenaiValue *)self);
        return NULL;
    }

    for (ssize_t i = 0; i < nvariants; i++) {
        hash_t h = menai_string_hash(self->variants[i].name);
        menai_ht_insert(&self->variant_ht, (MenaiValue *)self->variants[i].name, h, i);
    }

    if (menai_enumtype_register(vs, self) < 0) {
        menai_value_free(vs, (MenaiValue *)self);
        return NULL;
    }

    return self;
}
