/*
 * menai_vm.h — the public interface of the Menai VM.
 *
 * This is the surface an embedder compiles against: a VM state, the artefact
 * codec, validation, execution, error inspection, value marshalling,
 * cancellation and profiling.  Everything else — the value layout, the opcode
 * tables, the allocator — is private to the VM and may change without notice.
 *
 * The VM checks every operand position its opcode's contract declares, so a
 * wrong-typed operand raises rather than being reinterpreted and a code object
 * is memory-safe however it was produced (ADR-0094).  A successful decode is
 * still not a verdict: validation is a separate step and the contract is not a
 * shape.
 */
#ifndef MENAI_VM_H
#define MENAI_VM_H

#include <stddef.h>
#include <stdint.h>

#include "menai_vm_artifact.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct MenaiVMState MenaiVMState;
typedef struct MenaiCodeObject MenaiCodeObject;
typedef struct MenaiValue MenaiValue;

/*
 * MenaiAllocator — the allocation vtable a host may supply when it creates a
 * state.  Every block the VM obtains for its own state goes through it, so an
 * embedder with no libc supplies its own (ADR-0091 D6).  `allocate` and
 * `resize` return NULL on failure, `release` accepts NULL, and `context` is
 * passed back unchanged to every call.
 */
typedef struct {
    void *(*allocate)(void *context, size_t size);
    void *(*resize)(void *context, void *pointer, size_t size);
    void (*release)(void *context, void *pointer);
    void *context;
} MenaiAllocator;

/*
 * State lifetime.  One state is one VM instance: it owns the register file,
 * the allocation budget and the error slot, and states are independent of one
 * another.
 */
MenaiVMState *menai_vm_state_alloc(void);
MenaiVMState *menai_vm_state_alloc_with(const MenaiAllocator *allocator);
void menai_vm_state_free(MenaiVMState *vs);

/*
 * menai_vm_state_set_budget — set the allocation budget of a state, in bytes.
 * An allocation that would take the state past it fails with MENAI_ERR_NOMEM;
 * the register file, like every other allocation, is drawn from the same
 * budget.  The default is 8 GiB.
 */
void menai_vm_state_set_budget(MenaiVMState *vs, size_t bytes);

/*
 * menai_vm_validate — check a decoded code object's structure.
 *
 * Returns 0 when valid.  Returns -1 and writes a NUL-terminated description
 * into `message` (of `message_size` bytes) when not; pass NULL and 0 to ask
 * only whether it is valid.
 */
int menai_vm_validate(MenaiVMState *vs, MenaiCodeObject *code, char *message, size_t message_size);

/*
 * menai_vm_execute — run a code object and return its result value, or NULL
 * on failure.  On failure menai_vm_error_code names the reason.
 */
MenaiValue *menai_vm_execute(MenaiVMState *vs, MenaiCodeObject *code);

/*
 * menai_vm_execute_within — execute with an instruction budget.  The execution
 * fails with MENAI_ERR_BUDGET_EXCEEDED when it has run `instructions`
 * instructions without returning; the count is a function of the program
 * alone, so two hosts with the same budget agree on the outcome (ADR-0082 D6).
 */
MenaiValue *menai_vm_execute_within(MenaiVMState *vs, MenaiCodeObject *code,
                                    uint64_t instructions);
void menai_vm_code_release(MenaiVMState *vs, MenaiCodeObject *code);
void menai_vm_value_release(MenaiVMState *vs, MenaiValue *value);

/*
 * menai_vm_call — call a function value with arguments.
 *
 * This is how a host reaches a module's exports: a module compiled as a
 * program evaluates to a dict mapping each export name to its value, so the
 * host executes the artefact, takes the function out of the dict and calls it
 * here.  `function` must be a MENAI_KIND_FUNCTION value.  The arguments are
 * borrowed for the duration of the call.
 *
 * Returns the result, owned by the caller and released with
 * menai_vm_value_release, or NULL on failure: the callee raised, the arity was
 * wrong, the value is not a function, or an allocation failed.  The error
 * accessors say which, and menai_vm_error_value returns the raised value.
 */
MenaiValue *menai_vm_call(MenaiVMState *vs, MenaiValue *function,
                          const MenaiValue *const *args, size_t nargs);

/*
 * menai_vm_call_within — call with an instruction budget, on the same terms as
 * menai_vm_execute_within: the call fails with MENAI_ERR_BUDGET_EXCEEDED when
 * it has run `instructions` instructions, and the count is a function of the
 * program alone.
 */
