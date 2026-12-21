/*
 * menai_vm_gc.c — targeted mark-and-sweep cycle collector for closures.
 *
 * Closures (MenaiFunction) are the only Menai value type that can form
 * reference cycles, via letrec capture slots.  This collector tracks all
 * live closures in a registry and runs a five-phase mark-and-sweep at the
 * end of each execute call and at VM teardown.
 *
 * Phase 1: Mark all closures reachable from roots.
 * Phase 2: Partition the registry into live (marked) and dead (unmarked).
 * Phase 3: Break internal edges — bare refcount decrements only.
 * Phase 4: Free dead closures — destruction only.
 * Phase 5: Free orphaned non-closure values — destruction only.
 *
 * The phases are strictly separated.  See AGENTS.md for invariants.
 */
#include <stdlib.h>
#include <stdint.h>
#include <assert.h>

#include "menai_vm_c.h"

/*
 * gc_mark_value — recursively trace from a value, marking all reachable
 * closures.  Containers cannot form cycles in Menai, so re-traversal
 * through shared containers is wasted work but harmless.  The gc_mark bit
 * on MenaiFunction terminates cycles among closures.
 */
static void
gc_mark_value(MenaiValue *val)
{
    if (val == NULL) {
        return;
    }

    if (menai_is_immediate(val)) {
        return;
    }

    MenaiPoolHeader *ph = menai_get_pool_header(val);
    switch (ph->ob_type) {
    case MENAITYPE_INTEGER:
    case MENAITYPE_FLOAT:
    case MENAITYPE_STRING:
    case MENAITYPE_DICT_ELEMENT:
    case MENAITYPE_SET_ELEMENT:
        /* Leaf types — cannot contain closures. */
        break;

    case MENAITYPE_FUNCTION: {
        MenaiFunction *fn = (MenaiFunction *)val;
        if (fn->gc_mark) {
            return;
        }

        fn->gc_mark = MENAI_GC_MARK_MARKED;
        for (ssize_t i = 0; i < fn->ncap; i++) {
            if (fn->captures[i] != NULL) {
                gc_mark_value(fn->captures[i]);
            }
        }

        break;
    }

    case MENAITYPE_LIST: {
        MenaiList *lst = (MenaiList *)val;
        while (lst != NULL && lst->head != NULL) {
            gc_mark_value(lst->head);
            lst = lst->tail;
        }

        break;
    }

    case MENAITYPE_DICT: {
        MenaiDict *d = (MenaiDict *)val;
        for (ssize_t i = 0; i < d->length; i++) {
            MenaiDictElement *elem = d->elements[i];
            if (elem != NULL) {
                gc_mark_value(elem->key);
                gc_mark_value(elem->value);
            }
        }

        break;
    }

    case MENAITYPE_SET: {
        MenaiSet *s = (MenaiSet *)val;
        for (ssize_t i = 0; i < s->length; i++) {
            MenaiSetElement *elem = s->elements[i];
            if (elem != NULL) {
                gc_mark_value(elem->value);
            }
        }

        break;
    }

    case MENAITYPE_STRUCT: {
        MenaiStruct *st = (MenaiStruct *)val;
        gc_mark_value((MenaiValue *)st->struct_type);
        for (int i = 0; i < st->nfields; i++) {
            gc_mark_value(st->items[i]);
        }

        break;
    }

    case MENAITYPE_STRUCTTYPE: {
        MenaiStructType *stt = (MenaiStructType *)val;
        gc_mark_value((MenaiValue *)stt->name);
        for (int i = 0; i < stt->nfields; i++) {
            gc_mark_value((MenaiValue *)stt->fields[i].name);
        }

        break;
    }

    case MENAITYPE_ENUM: {
        MenaiEnum *e = (MenaiEnum *)val;
        gc_mark_value((MenaiValue *)e->enum_type);
        break;
    }

    case MENAITYPE_ENUMTYPE: {
        MenaiEnumType *et = (MenaiEnumType *)val;
        gc_mark_value((MenaiValue *)et->name);
        for (int i = 0; i < et->nvariants; i++) {
            gc_mark_value((MenaiValue *)et->variants[i].name);
        }

        break;
    }

    case MENAITYPE_SYMBOL: {
        MenaiSymbol *sym = (MenaiSymbol *)val;
        gc_mark_value((MenaiValue *)sym->name);
        break;
    }

    case MENAITYPE_BYTES: {
        MenaiBytes *b = (MenaiBytes *)val;
        if (b->owner != NULL) {
            gc_mark_value((MenaiValue *)b->owner);
        }

        break;
    }

    case MENAITYPE_VECTOR: {
        MenaiVector *v = (MenaiVector *)val;
        if (v->owner != NULL) {
            gc_mark_value((MenaiValue *)v->owner);
        } else {
            for (ssize_t i = 0; i < v->length; i++) {
                gc_mark_value(v->data[i]);
            }
        }
        break;
    }

    default:
        assert(0);
    }
}

