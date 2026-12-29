/*
 * artifact_fuzz.c — mutational fuzzer for the C artefact decoder of ADR-0092.
 *
 * Takes a seed artefact and applies random truncations and corruptions, then
 * calls menai_artifact_decode on the result.  A decode is allowed to fail; it
 * is not allowed to crash, and if it succeeds the code object must validate
 * without crashing, re-encode, and decode again to the same bytes.
 *
 * Build with -fsanitize=address,undefined so a memory error stops the run.
 * Usage: artifact_fuzz <iterations> <seed file>...
 *
 * The mutation sequence is deterministic: it always starts from the same RNG
 * state, so a run at a higher iteration count continues the sequence a shorter
 * run walked.  FUZZ_SEED, when set and non-empty, replaces that starting state
 * with the given number, which is what lets a scheduled run walk a sequence no
 * earlier run has seen.
 */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"
#include "menai_vm_artifact.h"
#include "menai_vm_opcodes.h"

static uint64_t rng_state = 0x9E3779B97F4A7C15ULL;

static uint64_t
rng_next(void)
{
    rng_state ^= rng_state >> 12;
    rng_state ^= rng_state << 25;
    rng_state ^= rng_state >> 27;
    return rng_state * 2685821657736338717ULL;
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

static size_t
mutate(uint8_t *buffer, size_t length)
{
    if (length == 0) {
        return 0;
    }

    switch (rng_next() % 5) {
    case 0:
        return (size_t)(rng_next() % (length + 1));

    case 1: {
        size_t flips = 1 + (size_t)(rng_next() % 4);
        for (size_t i = 0; i < flips; i++) {
            size_t at = (size_t)(rng_next() % length);
            buffer[at] ^= (uint8_t)(1 + (rng_next() % 255));
        }

        return length;
    }

    case 2: {
        size_t at = (size_t)(rng_next() % length);
        buffer[at] = (rng_next() & 1) ? 0x00 : 0xFF;
        return length;
    }

    case 3: {
        size_t at = (size_t)(rng_next() % length);
        size_t window = 1 + (size_t)(rng_next() % 8);
        if (window > length - at) {
            window = length - at;
        }

        for (size_t i = 0; i < window; i++) {
            buffer[at + i] = (uint8_t)rng_next();
        }

        return length;
    }

    default: {
        size_t at = (size_t)(rng_next() % length);
        size_t keep = (size_t)(rng_next() % (length + 1));
        if (keep > at) {
            memmove(buffer + at, buffer + keep, length - keep);
            return at + (length - keep);
        }

        return keep;
    }
    }
}

int
main(int argc, char *argv[])
{
    if (argc < 3) {
        fprintf(stderr, "usage: %s <iterations> <seed file>...\n", argv[0]);
        return 2;
    }

    const char *rng_seed = getenv("FUZZ_SEED");
    if (rng_seed != NULL && rng_seed[0] != '\0') {
        rng_state = (uint64_t)strtoull(rng_seed, NULL, 0) | 1ULL;
    }

    unsigned long iterations = strtoul(argv[1], NULL, 10);
    MenaiVMState *vs = menai_vm_state_alloc();
    if (vs == NULL) {
        fprintf(stderr, "cannot allocate a VM state\n");
        return 1;
    }

    unsigned long accepted = 0;
    unsigned long rejected = 0;
    unsigned long failures = 0;

    for (int i = 2; i < argc; i++) {
        size_t seed_length = 0;
        uint8_t *seed = read_file(argv[i], &seed_length);
        if (seed == NULL) {
            fprintf(stderr, "%s: cannot read\n", argv[i]);
            failures++;
            continue;
        }

        for (unsigned long iter = 0; iter < iterations; iter++) {
            size_t length = seed_length;
            uint8_t *buffer = (uint8_t *)malloc(seed_length + 16);
            if (buffer == NULL) {
                fprintf(stderr, "out of memory\n");
                return 1;
            }

            memcpy(buffer, seed, seed_length);
            length = mutate(buffer, length);

            MenaiArtifactError error;
            error.message[0] = '\0';
            MenaiCodeObject *code = NULL;

            if (menai_artifact_decode(vs, buffer, length, &code, &error) < 0) {
                rejected++;
                free(buffer);
                continue;
            }

            accepted++;

            MenaiValidationError verr;
            memset(&verr, 0, sizeof verr);
            (void)menai_validate(vs, code, &verr);

            int flags = (length >= 8 && (buffer[7] & 1) != 0) ? 1 : 0;

            uint8_t *again = NULL;
            size_t again_length = 0;
            if (menai_artifact_encode(vs, code, &again, &again_length, flags, &error) < 0) {
                fprintf(stderr, "%s: encode failed on an accepted mutation: %s\n", argv[i], error.message);
                failures++;
                menai_code_object_release(vs, code);
                free(buffer);
                continue;
            }

            MenaiCodeObject *restored = NULL;
            if (menai_artifact_decode(vs, again, again_length, &restored, &error) < 0) {
                fprintf(stderr, "%s: re-decode failed: %s\n", argv[i], error.message);
                failures++;
            } else {
                uint8_t *third = NULL;
                size_t third_length = 0;
                if (menai_artifact_encode(vs, restored, &third, &third_length, flags, &error) < 0) {
                    fprintf(stderr, "%s: re-encode failed: %s\n", argv[i], error.message);
                    failures++;
                } else if (third_length != again_length || memcmp(third, again, again_length) != 0) {
                    fprintf(stderr, "%s: encoding is not idempotent\n", argv[i]);
                    failures++;
                }

                free(third);
                menai_code_object_release(vs, restored);
            }

            free(again);
            menai_code_object_release(vs, code);
            free(buffer);
        }

        free(seed);
    }

    printf("accepted %lu, rejected %lu, failures %lu\n", accepted, rejected, failures);
    menai_vm_state_free(vs);
    return failures == 0 ? 0 : 1;
}
