/*
 * menai_vm_api.c — the facade declared in menai_vm.h over the VM core.
 *
 * The functions here exist so that an embedder includes menai_vm.h and
 * nothing else: each one is a thin adapter over an internal entry point, or
 * the little that a host needs that the core does not offer directly.
 */

#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"
#include "menai_vm.h"

int
menai_vm_validate(MenaiVMState *vs, MenaiCodeObject *code, char *message, size_t message_size)
{
    MenaiValidationError error;
    memset(&error, 0, sizeof error);

    if (menai_validate(vs, code, &error) == MENAI_OK) {
        return 0;
    }

    if (message != NULL && message_size > 0) {
        menai_vm_fmt(message, message_size, "%s",
                     error.message[0] != '\0' ? error.message : "invalid code object");
    }

    return -1;
}

MenaiValue *
menai_vm_execute(MenaiVMState *vs, MenaiCodeObject *code)
{
    return menai_vm_execute_native(vs, code);
}

MenaiValue *
menai_vm_execute_within(MenaiVMState *vs, MenaiCodeObject *code, uint64_t instructions)
{
    vs->_instruction_budget = instructions;

    MenaiValue *result = menai_vm_execute_native(vs, code);

    vs->_instruction_budget = UINT64_MAX;
    return result;
}

MenaiValue *
menai_vm_call(MenaiVMState *vs, MenaiValue *function,
              const MenaiValue *const *args, size_t nargs)
{
    return menai_vm_call_native(vs, function, args, nargs);
}

MenaiValue *
menai_vm_call_within(MenaiVMState *vs, MenaiValue *function,
                     const MenaiValue *const *args, size_t nargs,
                     uint64_t instructions)
{
    vs->_instruction_budget = instructions;

    MenaiValue *result = menai_vm_call_native(vs, function, args, nargs);

    vs->_instruction_budget = UINT64_MAX;
    return result;
}

void
menai_vm_code_release(MenaiVMState *vs, MenaiCodeObject *code)
{
    menai_code_object_release(vs, code);
}

void
menai_vm_value_release(MenaiVMState *vs, MenaiValue *value)
{
    menai_value_release(vs, value);
}

void
menai_vm_state_set_budget(MenaiVMState *vs, size_t bytes)
{
    vs->_byte_budget = bytes;
}

int
menai_vm_error_code(MenaiVMState *vs)
{
    return vs->error.code;
}

int
menai_vm_error_opcode(MenaiVMState *vs)
{
    return vs->error.opcode;
}

int
menai_vm_error_ip(MenaiVMState *vs)
{
    return vs->error.ip;
}

int
menai_vm_error_depth(MenaiVMState *vs)
{
    return vs->error.call_depth;
}

MenaiValue *
menai_vm_error_value(MenaiVMState *vs)
{
    return vs->error.user_value;
}

void
menai_vm_free(MenaiVMState *vs, void *pointer)
{
    menai_vm_mem_free(vs, pointer);
}

void
menai_vm_profiling_enable(MenaiVMState *vs)
{
    menai_vm_enable_profiling(vs);
}

void
menai_vm_profiling_counts(MenaiVMState *vs, uint64_t *counts, uint64_t *total)
{
    menai_vm_get_profile_data(vs, counts, total);
}

static char *
dup_text(MenaiVMState *vs, const char *text)
{
    size_t n = menai_strlen(text);
    char *copy = (char *)menai_vm_mem_alloc(vs, n + 1);
    if (copy != NULL) {
        memcpy(copy, text, n + 1);
    }

    return copy;
}

static int
integer_to_int64(MenaiValue *value, int64_t *out)
{
    if (menai_integer_is_inline(value)) {
        *out = menai_inline_integer_value(value);
        return 0;
    }

    MenaiInteger *boxed = (MenaiInteger *)value;
    if (boxed->big.length > 2) {
        return -1;
    }

    uint64_t magnitude = 0;
    for (ssize_t i = boxed->big.length - 1; i >= 0; i--) {
        magnitude = (magnitude << 32) | boxed->big.digits[i];
    }

    /*
     * The range is asymmetric: a negative integer may reach 2^63 in magnitude
     * and a positive one only 2^63 - 1.  A magnitude outside that belongs to the
     * caller's arbitrary-precision path, so it is refused here rather than cast
     * into a negative value that looks valid.
     */
    if (boxed->big.sign < 0) {
        if (magnitude > ((uint64_t)1 << 63)) {
            return -1;
        }

        *out = magnitude == ((uint64_t)1 << 63) ? INT64_MIN : -(int64_t)magnitude;
        return 0;
    }

    if (magnitude > (uint64_t)INT64_MAX) {
        return -1;
    }

    *out = (int64_t)magnitude;
    return 0;
}