MenaiValue *menai_vm_call_within(MenaiVMState *vs, MenaiValue *function,
                                 const MenaiValue *const *args, size_t nargs,
                                 uint64_t instructions);

/*
 * Error inspection: the outcome of the last execution in this state.  The code
 * is 0 on success and a negative MENAI_ERR_* value otherwise; the opcode,
 * instruction pointer and call depth name where it went wrong, and are -1 when
 * unknown.
 *
 * The codes are the ones the VM sets at each error site.  A host that must
 * tell one failure from another — a raised value from an exhausted budget, or
 * from an arity it got wrong — compares against these names and no others:
 * the numbering is part of the interface, and a code not named here is not a
 * distinction a host may rely on.
 */
#define MENAI_OK 0
#define MENAI_ERR_NOMEM -1
#define MENAI_ERR_VALUE -2
#define MENAI_ERR_OVERFLOW -3
#define MENAI_ERR_DIVISION_BY_ZERO -4
#define MENAI_ERR_TYPE -5
#define MENAI_ERR_EVAL -6
#define MENAI_ERR_CANCELLED -7
#define MENAI_ERR_TYPE_MISMATCH -8
#define MENAI_ERR_NOT_SYMBOL -9
#define MENAI_ERR_NOT_SYMBOL_PAIR -10
#define MENAI_ERR_IF_NOT_BOOLEAN -11
#define MENAI_ERR_ERROR_MSG_NOT_STRING -12
#define MENAI_ERR_NOT_CALLABLE -13
#define MENAI_ERR_APPLY_SECOND_NOT_LIST -14
#define MENAI_ERR_APPLY_FIRST_NOT_FUNCTION -15
#define MENAI_ERR_PATCH_CLOSURE_NOT_FUNCTION -16
#define MENAI_ERR_INDEX_NOT_INTEGER -17
#define MENAI_ERR_SLICE_INDICES_NOT_INTEGER -18
#define MENAI_ERR_NOT_SINGLE_CHAR_STRING -19
#define MENAI_ERR_RADIX_NOT_INTEGER -20
#define MENAI_ERR_OFFSET_NOT_INTEGER -21
#define MENAI_ERR_VALUE_NOT_INTEGER -22
#define MENAI_ERR_LIST_ELEMENTS_NOT_INTEGERS -23
#define MENAI_ERR_SLICE_START_NOT_INTEGER -24
#define MENAI_ERR_SLICE_END_NOT_INTEGER -25
#define MENAI_ERR_BYTE_NOT_INTEGER -26
#define MENAI_ERR_LIST_TO_STRING_NOT_STRINGS -27
#define MENAI_ERR_RANGE_NOT_INTEGER -28
#define MENAI_ERR_INDEX_OUT_OF_RANGE -30
#define MENAI_ERR_SLICE_START_OUT_OF_RANGE -31
#define MENAI_ERR_SLICE_END_OUT_OF_RANGE -32
#define MENAI_ERR_OFFSET_OUT_OF_BOUNDS -33
#define MENAI_ERR_MODULO_BY_ZERO -34
#define MENAI_ERR_INVALID_RADIX -35
#define MENAI_ERR_VALUE_OUT_OF_RANGE -36
#define MENAI_ERR_INVALID_CODEPOINT -37
#define MENAI_ERR_NEGATIVE_SLICE_INDEX -38
#define MENAI_ERR_NEGATIVE_EXPONENT -39
#define MENAI_ERR_NEGATIVE_SHIFT -40
#define MENAI_ERR_NEGATIVE_ARGUMENT -41
#define MENAI_ERR_SHIFT_TOO_LARGE -42
#define MENAI_ERR_INVALID_LOG_BASE -43
#define MENAI_ERR_SLICE_START_AFTER_END -44
#define MENAI_ERR_ARITY_MISMATCH -45
#define MENAI_ERR_STRUCT_ARITY_MISMATCH -46
#define MENAI_ERR_UNDEFINED_VARIABLE -47
#define MENAI_ERR_STRUCT_FIELD_NOT_FOUND -48
#define MENAI_ERR_EMPTY_LIST -49
#define MENAI_ERR_CALL_DEPTH_EXCEEDED -50
#define MENAI_ERR_UNHASHABLE_KEY -51
#define MENAI_ERR_INVALID_UTF8 -52
#define MENAI_ERR_HEX_EVEN_LENGTH -53
#define MENAI_ERR_INVALID_HEX_CHAR -54
#define MENAI_ERR_TRUNCATED_LEB128 -55
#define MENAI_ERR_RANGE_ZERO_STEP -56
#define MENAI_ERR_CLOSURE_INDEX_OUT_OF_RANGE -57
#define MENAI_ERR_MISSING_RETURN -58
#define MENAI_ERR_UNIMPLEMENTED_OPCODE -59
#define MENAI_ERR_USER_ERROR -60
#define MENAI_ERR_ENUM_VARIANT_NOT_FOUND -61
#define MENAI_ERR_INVALID_RANGES -62
#define MENAI_ERR_EXHAUSTIVE_SWITCH -63
#define MENAI_ERR_BUDGET_EXCEEDED -64