/*
 * _gc_is_dead — check if a MenaiValue * is a dead closure in the dead array.
 * Uses gc_mark == 2 as the "dead" marker (set in Phase 2 for dead closures).
 *
 * An immediate is never a closure, so it is never dead.
 */
static int
_gc_is_dead(MenaiValue *val)
{
    if (val == NULL) {
        return 0;
    }

    if (menai_is_immediate(val)) {
        return 0;
    }

    MenaiPoolHeader *ph = menai_get_pool_header(val);
    return ph->ob_type == MENAITYPE_FUNCTION && ((MenaiFunction *)val)->gc_mark == MENAI_GC_MARK_DEAD;
}

/*
 * _gc_detach_dead_from_list — NULL out elements of a list that are dead
 * closures, decrementing their refcounts.  This prevents the list's
 * finalizer from releasing already-freed closures when the list itself is
 * freed in Phase 5.  The bare decrement drops the reference the list held,
 * allowing the dead closure's refcnt to reach 0 for Phase 4.
 */
static void
_gc_detach_dead_from_list(MenaiList *lst)
{
    while (lst != NULL && lst->head != NULL) {
        MenaiValue *e = lst->head;
        if (_gc_is_dead(e)) {
            MenaiPoolHeader *ph = menai_get_pool_header(e);
            ph->ob_refcnt--;
            lst->head = NULL;
        }

        lst = lst->tail;
    }
}

/*
 * _gc_detach_dead_from_dict — NULL out keys/values of a dict that are dead
 * closures, decrementing their refcounts.
 */
static void
_gc_detach_dead_from_dict(MenaiDict *d)
{
    for (ssize_t i = 0; i < d->length; i++) {
        MenaiDictElement *elem = d->elements[i];
        if (elem == NULL) {
            continue;
        }

        MenaiValue *k = elem->key;
        if (_gc_is_dead(k)) {
            MenaiPoolHeader *ph = menai_get_pool_header(k);
            ph->ob_refcnt--;
            elem->key = NULL;
        }

        MenaiValue *v = elem->value;
        if (_gc_is_dead(v)) {
            MenaiPoolHeader *ph = menai_get_pool_header(v);
            ph->ob_refcnt--;
            elem->value = NULL;
        }
    }
}

/*
 * _gc_detach_dead_from_set — NULL out elements of a set that are dead
 * closures, decrementing their refcounts.
 */
static void
_gc_detach_dead_from_set(MenaiSet *s)
{
    for (ssize_t i = 0; i < s->length; i++) {
        MenaiSetElement *elem = s->elements[i];
        if (elem == NULL) {
            continue;
        }

        MenaiValue *v = elem->value;
        if (_gc_is_dead(v)) {
            MenaiPoolHeader *ph = menai_get_pool_header(v);
            ph->ob_refcnt--;
            elem->value = NULL;
        }
    }
}

/*
 * _gc_detach_dead_from_struct — NULL out fields of a struct that are dead
 * closures, decrementing their refcounts.
 */