MenaiValueKind
menai_vm_value_kind(MenaiValue *value)
{
    if (IS_MENAI_NONE(value)) {
        return MENAI_KIND_NONE;
    }

    if (IS_MENAI_BOOLEAN(value)) {
        return MENAI_KIND_BOOLEAN;
    }

    if (IS_MENAI_INTEGER(value)) {
        return MENAI_KIND_INTEGER;
    }

    if (IS_MENAI_FLOAT(value)) {
        return MENAI_KIND_FLOAT;
    }

    if (IS_MENAI_STRING(value)) {
        return MENAI_KIND_STRING;
    }

    if (IS_MENAI_SYMBOL(value)) {
        return MENAI_KIND_SYMBOL;
    }

    if (IS_MENAI_BYTES(value)) {
        return MENAI_KIND_BYTES;
    }

    if (IS_MENAI_LIST(value)) {
        return MENAI_KIND_LIST;
    }

    if (IS_MENAI_VECTOR(value)) {
        return MENAI_KIND_VECTOR;
    }

    if (IS_MENAI_DICT(value)) {
        return MENAI_KIND_DICT;
    }

    if (IS_MENAI_SET(value)) {
        return MENAI_KIND_SET;
    }

    if (IS_MENAI_STRUCT(value)) {
        return MENAI_KIND_STRUCT;
    }

    if (IS_MENAI_STRUCTTYPE(value)) {
        return MENAI_KIND_STRUCTTYPE;
    }

    if (IS_MENAI_ENUM(value)) {
        return MENAI_KIND_ENUM;
    }

    if (IS_MENAI_ENUMTYPE(value)) {
        return MENAI_KIND_ENUMTYPE;
    }

    return MENAI_KIND_FUNCTION;
}

int
menai_vm_value_boolean(MenaiValue *value)
{
    if (IS_MENAI_BOOLEAN(value)) {
        return menai_is_true(value);
    }

    return -1;
}

int
menai_vm_value_integer(MenaiValue *value, int64_t *out)
{
    if (!IS_MENAI_INTEGER(value)) {
        return -1;
    }

    return integer_to_int64(value, out);
}

int
menai_vm_value_float(MenaiValue *value, double *out)
{
    if (!IS_MENAI_FLOAT(value)) {
        return -1;
    }

    *out = menai_float_value(value);
    return 0;
}

/*
 * copy_text — a NUL-terminated UTF-8 copy of a MenaiString, in the state's
 * allocator.  The string holds code points, so this is a conversion.
 */
static char *
copy_text(MenaiVMState *vs, MenaiString *string, size_t *length)
{
    ssize_t nbytes = 0;
    char *utf8 = alloc_utf8_from_menai_string(vs, string, &nbytes);
    if (utf8 == NULL) {
        return NULL;
    }

    char *copy = (char *)menai_vm_mem_alloc(vs, (size_t)nbytes + 1);
    if (copy != NULL) {
        memcpy(copy, utf8, (size_t)nbytes);
        copy[nbytes] = '\0';
        if (length != NULL) {
            *length = (size_t)nbytes;
        }
    }

    menai_vm_free(vs, utf8);
    return copy;
}

char *
menai_vm_value_text(MenaiVMState *vs, MenaiValue *value, size_t *length)
{
    MenaiString *string = NULL;

    if (IS_MENAI_STRING(value)) {
        string = (MenaiString *)value;

    } else if (IS_MENAI_SYMBOL(value)) {
        string = ((MenaiSymbol *)value)->name;
    }

    if (string == NULL) {
        return NULL;
    }

    return copy_text(vs, string, length);
}

int
menai_vm_value_bytes(MenaiValue *value, const uint8_t **data, size_t *length)
{
    if (!IS_MENAI_BYTES(value)) {
        return -1;
    }

    MenaiBytes *bytes = (MenaiBytes *)value;
    if (data != NULL) {
        *data = bytes->data;
    }

    if (length != NULL) {
        *length = (size_t)bytes->length;
    }

    return 0;
}

