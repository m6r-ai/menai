/*
 * menai_vm_state.c — MenaiVMState lifecycle management.
 *
 * menai_vm_state_alloc creates and initialises a fresh MenaiVMState.  The
 * integer cache and the empty list/dict/set/vector singletons are allocated
 * from this instance's pool so they participate in the same allocator
 * lifecycle as every other value.  None and the booleans are immediates, so
 * they have no per-instance state at all.
 *
 * menai_vm_state_free drains the pool free-lists and frees the struct itself.
 *
 * menai_vm_state_alloc_with takes the allocation vtable the host supplies
 * (ADR-0091 D6); menai_vm_state_alloc uses the C library's malloc, realloc
 * and free.
 */
#include <stdlib.h>
#include <string.h>

#include "menai_vm_c.h"

/*
 * menai_vm_strdup — copy a C string onto the state's allocator.
 *
 * A NULL text stays NULL.  The copy is the state's to own: the caller returns
 * it with menai_vm_mem_free.  It is here, not beside the interpreter, so that
 * the error path does not add a copy routine to the dispatch loop's
 * translation unit — the compiler inlines a routine this small into the one
 * huge function and costs the whole loop a few percent (AGENTS.md, the
 * dispatch-loop section).
 */
char *
menai_vm_strdup(MenaiVMState *vs, const char *text)
{
    if (text == NULL) {
        return NULL;
    }

    size_t length = menai_strlen(text) + 1;
    char *copy = (char *)menai_vm_mem_alloc(vs, length);
    if (copy != NULL) {
        memcpy(copy, text, length);
    }

    return copy;
}

static void *
default_allocate(void *context, size_t size)
{
    (void)context;
    return malloc(size);
}

static void *
default_resize(void *context, void *pointer, size_t size)
{
    (void)context;
    return realloc(pointer, size);
}

static void
default_release(void *context, void *pointer)
{
    (void)context;
    free(pointer);
}

MenaiVMState *
menai_vm_state_alloc_with(const MenaiAllocator *allocator)
{
    static const MenaiAllocator default_allocator = {
        default_allocate, default_resize, default_release, NULL,
    };

    if (allocator == NULL) {
        allocator = &default_allocator;
    }

    if (allocator->allocate == NULL || allocator->resize == NULL ||
            allocator->release == NULL) {
        return NULL;
    }

    MenaiVMState *vs = allocator->allocate(allocator->context, sizeof(MenaiVMState));
    if (vs == NULL) {
        return NULL;
    }

    memset(vs, 0, sizeof *vs);
    vs->allocator = *allocator;

    /*
     * Set the allocation budget before the first allocation, so that the
     * singleton values are accounted against it like any other value.
     */
    vs->_bytes_in_use = 0;
    vs->_byte_budget = MENAI_DEFAULT_BYTE_BUDGET;
    vs->_instruction_budget = UINT64_MAX;

#ifdef MENAI_DEBUG_LEAKS
    menai_leak_set_init(&vs->_leak_set);
#endif

    vs->empty_list = alloc_menai_list(vs);
    if (!vs->empty_list) {
        menai_vm_state_free(vs);
        return NULL;
    }

    vs->empty_dict = alloc_menai_dict(vs, 0);
    if (!vs->empty_dict) {
        menai_vm_state_free(vs);
        return NULL;
    }

    vs->empty_set = alloc_menai_set(vs, 0);
    if (!vs->empty_set) {
        menai_vm_state_free(vs);
        return NULL;
    }

    vs->empty_vector = alloc_menai_vector(vs, 0);
    if (!vs->empty_vector) {
        menai_vm_state_free(vs);
        return NULL;
    }

    vs->_gc_threshold = GC_THRESHOLD;

    return vs;
}

MenaiVMState *
menai_vm_state_alloc(void)
{
    return menai_vm_state_alloc_with(NULL);
}

void
menai_vm_state_free(MenaiVMState *vs)
{
    /*
     * Final collection — reclaim any remaining cyclic closures before
     * teardown so they are not misreported as leaks.  With the execute-time
     * collection working, this should find nothing.
     */
    menai_closure_gc_collect(vs, NULL);
    menai_closure_registry_free(vs);
    menai_enumtype_registry_free(vs);

    vs->allocator.release(vs->allocator.context, vs->_trace.instr_counts);
    vs->allocator.release(vs->allocator.context, vs->_trace.call_counts);

    if (vs->empty_vector) {
        menai_value_free(vs, (MenaiValue *)vs->empty_vector);
    }

    if (vs->empty_set) {
        menai_value_free(vs, (MenaiValue *)vs->empty_set);
    }

    if (vs->empty_dict) {
        menai_value_free(vs, (MenaiValue *)vs->empty_dict);
    }

    if (vs->empty_list) {
        menai_value_free(vs, (MenaiValue *)vs->empty_list);
    }

#ifdef MENAI_DEBUG_LEAKS
    menai_leak_set_report(vs);
    menai_leak_set_final(&vs->_leak_set);
#endif

    BucketEntry *pool_bucket = vs->pool;
    for (int bucket = 0; bucket < MENAI_POOL_NUM_BUCKETS; bucket++, pool_bucket++) {
        void *ptr = pool_bucket->head;
        while (ptr) {
            void *next = *(void **)ptr;
            /* ptr is the user-visible area; the raw block is behind the header */
            vs->allocator.release(vs->allocator.context, (char *)ptr - sizeof(MenaiPoolHeader));
            ptr = next;
        }
    }

    MenaiAllocator allocator = vs->allocator;
    allocator.release(allocator.context, vs);
}
