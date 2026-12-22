/*
 * artifact_check.c — conformance check for the C artefact codec of ADR-0092.
 *
 * For each file named on the command line: decode the artefact, validate the
 * decoded code-object tree, re-encode it with the diagnostics flag the file
 * carries, and require the bytes to match exactly.  Exit status is the number
 * of failures.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"
#include "menai_vm_artifact.h"
#include "menai_vm_opcodes.h"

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

int
main(int argc, char *argv[])
{
    MenaiVMState *vs = menai_vm_state_alloc();
    if (vs == NULL) {
        fprintf(stderr, "cannot allocate a VM state\n");
        return 1;
    }

    int failures = 0;

    for (int i = 1; i < argc; i++) {
        size_t length = 0;
        uint8_t *data = read_file(argv[i], &length);
        if (data == NULL) {
            fprintf(stderr, "%s: cannot read\n", argv[i]);
            failures++;
            continue;
        }

        MenaiArtifactError error;
        error.message[0] = '\0';

        MenaiCodeObject *code = NULL;
        if (menai_artifact_decode(vs, data, length, &code, &error) < 0) {
            fprintf(stderr, "%s: decode failed: %s\n", argv[i], error.message);
            free(data);
            failures++;
            continue;
        }

        MenaiValidationError verr;
        memset(&verr, 0, sizeof verr);
        if (menai_validate(vs, code, &verr) != MENAI_OK) {
            fprintf(stderr, "%s: validate failed: %s\n", argv[i],
                    verr.message ? verr.message : "(no detail)");
            menai_vm_mem_free(vs, (void *)verr.message);
            menai_code_object_release(vs, code);
            free(data);
            failures++;
            continue;
        }

        int diagnostics = length >= 8 && (data[7] & 1) != 0;

        uint8_t *again = NULL;
        size_t again_length = 0;
        if (menai_artifact_encode(vs, code, &again, &again_length, diagnostics, &error) < 0) {
            fprintf(stderr, "%s: encode failed: %s\n", argv[i], error.message);
            menai_code_object_release(vs, code);
            free(data);
            failures++;
            continue;
        }

        /*
         * The compiler digest is opaque provenance rather than part of the code
         * object: a reader records it but does not retain it, so a re-encode
         * carries its own.  Copy the original back to compare the rest.
         */
        if (again_length == length && length >= 32) {
            memcpy(again + 16, data + 16, 16);
        }

        if (again_length != length || memcmp(again, data, length) != 0) {
            fprintf(stderr, "%s: re-encoding differs (%zu then %zu bytes)\n",
                    argv[i], length, again_length);
            failures++;
        }

        free(again);
        menai_code_object_release(vs, code);
        free(data);
    }

    menai_vm_state_free(vs);
    return failures;
}