size_t
menai_vm_value_length(MenaiValue *value)
{
    switch (menai_vm_value_kind(value)) {
    case MENAI_KIND_LIST: return (size_t)((MenaiList *)value)->length;
    case MENAI_KIND_VECTOR: return (size_t)((MenaiVector *)value)->length;
    case MENAI_KIND_DICT: return (size_t)((MenaiDict *)value)->length;
    case MENAI_KIND_SET: return (size_t)((MenaiSet *)value)->length;
    case MENAI_KIND_STRUCT: return (size_t)((MenaiStruct *)value)->nfields;
    case MENAI_KIND_STRUCTTYPE: return (size_t)((MenaiStructType *)value)->nfields;
    case MENAI_KIND_ENUMTYPE: return (size_t)((MenaiEnumType *)value)->nvariants;
    default: return 0;
    }
}

MenaiValue *
menai_vm_value_element(MenaiValue *value, size_t index)
{
    switch (menai_vm_value_kind(value)) {
    case MENAI_KIND_LIST: {
        MenaiList *cell = (MenaiList *)value;
        for (size_t i = 0; i < index && cell != NULL && cell->length > 0; i++) {
            cell = cell->tail;
        }

        return cell != NULL && cell->length > 0 ? cell->head : NULL;
    }

    case MENAI_KIND_VECTOR: {
        MenaiVector *vector = (MenaiVector *)value;
        return index < (size_t)vector->length ? vector->data[index] : NULL;
    }

    case MENAI_KIND_DICT: {
        MenaiDict *dict = (MenaiDict *)value;
        return index < (size_t)dict->length ? dict->elements[index]->key : NULL;
    }

    case MENAI_KIND_SET: {
        MenaiSet *set = (MenaiSet *)value;
        return index < (size_t)set->length ? set->elements[index]->value : NULL;
    }

    case MENAI_KIND_STRUCT: {
        MenaiStruct *structure = (MenaiStruct *)value;
        return index < (size_t)structure->nfields ? structure->items[index] : NULL;
    }

    default:
        return NULL;
    }
}

MenaiValue *
menai_vm_value_map_value(MenaiValue *value, size_t index)
{
    if (!IS_MENAI_DICT(value)) {
        return NULL;
    }

    MenaiDict *dict = (MenaiDict *)value;
    return index < (size_t)dict->length ? dict->elements[index]->value : NULL;
}

MenaiValue *
menai_vm_value_map_get(MenaiVMState *vs, MenaiValue *value,
                       const char *key, size_t key_length)
{
    if (!IS_MENAI_DICT(value)) {
        return NULL;
    }

    MenaiString *string = alloc_menai_string_from_utf8(vs, key, (ssize_t)key_length);
    if (string == NULL) {
        return NULL;
    }

    MenaiDict *dict = (MenaiDict *)value;
    ssize_t index = menai_ht_lookup(&dict->ht, (MenaiValue *)string, menai_string_hash(string));
    menai_value_release(vs, (MenaiValue *)string);

    return index < 0 ? NULL : dict->elements[index]->value;
}

MenaiValue *
menai_vm_value_none(MenaiVMState *vs)
{
    (void)vs;
    return menai_none();
}

MenaiValue *
menai_vm_value_boolean_new(MenaiVMState *vs, int flag)
{
    (void)vs;
    return menai_boolean(flag);
}

MenaiValue *
menai_vm_value_integer_new(MenaiVMState *vs, int64_t value)
{
    return alloc_menai_integer_from_int64(vs, value);
}

MenaiValue *
menai_vm_value_float_new(MenaiVMState *vs, double value)
{
    return alloc_menai_float(vs, value);
}

MenaiValue *
menai_vm_value_string_new(MenaiVMState *vs, const char *utf8, size_t length)
{
    return (MenaiValue *)alloc_menai_string_from_utf8(vs, utf8, (ssize_t)length);
}

MenaiValue *
menai_vm_value_bytes_new(MenaiVMState *vs, const uint8_t *data, size_t length)
{
    return (MenaiValue *)alloc_menai_bytes_from_raw(vs, data, (ssize_t)length);
}

