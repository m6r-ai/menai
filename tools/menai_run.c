/*
 * menai_run.c — run a compiled Menai artefact.
 *
 * Usage: menai-run <file.mnar>...
 *
 * Each file is decoded, validated and executed, and the result is described
 * and printed.  The program includes only menai_vm.h and links only libmenai,
 * which is what the public interface is for: no CPython is involved.
 * The exit status is non-zero if any file failed.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm.h"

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
    uint64_t budget = 0;
    int first = 1;

    if (first < argc && strcmp(argv[first], "--budget") == 0) {
        if (first + 1 >= argc) {
            fprintf(stderr, "usage: %s [--budget N] <artefact>...\n", argv[0]);
            return 2;
        }

        budget = strtoull(argv[first + 1], NULL, 10);
        first += 2;
    }

    if (first >= argc) {
        fprintf(stderr, "usage: %s [--budget N] <artefact>...\n", argv[0]);
        return 2;
    }

    MenaiVMState *vs = menai_vm_state_alloc();
    if (vs == NULL) {
        fprintf(stderr, "cannot allocate a VM state\n");
        return 1;
    }

    int failures = 0;

    for (int i = first; i < argc; i++) {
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
            fprintf(stderr, "%s: %s\n", argv[i], error.message);
            free(data);
            failures++;
            continue;
        }

        free(data);

        char message[256];
        if (menai_vm_validate(vs, code, message, sizeof message) < 0) {
            fprintf(stderr, "%s: invalid code: %s\n", argv[i], message);
            menai_vm_code_release(vs, code);
            failures++;
            continue;
        }

        menai_vm_clear_cancel(vs);
        MenaiValue *result = budget != 0
            ? menai_vm_execute_within(vs, code, budget)
            : menai_vm_execute(vs, code);

        if (result == NULL) {
            fprintf(stderr, "%s: execution failed (error %d)\n", argv[i],
                    menai_vm_error_code(vs));
            menai_vm_code_release(vs, code);
            failures++;
            continue;
        }

        char *text = menai_vm_describe(vs, result);
        printf("%s\n", text != NULL ? text : "<undescribable>");
        menai_vm_free(vs, text);
        menai_vm_value_release(vs, result);
        menai_vm_code_release(vs, code);
    }

    menai_vm_state_free(vs);
    return failures == 0 ? 0 : 1;
}