static void
_gc_detach_dead_from_struct(MenaiStruct *st)
{
    for (int i = 0; i < st->nfields; i++) {
        MenaiValue *item = st->items[i];
        if (_gc_is_dead(item)) {
            MenaiPoolHeader *ph = menai_get_pool_header(item);
            ph->ob_refcnt--;
            st->items[i] = NULL;
        }
    }
}

/*
 * _gc_detach_dead_from_vector — NULL out elements of a vector that are dead
 * closures, decrementing their refcounts.
 */
static void
_gc_detach_dead_from_vector(MenaiVector *v)
{
    for (ssize_t i = 0; i < v->length; i++) {
        MenaiValue *item = v->data[i];
        if (_gc_is_dead(item)) {
            MenaiPoolHeader *ph = menai_get_pool_header(item);
            ph->ob_refcnt--;
            v->data[i] = NULL;
        }
    }
}

#ifdef MENAI_DEBUG_GC
/*
 * _gc_reg_count — count how many slots of the live register file point at val.
 *
 * Used by the MENAI_DEBUG_GC trace to detect a value being freed while a
 * register still references it.  A non-zero result at a Phase 4/5 free is a
 * use-after-free in the making: the register is a live root that the mark
 * phase failed to trace, or the value was placed in the register without a
 * retain.
 */
static int
_gc_reg_count(MenaiVMState *vs, MenaiValue *val)
{
    int count = 0;
    if (vs->regs != NULL) {
        for (size_t i = 0; i < vs->num_regs; i++) {
            if (vs->regs[i] == val) {
                count++;
            }
        }
    }

    return count;
}
#endif

/*
 * _gc_sweep — shared sweep logic for the closure cycle collector.
 *
 * Phases 2–5: partition, break edges, free dead closures, free orphans.
 * Called after the caller has completed Phase 1 (marking from appropriate
 * roots).
 */
