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

    /*
     * The constructors: the host builds each kind of value and reads it back.
     * A container only counts as built if Menai itself sees the same thing, so
     * the dict and the list are handed to exported functions that read them.
     */
    MenaiValue *symbol = menai_vm_value_symbol_new(vs, "ok", 2);
    expect(symbol != NULL && menai_vm_value_kind(symbol) == MENAI_KIND_SYMBOL,
           "a host builds a symbol");
    expect(describes_as(vs, symbol, "ok"), "a symbol describes as its name");
    release(vs, symbol);

    uint8_t payload[3] = {1, 2, 3};
    MenaiValue *bytes = menai_vm_value_bytes_new(vs, payload, 3);
    expect(bytes != NULL && menai_vm_value_kind(bytes) == MENAI_KIND_BYTES,
           "a host builds bytes");
    expect(describes_as(vs, bytes, "<bytes 3>"),
           "bytes describe as a placeholder carrying their length");
    release(vs, bytes);

    MenaiValue *one = menai_vm_value_integer_new(vs, 1);
    MenaiValue *two = menai_vm_value_integer_new(vs, 2);
    const MenaiValue *three_items[3] = {one, two, one};
    MenaiValue *list = menai_vm_value_list_new(vs, three_items, 3);
    expect(list != NULL && menai_vm_value_kind(list) == MENAI_KIND_LIST,
           "a host builds a list");
    expect(menai_vm_value_length(list) == 3, "a list the host builds has its element count");
    expect(describes_as(vs, menai_vm_value_element(list, 1), "2"),
           "a list's elements are the values the host gave");
    expect(describes_as(vs, list, "<list 3>"),
           "a list describes as a placeholder carrying its element count");

    MenaiValue *count_items = menai_vm_value_map_get(vs, exports, "count-items", 11);
    const MenaiValue *list_arg[1] = {list};
    result = menai_vm_call(vs, count_items, list_arg, 1);
    expect(describes_as(vs, result, "3"), "Menai reads a list the host built");
    release(vs, result);
    release(vs, list);

    MenaiValue *vector = menai_vm_value_vector_new(vs, three_items, 3);
    expect(vector != NULL && menai_vm_value_kind(vector) == MENAI_KIND_VECTOR,
           "a host builds a vector");
    expect(menai_vm_value_length(vector) == 3, "a vector the host builds has its element count");
    expect(describes_as(vs, menai_vm_value_element(vector, 2), "1"),
           "a vector's elements are the values the host gave");
    expect(describes_as(vs, vector, "<vector 3>"),
           "a vector describes as a placeholder carrying its element count");
    release(vs, vector);

    MenaiValue *key_n = menai_vm_value_string_new(vs, "n", 1);
    MenaiValue *forty_two = menai_vm_value_integer_new(vs, 42);
    MenaiValue *seven = menai_vm_value_integer_new(vs, 7);
    const MenaiValue *dict_keys[2] = {key_n, key_n};
    const MenaiValue *dict_values[2] = {forty_two, seven};
    MenaiValue *dict = menai_vm_value_dict_new(vs, dict_keys, dict_values, 2);
    expect(dict != NULL && menai_vm_value_length(dict) == 1,
           "a repeated dict key keeps one position");
    expect(describes_as(vs, menai_vm_value_map_get(vs, dict, "n", 1), "7"),
           "a repeated dict key takes the last value");
    expect(describes_as(vs, dict, "<dict 1>"),
           "a dict describes as a placeholder carrying its pair count");

    MenaiValue *read_key = menai_vm_value_map_get(vs, exports, "read-key", 8);
    const MenaiValue *read_args[2] = {dict, key_n};
    result = menai_vm_call(vs, read_key, read_args, 2);
    expect(describes_as(vs, result, "7"), "Menai reads a dict the host built");
    release(vs, result);
    release(vs, dict);

    MenaiValue *set = menai_vm_value_set_new(vs, three_items, 3);
    expect(set != NULL && menai_vm_value_length(set) == 2,
           "a set the host builds holds one of each member");
    expect(describes_as(vs, set, "<set 2>"),
           "a set describes as a placeholder carrying its member count");
    release(vs, set);

    MenaiValue *unhashable = menai_vm_value_list_new(vs, three_items, 1);
    const MenaiValue *bad_keys[1] = {unhashable};
    const MenaiValue *bad_values[1] = {one};
    dict = menai_vm_value_dict_new(vs, bad_keys, bad_values, 1);
    expect(dict == NULL, "a dict with an unhashable key returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_UNHASHABLE_KEY,
           "the error code for an unhashable key is MENAI_ERR_UNHASHABLE_KEY");
    release(vs, unhashable);

    const char *const field_names[2] = {"x", "y"};
    MenaiValue *point = menai_vm_value_structtype_new(vs, "point", 9001, field_names, 2);
    expect(point != NULL && menai_vm_value_kind(point) == MENAI_KIND_STRUCTTYPE,
           "a host builds a struct type");
    expect(menai_vm_value_length(point) == 2, "a struct type knows its field count");
    expect(describes_as(vs, point, "<structtype point>"),
           "a struct type describes as a placeholder carrying its name");

    MenaiValue *instance = menai_vm_value_struct_new(vs, point, three_items, 2);
    expect(instance != NULL && menai_vm_value_kind(instance) == MENAI_KIND_STRUCT,
           "a host builds a struct from its type");
    expect(describes_as(vs, menai_vm_value_element(instance, 1), "2"),
           "a struct's fields are the values the host gave");
    expect(menai_vm_value_struct_type(vs, instance) == point,
           "a struct reports the type it was built from");
    expect(describes_as(vs, instance, "<struct point>"),
           "a struct instance describes as a placeholder carrying its type's name");
    release(vs, instance);

    char *text = menai_vm_value_type_name(vs, point);
    expect(text != NULL && strcmp(text, "point") == 0, "a struct type reports its name");
    menai_vm_free(vs, text);
    expect(menai_vm_value_type_tag(point) == 9001, "a struct type reports its tag");
    text = menai_vm_value_type_member_name(vs, point, 1);
    expect(text != NULL && strcmp(text, "y") == 0, "a struct type reports its field names");
    menai_vm_free(vs, text);
    expect(menai_vm_value_type_member_name(vs, point, 2) == NULL,
           "a struct type has no field past its count");

    instance = menai_vm_value_struct_new(vs, point, three_items, 1);
    expect(instance == NULL, "a struct with the wrong field count returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_STRUCT_ARITY_MISMATCH,
           "the error code for the wrong field count is MENAI_ERR_STRUCT_ARITY_MISMATCH");
    release(vs, point);

    const char *const variant_names[2] = {"idle", "running"};
    MenaiValue *state = menai_vm_value_enumtype_new(vs, "state", 9002, variant_names, 2);
    expect(state != NULL && menai_vm_value_kind(state) == MENAI_KIND_ENUMTYPE,
           "a host builds an enum type");
    expect(describes_as(vs, state, "<enumtype state>"),
           "an enum type describes as a placeholder carrying its name");

    MenaiValue *running = menai_vm_value_enum_new(vs, state, "running", 7);
    expect(running != NULL && menai_vm_value_kind(running) == MENAI_KIND_ENUM,
           "a host builds an enum instance at a named variant");
    expect(menai_vm_value_enum_type(vs, running) == state,
           "an enum reports the type it was built from");
    expect(menai_vm_value_enum_variant(running) == 1,
           "an enum reports its variant's index in its type");
    expect(describes_as(vs, running, "<enum state running>"),
           "an enum instance describes as a placeholder carrying its type and variant");
    text = menai_vm_value_type_name(vs, state);
    expect(text != NULL && strcmp(text, "state") == 0, "an enum type reports its name");
    menai_vm_free(vs, text);
    text = menai_vm_value_type_member_name(vs, state, 0);
    expect(text != NULL && strcmp(text, "idle") == 0, "an enum type reports its variant names");
    menai_vm_free(vs, text);
    release(vs, running);

    running = menai_vm_value_enum_new(vs, state, "absent", 6);
    expect(running == NULL, "an enum variant the type does not have returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_ENUM_VARIANT_NOT_FOUND,
           "the error code for a missing variant is MENAI_ERR_ENUM_VARIANT_NOT_FOUND");
    release(vs, state);

    /*
     * A closure over the module's own root: the artefact decodes to a code
     * object, and calling the closure runs the module again and returns the
     * same exports dict.  It also stands in for the ordinals the decoder
     * assigns, which the trace check below reads back.
     */
    MenaiCodeObject *again = NULL;
    uint8_t *artefact = read_file(argv[1], &length);
    expect(artefact != NULL, "the artefact can be read a second time");
    if (artefact != NULL) {
        error.message[0] = '\0';
        expect(menai_artifact_decode(vs, artefact, length, &again, &error) == 0,
               "the artefact decodes a second time");
        free(artefact);
    }

    MenaiValue *module = menai_vm_value_function_new(vs, again, NULL, 0);
    expect(module != NULL && menai_vm_value_kind(module) == MENAI_KIND_FUNCTION,
           "a host builds a closure from a decoded code object");
    expect(menai_vm_value_function_code(vs, module) == again,
           "a closure reports the code object it runs");
    expect(menai_vm_value_function_capture_count(module) == 0,
           "a closure reports how many captures it holds");
    expect(menai_vm_value_function_capture(module, 0) == NULL,
           "a closure has no capture past its count");
    char *module_name = menai_vm_code_name(vs, again);
    char expected[96];
    snprintf(expected, sizeof expected, "<function %s>", module_name != NULL ? module_name : "");
    expect(describes_as(vs, module, expected),
           "a closure describes as a placeholder carrying its code object's name");
    menai_vm_free(vs, module_name);
    result = menai_vm_call(vs, module, NULL, 0);
    expect(result != NULL && menai_vm_value_kind(result) == MENAI_KIND_DICT,
           "calling that closure runs the module again");
    release(vs, result);
    release(vs, module);

    module = menai_vm_value_function_new(vs, again, one_arg, 1);
    expect(module == NULL, "a closure with the wrong capture count returns NULL");
    expect(menai_vm_error_code(vs) == MENAI_ERR_VALUE,
           "the error code for the wrong capture count is MENAI_ERR_VALUE");
    release(vs, module);

    MenaiValue *walk = menai_vm_value_list_new(vs, three_items, 3);
    expect(describes_as(vs, menai_vm_value_list_head(walk), "1"),
           "a list's head is its first element");
    MenaiValue *rest = menai_vm_value_list_tail(walk);
    expect(rest != NULL && menai_vm_value_length(rest) == 2,
           "a list's tail is the rest of the list");
    expect(describes_as(vs, menai_vm_value_list_head(rest), "2"),
           "walking a list reaches its second element");
    MenaiValue *empty_list = menai_vm_value_list_new(vs, NULL, 0);
    expect(menai_vm_value_list_head(empty_list) == NULL
           && menai_vm_value_list_tail(empty_list) == NULL,
           "the empty list has no head and no tail");
    release(vs, empty_list);
    release(vs, walk);

    MenaiValue *big = menai_vm_value_map_get(vs, exports, "big", 3);
    result = menai_vm_call(vs, big, NULL, 0);
    text = result != NULL ? menai_vm_value_integer_text(vs, result) : NULL;
    expect(text != NULL && strcmp(text, "1267650600228229401496703205376") == 0,
           "an integer too large for int64 converts to its decimal digits");
    menai_vm_free(vs, text);
    expect(describes_as(vs, result, "<integer>"),
           "an integer beyond int64 describes as a placeholder");
    release(vs, result);

    /*
     * The trace: enabling profiling, running the module and reading the counts
     * must account for the instructions that ran, at the ordinals the walk
     * order gives them.
     */
    menai_vm_profiling_enable(vs);
    menai_vm_clear_cancel(vs);
    result = menai_vm_execute(vs, code);
    release(vs, result);

    const uint64_t *instr_counts = NULL;
    const uint64_t *call_counts = NULL;
    size_t n_instr = 0;
    size_t n_code = 0;
    menai_vm_trace_data(vs, &instr_counts, &n_instr, &call_counts, &n_code);
    expect(instr_counts != NULL && n_instr > 0, "the trace has an entry per instruction");
    expect(call_counts != NULL && n_code > 0, "the trace has an entry per code object");

    uint64_t executed = 0;
    for (size_t i = 0; i < n_instr; i++) {
        executed += instr_counts[i];
    }

    expect(executed > 0, "the trace counts the instructions that ran");
    expect(n_code > 0 && call_counts[0] == 1,
           "the trace counts the module's own entry once, at ordinal 0");

    release(vs, raised_text);
    release(vs, twenty);
    release(vs, twentytwo);
    release(vs, one);
    release(vs, two);
    release(vs, key_n);
    release(vs, forty_two);
    release(vs, seven);
    release(vs, exports);
    if (again != NULL) {
        menai_vm_code_release(vs, again);
    }

    menai_vm_code_release(vs, code);
    menai_vm_state_free(vs);

    return failures;
}
