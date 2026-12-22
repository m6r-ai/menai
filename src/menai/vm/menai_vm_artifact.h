/*
 * menai_vm_artifact.h — the compiled-artefact codec of ADR-0092.
 *
 * The layout is specified in docs/artefact_format.md; this is one
 * implementation of it.  The decoder is total: it never trusts a count,
 * never recurses without a bound, and refuses a table that is not the
 * canonical walk.  A successful decode proves the bytes are a well-formed
 * tree of code objects, not that the program may be run unsandboxed — see
 * ADR-0091 for that boundary.
 */
#ifndef MENAI_VM_ARTIFACT_H
#define MENAI_VM_ARTIFACT_H

#include <stddef.h>
#include <stdint.h>

struct MenaiVMState;
struct MenaiCodeObject;

#define MENAI_ARTIFACT_FORMAT_VERSION 1
#define MENAI_ARTIFACT_LANGUAGE_VERSION 1
#define MENAI_ARTIFACT_ERROR_MAX 256

typedef struct {
    char message[MENAI_ARTIFACT_ERROR_MAX];
} MenaiArtifactError;

/*
 * menai_artifact_opcode_digest — the opcode-ABI digest: a CRC-32 over every
 * opcode's name in numeric order, each followed by a NUL byte.
 */
uint32_t menai_artifact_opcode_digest(struct MenaiVMState *vs);

/*
 * menai_artifact_decode — decode a canonical artefact into a code-object tree.
 *
 * On success returns 0 and stores a retained root in *out (release it with
 * menai_code_object_release).  On failure returns -1, fills error->message
 * when error is non-NULL, and leaves *out NULL.
 */
int menai_artifact_decode(struct MenaiVMState *vs, const uint8_t *data, size_t length,
                          struct MenaiCodeObject **out, MenaiArtifactError *error);

/*
 * menai_artifact_encode — encode a code-object tree into its canonical form.
 *
 * diagnostics keeps the name, source positions and parameter and capture
 * names; a stripped artefact drops them.  On success returns 0 and stores a
 * malloc'd buffer in *out that the caller frees.  On failure returns -1.
 */
int menai_artifact_encode(struct MenaiVMState *vs, struct MenaiCodeObject *code,
                          uint8_t **out, size_t *out_length, int diagnostics,
                          MenaiArtifactError *error);

#endif