MenaiValue *
menai_vm_value_symbol_new(MenaiVMState *vs, const char *utf8, size_t length)
{
    MenaiString *name = alloc_menai_string_from_utf8(vs, utf8, (ssize_t)length);
    if (name == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    MenaiSymbol *symbol = alloc_menai_symbol(vs, name);
    menai_value_release(vs, (MenaiValue *)name);
    if (symbol == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
    }

    return (MenaiValue *)symbol;
}

MenaiValue *
menai_vm_value_list_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count)
{
    MenaiList *list = menai_empty_list(vs);
    menai_value_retain((MenaiValue *)list);

    for (size_t i = count; i > 0; i--) {
        MenaiList *cell = alloc_menai_list(vs);
        if (cell == NULL) {
            menai_value_release(vs, (MenaiValue *)list);
            vs->error.code = MENAI_ERR_NOMEM;
            return NULL;
        }

        MenaiValue *item = (MenaiValue *)items[i - 1];
        menai_value_retain(item);
        cell->head = item;
        cell->tail = list;
        cell->length = list->length + 1;
        list = cell;
    }

    return (MenaiValue *)list;
}

MenaiValue *
menai_vm_value_vector_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count)
{
    MenaiVector *vector = alloc_menai_vector(vs, (ssize_t)count);
    if (vector == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    for (size_t i = 0; i < count; i++) {
        menai_value_retain((MenaiValue *)items[i]);
        vector->inline_data[i] = (MenaiValue *)items[i];
    }

    return (MenaiValue *)vector;
}

MenaiValue *
menai_vm_value_dict_new(MenaiVMState *vs, const MenaiValue *const *keys,
                        const MenaiValue *const *values, size_t count)
{
    MenaiDict *dict = alloc_menai_dict(vs, (ssize_t)count);
    if (dict == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    if (menai_ht_init(vs, &dict->ht, (ssize_t)count) < 0) {
        menai_value_free(vs, (MenaiValue *)dict);
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    for (size_t i = 0; i < count; i++) {
        MenaiValue *key = (MenaiValue *)keys[i];
        hash_t hash = menai_value_hash(key);
        if (hash == -1) {
            menai_value_release(vs, (MenaiValue *)dict);
            vs->error.code = MENAI_ERR_UNHASHABLE_KEY;
            return NULL;
        }

        ssize_t at = menai_ht_lookup(&dict->ht, key, hash);
        if (at >= 0) {
            /* A repeated key keeps its first position and takes the last value. */
            MenaiValue *value = (MenaiValue *)values[i];
            menai_value_retain(value);
            menai_value_release(vs, dict->elements[at]->value);
            dict->elements[at]->value = value;
            continue;
        }

        MenaiDictElement *element = alloc_menai_dict_element(vs, key, (MenaiValue *)values[i], hash);
        if (element == NULL) {
            menai_value_release(vs, (MenaiValue *)dict);
            vs->error.code = MENAI_ERR_NOMEM;
            return NULL;
        }

        /* The element takes the reference it is given, so the dict owns one. */
        menai_value_retain(key);
        menai_value_retain((MenaiValue *)values[i]);
        ssize_t slot = dict->length;
        dict->elements[slot] = element;
        dict->length = slot + 1;
        menai_ht_insert(&dict->ht, element->key, element->hash, slot);
    }

    return (MenaiValue *)dict;
}

MenaiValue *
menai_vm_value_set_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count)
{
    MenaiSet *set = alloc_menai_set(vs, (ssize_t)count);
    if (set == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    if (menai_ht_init(vs, &set->ht, (ssize_t)count) < 0) {
        menai_value_free(vs, (MenaiValue *)set);
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    for (size_t i = 0; i < count; i++) {
        MenaiValue *item = (MenaiValue *)items[i];
        hash_t hash = menai_value_hash(item);
        if (hash == -1) {
            menai_value_release(vs, (MenaiValue *)set);
            vs->error.code = MENAI_ERR_UNHASHABLE_KEY;
            return NULL;
        }

        if (menai_ht_lookup(&set->ht, item, hash) >= 0) {
            continue;
        }

        MenaiSetElement *element = alloc_menai_set_element(vs, item, hash);
        if (element == NULL) {
            menai_value_release(vs, (MenaiValue *)set);
            vs->error.code = MENAI_ERR_NOMEM;
            return NULL;
        }

        /* The element takes the reference it is given, so the set owns one. */
        menai_value_retain(item);
        ssize_t slot = set->length;
        set->elements[slot] = element;
        set->length = slot + 1;
        menai_ht_insert(&set->ht, element->value, element->hash, slot);
    }

    return (MenaiValue *)set;
}

MenaiValue *
menai_vm_value_struct_new(MenaiVMState *vs, MenaiValue *type,
                          const MenaiValue *const *items, size_t count)
{
    if (!IS_MENAI_STRUCTTYPE(type)) {
        vs->error.code = MENAI_ERR_TYPE_MISMATCH;
        return NULL;
    }

    MenaiStructType *struct_type = (MenaiStructType *)type;
    if (count != (size_t)struct_type->nfields) {
        vs->error.code = MENAI_ERR_STRUCT_ARITY_MISMATCH;
        return NULL;
    }

    MenaiStruct *instance = alloc_menai_struct(vs, struct_type, (ssize_t)count);
    if (instance == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    for (size_t i = 0; i < count; i++) {
        menai_value_retain((MenaiValue *)items[i]);
        instance->items[i] = (MenaiValue *)items[i];
    }

    return (MenaiValue *)instance;
}

/*
 * alloc_name_array — the array of MenaiString the type allocators take.
 *
 * Returns 0 and stores a pool-allocated array of `count` strings, each with a
 * reference the caller releases, or -1 after releasing what it made.
 */
static int
alloc_name_array(MenaiVMState *vs, const char *const *names, size_t count, MenaiString ***out_strings)
{
    *out_strings = NULL;
    if (count == 0) {
        return 0;
    }

    MenaiString **strings = (MenaiString **)menai_pool_alloc(vs, count * sizeof(MenaiString *));
    if (strings == NULL) {
        return -1;
    }

    memset(strings, 0, count * sizeof(MenaiString *));
    for (size_t i = 0; i < count; i++) {
        strings[i] = alloc_menai_string_from_utf8(vs, names[i], (ssize_t)menai_strlen(names[i]));
        if (strings[i] == NULL) {
            for (size_t j = 0; j < i; j++) {
                menai_value_release(vs, (MenaiValue *)strings[j]);
            }

            menai_pool_free(vs, strings);
            return -1;
        }
    }

    *out_strings = strings;
    return 0;
}

static MenaiValue *
value_type_new(MenaiVMState *vs, const char *name, int tag, const char *const *names,
               size_t count, int is_enum)
{
    MenaiString *name_string = alloc_menai_string_from_utf8(vs, name, (ssize_t)menai_strlen(name));
    if (name_string == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    MenaiString **strings = NULL;
    if (alloc_name_array(vs, names, count, &strings) < 0) {
        menai_value_release(vs, (MenaiValue *)name_string);
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    MenaiValue *type = is_enum
        ? (MenaiValue *)alloc_menai_enumtype(vs, name_string, tag, strings, (ssize_t)count)
        : (MenaiValue *)alloc_menai_structtype(vs, name_string, tag, strings, (ssize_t)count);

    menai_value_release(vs, (MenaiValue *)name_string);
    for (size_t i = 0; i < count; i++) {
        menai_value_release(vs, (MenaiValue *)strings[i]);
    }

    menai_pool_free(vs, strings);
    if (type == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
    }

    return type;
}

MenaiValue *
menai_vm_value_structtype_new(MenaiVMState *vs, const char *name, int tag,
                              const char *const *field_names, size_t count)
{
    return value_type_new(vs, name, tag, field_names, count, 0);
}

MenaiValue *
menai_vm_value_enumtype_new(MenaiVMState *vs, const char *name, int tag,
                            const char *const *variant_names, size_t count)
{
    /*
     * A variant index is stored in the 12-bit field of an enum value, so a
     * type with more variants than that would have values it cannot encode.
     */
    if (count > (size_t)MENAI_ENUM_VARIANT_LIMIT) {
        vs->error.code = MENAI_ERR_VALUE;
        return NULL;
    }

    return value_type_new(vs, name, tag, variant_names, count, 1);
}

MenaiValue *
menai_vm_value_enum_new(MenaiVMState *vs, MenaiValue *type, const char *variant, size_t length)
{
    if (!IS_MENAI_ENUMTYPE(type)) {
        vs->error.code = MENAI_ERR_TYPE_MISMATCH;
        return NULL;
    }

    MenaiEnumType *enum_type = (MenaiEnumType *)type;
    MenaiString *name = alloc_menai_string_from_utf8(vs, variant, (ssize_t)length);
    if (name == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    ssize_t index = menai_ht_lookup(&enum_type->variant_ht, (MenaiValue *)name,
                                    menai_string_hash(name));
    menai_value_release(vs, (MenaiValue *)name);
    if (index < 0) {
        vs->error.code = MENAI_ERR_ENUM_VARIANT_NOT_FOUND;
        return NULL;
    }

    return menai_make_inline_enum(enum_type->tag, (int)index);
}

MenaiValue *
menai_vm_value_function_new(MenaiVMState *vs, MenaiCodeObject *code,
                            const MenaiValue *const *captures, size_t count)
{
    if (code == NULL) {
        vs->error.code = MENAI_ERR_VALUE;
        return NULL;
    }

    /*
     * The closure is built before the count is checked, because the count it
     * must match is the code object's and the closure is what reads it.
     */
    MenaiFunction *function = alloc_menai_function(vs, code);
    if (function == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    if (count != (size_t)function->ncap) {
        menai_value_release(vs, (MenaiValue *)function);
        vs->error.code = MENAI_ERR_VALUE;
        return NULL;
    }

    for (size_t i = 0; i < count; i++) {
        menai_value_retain((MenaiValue *)captures[i]);
        function->captures[i] = (MenaiValue *)captures[i];
    }

    return (MenaiValue *)function;
}

MenaiValue *
menai_vm_value_integer_from_text(MenaiVMState *vs, const char *digits, size_t length, int base)
{
    char *text = (char *)menai_vm_mem_alloc(vs, length + 1);
    if (text == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    memcpy(text, digits, length);
    text[length] = '\0';

    MenaiBigInt big;
    menai_bigint_init(&big);
    int status = menai_bigint_from_string(vs, text, base, &big);
    menai_vm_mem_free(vs, text);
    if (status != 0) {
        vs->error.code = MENAI_ERR_VALUE;
        return NULL;
    }

    /*
     * alloc_menai_integer_from_bigint takes the digits and narrows the value to
     * the inline form when it fits, which is the same narrowing the artefact
     * reader applies.
     */
    MenaiValue *value = alloc_menai_integer_from_bigint(vs, big);
    if (value == NULL) {
        vs->error.code = MENAI_ERR_NOMEM;
    }

    return value;
}

void
menai_vm_trace_data(MenaiVMState *vs, const uint64_t **instr_counts, size_t *n_instr,
                    const uint64_t **call_counts, size_t *n_code)
{
    uint64_t *instr = NULL;
    uint64_t *calls = NULL;
    size_t n = 0;
    size_t m = 0;

    menai_vm_get_trace_data(vs, &instr, &n, &calls, &m);

    if (instr_counts != NULL) {
        *instr_counts = instr;
    }

    if (n_instr != NULL) {
        *n_instr = n;
    }

    if (call_counts != NULL) {
        *call_counts = calls;
    }

    if (n_code != NULL) {
        *n_code = m;
    }
}

MenaiValue *
menai_vm_value_struct_type(MenaiVMState *vs, MenaiValue *value)
{
    (void)vs;
    return IS_MENAI_STRUCT(value) ? (MenaiValue *)((MenaiStruct *)value)->struct_type : NULL;
}

MenaiValue *
menai_vm_value_enum_type(MenaiVMState *vs, MenaiValue *value)
{
    if (!IS_MENAI_ENUM(value)) {
        return NULL;
    }

    return (MenaiValue *)menai_enumtype_lookup(vs, menai_inline_enum_type_tag(value));
}

int
menai_vm_value_enum_variant(MenaiValue *value)
{
    return IS_MENAI_ENUM(value) ? menai_inline_enum_variant(value) : -1;
}

char *
menai_vm_value_type_name(MenaiVMState *vs, MenaiValue *type)
{
    if (IS_MENAI_STRUCTTYPE(type)) {
        return copy_text(vs, ((MenaiStructType *)type)->name, NULL);
    }

    if (IS_MENAI_ENUMTYPE(type)) {
        return copy_text(vs, ((MenaiEnumType *)type)->name, NULL);
    }

    return NULL;
}

int
menai_vm_value_type_tag(MenaiValue *type)
{
    if (IS_MENAI_STRUCTTYPE(type)) {
        return ((MenaiStructType *)type)->tag;
    }

    if (IS_MENAI_ENUMTYPE(type)) {
        return ((MenaiEnumType *)type)->tag;
    }

    return -1;
}

char *
menai_vm_value_type_member_name(MenaiVMState *vs, MenaiValue *type, size_t index)
{
    if (IS_MENAI_STRUCTTYPE(type)) {
        MenaiStructType *struct_type = (MenaiStructType *)type;
        return index < (size_t)struct_type->nfields
            ? copy_text(vs, struct_type->fields[index].name, NULL)
            : NULL;
    }

    if (IS_MENAI_ENUMTYPE(type)) {
        MenaiEnumType *enum_type = (MenaiEnumType *)type;
        return index < (size_t)enum_type->nvariants
            ? copy_text(vs, enum_type->variants[index].name, NULL)
            : NULL;
    }

    return NULL;
}

MenaiCodeObject *
menai_vm_value_function_code(MenaiVMState *vs, MenaiValue *value)
{
    (void)vs;
    return IS_MENAI_FUNCTION(value) ? ((MenaiFunction *)value)->bytecode : NULL;
}

size_t
menai_vm_value_function_capture_count(MenaiValue *value)
{
    return IS_MENAI_FUNCTION(value) ? (size_t)((MenaiFunction *)value)->ncap : 0;
}

MenaiValue *
menai_vm_value_function_capture(MenaiValue *value, size_t index)
{
    if (!IS_MENAI_FUNCTION(value)) {
        return NULL;
    }

    MenaiFunction *function = (MenaiFunction *)value;
    return index < (size_t)function->ncap ? function->captures[index] : NULL;
}

MenaiValue *
menai_vm_value_list_head(MenaiValue *list)
{
    if (!IS_MENAI_LIST(list) || ((MenaiList *)list)->length == 0) {
        return NULL;
    }

    return ((MenaiList *)list)->head;
}

MenaiValue *
menai_vm_value_list_tail(MenaiValue *list)
{
    if (!IS_MENAI_LIST(list) || ((MenaiList *)list)->length == 0) {
        return NULL;
    }

    return (MenaiValue *)((MenaiList *)list)->tail;
}

char *
menai_vm_value_integer_text(MenaiVMState *vs, MenaiValue *value)
{
    if (!IS_MENAI_INTEGER(value)) {
        return NULL;
    }

    if (menai_integer_is_inline(value)) {
        char text[24];
        menai_vm_fmt(text, sizeof text, "%lld", (long long)menai_inline_integer_value(value));
        size_t length = menai_strlen(text);
        char *copy = (char *)menai_vm_mem_alloc(vs, length + 1);
        if (copy != NULL) {
            memcpy(copy, text, length + 1);
        }

        return copy;
    }

    MenaiInteger *boxed = (MenaiInteger *)value;
    MenaiString *digits = menai_bigint_to_menai_string(vs, &boxed->big, 10);
    if (digits == NULL) {
        return NULL;
    }

    char *text = copy_text(vs, digits, NULL);
    menai_value_release(vs, (MenaiValue *)digits);
    return text;
}

/*
 * copy_c_string — a heap copy of a C string in the state's allocator, or NULL
 * for a NULL string.  The code object's metadata is C strings (the names came
 * from the compiler or the artefact's diagnostics table), so this is a copy and
 * not a conversion.
 */
static char *
copy_c_string(MenaiVMState *vs, const char *text)
{
    if (text == NULL) {
        return NULL;
    }

    size_t length = menai_strlen(text);
    char *copy = (char *)menai_vm_mem_alloc(vs, length + 1);
    if (copy != NULL) {
        memcpy(copy, text, length + 1);
    }

    return copy;
}

char *
menai_vm_code_name(MenaiVMState *vs, MenaiCodeObject *code)
{
    return code != NULL ? copy_c_string(vs, code->name) : NULL;
}

size_t
menai_vm_code_param_count(MenaiCodeObject *code)
{
    return code != NULL ? (size_t)code->nparam_names : 0;
}

char *
menai_vm_code_param_name(MenaiVMState *vs, MenaiCodeObject *code, size_t index)
{
    if (code == NULL || index >= (size_t)code->nparam_names) {
        return NULL;
    }

    return copy_c_string(vs, code->param_names[index]);
}

int
menai_vm_code_is_variadic(MenaiCodeObject *code)
{
    return code != NULL && code->is_variadic != 0;
}

/*
 * describe_named — the placeholder for a value known by a name: "<kind name>",
 * or "<kind>" when there is no name to show.
 */
static char *
describe_named(MenaiVMState *vs, const char *kind, const char *name)
{
    if (name == NULL || name[0] == '\0') {
        char text[64];
        menai_vm_fmt(text, sizeof text, "<%s>", kind);
        return dup_text(vs, text);
    }

    size_t size = menai_strlen(kind) + menai_strlen(name) + 4;
    char *text = (char *)menai_vm_mem_alloc(vs, size);
    if (text != NULL) {
        menai_vm_fmt(text, size, "<%s %s>", kind, name);
    }

    return text;
}

/*
 * describe_enum — the placeholder for an enum instance: "<enum type variant>".
 * Returns NULL when the names cannot be read or allocated, so that the caller
 * falls back to the bare placeholder.
 */
static char *
describe_enum(MenaiVMState *vs, MenaiValue *value)
{
    MenaiValue *type = menai_vm_value_enum_type(vs, value);
    if (type == NULL) {
        return NULL;
    }

    char *type_name = menai_vm_value_type_name(vs, type);
    char *variant_name = menai_vm_value_type_member_name(vs, type, (size_t)menai_vm_value_enum_variant(value));
    char *text = NULL;
    if (type_name != NULL && variant_name != NULL) {
        size_t size = menai_strlen(type_name) + menai_strlen(variant_name) + 9;
        text = (char *)menai_vm_mem_alloc(vs, size);
        if (text != NULL) {
            menai_vm_fmt(text, size, "<enum %s %s>", type_name, variant_name);
        }
    }

    menai_vm_free(vs, type_name);
    menai_vm_free(vs, variant_name);
    return text;
}

char *
menai_vm_describe(MenaiVMState *vs, MenaiValue *value)
{
    static const char *const names[] = {
        "none", "boolean", "integer", "float", "string", "symbol", "bytes",
        "list", "vector", "dict", "set", "struct", "structtype", "enum",
        "enumtype", "function",
    };

    if (value == NULL) {
        return NULL;
    }

    MenaiValueKind kind = menai_vm_value_kind(value);

    switch (kind) {
    case MENAI_KIND_NONE:
        return dup_text(vs, "#none");

    case MENAI_KIND_BOOLEAN:
        return dup_text(vs, menai_vm_value_boolean(value) ? "#t" : "#f");

    case MENAI_KIND_INTEGER: {
        int64_t number;
        if (menai_vm_value_integer(value, &number) < 0) {
            return dup_text(vs, "<integer>");
        }

        char text[32];
        menai_vm_fmt(text, sizeof text, "%lld", (long long)number);
        return dup_text(vs, text);
    }

    case MENAI_KIND_FLOAT: {
        double number = 0.0;
        menai_vm_value_float(value, &number);
        char text[32];
        if (menai_double_to_text(number, text, sizeof text) < 0) {
            return dup_text(vs, "<float>");
        }

        return dup_text(vs, text);
    }

    case MENAI_KIND_STRING:
    case MENAI_KIND_SYMBOL:
        return menai_vm_value_text(vs, value, NULL);

    case MENAI_KIND_BYTES: {
        const uint8_t *data = NULL;
        size_t length = 0;
        menai_vm_value_bytes(value, &data, &length);
        char text[64];
        menai_vm_fmt(text, sizeof text, "<bytes %zu>", length);
        return dup_text(vs, text);
    }

    case MENAI_KIND_LIST:
    case MENAI_KIND_VECTOR:
    case MENAI_KIND_DICT:
    case MENAI_KIND_SET: {
        char text[64];
        menai_vm_fmt(text, sizeof text, "<%s %zu>", names[kind], menai_vm_value_length(value));
        return dup_text(vs, text);
    }

    case MENAI_KIND_STRUCT:
    case MENAI_KIND_STRUCTTYPE:
    case MENAI_KIND_ENUMTYPE: {
        MenaiValue *type = kind == MENAI_KIND_STRUCT ? menai_vm_value_struct_type(vs, value) : value;
        char *name = type != NULL ? menai_vm_value_type_name(vs, type) : NULL;
        char *text = describe_named(vs, names[kind], name);
        menai_vm_free(vs, name);
        return text;
    }

    case MENAI_KIND_ENUM: {
        char *text = describe_enum(vs, value);
        return text != NULL ? text : dup_text(vs, "<enum>");
    }

    case MENAI_KIND_FUNCTION: {
        MenaiCodeObject *code = menai_vm_value_function_code(vs, value);
        char *name = code != NULL ? menai_vm_code_name(vs, code) : NULL;
        char *text = describe_named(vs, names[kind], name);
        menai_vm_free(vs, name);
        return text;
    }

    default:
        return dup_text(vs, "<value>");
    }
}