int menai_vm_error_code(MenaiVMState *vs);
int menai_vm_error_opcode(MenaiVMState *vs);
int menai_vm_error_ip(MenaiVMState *vs);
int menai_vm_error_depth(MenaiVMState *vs);

/*
 * menai_vm_error_value — the value a raising program gave to `error`.
 *
 * Non-NULL for MENAI_ERR_USER_ERROR and MENAI_ERR_UNDEFINED_VARIABLE, and NULL
 * for any other failure.  The error record owns the value: it stays valid
 * until the next execution or call in this state, which releases it, and the
 * caller must not release it.
 *
 * A compiler is a Menai program, so its diagnostics are a raised Menai value
 * rather than a message this interface knows the shape of (ADR-0091).  This is
 * how a host reads one.
 */
MenaiValue *menai_vm_error_value(MenaiVMState *vs);

/*
 * Value kinds.
 */
typedef enum {
    MENAI_KIND_NONE = 0,
    MENAI_KIND_BOOLEAN,
    MENAI_KIND_INTEGER,
    MENAI_KIND_FLOAT,
    MENAI_KIND_STRING,
    MENAI_KIND_SYMBOL,
    MENAI_KIND_BYTES,
    MENAI_KIND_LIST,
    MENAI_KIND_VECTOR,
    MENAI_KIND_DICT,
    MENAI_KIND_SET,
    MENAI_KIND_STRUCT,
    MENAI_KIND_STRUCTTYPE,
    MENAI_KIND_ENUM,
    MENAI_KIND_ENUMTYPE,
    MENAI_KIND_FUNCTION,
} MenaiValueKind;

MenaiValueKind menai_vm_value_kind(MenaiValue *value);

/*
 * Scalar accessors.  Each returns 0 on success and -1 if the value is not of
 * that kind.  menai_vm_value_boolean returns 1 or 0, or -1.
 */
int menai_vm_value_boolean(MenaiValue *value);
int menai_vm_value_integer(MenaiValue *value, int64_t *out);
int menai_vm_value_float(MenaiValue *value, double *out);

/*
 * Text and bytes.  menai_vm_value_text returns a NUL-terminated UTF-8 copy of a
 * string's or symbol's text (free with menai_vm_free), or NULL; *length, when
 * not NULL, receives the byte count.  menai_vm_value_bytes points at the
 * value's own bytes, which it does not copy and which stay valid while the
 * value lives.
 */
char *menai_vm_value_text(MenaiVMState *vs, MenaiValue *value, size_t *length);
int menai_vm_value_bytes(MenaiValue *value, const uint8_t **data, size_t *length);

/*
 * Containers.  menai_vm_value_length is the element count of a list, vector,
 * dict, set, struct, struct type or enum type, and 0 for anything else.
 * menai_vm_value_element borrows element `index` (for a dict, its key; for a
 * set, its member), or returns NULL when out of range; menai_vm_value_map_value
 * borrows the value that goes with a dict key.
 */
size_t menai_vm_value_length(MenaiValue *value);
MenaiValue *menai_vm_value_element(MenaiValue *value, size_t index);
MenaiValue *menai_vm_value_map_value(MenaiValue *value, size_t index);

/*
 * menai_vm_value_map_get — borrow the value a dict stores under a string key,
 * or NULL when the dict holds no such key or `value` is not a dict.  The
 * lookup is a hash lookup rather than a scan: a host reading a known export
 * out of a module's dict should not pay for the length of the dict.
 */
MenaiValue *menai_vm_value_map_get(MenaiVMState *vs, MenaiValue *value,
                                   const char *key, size_t key_length);

/*
 * Constructors.  Each returns a new value the caller releases with
 * menai_vm_value_release, or NULL when the state has no memory.
 */
MenaiValue *menai_vm_value_none(MenaiVMState *vs);
MenaiValue *menai_vm_value_boolean_new(MenaiVMState *vs, int flag);
MenaiValue *menai_vm_value_integer_new(MenaiVMState *vs, int64_t value);
MenaiValue *menai_vm_value_float_new(MenaiVMState *vs, double value);
MenaiValue *menai_vm_value_string_new(MenaiVMState *vs, const char *utf8, size_t length);
MenaiValue *menai_vm_value_bytes_new(MenaiVMState *vs, const uint8_t *data, size_t length);

