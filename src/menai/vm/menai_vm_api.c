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
    if (menai_is_fixnum(value)) {
        *out = menai_fixnum_value(value);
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

    *out = boxed->big.sign < 0 ? -(int64_t)magnitude : (int64_t)magnitude;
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
    if (menai_tag(value) == MENAI_TAG_TRUE) {
        return 1;
    }

    if (menai_tag(value) == MENAI_TAG_FALSE) {
        return 0;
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
    return flag ? menai_boolean_true() : menai_boolean_false();
}

MenaiValue *
menai_vm_value_integer_new(MenaiVMState *vs, int64_t value)
{
    return alloc_menai_integer_from_long(vs, value);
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

char *
menai_vm_describe(MenaiVMState *vs, MenaiValue *value)
{
    (void)vs;

    if (value == NULL) {
        return NULL;
    }

    switch (menai_vm_value_kind(value)) {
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

    default: {
        static const char *const names[] = {
            "none", "boolean", "integer", "float", "string", "symbol", "bytes",
            "list", "vector", "dict", "set", "struct", "structtype", "enum",
            "enumtype", "function",
        };
        char text[64];
        menai_vm_fmt(text, sizeof text, "<%s>", names[menai_vm_value_kind(value)]);
        return dup_text(vs, text);
    }
    }
}
