/*
 * api_check.c — conformance check for the public interface of ADR-0091.
 *
 * Includes only menai_vm.h and links only libmenai, so every step below is one
 * an embedder can take: decode an artefact, validate it, execute it, take an
 * export out of the result and call it with arguments.  The module it runs is
 * tools/api_check.menai, whose functions give the host each outcome in turn —
 * a value, a variadic call, an arity it gets wrong, a value the callee raised,
 * and a call that outlives its instruction budget.
 *
 * Usage: api_check <module.mnar>.  Exit status is the number of failures.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm.h"

static int failures;

static void
expect(int condition, const char *what)
{
    if (!condition) {
        fprintf(stderr, "api_check: %s\n", what);
        failures++;
    }
}

static uint8_t *
read_file(const char *path, size_t *out_length)
{
    FILE *file = fopen(path, "rb");
    if (file == NULL) {
        return NULL;
    }

    if (fseek(file, 0, SEEK_END) != 0) {
        fclose(file);
        return NULL;
    }

    long size = ftell(file);
    if (size < 0) {
        fclose(file);
        return NULL;
    }

    rewind(file);
    uint8_t *data = (uint8_t *)malloc((size_t)size + 1);
    if (data == NULL) {
        fclose(file);
        return NULL;
    }

    if (size > 0 && fread(data, 1, (size_t)size, file) != (size_t)size) {
        free(data);
        fclose(file);
        return NULL;
    }

    fclose(file);
    *out_length = (size_t)size;
    return data;
}

static void
release(MenaiVMState *vs, MenaiValue *value)
{
    if (value != NULL) {
        menai_vm_value_release(vs, value);
    }
}

static int
describes_as(MenaiVMState *vs, MenaiValue *value, const char *text)
{
    if (value == NULL) {
        return 0;
    }

    char *described = menai_vm_describe(vs, value);
    if (described == NULL) {
        return 0;
    }

    int same = strcmp(described, text) == 0;
    menai_vm_free(vs, described);
    return same;
}

int
main(int argc, char *argv[])
{
    if (argc != 2) {
        fprintf(stderr, "usage: %s <module.mnar>\n", argv[0]);
        return 2;
    }

    MenaiVMState *vs = menai_vm_state_alloc();
    if (vs == NULL) {
        fprintf(stderr, "cannot allocate a VM state\n");
        return 1;
    }

    size_t length = 0;
    uint8_t *data = read_file(argv[1], &length);
    if (data == NULL) {
        fprintf(stderr, "%s: cannot read\n", argv[1]);
        menai_vm_state_free(vs);
        return 1;
    }

    MenaiArtifactError error;
    error.message[0] = '\0';
    MenaiCodeObject *code = NULL;
    if (menai_artifact_decode(vs, data, length, &code, &error) < 0) {
        fprintf(stderr, "%s: %s\n", argv[1], error.message);
        free(data);
        menai_vm_state_free(vs);
        return 1;
    }

    free(data);

    char message[256];
    if (menai_vm_validate(vs, code, message, sizeof message) < 0) {
        fprintf(stderr, "%s: invalid code: %s\n", argv[1], message);
        menai_vm_code_release(vs, code);
        menai_vm_state_free(vs);
        return 1;
    }

    menai_vm_clear_cancel(vs);
    MenaiValue *exports = menai_vm_execute(vs, code);
    expect(exports != NULL, "the module's artefact executes");
    expect(exports != NULL && menai_vm_value_kind(exports) == MENAI_KIND_DICT,
           "a module evaluates to a dict of its exports");
    if (exports == NULL) {
        menai_vm_code_release(vs, code);
        menai_vm_state_free(vs);
        return failures;
    }

    MenaiValue *add = menai_vm_value_map_get(vs, exports, "add", 3);
    expect(add != NULL && menai_vm_value_kind(add) == MENAI_KIND_FUNCTION,
           "menai_vm_value_map_get finds an exported function");
    expect(menai_vm_value_map_get(vs, exports, "absent", 6) == NULL,
           "menai_vm_value_map_get returns NULL for a key the dict does not hold");

    MenaiValue *twenty = menai_vm_value_integer_new(vs, 20);
    MenaiValue *twentytwo = menai_vm_value_integer_new(vs, 22);
    expect(twenty != NULL && twentytwo != NULL, "the host builds integer arguments");

    const MenaiValue *two_args[2] = {twenty, twentytwo};
    MenaiValue *result = menai_vm_call(vs, add, two_args, 2);
    expect(describes_as(vs, result, "42"), "calling add with (20 22) gives 42");
    expect(menai_vm_error_code(vs) == MENAI_OK, "a call that returns leaves no error code");
    release(vs, result);

    MenaiValue *count = menai_vm_value_map_get(vs, exports, "count", 5);
    result = menai_vm_call(vs, count, NULL, 0);
    expect(describes_as(vs, result, "0"), "a variadic callee called with no arguments sees none");
    release(vs, result);

    result = menai_vm_call(vs, count, two_args, 2);
    expect(describes_as(vs, result, "2"), "a variadic callee receives every argument");
    release(vs, result);

    result = menai_vm_call(vs, add, two_args, 1);
    expect(result == NULL, "calling with the wrong arity returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_ARITY_MISMATCH,
           "the error code for the wrong arity is MENAI_ERR_ARITY_MISMATCH");

    result = menai_vm_call(vs, exports, two_args, 2);
    expect(result == NULL, "calling a value that is not a function returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_NOT_CALLABLE,
           "the error code for a value that is not callable is MENAI_ERR_NOT_CALLABLE");

    MenaiValue *boom = menai_vm_value_map_get(vs, exports, "boom", 4);
    MenaiValue *raised_text = menai_vm_value_string_new(vs, "bad source", 10);
    const MenaiValue *one_arg[1] = {raised_text};
    result = menai_vm_call(vs, boom, one_arg, 1);
    expect(result == NULL, "a callee that raises returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_USER_ERROR,
           "the error code for a raised value is MENAI_ERR_USER_ERROR");

    MenaiValue *raised = menai_vm_error_value(vs);
    expect(raised != NULL && menai_vm_value_kind(raised) == MENAI_KIND_DICT,
           "menai_vm_error_value returns the value the callee raised");
    MenaiValue *kind = menai_vm_value_map_get(vs, raised, "kind", 4);
    char *kind_text = kind != NULL ? menai_vm_value_text(vs, kind, NULL) : NULL;
    expect(kind_text != NULL && strcmp(kind_text, "check-error") == 0,
           "the raised value is the dict the callee built");
    menai_vm_free(vs, kind_text);

    result = menai_vm_call(vs, add, two_args, 2);
    expect(describes_as(vs, result, "42"), "a call after a failure still works");
    expect(menai_vm_error_value(vs) == NULL, "a successful call leaves no raised value");
    release(vs, result);

    MenaiValue *spin = menai_vm_value_map_get(vs, exports, "spin", 4);
    const MenaiValue *spin_arg[1] = {twenty};
    result = menai_vm_call_within(vs, spin, spin_arg, 1, 100000);
    expect(result == NULL, "a call that outlives its budget returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_BUDGET_EXCEEDED,
           "the error code for an exhausted budget is MENAI_ERR_BUDGET_EXCEEDED");
    release(vs, result);

    release(vs, raised_text);
    release(vs, twenty);
    release(vs, twentytwo);
    release(vs, exports);
    menai_vm_code_release(vs, code);
    menai_vm_state_free(vs);

    return failures;
}