/*
 * Container constructors.  Each returns a new value the caller releases with
 * menai_vm_value_release, or NULL on failure; each borrows the values it is
 * given and retains what it keeps.
 *
 * A dict keeps the language's rules for its keys: a key that repeats keeps its
 * first position and takes the last value, and a key that cannot be hashed is
 * MENAI_ERR_UNHASHABLE_KEY.  A set drops a member it already holds.  A struct
 * takes its field count from the type: `type` must be a MENAI_KIND_STRUCTTYPE
 * value with exactly `count` fields (MENAI_ERR_STRUCT_ARITY_MISMATCH when it
 * has a different number, MENAI_ERR_TYPE_MISMATCH when it is not a struct type).
 */
MenaiValue *menai_vm_value_symbol_new(MenaiVMState *vs, const char *utf8, size_t length);
MenaiValue *menai_vm_value_list_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count);
MenaiValue *menai_vm_value_vector_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count);
MenaiValue *menai_vm_value_dict_new(MenaiVMState *vs, const MenaiValue *const *keys,
                                    const MenaiValue *const *values, size_t count);
MenaiValue *menai_vm_value_set_new(MenaiVMState *vs, const MenaiValue *const *items, size_t count);
MenaiValue *menai_vm_value_struct_new(MenaiVMState *vs, MenaiValue *type,
                                      const MenaiValue *const *items, size_t count);

/*
 * Type constructors.  `tag` is the type's nominal identity — two struct types,
 * or two enum types, with the same tag are the same type, which is what
 * struct-is-instance? and enum-is-instance? compare.  The compiler assigns a
 * tag to each type a program declares and the artefact carries it, so a host
 * building a type beside a loaded program's types must keep its tags clear of
 * theirs.  Names are NUL-terminated UTF-8 and are copied.
 */
MenaiValue *menai_vm_value_structtype_new(MenaiVMState *vs, const char *name, int tag,
                                          const char *const *field_names, size_t count);
MenaiValue *menai_vm_value_enumtype_new(MenaiVMState *vs, const char *name, int tag,
                                        const char *const *variant_names, size_t count);

/*
 * menai_vm_value_enum_new — an instance of `type` at the named variant.  A
 * variant the enum type does not have is MENAI_ERR_ENUM_VARIANT_NOT_FOUND.
 */
MenaiValue *menai_vm_value_enum_new(MenaiVMState *vs, MenaiValue *type,
                                    const char *variant, size_t length);

/*
 * menai_vm_value_function_new — a closure over `code` with `count` captures.
 *
 * `count` must be the code object's capture count, which the artefact carries
 * (MENAI_ERR_VALUE otherwise).  The ordinals the tracer indexes by are
 * assigned by whoever produced the code object — the bridge's conversion or
 * the artefact decoder — so a code object from either traces correctly.
 */
MenaiValue *menai_vm_value_function_new(MenaiVMState *vs, MenaiCodeObject *code,
                                        const MenaiValue *const *captures, size_t count);

/*
 * menai_vm_value_integer_from_text — an integer from its digits, for the
 * magnitudes the int64 of menai_vm_value_integer_new does not reach.
 *
 * `digits` is in `base` (2, 8, 10 or 16), optionally signed, and is copied; the
 * result is an inline integer when the value fits and a bignum otherwise.  A text
 * that is not an integer in that base is MENAI_ERR_VALUE.
 */
MenaiValue *menai_vm_value_integer_from_text(MenaiVMState *vs, const char *digits,
                                             size_t length, int base);

/*
 * The parts of a composite value: what a binding marshalling one needs beyond
 * the kind, the length and the elements — a struct's type, an enum's type and
 * variant, a type's identity and member names, a function's code object and
 * captures, the link a list's cells are joined by, and the digits of an integer
 * too large for the int64 accessor.  Each borrows what it returns; NULL (or -1,
 * for the tag and the variant index) when the value is not of that kind.
 *
 * A struct's type belongs to the struct and is valid while it is.  An enum
 * value is an immediate that owns nothing, so its type belongs to the state
 * and is valid while the state is; a tag no descriptor of the state has
 * answers NULL.
 */

/* A struct's type, or an enum's type. */
MenaiValue *menai_vm_value_struct_type(MenaiVMState *vs, MenaiValue *value);
MenaiValue *menai_vm_value_enum_type(MenaiVMState *vs, MenaiValue *value);

