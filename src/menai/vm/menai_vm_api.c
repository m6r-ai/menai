/*
 * menai_vm_api.c — the facade declared in menai_vm.h over the VM core.
 *
 * The functions here exist so that an embedder includes menai_vm.h and
 * nothing else: each one is a thin adapter over an internal entry point, or
 * the little that a host needs that the core does not offer directly.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"
#include "menai_vm.h"

int
menai_vm_validate(MenaiCodeObject *code, char *message, size_t message_size)
{
    MenaiValidationError error;
    memset(&error, 0, sizeof error);

    if (menai_validate(code, &error) == MENAI_OK) {
        return 0;
    }

    if (message != NULL && message_size > 0) {
        snprintf(message, message_size, "%s",
                 error.message != NULL ? error.message : "invalid code object");
    }

    free((void *)error.message);
    return -1;
}

MenaiValue *
menai_vm_execute(MenaiVMState *vs, MenaiCodeObject *code)
{
    return menai_vm_execute_native(vs, code);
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

int
menai_vm_error_code(MenaiVMState *vs)
{
    return vs->error.code;
}

void
menai_vm_free(void *pointer)
{
    free(pointer);
}

static char *
dup_text(const char *text)
{
    size_t n = strlen(text);
    char *copy = (char *)malloc(n + 1);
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

static const char *
value_kind_name(MenaiValue *value)
{
    switch (menai_tag(value)) {
    case MENAI_TAG_NONE: return "none";
    case MENAI_TAG_FALSE:
    case MENAI_TAG_TRUE: return "boolean";
    case MENAI_TAG_FIXNUM: return "integer";
    case MENAI_TAG_FLOAT: return "float";
    default: break;
    }

    switch (menai_get_pool_header(value)->ob_type) {
    case MENAITYPE_INTEGER: return "integer";
    case MENAITYPE_FLOAT: return "float";
    case MENAITYPE_STRING: return "string";
    case MENAITYPE_BYTES: return "bytes";
    case MENAITYPE_SYMBOL: return "symbol";
    case MENAITYPE_LIST: return "list";
    case MENAITYPE_VECTOR: return "vector";
    case MENAITYPE_DICT: return "dict";
    case MENAITYPE_SET: return "set";
    case MENAITYPE_STRUCT: return "struct";
    case MENAITYPE_STRUCTTYPE: return "structtype";
    case MENAITYPE_ENUM: return "enum";
    case MENAITYPE_ENUMTYPE: return "enumtype";
    case MENAITYPE_FUNCTION: return "function";
    default: return "value";
    }
}

char *
menai_vm_describe(MenaiVMState *vs, MenaiValue *value)
{
    (void)vs;

    if (value == NULL) {
        return NULL;
    }

    if (IS_MENAI_NONE(value)) {
        return dup_text("#none");
    }

    if (menai_tag(value) == MENAI_TAG_TRUE) {
        return dup_text("#t");
    }

    if (menai_tag(value) == MENAI_TAG_FALSE) {
        return dup_text("#f");
    }

    if (IS_MENAI_INTEGER(value)) {
        int64_t number;
        if (integer_to_int64(value, &number) < 0) {
            return dup_text("<integer>");
        }

        char text[32];
        snprintf(text, sizeof text, "%lld", (long long)number);
        return dup_text(text);
    }

    if (IS_MENAI_FLOAT(value)) {
        char text[64];
        snprintf(text, sizeof text, "%.17g", menai_float_value(value));
        return dup_text(text);
    }

    if (IS_MENAI_STRING(value)) {
        ssize_t nbytes = 0;
        char *utf8 = alloc_utf8_from_menai_string((MenaiString *)value, &nbytes);
        if (utf8 == NULL) {
            return NULL;
        }

        char *copy = (char *)malloc((size_t)nbytes + 1);
        if (copy != NULL) {
            memcpy(copy, utf8, (size_t)nbytes);
            copy[nbytes] = '\0';
        }

        free(utf8);
        return copy;
    }

    char text[64];
    snprintf(text, sizeof text, "<%s>", value_kind_name(value));
    return dup_text(text);
}