static void
_gc_sweep(MenaiVMState *vs)
{
    /*
     * Phase 2 — Partition.
     *
     * Walk the registry.  Marked closures survive: clear their gc_mark bit
     * and compact them into the front of the registry.  Unmarked closures
     * go into a separate dead array and are tagged gc_mark = 2 so they can
     * be identified as dead by the orphan-detachment pass in Phase 3.
     */
    ssize_t live_count = 0;
    ssize_t dead_count = 0;

    MenaiFunction **dead = (MenaiFunction **)menai_pool_alloc(vs, (size_t)vs->_closure_registry_count * sizeof(MenaiFunction *));
    if (dead == NULL) {
        /* Bail — clear all marks and try next time. */
        for (ssize_t i = 0; i < vs->_closure_registry_count; i++) {
            vs->_closure_registry[i]->gc_mark = 0;
        }

        return;
    }

    for (ssize_t i = 0; i < vs->_closure_registry_count; i++) {
        MenaiFunction *fn = vs->_closure_registry[i];
        if (fn->gc_mark) {
            fn->gc_mark = 0;
            fn->registry_index = live_count;
            vs->_closure_registry[live_count++] = fn;
        } else {
            fn->gc_mark = MENAI_GC_MARK_DEAD;
            fn->registry_index = -1;
            dead[dead_count++] = fn;
        }
    }

    vs->_closure_registry_count = live_count;

    /*
     * Phase 3 — Break internal edges (arithmetic only).
     *
     * For each dead closure, decrement each capture's refcount with a bare
     * decrement and NULL the slot.  Nothing may be freed in this phase.
     *
     * Non-closure captures that reach refcnt == 0 are collected into the
     * orphans array for Phase 5.  They cannot be freed here because a
     * cascading finalizer (e.g. a list releasing its elements)
     * could free a dead closure that is still referenced by the dead array,
     * causing a use-after-free in Phase 4.
     */
    ssize_t orphan_count = 0;
    MenaiValue **orphans = NULL;
    if (dead_count > 0) {
        orphans = (MenaiValue **)menai_pool_alloc(vs, (size_t)dead_count * sizeof(MenaiValue *));
        /* If allocation fails, orphans are leaked — acceptable in OOM. */
    }

    for (ssize_t i = 0; i < dead_count; i++) {
        MenaiFunction *fn = dead[i];
        for (ssize_t j = 0; j < fn->ncap; j++) {
            MenaiValue *cap = fn->captures[j];
            if (cap) {
                if (menai_is_immediate(cap)) {
                    /*
                     * An immediate capture holds no reference, so there is no
                     * count to drop; clearing the slot is the whole job.
                     */
                    fn->captures[j] = NULL;
                    continue;
                }

                MenaiPoolHeader *ph = menai_get_pool_header(cap);
                ph->ob_refcnt--;
                fn->captures[j] = NULL;

                if (ph->ob_type != MENAITYPE_FUNCTION &&
                    ph->ob_refcnt == 0 && orphans != NULL) {
                    orphans[orphan_count++] = cap;
                }
            }
        }
    }

    /*
     * Phase 3b — Detach dead closures from orphaned containers.
     *
     * Orphaned containers (lists, dicts, sets, structs) may hold references
     * to dead closures.  When the container is freed in Phase 5, its
     * finalizer would release those elements — but the dead closures are
     * freed in Phase 4, causing a use-after-free.  To prevent this, NULL
     * out any elements that are dead closures (gc_mark == 2) and decrement
     * their refcounts with a bare decrement.  This drops the reference the
     * container held, allowing the dead closure's refcnt to reach 0 for
     * Phase 4.  Without this decrement, the dead closure would retain a
     * dangling refcnt > 0 and never be freed.
     */
    for (ssize_t i = 0; i < orphan_count; i++) {
        MenaiValue *v = orphans[i];
        MenaiPoolHeader *ph = menai_get_pool_header(v);
        switch (ph->ob_type) {
        case MENAITYPE_LIST:
            _gc_detach_dead_from_list((MenaiList *)v);
            break;

        case MENAITYPE_DICT:
            _gc_detach_dead_from_dict((MenaiDict *)v);
            break;

        case MENAITYPE_SET:
            _gc_detach_dead_from_set((MenaiSet *)v);
            break;

        case MENAITYPE_STRUCT:
            _gc_detach_dead_from_struct((MenaiStruct *)v);
            break;

        case MENAITYPE_VECTOR:
            _gc_detach_dead_from_vector((MenaiVector *)v);
            break;

        default:
            break;
        }
    }

    /*
     * Phase 4 — Free dead closures (destruction only).
     *
     * After Phase 3, a dead closure's refcount is zero only if every
     * reference came from other dead closures' capture slots.  A closure
     * with refcnt > 0 still has an external reference (e.g. from a code
     * object's constant pool, which is released after the GC runs).  Such
     * closures must not be freed — they are returned to the registry and
     * will be reclaimed when the external reference is released (or by a
     * future collection once the external reference is gone).
     *
     * For closures with refcnt == 0, call menai_value_free directly — do
     * not use menai_value_release, which would decrement again.  The
     * finalizer releases any captures that pointed at live values (those
     * edges were not broken in Phase 3 because the capture pointed outside
     * the dead set).  The _gc_in_progress flag prevents the finalizer from
     * touching the already-compacted registry.
     *
     * Clear gc_mark before freeing so the finalizer sees a clean state.
     */
    vs->_gc_in_progress = 1;

    for (ssize_t i = 0; i < dead_count; i++) {
        MenaiFunction *fn = dead[i];
        /*
         * A closure in the dead array may already have been destroyed when an
         * earlier entry's finalizer released a reference to it: a code
         * object's constant pool can hold a closure, and destroying that code
         * object releases it.  The freed closure is tagged so its own dead
         * entry is skipped rather than destroyed a second time.
         */
        if (fn->gc_mark == MENAI_GC_MARK_FREED) {
            continue;
        }

        fn->gc_mark = MENAI_GC_MARK_UNMARKED;
        MenaiPoolHeader *ph = menai_get_pool_header(fn);
        if (ph->ob_refcnt == 0) {
            MENAI_GC_LOG(
                "GC-P4 free closure %p refcnt=0 regs=%d registry_count=%zd\n",
                (void *)fn, _gc_reg_count(vs, (MenaiValue *)fn),
                vs->_closure_registry_count);
            menai_value_free(vs, (MenaiValue *)fn);
        } else {
            /*
             * External reference still exists — return to the registry.
             * This closure is not part of a pure cycle; it will be
             * reclaimed when the external reference is released.
             */
            MENAI_GC_LOG(
                "GC-P4 SURVIVOR closure %p refcnt=%u name=%s regs=%d\n",
                (void *)fn, (unsigned)ph->ob_refcnt,
                (fn->bytecode && fn->bytecode->name) ? fn->bytecode->name : "?",
                _gc_reg_count(vs, (MenaiValue *)fn));
            fn->registry_index = vs->_closure_registry_count;
            vs->_closure_registry[vs->_closure_registry_count++] = fn;
        }
    }

    /*
     * Phase 5 — Free orphaned non-closure values (destruction only).
     *
     * Non-closure values whose last reference was a dead closure capture
     * have refcnt == 0 after Phase 3 but were not freed there (to avoid
     * cascading frees that could corrupt the dead array).  Now that all
     * dead closures have been destroyed in Phase 4, it is safe to free all
     * orphans.  Container finalizers are safe because Phase 3b already
     * NULLed out dead closure elements, and no orphan can contain another
     * orphan: a value held by a container has refcnt > 0 (from the
     * container), so it would not have reached refcnt == 0 in Phase 3 and
     * would not be in the orphans array.
     */
    for (ssize_t i = 0; i < orphan_count; i++) {
        MENAI_GC_LOG(
            "GC-P5 free orphan %p regs=%d\n",
            (void *)orphans[i], _gc_reg_count(vs, orphans[i]));
        menai_value_free(vs, orphans[i]);
    }

    menai_pool_free(vs, orphans);
    vs->_gc_in_progress = 0;
    menai_pool_free(vs, dead);
}