/* An enum's variant, as the index of the variant in its type, or -1. */
int menai_vm_value_enum_variant(MenaiValue *value);

/*
 * A type's name, its tag and the name of one of its members — a field for a
 * struct type, a variant for an enum type.  The name accessors return a copy
 * the caller frees with menai_vm_free, and NULL when the type has no member at
 * `index`.
 */
char *menai_vm_value_type_name(MenaiVMState *vs, MenaiValue *type);
int menai_vm_value_type_tag(MenaiValue *type);
char *menai_vm_value_type_member_name(MenaiVMState *vs, MenaiValue *type, size_t index);

/*
 * A function value's code object — borrowed, and valid while the function is —
 * and its captures, which are the values the closure closed over.
 */
MenaiCodeObject *menai_vm_value_function_code(MenaiVMState *vs, MenaiValue *value);
size_t menai_vm_value_function_capture_count(MenaiValue *value);
MenaiValue *menai_vm_value_function_capture(MenaiValue *value, size_t index);

/*
 * The head and tail of a list, so that a binding walks a list as n steps
 * rather than as n walks from the head.  Both return NULL for the empty list.
 */
MenaiValue *menai_vm_value_list_head(MenaiValue *list);
MenaiValue *menai_vm_value_list_tail(MenaiValue *list);

/*
 * menai_vm_value_integer_text — an integer's decimal digits, for the integers
 * that do not fit the int64 the plain accessor reaches.  Returns a copy the
 * caller frees with menai_vm_free, or NULL when the value is not an integer or
 * the allocation fails.
 */
char *menai_vm_value_integer_text(MenaiVMState *vs, MenaiValue *value);

/*
 * The metadata of a code object, for a binding marshalling a function value:
 * its name, its parameters and whether it takes a rest parameter.  The name is
 * NULL when the code object has none (a stripped artefact carries none), and a
 * parameter without a name is NULL.  The strings are copies the caller frees
 * with menai_vm_free.
 */
char *menai_vm_code_name(MenaiVMState *vs, MenaiCodeObject *code);
size_t menai_vm_code_param_count(MenaiCodeObject *code);
char *menai_vm_code_param_name(MenaiVMState *vs, MenaiCodeObject *code, size_t index);
int menai_vm_code_is_variadic(MenaiCodeObject *code);

/*
 * menai_vm_describe — render a value as text, for a host's diagnostics.
 *
 * Returns a malloc'd NUL-terminated string that the caller frees with
 * menai_vm_free, or NULL if the allocation fails.  The text is a display
 * form, not an encoding (ADR-0082 D3): its format may change.
 *
 * A scalar renders as its value.  A container renders as a placeholder that
 * carries its size or its type — "<list 3>", "<dict 12>", "<bytes 16>",
 * "<struct Point>", "<enum state idle>", "<function add>" — and its contents
 * are not rendered: a host that needs them walks the value with the
 * accessors above.  An integer beyond the int64 accessor renders "<integer>";
 * its digits are menai_vm_value_integer_text's business.
 */
char *menai_vm_describe(MenaiVMState *vs, MenaiValue *value);
void menai_vm_free(MenaiVMState *vs, void *pointer);

/*
 * Cancellation: menai_vm_cancel may be called from another thread while an
 * execution is in flight; the flag is polled at the VM's cancellation check
 * points, and menai_vm_clear_cancel resets it before the next execution.
 */
void menai_vm_cancel(MenaiVMState *vs);
void menai_vm_clear_cancel(MenaiVMState *vs);

/*
 * Profiling.  Enabling resets the counters; the counts array has one entry per
 * opcode, so pass MENAI_OPCODE_COUNT (from menai_vm_opcodes.h) of them.
 */
void menai_vm_profiling_enable(MenaiVMState *vs);
void menai_vm_profiling_counts(MenaiVMState *vs, uint64_t *counts, uint64_t *total);

/*
 * menai_vm_trace_data — the per-instruction and per-code-object counts of the
 * last run, when profiling is enabled.
 *
 * Each array has one entry per instruction, or per code object, of the code
 * tree that ran, in the walk order of ADR-0028; both are owned by the state
 * and stay valid until the next run.  Either may be NULL with a count of zero
 * when profiling has not been enabled.  A host profiles by enabling, running,
 * and reading: the counts are a function of the program alone.
 */
void menai_vm_trace_data(MenaiVMState *vs, const uint64_t **instr_counts, size_t *n_instr,
                         const uint64_t **call_counts, size_t *n_code);

#ifdef __cplusplus
}
#endif

#endif
