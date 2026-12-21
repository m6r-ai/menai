/*
 * menai_vm.h — the public interface of the Menai VM.
 *
 * This is the surface an embedder compiles against: a VM state, the artefact
 * codec, validation, execution, error inspection, value description and
 * cancellation.  Everything else — the value layout, the opcode tables, the
 * allocator — is private to the VM and may change without notice.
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
 * State lifetime.  One state is one VM instance: it owns the register file,
 * the allocation budget and the error slot, and states are independent of one
 * another.
 */
MenaiVMState *menai_vm_state_alloc(void);
void menai_vm_state_free(MenaiVMState *vs);

/*
 * menai_vm_validate — check a decoded code object's structure.
 *
 * Returns 0 when valid.  Returns -1 and writes a NUL-terminated description
 * into `message` (of `message_size` bytes) when not; pass NULL and 0 to ask
 * only whether it is valid.
 */
int menai_vm_validate(MenaiCodeObject *code, char *message, size_t message_size);

/*
 * menai_vm_execute — run a code object and return its result value, or NULL
 * on failure.  On failure menai_vm_error_code names the reason.
 */
MenaiValue *menai_vm_execute(MenaiVMState *vs, MenaiCodeObject *code);
void menai_vm_code_release(MenaiVMState *vs, MenaiCodeObject *code);
void menai_vm_value_release(MenaiVMState *vs, MenaiValue *value);

/*
 * menai_vm_error_code — the outcome of the last execution in this state:
 * 0 on success, otherwise a negative MENAI_ERR_* code.
 */
int menai_vm_error_code(MenaiVMState *vs);

/*
 * menai_vm_describe — render a value as text, for a host's diagnostics.
 *
 * Returns a malloc'd NUL-terminated string that the caller frees with
 * menai_vm_free, or NULL if the allocation fails.  The text is a display
 * form, not an encoding (ADR-0082 D3): its format may change.
 */
char *menai_vm_describe(MenaiVMState *vs, MenaiValue *value);
void menai_vm_free(void *pointer);

/*
 * Cancellation: menai_vm_cancel may be called from another thread while an
 * execution is in flight; the flag is polled at the VM's cancellation check
 * points, and menai_vm_clear_cancel resets it before the next execution.
 */
void menai_vm_cancel(MenaiVMState *vs);
void menai_vm_clear_cancel(MenaiVMState *vs);

#ifdef __cplusplus
}
#endif

#endif
