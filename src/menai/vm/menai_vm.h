/*
 * menai_vm.h — the public interface of the Menai VM.
 *
 * This is the surface an embedder compiles against: a VM state, the artefact
 * codec, validation, execution, error inspection, value marshalling,
 * cancellation and profiling.  Everything else — the value layout, the opcode
 * tables, the allocator — is private to the VM and may change without notice.
 *
 * Bytecode is trusted by provenance (ADR-0091): a release build is memory-safe
 * only for bytecode the matching compiler produced.  A host that accepts
 * bytecode from elsewhere builds with MENAI_CHECKED.  A successful decode is
 * not a verdict.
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
 * Error inspection: the outcome of the last execution in this state.  The code
 * is 0 on success and a negative MENAI_ERR_* value otherwise; the opcode,
 * instruction pointer and call depth name where it went wrong, and are -1 when
 * unknown.
 */
int menai_vm_error_code(MenaiVMState *vs);
int menai_vm_error_opcode(MenaiVMState *vs);
int menai_vm_error_ip(MenaiVMState *vs);
int menai_vm_error_depth(MenaiVMState *vs);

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
 * menai_vm_describe — render a value as text, for a host's diagnostics.
 *
 * Returns a malloc'd NUL-terminated string that the caller frees with
 * menai_vm_free, or NULL if the allocation fails.  The text is a display
 * form, not an encoding (ADR-0082 D3): its format may change.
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

#ifdef __cplusplus
}
#endif

#endif