/*
 * menai_closure_gc_collect — run the closure cycle collector at the end of
 * an execute call or at VM teardown.
 *
 * Phase 1: Mark all closures reachable from the execute result.
 * Phases 2–5: delegated to _gc_sweep.
 *
 * extra_root is the execute result (or NULL at teardown).
 */
void
menai_closure_gc_collect(MenaiVMState *vs, MenaiValue *extra_root)
{
    /*
     * Phase 1 — Mark from the execute result.
     */
    if (extra_root != NULL) {
        gc_mark_value(extra_root);
    }

    _gc_sweep(vs);
}

/*
 * menai_closure_gc_collect_during — run the collector mid-execution.
 *
 * Phase 1: Mark all closures reachable from the live registers.
 * Phases 2–5: delegated to _gc_sweep.
 *
 * vs->regs[0..vs->num_regs-1] are traced as roots.  Unused slots hold the
 * none singleton (a leaf type, skipped by the marker at negligible cost).
 */
void
menai_closure_gc_collect_during(MenaiVMState *vs)
{
    MENAI_GC_LOG(
        "GC-DURING enter registry_count=%zd threshold=%zd num_regs=%zu\n",
        vs->_closure_registry_count, vs->_gc_threshold, vs->num_regs);

    /*
     * Phase 1 — Mark from live registers.
     */
    if (vs->regs != NULL) {
        for (size_t i = 0; i < vs->num_regs; i++) {
            gc_mark_value(vs->regs[i]);
        }
    }

    _gc_sweep(vs);

    /*
     * Set the next threshold to double the current registry size, so the
     * collector runs at most every O(threshold) allocations.
     */
    vs->_gc_threshold = vs->_closure_registry_count * 2;
    if (vs->_gc_threshold < GC_THRESHOLD) {
        vs->_gc_threshold = GC_THRESHOLD;
    }
}

/*
 * menai_closure_registry_free — free the registry array itself.
 * Called from menai_vm_state_free after the final collection.
 */
void
menai_closure_registry_free(MenaiVMState *vs)
{
    vs->allocator.release(vs->allocator.context, vs->_closure_registry);
    vs->_closure_registry = NULL;
    vs->_closure_registry_count = 0;
    vs->_closure_registry_capacity = 0;
}
