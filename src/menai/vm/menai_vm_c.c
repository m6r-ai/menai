/*
 * menai_vm_c.c — C implementation of the Menai VM execute loop.
 */
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <limits.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "menai_vm_c.h"

/*
 * Opcode values — generated from menai_bytecode.py Opcode enum.
 * Do not edit by hand; regenerate with: python -m tools.gen_opcode_defs
 */
#include "menai_vm_opcodes.h"

/*
 * Portable overflow-detecting arithmetic for the inline integer fast paths.
 *
 * The operands and the result are int64_t rather than long because the inline integer
 * payload is 61 bits wide on every target, while a C long is 32 bits on Windows.
 * Computing in long would narrow the operands, so a value the payload already
 * holds would be reported as overflowing.
 *
 * _menai_mul_overflow(a, b, &result) returns 1 if a*b overflows int64_t, 0 otherwise.
 * _menai_shl_overflow(a, shift, &result) returns 1 if a<<shift overflows int64_t.
 * The caller must ensure 0 <= shift < (int64_t)(sizeof(int64_t) * 8).
 *
 * Addition and subtraction of two inline integers need no equivalent.  Each operand is
 * within +/-2^60, so the result is within +/-2^61 and cannot overflow an
 * int64_t: those opcodes compute in the int64_t scratch and then build an inline integer,
 * boxing only the results that leave the inline integer range.
 */
#if defined(__GNUC__) || defined(__clang__)
#define _menai_mul_overflow(a, b, rp) __builtin_mul_overflow((a), (b), (rp))
#else
static inline int
_menai_mul_overflow(int64_t a, int64_t b, int64_t *r) {
    /*
     * Multiply with wrapping unsigned arithmetic, then verify the product by
     * dividing it back.  A double cannot do this check: the product of two
     * inline integers needs far more than a double's 53-bit mantissa, so an out-of-range
     * product rounds to a value that still compares inside the range.
     */
    *r = (int64_t)((uint64_t)a * (uint64_t)b);
    if (a == 0 || b == 0) {
        return 0;
    }

    /* These are the only two cases whose quotient is not representable. */
    if (a == -1) {
        return b == INT64_MIN;
    }

    if (b == -1) {
        return a == INT64_MIN;
    }

    return *r / a != b;
}

#endif

/*
 * Left-shift overflow detection is implemented portably rather than with a
 * compiler builtin: __builtin_shift_left_overflow is only available in recent
 * GCC and Clang, and the CI toolchain is not guaranteed to provide it.
 *
 * The caller guarantees 0 <= shift < bit width, so the shift itself is well
 * defined. Overflow is detected in two ways: bits shifted out of the top of
 * the unsigned bit pattern (which the shift-back check catches), and a change
 * of sign (which occurs when a non-zero value shifts into the sign bit).
 */
static inline int
_menai_shl_overflow(int64_t a, int64_t shift, int64_t *r) {
    uint64_t ua = (uint64_t)a;
    uint64_t ur = ua << shift;
    *r = (int64_t)ur;
    if ((ur >> shift) != ua) {
        return 1;
    }

    return a != 0 && ((a < 0) != (*r < 0));
}

/*
 * Limits
 */
#define MAX_FRAME_DEPTH 1024

/*
 * Cancellation check interval.
 */
#define CANCEL_CHECK_INTERVAL (1 << 20)

/*
 * Instruction encoding constants — must match menai_bytecode.py
 */
#define TAG_SHIFT 61
#define TAG_MASK 0x7u
#define OPCODE_SHIFT 48
#define DEST_SHIFT 36
#define SRC0_SHIFT 24
#define SRC1_SHIFT 12
#define FIELD_MASK 0xFFFu
#define OPCODE_MASK 0x1FFFu

/*
 * Profiling and tracing control — enable and extract.
 * These are always compiled in (not under MENAI_PROFILE) so the bridge
 * can call them regardless of build mode.  When profiling is not compiled
 * into the dispatch loop the counters simply stay at zero.
 *
 * Enabling resets both the opcode histogram and the trace arrays.  The trace
 * arrays are sized to the code tree by menai_vm_prepare_trace at the start of
 * each execute call; enabling only clears the enabled flag and the counters
 * that are already allocated.
 */
void
menai_vm_enable_profiling(MenaiVMState *vs)
{
    memset(&vs->_profile, 0, sizeof(MenaiProfileData));
    vs->_profile.enabled = 1;

    vs->_trace.enabled = 1;
}

void
menai_vm_get_profile_data(MenaiVMState *vs, uint64_t *out_counts, uint64_t *out_total_instr)
{
    memcpy(out_counts, vs->_profile.opcode_counts, sizeof(vs->_profile.opcode_counts));
    *out_total_instr = vs->_profile.total_instructions;
}

/*
 * menai_vm_prepare_trace — size and zero the trace arrays for a code tree.
 *
 * Called at the start of every execute call.  The arrays are reallocated only
 * when the tree size changes, and are zeroed on every call so that a trace
 * reflects a single execution.  Does nothing when tracing is disabled.
 *
 * Returns MENAI_OK, or MENAI_ERR_NOMEM on allocation failure.
 */
int
menai_vm_prepare_trace(MenaiVMState *vs, MenaiCodeObject *code)
{
    if (!vs->_trace.enabled) {
        return MENAI_OK;
    }

    size_t n_instr = 0;
    size_t n_code = 0;
    menai_code_object_count(code, &n_instr, &n_code);

    if (n_instr != vs->_trace.n_instr) {
        vs->allocator.release(vs->allocator.context, vs->_trace.instr_counts);
        vs->_trace.instr_counts = NULL;
        if (n_instr > 0) {
            vs->_trace.instr_counts = (uint64_t *)vs->allocator.allocate(
                vs->allocator.context, n_instr * sizeof(uint64_t));
            if (!vs->_trace.instr_counts) {
                vs->_trace.n_instr = 0;
                return MENAI_ERR_NOMEM;
            }
        }

        vs->_trace.n_instr = n_instr;
    }

    if (n_code != vs->_trace.n_code) {
        vs->allocator.release(vs->allocator.context, vs->_trace.call_counts);
        vs->_trace.call_counts = NULL;
        if (n_code > 0) {
            vs->_trace.call_counts = (uint64_t *)vs->allocator.allocate(
                vs->allocator.context, n_code * sizeof(uint64_t));
            if (!vs->_trace.call_counts) {
                vs->_trace.n_code = 0;
                return MENAI_ERR_NOMEM;
            }
        }

        vs->_trace.n_code = n_code;
    }

    if (n_instr > 0) {
        memset(vs->_trace.instr_counts, 0, n_instr * sizeof(uint64_t));
    }

    if (n_code > 0) {
        memset(vs->_trace.call_counts, 0, n_code * sizeof(uint64_t));
    }

    return MENAI_OK;
}

void
menai_vm_get_trace_data(MenaiVMState *vs, uint64_t **out_instr, size_t *out_n_instr, uint64_t **out_calls, size_t *out_n_code)
{
    *out_instr = vs->_trace.instr_counts;
    *out_n_instr = vs->_trace.n_instr;
    *out_calls = vs->_trace.call_counts;
    *out_n_code = vs->_trace.n_code;
}

/*
 * reserve_trace — make the trace arrays cover the ordinals a code object and
 * its descendants occupy, without clearing what has been counted.
 *
 * menai_vm_prepare_trace sizes the arrays from the root of a tree, the only
 * object whose walk covers the whole range.  menai_vm_call enters a code
 * object from inside its tree, so a host that enabled profiling after its last
 * execute — or that never executed this tree's root — would otherwise count
 * past the end of the array.  A code object's descendants are contiguous in
 * the walk order (ADR-0028), so the range the callee can touch runs from its
 * own ordinal for the length of its subtree.
 *
 * Returns MENAI_OK, or MENAI_ERR_NOMEM on allocation failure.
 */
static int
reserve_trace(MenaiVMState *vs, MenaiCodeObject *code)
{
    if (!vs->_trace.enabled) {
        return MENAI_OK;
    }

    size_t sub_instr = 0;
    size_t sub_code = 0;
    menai_code_object_count(code, &sub_instr, &sub_code);

    size_t need_instr = (size_t)code->instr_base + sub_instr;
    if (need_instr > vs->_trace.n_instr) {
        uint64_t *grown = (uint64_t *)vs->allocator.allocate(vs->allocator.context,
                                                            need_instr * sizeof(uint64_t));
        if (grown == NULL) {
            return MENAI_ERR_NOMEM;
        }

        if (vs->_trace.instr_counts != NULL) {
            memcpy(grown, vs->_trace.instr_counts, vs->_trace.n_instr * sizeof(uint64_t));
            vs->allocator.release(vs->allocator.context, vs->_trace.instr_counts);
        }

        memset(grown + vs->_trace.n_instr, 0,
               (need_instr - vs->_trace.n_instr) * sizeof(uint64_t));
        vs->_trace.instr_counts = grown;
        vs->_trace.n_instr = need_instr;
    }

    size_t need_code = (size_t)code->code_ordinal + sub_code;
    if (need_code > vs->_trace.n_code) {
        uint64_t *grown = (uint64_t *)vs->allocator.allocate(vs->allocator.context,
                                                            need_code * sizeof(uint64_t));
        if (grown == NULL) {
            return MENAI_ERR_NOMEM;
        }

        if (vs->_trace.call_counts != NULL) {
            memcpy(grown, vs->_trace.call_counts, vs->_trace.n_code * sizeof(uint64_t));
            vs->allocator.release(vs->allocator.context, vs->_trace.call_counts);
        }

        memset(grown + vs->_trace.n_code, 0,
               (need_code - vs->_trace.n_code) * sizeof(uint64_t));
        vs->_trace.call_counts = grown;
        vs->_trace.n_code = need_code;
    }

    return MENAI_OK;
}

/*
 * Integer accessors that span both representations.
 *
 * An integer is either an inline integer or a boxed MenaiInteger holding a
 * MenaiBigInt.  Callers that only look at inline integers (the fast paths) use
 * menai_integer_is_inline directly; everything below is for the general case, where
 * a value may be either form.
 */

/*
 * menai_integer_boxed — the boxed view of an integer known not to be an inline integer.
 *
 * A slow path that has already established that a value is not an inline integer needs the
 * MenaiInteger view to reach the bignum.  Naming the narrowing keeps the claim in
 * one place per handler rather than repeating a cast at every field access, and
 * mirrors how the type predicates treat the two representations as one type.
 */
static inline MenaiInteger *
menai_integer_boxed(MenaiValue *val)
{
    return (MenaiInteger *)val;
}

/*
 * menai_integer_is_big — the value is a bignum, which is the only boxed integer
 * form, so this is simply "not an inline integer" for a value already known to be an
 * integer.
 */
static inline int
menai_integer_is_big(MenaiValue *val)
{
    return !menai_integer_is_inline(val);
}

/*
 * menai_integer_to_menai_bigint — promote any integer to an owned MenaiBigInt.
 * Caller must free *out after use; *out must be initialised before calling.
 * Returns 0 on success, negative MENAI_ERR_* on failure.
 */
static inline int
menai_integer_to_menai_bigint(MenaiVMState *vs, MenaiValue *val, MenaiBigInt *out)
{
    if (menai_integer_is_inline(val)) {
        return menai_bigint_from_int64(vs, menai_inline_integer_value(val), out);
    }

    return menai_bigint_copy(vs, &menai_integer_boxed(val)->big, out);
}

/*
 * menai_integer_to_int64 — the value as an int64_t, whether inline or boxed.
 *
 * Returns 0 on success and MENAI_ERR_OVERFLOW if the value is a bignum too wide
 * for an int64_t.  The inline integer payload is exactly the width of an int64_t, so
 * an inline integer always succeeds.
 *
 * This is for an operand that carries a value, where a bignum is a legitimate
 * argument and must be decoded: SWITCH_INTEGER compares the scrutinee against a
 * jump table, RANGE counts between its bounds, FLOAT_LDEXP scales by its
 * exponent, and FUNCTION_ACCEPTS_P compares an arity.
 *
 * An operand that carries a size — an index, an offset, a slice bound, a radix,
 * a codepoint or a shift count — can never be satisfied by a bignum.  Those
 * opcodes use menai_integer_to_inline instead, which refuses one without
 * decoding it.
 */
static inline int
menai_integer_to_int64(MenaiValue *val, int64_t *out)
{
    if (menai_integer_is_inline(val)) {
        *out = menai_inline_integer_value(val);
        return 0;
    }

    return menai_bigint_to_int64(&menai_integer_boxed(val)->big, out);
}

/*
 * menai_integer_to_long — extract a C long.
 * Returns 0 on success, -1 on error (value too large for a C long).
 */
static inline int
menai_integer_to_long(MenaiValue *val, long *out)
{
    int64_t wide;
    if (menai_integer_to_int64(val, &wide) < 0) {
        return -1;
    }

    if (wide < (int64_t)LONG_MIN || wide > (int64_t)LONG_MAX) {
        return -1;
    }

    *out = (long)wide;
    return 0;
}

/*
 * menai_integer_to_long_long — extract a C long long.
 * Returns 0 on success, -1 on error (value too large for a C long long).
 */
static inline int
menai_integer_to_long_long(MenaiValue *val, long long *out)
{
    int64_t wide;
    if (menai_integer_to_int64(val, &wide) < 0) {
        return -1;
    }

    *out = (long long)wide;
    return 0;
}

/*
 * menai_integer_to_uint64 — extract a uint64_t.
 * Returns 0 on success, -1 on error (negative, or too large).
 */
static inline int
menai_integer_to_uint64(MenaiValue *val, uint64_t *out)
{
    /*
     * A bignum is used here rather than menai_integer_to_int64 because the
     * unsigned range reaches past INT64_MAX, and an unsigned 64-bit value above
     * that is stored as a bignum.
     */
    if (menai_integer_is_inline(val)) {
        int64_t wide = menai_inline_integer_value(val);
        if (wide < 0) {
            return -1;
        }

        *out = (uint64_t)wide;
        return 0;
    }

    return menai_bigint_to_uint64(&menai_integer_boxed(val)->big, out);
}

/*
 * menai_integer_to_inline — extract the value of an integer that must be inline,
 * treating a bignum as a failure.
 *
 * Returns 0 on success and MENAI_ERR_OVERFLOW for a bignum.  Every opcode that
 * takes a size uses this: an index, an offset, a slice bound, a field index, a
 * radix, a codepoint or a shift count.  A bignum can never satisfy one of those,
 * so refusing it outright loses no diagnosis that matters, and it keeps the
 * bignum decoding path out of the opcode body entirely.
 *
 * The one thing it can change is which out-of-range error a bigint operand is
 * named with: an opcode that distinguishes a negative size from an over-large
 * one reports its over-large error here, because the value never had a size to
 * be negative.  A caller for which that distinction is the whole point needs
 * menai_integer_to_int64 and its own range check instead.
 *
 * A value that is not an integer at all must never reach this: the guard
 * opcodes prove the operand's type first, so for the caller "not an inline integer" is
 * exactly "bignum".
 *
 * The destination is a ssize_t because that is what the surrounding length,
 * capability and offset arithmetic uses.  An inline integer payload is 61 bits and a
 * ssize_t is pointer-width; the two agree in width on every supported platform,
 * which menai_vm_c.h asserts at compile time.
 */
static inline int
menai_integer_to_inline(MenaiValue *val, ssize_t *out)
{
    if (MENAI_LIKELY(menai_integer_is_inline(val))) {
        *out = (ssize_t)menai_inline_integer_value(val);
        return 0;
    }

    return MENAI_ERR_OVERFLOW;
}

/*
 * menai_integer_is_zero and menai_integer_sign — the two questions the division,
 * modulo and exponentiation opcodes ask before choosing a path.
 */
static inline int
menai_integer_is_zero(MenaiValue *val)
{
    if (menai_integer_is_inline(val)) {
        return menai_inline_integer_value(val) == 0;
    }

    return ((MenaiInteger *)val)->big.sign == 0;
}

static inline int
menai_integer_sign(MenaiValue *val)
{
    if (menai_integer_is_inline(val)) {
        int64_t v = menai_inline_integer_value(val);
        return v < 0 ? -1 : (v > 0 ? 1 : 0);
    }

    return ((MenaiInteger *)val)->big.sign;
}

/*
 * Frame struct
 *
 * All fields are plain C.  code_obj is a retained MenaiCodeObject *; all
 * other pointers are borrowed from it and live as long as code_obj does.
 */
typedef struct {
    MenaiCodeObject *code_obj;       /* retained — owns all frame metadata */
    MenaiValue **constants_items;    /* borrowed from code_obj->constants */
    MenaiCodeObject **children;      /* borrowed from code_obj->children */
    ssize_t nchildren;               /* borrowed from code_obj->nchildren */
    uint64_t *instrs;                /* borrowed from code_obj->instrs */
    int local_count;
    int ip;
    int base;
    MenaiValue **frame_regs;
    int return_dest;
    int instr_base;                  /* global ordinal of this frame's instruction 0 */
    int code_ordinal;                /* this frame's code object ordinal */
} Frame;

/*
 * operand — resolve a source operand field to a MenaiValue *.
 *
 * When is_const is nonzero the field holds a constant-pool index and the value
 * is read from the frame's constant pool; otherwise the field holds a register
 * slot and the value is read from the register file.  The tag bit for source
 * position i is bit i of the instruction's tag, so the caller passes tag & 1
 * for src0, tag & 2 for src1, and tag & 4 for src2.
 *
 * A constant-pool value is owned by the code object, which outlives the frame,
 * so no retain or release is needed for a constant operand read.
 */
static inline MenaiValue *
operand(MenaiValue **constants_items, MenaiValue **frame_regs, int field, int is_const)
{
    if (is_const) {
        return constants_items[field];
    }

    return frame_regs[field];
}

/*
 * return_operand — resolve a return value and take an owned reference to it.
 *
 * The frame that is about to be popped cannot run again, so a value returned
 * from one of its registers is transferred: the slot is cleared and the
 * caller's destination slot takes over its reference.  Retaining instead would
 * leave the caller holding a second reference to a value that is otherwise
 * unreachable, and a value with two references can never be updated in place,
 * so a collection returned from a call would copy on its first update.
 *
 * A constant operand is different: the code object's constant pool owns its own
 * reference and outlives the frame, so the result needs one of its own.
 *
 * This mirrors OP_MOVE, and for the same reason.
 */
static inline MenaiValue *
return_operand(MenaiValue **constants_items, MenaiValue **frame_regs, int field, int is_const)
{
    if (is_const) {
        MenaiValue *value = constants_items[field];
        menai_value_retain(value);
        return value;
    }

    MenaiValue *value = frame_regs[field];
    frame_regs[field] = menai_none();
    return value;
}

/*
 * Initial number of registers to allocate.  The register file grows on
 * demand via realloc when more slots are needed.
 */
#define INITIAL_REG_CAPACITY 256

/*
 * ensure_reg_capacity — ensure the register file has at least needed_regs
 * slots, growing by doubling if necessary.
 *
 * The register file is a flat array of MenaiValue * pointers with no fixed
 * stride.  Each frame occupies a variable number of slots starting at
 * frame->base.  We start with INITIAL_REG_CAPACITY slots and double on demand.
 *
 * After reallocation, the base pointer may move, so every live frame's frame_regs
 * pointer (which is regs + base) must be refreshed.  The caller's regs local
 * variable is updated via the out parameter.
 *
 * Returns MENAI_OK on success (capacity already sufficient or grown), or a
 * MENAI_ERR_NOMEM on allocation failure.
 */
static int
ensure_reg_capacity(MenaiVMState *vs, size_t needed_regs, Frame *frames, int frame_depth)
{
    size_t new_num_regs = vs->num_regs;
    while (new_num_regs < needed_regs) {
        new_num_regs *= 2;
    }

    MenaiValue **new_regs = (MenaiValue **)menai_pool_alloc(vs, new_num_regs * sizeof(MenaiValue *));
    if (MENAI_UNLIKELY(!new_regs)) {
        return MENAI_ERR_NOMEM;
    }

    memcpy(new_regs, vs->regs, vs->num_regs * sizeof(MenaiValue *));
    menai_pool_free(vs, vs->regs);

    /* Initialise the newly allocated slots to menai_none. */
    for (size_t i = vs->num_regs; i < new_num_regs; i++) {
        new_regs[i] = menai_none();
    }

    vs->regs = new_regs;
    vs->num_regs = new_num_regs;

    /* Refresh frame_regs for all live frames — the base pointer may have moved. */
    for (int d = 1; d <= frame_depth; d++) {
        frames[d].frame_regs = new_regs + frames[d].base;
    }

    return MENAI_OK;
}

/*
 * call_setup — shared logic for CALL, APPLY, and top-level entry
 *
 * Sets up new_frame for a call to the code object co with arity arguments
 * already written into regs[callee_base .. callee_base+arity-1].
 * ncap/captures describe the closure environment (0/NULL for a top-level
 * code object that has no captures).
 *
 * Handles:
 *   - arity checking (fixed and variadic)
 *   - variadic rest-list packing
 *   - capture slot population
 *
 * On an arity mismatch, *out_expected receives the parameter count the callee
 * declared (the minimum, for a variadic callee) and *out_callee the callee's
 * name, so the caller can report which call was wrong.  Both are left untouched
 * on success.
 *
 * Returns MENAI_OK on success, or a MENAI_ERR_* code on error.
 */
static int
call_setup(MenaiVMState *vs, Frame *new_frame, MenaiCodeObject *co, MenaiValue **regs, int callee_base, int arity, int return_dest, ssize_t ncap, MenaiValue **captures, int *out_expected, const char **out_callee)
{
    int param_count = co->param_count;
    int is_variadic = co->is_variadic;

    if (is_variadic) {
        int min_arity = param_count - 1;
        if (MENAI_UNLIKELY(arity < min_arity)) {
            *out_expected = min_arity;
            *out_callee = co->name;
            return MENAI_ERR_ARITY_MISMATCH;
        }

        /* Pack excess args into a MenaiList for the rest parameter. */
        int rest_count = arity - min_arity;
        MenaiList *rest_list = menai_empty_list(vs);
        menai_value_retain((MenaiValue *)rest_list);

        for (int k = rest_count - 1; k >= 0; k--) {
            MenaiValue *elem = regs[callee_base + min_arity + k];
            MenaiList *cell = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!cell)) {
                menai_value_release(vs, (MenaiValue *)rest_list);
                return MENAI_ERR_NOMEM;
            }

            menai_value_retain(elem);
            cell->head = elem;
            cell->tail = rest_list;
            cell->length = rest_list->length + 1;
            rest_list = cell;
        }

        menai_value_release(vs, regs[callee_base + min_arity]);
        regs[callee_base + min_arity] = (MenaiValue *)rest_list;
    } else if (MENAI_UNLIKELY(arity != param_count)) {
        *out_expected = param_count;
        *out_callee = co->name;
        return MENAI_ERR_ARITY_MISMATCH;
    }

    /* Populate capture slots */
    MenaiValue **reg = &regs[callee_base + param_count];
    for (ssize_t i = 0; i < ncap; i++) {
        MenaiValue *cv = *captures++;
        menai_value_retain(cv);
        menai_value_release(vs, *reg);
        *reg++ = cv;
    }

    menai_code_object_retain(co);
    new_frame->code_obj = co;
    new_frame->constants_items = co->constants;
    new_frame->children = co->children;
    new_frame->nchildren = co->nchildren;
    new_frame->instrs = co->instrs;
    new_frame->local_count = co->local_count;
    new_frame->ip = 0;
    new_frame->base = callee_base;
    new_frame->frame_regs = regs + callee_base;
    new_frame->return_dest = return_dest;
    new_frame->instr_base = co->instr_base;
    new_frame->code_ordinal = co->code_ordinal;

    /*
     * Count the call against the callee.  call_setup is the single path taken
     * by CALL, TAIL_CALL, APPLY, and TAIL_APPLY, so counting here covers every
     * function call exactly once.  This also counts entry to the top-level
     * code object, which is a genuine call into it; the module therefore
     * reports one call.
     */
    if (vs->_profile.enabled) {
        vs->_trace.call_counts[co->code_ordinal]++;
    }

    return MENAI_OK;
}

/*
 * Internal execute — the dispatch loop, entered at frame depth 1.
 *
 * Returns the result value (new reference) or NULL on error.
 *
 * A program is entered with no arguments and no captures: entry_function is
 * NULL and the code object is the program.  A host call (menai_vm_call) enters
 * the same frame with the arguments the embedder supplied, bound as the callee
 * function's parameters.
 */
static MenaiValue *
execute_loop(MenaiVMState *vs, MenaiCodeObject *code, const MenaiValue *const *entry_args,
             size_t entry_nargs, MenaiFunction *entry_function)
{
    int vm_err = MENAI_OK;
    MenaiValue *vm_user_value = NULL;

    /*
     * Arity diagnostics.  Set at each arity error site so the bridge can name
     * the callee and report both counts.  -1 means "not an arity error".
     */
    int vm_arity_expected = -1;
    int vm_arity_actual = -1;
    const char *vm_arity_callee = NULL;

    /*
     * Type the failing operand check required, as a MENAI_OPT_* identifier.
     * Set beside the tag test in the opcode's case body, so the bridge can
     * name the type in the message; MENAI_OPT_UNRESTRICTED means the raise was
     * not an operand check.
     */
    int vm_expected_type = MENAI_OPT_UNRESTRICTED;

    /*
     * Clear any register dump left by a previous error.  The bridge consumes
     * and releases it after each error, but a run that errors and is never
     * translated (or a subsequent successful run) must not leave a stale
     * dump behind.
     */
    vs->error.frame_dump_count = 0;

    MenaiValue **regs = vs->regs;

    /* Frame stack — depth 0 is the sentinel. */
    Frame frames[MAX_FRAME_DEPTH + 1];
    frames[0] = (Frame){
        .code_obj = NULL,
        .constants_items = NULL,
        .instrs = NULL,
    };

    /*
     * Set up frame at depth 1 — emulate a call from frame 0 (the sentinel).
     *
     * A host call's arguments are borrowed from the embedder and retained into
     * the parameter slots the frame then owns, which is how every other
     * argument reaches a callee.  The arity was checked before entry, so the
     * only failure call_setup can report here is an allocation failure while
     * packing a variadic rest list; the teardown that releases the registers
     * is the caller's, so there is nothing to unwind before returning.
     */
    if (entry_function == NULL) {
        vm_err = call_setup(vs, &frames[1], code, regs, 0, 0, 0, 0, NULL, &vm_arity_expected, &vm_arity_callee);
        assert(vm_err == MENAI_OK);

    } else {
        for (size_t i = 0; i < entry_nargs; i++) {
            menai_value_retain((MenaiValue *)entry_args[i]);
            menai_value_release(vs, regs[i]);
            regs[i] = (MenaiValue *)entry_args[i];
        }

        vm_err = call_setup(vs, &frames[1], code, regs, 0, (int)entry_nargs, 0,
                            entry_function->ncap, entry_function->captures,
                            &vm_arity_expected, &vm_arity_callee);
        if (MENAI_UNLIKELY(vm_err != MENAI_OK)) {
            vs->error.code = vm_err;
            vs->error.opcode = 0;
            vs->error.ip = 0;
            vs->error.call_depth = 1;
            return NULL;
        }
    }

    int frame_depth = 1;
    Frame *frame = &frames[1];
    int cur_ip = 0;

    /*
     * Instruction counting serves the two things that watch a run's length: the
     * cancellation flag, polled every CANCEL_CHECK_INTERVAL instructions, and
     * the budget of menai_vm_execute_within (ADR-0082 D6), which fires before
     * the instruction after the one it names.  Both are events on the one
     * count: the budget's deadline is aligned onto a poll by starting
     * instr_count where it falls, and fires_left counts the polls until it is
     * reached, so the loop's per-instruction work is the cancellation poll's
     * own and a run without a budget is unchanged.
     */
    int instr_count = 0;
    uint64_t fires_left = 0;

    const uint64_t instruction_budget = vs->_instruction_budget;
    if (instruction_budget != UINT64_MAX) {
        uint64_t target = instruction_budget + 1;
        instr_count = (int)((CANCEL_CHECK_INTERVAL - (target % CANCEL_CHECK_INTERVAL))
                            % CANCEL_CHECK_INTERVAL);
        fires_left = (target + CANCEL_CHECK_INTERVAL - 1) / CANCEL_CHECK_INTERVAL;
    }

    /*
     * The instruction pointer lives in this local, not in frame->ip.  A frame
     * struct sits in the array below and is reachable through a pointer the
     * compiler cannot prove does not alias the register file, so `instrs[...]`
     * and `instrs[frame->ip++]` are a load and a store on the critical path of
     * every instruction.  The local is written back to the frame only at the
     * points that leave this instruction stream: a call, which suspends the
     * frame, and a return, which resumes its caller's.
     */
    int ip = frame->ip;
    MenaiValue **frame_regs = frame->frame_regs;
    MenaiValue **constants_items = frame->constants_items;
    uint64_t *instrs = frame->instrs;

    /*
     * Profiling is a property of the run, not of an instruction.  It is enabled
     * before execute_loop is entered and cannot change while it runs, but the
     * compiler cannot know that: every opcode body hands `vs` to a function
     * that may write it, so the flag would be reloaded from the VM state on
     * every instruction, from a cache line that holds none of the hot state,
     * since _profile sits behind its counter array.  Deciding once also
     * removes the address arithmetic the counters need from every iteration.
     *
     * menai_vm_enable_profiling sets the profile and trace flags together and
     * menai_vm_prepare_trace sizes both arrays, so one test governs both.  The
     * loop relied on that pairing before the pointers were hoisted.
     */
    const int profiling = vs->_profile.enabled;
    MenaiProfileData *prof = profiling ? &vs->_profile : NULL;
    MenaiTraceData *trace_data = profiling ? &vs->_trace : NULL;

    while (1) {
        /* Cancellation check */
        if ((++instr_count & (CANCEL_CHECK_INTERVAL - 1)) == 0) {
            instr_count = 0;

            if (MENAI_UNLIKELY(vs->_cancel_flag)) {
                vm_err = MENAI_ERR_CANCELLED;
                goto error;
            }

            if (fires_left != 0 && --fires_left == 0) {
                vm_err = MENAI_ERR_BUDGET_EXCEEDED;
                goto error;
            }
        }

        /* Fetch and decode instruction */
        cur_ip = ip;
        uint64_t word = instrs[ip++];
        int opcode = (int)((word >> OPCODE_SHIFT) & OPCODE_MASK);
        int dest = (int)((word >> DEST_SHIFT) & FIELD_MASK);
        int src0 = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
        int tag = (int)((word >> TAG_SHIFT) & TAG_MASK);

        /*
         * The opcode bounds every table the loop indexes, the profile's counters
         * among them, so it is checked before anything uses it as an index.  An
         * opcode's operand types are checked by its own case body, at the point
         * where it reads each operand, so a code object is memory-safe however
         * it was produced.  See ADR-0094.
         */
        if (MENAI_UNLIKELY(opcode < 0 || opcode >= MENAI_OPCODE_COUNT)) {
            vm_err = MENAI_ERR_UNIMPLEMENTED_OPCODE;
            goto error;
        }

        if (profiling) {
            prof->opcode_counts[opcode]++;
            prof->total_instructions++;

            /*
             * cur_ip is the index of the instruction just fetched, so
             * frame->instr_base + cur_ip is its global ordinal.  The trace
             * arrays are sized to the code tree by menai_vm_prepare_trace.
             */
            trace_data->instr_counts[frame->instr_base + cur_ip]++;
        }

        switch (opcode) {
        case OP_LOAD_NONE: {
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_none();
            break;
        }

        case OP_LOAD_TRUE: {
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_boolean_true();
            break;
        }

        case OP_LOAD_FALSE: {
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_boolean_false();
            break;
        }

        case OP_LOAD_EMPTY_LIST: {
            MenaiValue *val = (MenaiValue *)menai_empty_list(vs);
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LOAD_EMPTY_DICT: {
            MenaiValue *val = (MenaiValue *)vs->empty_dict;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LOAD_EMPTY_SET: {
            MenaiValue *val = (MenaiValue *)vs->empty_set;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LOAD_CONST: {
            MenaiValue *val = frame->constants_items[src0];
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_COPY: {
            MenaiValue *val = frame_regs[src0];
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_MOVE: {
            /*
             * Transfer: the source slot stops holding the value.  The emitter
             * only emits MOVE where src0 is the last use of its definition, so
             * the release cannot free a value anything still reads.  Clearing
             * to #none rather than NULL keeps the slot a legal operand and
             * makes the release, the register-file sweep and the teardown a
             * no-op: an immediate has no count.  See ADR-0076.
             *
             * Clearing the source before releasing the destination makes a
             * move onto its own slot a no-op, which is the shape the emitter
             * never produces: it skips a copy whose slots are equal.
             */
            MenaiValue *val = frame_regs[src0];
            frame_regs[src0] = menai_none();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_JUMP: {
            ip = src0;
            break;
        }

        case OP_JUMP_IF_FALSE: {
            MenaiValue *cond_value = frame_regs[src0];
            if (menai_is_false(cond_value)) {
                int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
                ip = src1;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(cond_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            break;
        }

        case OP_JUMP_IF_TRUE: {
            MenaiValue *cond_value = frame_regs[src0];
            if (menai_is_true(cond_value)) {
                int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
                ip = src1;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(cond_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            break;
        }

        case OP_SWITCH_INTEGER: {
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            const MenaiJumpTable *t = &frame->code_obj->jump_tables[src1];
            MenaiValue *scrutinee = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(scrutinee))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int64_t index;
            if (menai_integer_to_int64(scrutinee, &index) == 0) {
                long long target = (long long)index - t->min;
                if (target >= 0 && target < (long long)t->count) {
                    ip = t->targets[target];
                    break;
                }
            }

            ip = t->default_target;
            break;
        }

        case OP_SWITCH_ENUM: {
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            const MenaiJumpTable *t = &frame->code_obj->jump_tables[src1];
            MenaiValue *e_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(e_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *e = (MenaiEnum *)e_value;
            long long target = (long long)e->variant_index - t->min;

            if (target >= 0 && target < (long long)t->count) {
                ip = t->targets[target];
                break;
            }

            /*
             * A negative default target marks a switch compiled as exhaustive:
             * the arms cover every variant of the value's enum type, and the
             * compiler deleted the fall-through block because no index can
             * leave the table.  Reaching this point means that proof was wrong,
             * which is a compiler fault, so report it rather than jump.
             */
            if (t->default_target < 0) {
                vm_err = MENAI_ERR_EXHAUSTIVE_SWITCH;
                goto error;
            }

            ip = t->default_target;
            break;
        }

        case OP_RAISE_ERROR: {
            MenaiValue *val = operand(constants_items, frame_regs, src0, tag & 1);

            /*
             * Retain the value so it survives frame cleanup, and store it
             * in the error struct for the bridge to convert to a Python
             * MenaiValue.  The bridge releases it after conversion.
             */
            menai_value_retain(val);
            vm_err = MENAI_ERR_USER_ERROR;
            vm_user_value = val;
            goto error;
        }

        case OP_RETURN: {
            MenaiValue *retval = return_operand(constants_items, frame_regs, src0, tag & 1);

            int saved_return_dest = frame->return_dest;
            menai_code_object_release(vs, frame->code_obj);
            frame->code_obj = NULL;

            frame--;
            if (--frame_depth == 0) {
                /* Top-level return — exit the loop. */
                return retval;
            }

            /* Store result into caller's register window. */
            menai_value_release(vs, regs[frame->base + saved_return_dest]);
            regs[frame->base + saved_return_dest] = retval;

            ip = frame->ip;
            frame_regs = frame->frame_regs;
            constants_items = frame->constants_items;
            instrs = frame->instrs;
            break;
        }

        case OP_RETURN_IF_FALSE: {
            MenaiValue *cond_value = frame_regs[src0];
            if (menai_is_false(cond_value)) {
                int val_reg = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
                MenaiValue *retval = return_operand(constants_items, frame_regs, val_reg, tag & 2);

                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;

                frame--;
                if (--frame_depth == 0) {
                    /* Top-level return — exit the loop. */
                    return retval;
                }

                /* Store result into caller's register window. */
                menai_value_release(vs, regs[frame->base + saved_return_dest]);
                regs[frame->base + saved_return_dest] = retval;

                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(cond_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            break;
        }

        case OP_RETURN_IF_TRUE: {
            MenaiValue *cond_value = frame_regs[src0];
            if (menai_is_true(cond_value)) {
                int val_reg = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
                MenaiValue *retval = return_operand(constants_items, frame_regs, val_reg, tag & 2);

                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;

                frame--;
                if (--frame_depth == 0) {
                    /* Top-level return — exit the loop. */
                    return retval;
                }

                /* Store result into caller's register window. */
                menai_value_release(vs, regs[frame->base + saved_return_dest]);
                regs[frame->base + saved_return_dest] = retval;

                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(cond_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            break;
        }

        case OP_CALL: {
            MenaiValue *raw = operand(constants_items, frame_regs, src0, tag & 1);
            int arity = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            int callee_base = frame->base + frame->local_count;

            if (IS_MENAI_FUNCTION(raw)) {
                if (MENAI_UNLIKELY(frame_depth >= MAX_FRAME_DEPTH)) {
                    vm_err = MENAI_ERR_CALL_DEPTH_EXCEEDED;
                    goto error;
                }

                MenaiFunction *fraw = (MenaiFunction *)raw;
                MenaiCodeObject *callee_co = fraw->bytecode;
                size_t needed_regs = (size_t)callee_base + callee_co->local_count + callee_co->outgoing_arg_slots;
                if (needed_regs > vs->num_regs) {
                    vm_err = ensure_reg_capacity(vs, needed_regs, frames, frame_depth);
                    if (MENAI_UNLIKELY(vm_err < 0)) {
                        goto error;
                    }

                    regs = vs->regs;
                }

                /*
                 * The caller is suspended here, so its position has to reach its
                 * frame: this is the point a return to it resumes at.
                 */
                frame->ip = ip;
                frame_depth++;
                frame++;
                vm_err = call_setup(vs, frame, callee_co, regs, callee_base, arity, dest, fraw->ncap, fraw->captures, &vm_arity_expected, &vm_arity_callee);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    vm_arity_actual = arity;
                    frame--;
                    frame_depth--;
                    goto error;
                }

                /* call_setup will have changed our frame registers so update them. */
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_STRUCTTYPE(raw)) {
                /* Struct constructor call */
                MenaiStructType *sraw = (MenaiStructType *)raw;
                int n_fields = sraw->nfields;
                if (MENAI_UNLIKELY(arity != (int)n_fields)) {
                    vm_err = MENAI_ERR_STRUCT_ARITY_MISMATCH;
                    vm_arity_expected = (int)n_fields;
                    vm_arity_actual = arity;
                    goto error;
                }

                MenaiStruct *instance = alloc_menai_struct(vs, sraw, n_fields);
                if (MENAI_UNLIKELY(!instance)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                /*
                 * The staged arguments are handed to the instance, so the
                 * outgoing slots are cleared.  The call consumed them and no
                 * frame is going to be pushed over them.
                 */
                for (int i = 0; i < n_fields; i++) {
                    instance->items[i] = regs[callee_base + i];
                    regs[callee_base + i] = menai_none();
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)instance;
                break;
            }

            if (IS_MENAI_ENUMTYPE(raw)) {
                /*
                 * Enum constructor call: the single argument is a quoted variant
                 * name (a MenaiSymbol).  Resolve it to the variant's dense index
                 * via the enumtype's name-to-index table and allocate the value.
                 */
                MenaiEnumType *eraw = (MenaiEnumType *)raw;
                if (MENAI_UNLIKELY(arity != 1)) {
                    vm_err = MENAI_ERR_ARITY_MISMATCH;
                    vm_arity_expected = 1;
                    vm_arity_actual = arity;
                    goto error;
                }

                MenaiValue *arg = regs[callee_base];
                if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(arg))) {
                    vm_err = MENAI_ERR_NOT_SYMBOL;
                    goto error;
                }

                MenaiString *variant_name = ((MenaiSymbol *)arg)->name;
                ssize_t variant_index = menai_ht_lookup(&eraw->variant_ht, (MenaiValue *)variant_name,
                                                        menai_string_hash(variant_name));
                if (MENAI_UNLIKELY(variant_index < 0)) {
                    vm_err = MENAI_ERR_ENUM_VARIANT_NOT_FOUND;
                    goto error;
                }

                MenaiEnum *instance = alloc_menai_enum(vs, eraw, (int)variant_index);
                if (MENAI_UNLIKELY(!instance)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)instance;
                break;
            }

            vm_err = MENAI_ERR_NOT_CALLABLE;
            goto error;
        }

        case OP_TAIL_CALL: {
            MenaiValue *raw = operand(constants_items, frame_regs, src0, tag & 1);
            int n_args = (int)((word >> SRC1_SHIFT) & FIELD_MASK);

            int local_count = frame->local_count;

            if (IS_MENAI_FUNCTION(raw)) {
                /*
                 * Take an owned reference before the arg-moving loop.
                 * The loop may overwrite regs[base+src0] if src0 < n_args,
                 * which would decrement raw's refcount to zero and free it.
                 */
                menai_value_retain(raw);

                /*
                 * Move outgoing args down to base+0..n_args-1 in place.
                 *
                 * The outgoing zone dies with the frame this opcode replaces,
                 * so the argument is transferred rather than copied: the slot
                 * it came from is cleared and the callee's parameter slot takes
                 * over its reference.  Retaining instead would leave the
                 * parameter holding a second reference, and a value with two
                 * references cannot be updated in place, which is what a
                 * collection accumulator needs to stay linear.
                 *
                 * A function with no locals stages its arguments at slot 0, so
                 * arg_slot and i name the same slot and the value is already
                 * where the callee wants it.  Releasing it there would free the
                 * value about to be stored, so the pair is skipped, exactly as
                 * the emitter skips a copy whose slots are equal.
                 */
                for (int i = 0; i < n_args; i++) {
                    int arg_slot = local_count + i;
                    if (arg_slot == i) {
                        continue;
                    }

                    MenaiValue *v = frame_regs[arg_slot];
                    frame_regs[arg_slot] = menai_none();
                    menai_value_release(vs, frame_regs[i]);
                    frame_regs[i] = v;
                }

                /* Reuse current frame — release old code_obj and instructions. */
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;

                int saved_return_dest = frame->return_dest;
                MenaiFunction *fraw = (MenaiFunction *)raw;
                MenaiCodeObject *callee_co = fraw->bytecode;
                size_t needed_regs = (size_t)frame->base + callee_co->local_count + callee_co->outgoing_arg_slots;
                if (needed_regs > vs->num_regs) {
                    vm_err = ensure_reg_capacity(vs, needed_regs, frames, frame_depth);
                    if (MENAI_UNLIKELY(vm_err < 0)) {
                        menai_value_release(vs, raw);
                        goto error;
                    }

                    regs = vs->regs;
                }

                vm_err = call_setup(vs, frame, callee_co, regs, frame->base, n_args, saved_return_dest, fraw->ncap, fraw->captures, &vm_arity_expected, &vm_arity_callee);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    vm_arity_actual = n_args;
                    menai_value_release(vs, raw);
                    goto error;
                }

                menai_value_release(vs, raw);
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_STRUCTTYPE(raw)) {
                MenaiStructType *sraw = (MenaiStructType *)raw;
                int n_fields = sraw->nfields;
                if (MENAI_UNLIKELY(n_args != (int)n_fields)) {
                    vm_err = MENAI_ERR_STRUCT_ARITY_MISMATCH;
                    vm_arity_expected = (int)n_fields;
                    vm_arity_actual = n_args;
                    goto error;
                }

                MenaiStruct *retval = alloc_menai_struct(vs, sraw, n_fields);
                if (MENAI_UNLIKELY(!retval)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                /*
                 * The staged arguments are handed to the instance.  This frame
                 * is being replaced, so its outgoing slots die with it.
                 */
                for (int i = 0; i < n_fields; i++) {
                    retval->items[i] = frame_regs[local_count + i];
                    frame_regs[local_count + i] = menai_none();
                }

                /* Tail-return the struct: pop frame and deliver to caller. */
                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;
                if (--frame_depth == 0) {
                    return (MenaiValue *)retval;
                }

                Frame *caller = &frames[frame_depth];
                menai_value_release(vs, regs[caller->base + saved_return_dest]);
                regs[caller->base + saved_return_dest] = (MenaiValue *)retval;
                frame = caller;
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_ENUMTYPE(raw)) {
                /*
                 * Enum constructor call in tail position: the single argument is
                 * a quoted variant name (a MenaiSymbol).  Resolve it to the
                 * variant's dense index and tail-return the value.
                 */
                MenaiEnumType *eraw = (MenaiEnumType *)raw;
                if (MENAI_UNLIKELY(n_args != 1)) {
                    vm_err = MENAI_ERR_ARITY_MISMATCH;
                    vm_arity_expected = 1;
                    vm_arity_actual = n_args;
                    goto error;
                }

                MenaiValue *arg = frame_regs[local_count];
                if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(arg))) {
                    vm_err = MENAI_ERR_NOT_SYMBOL;
                    goto error;
                }

                MenaiString *variant_name = ((MenaiSymbol *)arg)->name;
                ssize_t variant_index = menai_ht_lookup(&eraw->variant_ht, (MenaiValue *)variant_name,
                                                        menai_string_hash(variant_name));
                if (MENAI_UNLIKELY(variant_index < 0)) {
                    vm_err = MENAI_ERR_ENUM_VARIANT_NOT_FOUND;
                    goto error;
                }

                MenaiEnum *retval = alloc_menai_enum(vs, eraw, (int)variant_index);
                if (MENAI_UNLIKELY(!retval)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;
                if (--frame_depth == 0) {
                    return (MenaiValue *)retval;
                }

                Frame *caller = &frames[frame_depth];
                menai_value_release(vs, regs[caller->base + saved_return_dest]);
                regs[caller->base + saved_return_dest] = (MenaiValue *)retval;
                frame = caller;
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            vm_err = MENAI_ERR_NOT_CALLABLE;
            goto error;
        }

        case OP_APPLY: {
            /*
             * APPLY dest, src0, src1:
             * src0 = function register, src1 = arg_list register.
             * Scatters the list into the callee's register window and pushes a frame.
             */
            MenaiValue *raw_func = frame_regs[src0];
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *raw_args = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(raw_args))) {
                vm_err = MENAI_ERR_APPLY_SECOND_NOT_LIST;
                goto error;
            }

            MenaiList *list = (MenaiList *)raw_args;
            int arity = (int)list->length;

            /*
             * Collect cons-cell elements into a scratch array.  The array is
             * sized by the argument count, which a Menai program controls, so
             * it must come from the heap: a stack allocation of an unbounded
             * size would run off the end of the C stack and fault rather than
             * reporting an error.
             */
            MenaiValue **apply_elems = (MenaiValue **)menai_pool_alloc(vs, (size_t)arity * sizeof(MenaiValue *));
            if (MENAI_UNLIKELY(!apply_elems)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *cur = list;
            for (int i = 0; i < arity; i++) {
                apply_elems[i] = cur->head;
                cur = cur->tail;
            }

            if (IS_MENAI_FUNCTION(raw_func)) {
                if (MENAI_UNLIKELY(frame_depth >= MAX_FRAME_DEPTH)) {
                    vm_err = MENAI_ERR_CALL_DEPTH_EXCEEDED;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                int callee_base = frame->base + frame->local_count;
                MenaiFunction *fraw = (MenaiFunction *)raw_func;
                MenaiCodeObject *callee_co = fraw->bytecode;
                size_t needed_regs = (size_t)callee_base + callee_co->local_count + callee_co->outgoing_arg_slots;

                /*
                 * APPLY scatters `arity` arguments into the callee window at
                 * callee_base, so the register file must have room for
                 * callee_base + arity slots regardless of the callee's own
                 * local_count.  The callee's local_count only covers its
                 * internal slots, not the incoming argument slots, and for a
                 * variadic callee the incoming count is not known statically.
                 */
                if ((size_t)(callee_base + arity) > needed_regs) {
                    needed_regs = (size_t)(callee_base + arity);
                }

                if (needed_regs > vs->num_regs) {
                    vm_err = ensure_reg_capacity(vs, needed_regs, frames, frame_depth);
                    if (MENAI_UNLIKELY(vm_err < 0)) {
                        menai_pool_free(vs, apply_elems);
                        goto error;
                    }

                    regs = vs->regs;
                    frame_regs = frame->frame_regs;
                }

                /* Scatter list elements into the callee window */
                for (int i = 0; i < arity; i++) {
                    MenaiValue *val = apply_elems[i];
                    menai_value_retain(val);
                    menai_value_release(vs, regs[callee_base + i]);
                    regs[callee_base + i] = val;
                }

                menai_pool_free(vs, apply_elems);

                frame->ip = ip;
                frame_depth++;
                frame++;
                vm_err = call_setup(vs, frame, callee_co, regs, callee_base, arity, dest, fraw->ncap, fraw->captures, &vm_arity_expected, &vm_arity_callee);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    vm_arity_actual = arity;
                    frame--;
                    frame_depth--;
                    goto error;
                }

                /* call_setup will have changed our frame registers so update them. */
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_STRUCTTYPE(raw_func)) {
                MenaiStructType *sraw_func = (MenaiStructType *)raw_func;
                int n_fields = sraw_func->nfields;
                if (MENAI_UNLIKELY(arity != (int)n_fields)) {
                    vm_err = MENAI_ERR_STRUCT_ARITY_MISMATCH;
                    vm_arity_expected = (int)n_fields;
                    vm_arity_actual = arity;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                /*
                 * apply_elems borrows from the argument list's cells, which go
                 * on owning what they hold, so the instance needs a reference
                 * of its own for each field.  This is the one place a struct is
                 * built from borrowed arguments: everywhere else the caller is
                 * handing over a staged value.
                 */
                MenaiStruct *instance = alloc_menai_struct(vs, sraw_func, n_fields);
                if (MENAI_UNLIKELY(!instance)) {
                    vm_err = MENAI_ERR_NOMEM;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                for (int i = 0; i < n_fields; i++) {
                    menai_value_retain(apply_elems[i]);
                    instance->items[i] = apply_elems[i];
                }

                menai_pool_free(vs, apply_elems);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)instance;
                break;
            }

            if (IS_MENAI_ENUMTYPE(raw_func)) {
                /*
                 * Enum constructor applied to an argument list whose single
                 * element is a quoted variant name (a MenaiSymbol).
                 */
                MenaiEnumType *eraw_func = (MenaiEnumType *)raw_func;
                if (MENAI_UNLIKELY(arity != 1)) {
                    vm_err = MENAI_ERR_ARITY_MISMATCH;
                    vm_arity_expected = 1;
                    vm_arity_actual = arity;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiValue *arg = apply_elems[0];
                if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(arg))) {
                    vm_err = MENAI_ERR_NOT_SYMBOL;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiString *variant_name = ((MenaiSymbol *)arg)->name;
                ssize_t variant_index = menai_ht_lookup(&eraw_func->variant_ht, (MenaiValue *)variant_name,
                                                        menai_string_hash(variant_name));
                if (MENAI_UNLIKELY(variant_index < 0)) {
                    vm_err = MENAI_ERR_ENUM_VARIANT_NOT_FOUND;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiEnum *instance = alloc_menai_enum(vs, eraw_func, (int)variant_index);
                if (MENAI_UNLIKELY(!instance)) {
                    vm_err = MENAI_ERR_NOMEM;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                menai_pool_free(vs, apply_elems);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)instance;
                break;
            }

            vm_err = MENAI_ERR_APPLY_FIRST_NOT_FUNCTION;
            menai_pool_free(vs, apply_elems);
            goto error;
        }

        case OP_TAIL_APPLY: {
            /*
             * TAIL_APPLY src0, src1:
             * src0 = function register, src1 = arg_list register.
             * Reuses current frame (tail position).
             */
            MenaiValue *raw_func = frame_regs[src0];
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *raw_args = frame_regs[src1];

            if (MENAI_UNLIKELY(!IS_MENAI_LIST(raw_args))) {
                vm_err = MENAI_ERR_APPLY_SECOND_NOT_LIST;
                goto error;
            }

            MenaiList *list = (MenaiList *)raw_args;
            int arity = (int)list->length;

            /*
             * Collect cons-cell elements into a scratch array.  The array is
             * sized by the argument count, which a Menai program controls, so
             * it must come from the heap: a stack allocation of an unbounded
             * size would run off the end of the C stack and fault rather than
             * reporting an error.
             */
            MenaiValue **apply_elems = (MenaiValue **)menai_pool_alloc(vs, (size_t)arity * sizeof(MenaiValue *));
            if (MENAI_UNLIKELY(!apply_elems)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *cur = list;
            for (int i = 0; i < arity; i++) {
                apply_elems[i] = cur->head;
                cur = cur->tail;
            }

            if (IS_MENAI_FUNCTION(raw_func)) {
                /* Own raw_func before the scatter loop which may overwrite its slot. */
                menai_value_retain(raw_func);

                /*
                 * TAIL_APPLY scatters `arity` arguments into the current frame
                 * window at frame->base, so the register file must have room for
                 * frame->base + arity slots before the scatter runs.  The
                 * callee's own local_count only covers its internal slots, not
                 * the incoming argument slots, and for a variadic callee the
                 * incoming count is not known statically.
                 */
                MenaiFunction *fraw = (MenaiFunction *)raw_func;
                MenaiCodeObject *callee_co = fraw->bytecode;
                size_t needed_regs = (size_t)frame->base + callee_co->local_count + callee_co->outgoing_arg_slots;
                if ((size_t)(frame->base + arity) > needed_regs) {
                    needed_regs = (size_t)(frame->base + arity);
                }

                if (needed_regs > vs->num_regs) {
                    vm_err = ensure_reg_capacity(vs, needed_regs, frames, frame_depth);
                    if (MENAI_UNLIKELY(vm_err < 0)) {
                        menai_value_release(vs, raw_func);
                        menai_pool_free(vs, apply_elems);
                        goto error;
                    }

                    regs = vs->regs;
                    frame_regs = frame->frame_regs;
                }

                /*
                 * Scatter args into base+0..arity-1 (reusing current frame's
                 * base).  Retain every argument before releasing any slot, so
                 * that releasing the arg-list slot cannot free the cells whose
                 * heads are still referenced by apply_elems.  The register file
                 * has already been grown to cover frame->base + arity, so every
                 * slot released here is a valid, initialised slot.
                 */
                for (int i = 0; i < arity; i++) {
                    menai_value_retain(apply_elems[i]);
                }
                for (int i = 0; i < arity; i++) {
                    menai_value_release(vs, frame_regs[i]);
                }
                for (int i = 0; i < arity; i++) {
                    frame_regs[i] = apply_elems[i];
                }

                /* Release old code_obj and instructions, reuse frame. */
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;

                int saved_return_dest = frame->return_dest;
                vm_err = call_setup(vs, frame, callee_co, regs, frame->base, arity, saved_return_dest, fraw->ncap, fraw->captures, &vm_arity_expected, &vm_arity_callee);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    vm_arity_actual = arity;
                    menai_value_release(vs, raw_func);
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                menai_value_release(vs, raw_func);
                menai_pool_free(vs, apply_elems);
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_STRUCTTYPE(raw_func)) {
                MenaiStructType *sraw_func = (MenaiStructType *)raw_func;
                int n_fields = sraw_func->nfields;
                if (MENAI_UNLIKELY(arity != (int)n_fields)) {
                    vm_err = MENAI_ERR_STRUCT_ARITY_MISMATCH;
                    vm_arity_expected = (int)n_fields;
                    vm_arity_actual = arity;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                /*
                 * As in OP_APPLY: apply_elems borrows from the argument list,
                 * so the instance needs a reference of its own per field.
                 */
                MenaiStruct *retval = alloc_menai_struct(vs, sraw_func, n_fields);
                if (MENAI_UNLIKELY(!retval)) {
                    vm_err = MENAI_ERR_NOMEM;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                for (int i = 0; i < n_fields; i++) {
                    menai_value_retain(apply_elems[i]);
                    retval->items[i] = apply_elems[i];
                }

                menai_pool_free(vs, apply_elems);
                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;
                if (--frame_depth == 0) {
                    return (MenaiValue *)retval;
                }

                Frame *caller = &frames[frame_depth];
                menai_value_release(vs, regs[caller->base + saved_return_dest]);
                regs[caller->base + saved_return_dest] = (MenaiValue *)retval;
                frame = caller;
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            if (IS_MENAI_ENUMTYPE(raw_func)) {
                /*
                 * Enum constructor applied in tail position to an argument list
                 * whose single element is a quoted variant name (a MenaiSymbol).
                 */
                MenaiEnumType *eraw_func = (MenaiEnumType *)raw_func;
                if (MENAI_UNLIKELY(arity != 1)) {
                    vm_err = MENAI_ERR_ARITY_MISMATCH;
                    vm_arity_expected = 1;
                    vm_arity_actual = arity;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiValue *arg = apply_elems[0];
                if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(arg))) {
                    vm_err = MENAI_ERR_NOT_SYMBOL;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiString *variant_name = ((MenaiSymbol *)arg)->name;
                ssize_t variant_index = menai_ht_lookup(&eraw_func->variant_ht, (MenaiValue *)variant_name,
                                                        menai_string_hash(variant_name));
                if (MENAI_UNLIKELY(variant_index < 0)) {
                    vm_err = MENAI_ERR_ENUM_VARIANT_NOT_FOUND;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                MenaiEnum *retval = alloc_menai_enum(vs, eraw_func, (int)variant_index);
                if (MENAI_UNLIKELY(!retval)) {
                    vm_err = MENAI_ERR_NOMEM;
                    menai_pool_free(vs, apply_elems);
                    goto error;
                }

                menai_pool_free(vs, apply_elems);
                int saved_return_dest = frame->return_dest;
                menai_code_object_release(vs, frame->code_obj);
                frame->code_obj = NULL;
                if (--frame_depth == 0) {
                    return (MenaiValue *)retval;
                }

                Frame *caller = &frames[frame_depth];
                menai_value_release(vs, regs[caller->base + saved_return_dest]);
                regs[caller->base + saved_return_dest] = (MenaiValue *)retval;
                frame = caller;
                ip = frame->ip;
                frame_regs = frame->frame_regs;
                constants_items = frame->constants_items;
                instrs = frame->instrs;
                break;
            }

            vm_err = MENAI_ERR_APPLY_FIRST_NOT_FUNCTION;
            menai_pool_free(vs, apply_elems);
            goto error;
        }

        case OP_NONE_P: {
            MenaiValue *bool_val = IS_MENAI_NONE(frame_regs[src0]) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BOOLEAN_P: {
            MenaiValue *bool_val = IS_MENAI_BOOLEAN(frame_regs[src0]) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BOOLEAN_EQ_P: {
            MenaiValue *a = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            MenaiValue *bool_val = menai_boolean_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BOOLEAN_NEQ_P: {
            MenaiValue *a = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            MenaiValue *bool_val = !menai_boolean_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BOOLEAN_NOT: {
            MenaiValue *cond_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_BOOLEAN(cond_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BOOLEAN;
                goto error;
            }

            MenaiValue *bool_val = menai_is_false(cond_value) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SYMBOL_P: {
            MenaiValue *bool_val = IS_MENAI_SYMBOL(frame_regs[src0]) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SYMBOL_EQ_P: {
            MenaiValue *a_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *a = (MenaiSymbol *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *b = (MenaiSymbol *)b_value;
            MenaiValue *bool_val = menai_symbol_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SYMBOL_NEQ_P: {
            MenaiValue *a_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *a = (MenaiSymbol *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *b = (MenaiSymbol *)b_value;
            MenaiValue *bool_val = !menai_symbol_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SYMBOL_TO_STRING: {
            MenaiValue *a_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *a = (MenaiSymbol *)a_value;
            MenaiValue *val = (MenaiValue *)a->name;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_FUNCTION_P: {
            MenaiValue *bool_val = IS_MENAI_FUNCTION(frame_regs[src0]) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FUNCTION_EQ_P: {
            MenaiValue *a = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiValue *bool_val = menai_function_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FUNCTION_NEQ_P: {
            MenaiValue *a = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiValue *bool_val = !menai_function_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FUNCTION_MIN_ARITY: {
            MenaiValue *f_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(f_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiFunction *f = (MenaiFunction *)f_value;
            int min_a = f->bytecode->is_variadic ? f->bytecode->param_count - 1 : f->bytecode->param_count;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(min_a);
            break;
        }

        case OP_FUNCTION_VARIADIC_P: {
            MenaiValue *f_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(f_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiFunction *f = (MenaiFunction *)f_value;
            MenaiValue *bool_val = f->bytecode->is_variadic ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FUNCTION_ACCEPTS_P: {
            MenaiValue *f_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(f_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiFunction *f = (MenaiFunction *)f_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *n_obj = frame_regs[src1];
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(n_obj))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int pc = f->bytecode->param_count;
            int is_var = f->bytecode->is_variadic;

            int64_t n;
            vm_err = menai_integer_to_int64(n_obj, &n);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            int accepts = is_var ? (n >= pc - 1) : (n == pc);
            MenaiValue *bool_val = accepts ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_INTEGER_P: {
            MenaiValue *v = operand(constants_items, frame_regs, src0, tag & 1);
            MenaiValue *bool_val = IS_MENAI_INTEGER(v) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_INTEGER_EQ_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = (uintptr_t)a == (uintptr_t)b ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            MenaiValue *bool_val = menai_integer_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_INTEGER_NEQ_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = (uintptr_t)a != (uintptr_t)b ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            MenaiValue *bool_val = !menai_integer_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_INTEGER_LT_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = menai_inline_integer_value(a) < menai_inline_integer_value(b) ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *bool_val = menai_bigint_lt(pa, pb) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_GT_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = menai_inline_integer_value(a) > menai_inline_integer_value(b) ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *bool_val = menai_bigint_gt(pa, pb) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_LTE_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = menai_inline_integer_value(a) <= menai_inline_integer_value(b) ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *bool_val = menai_bigint_le(pa, pb) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_GTE_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *bool_val = menai_inline_integer_value(a) >= menai_inline_integer_value(b) ? menai_boolean_true() : menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *bool_val = menai_bigint_ge(pa, pb) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_ABS: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);

            if (menai_integer_is_inline(a)) {
                /*
                 * An inline integer is within +/-2^60, so negating the magnitude cannot
                 * overflow the int64_t scratch.  |MENAI_INLINE_INTEGER_MIN| is one more
                 * than MENAI_INLINE_INTEGER_MAX, so that magnitude is the only result
                 * that leaves the inline integer range.
                 */
                int64_t sv = menai_inline_integer_value(a);
                int64_t magnitude = sv < 0 ? -sv : sv;
                if (MENAI_LIKELY(menai_integer_fits_inline(magnitude))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(magnitude);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, magnitude);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_abs(vs, &menai_integer_boxed(a)->big, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_NEG: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);

            if (menai_integer_is_inline(a)) {
                /*
                 * An inline integer is within +/-2^60, so negating it cannot overflow the
                 * int64_t scratch.  Negating MENAI_INLINE_INTEGER_MIN is the only case
                 * that leaves the inline integer range.
                 */
                int64_t sv = menai_inline_integer_value(a);
                int64_t negated = -sv;
                if (MENAI_LIKELY(menai_integer_fits_inline(negated))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(negated);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, negated);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_neg(vs, &menai_integer_boxed(a)->big, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_NOT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);

            if (MENAI_LIKELY(menai_integer_is_inline(a))) {
                /*
                 * ~x is -x - 1, which maps MENAI_INLINE_INTEGER_MIN and MENAI_INLINE_INTEGER_MAX
                 * onto each other and every value between onto a value between, so
                 * the result of an inline integer operand is always an inline integer.
                 */
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(~menai_inline_integer_value(a));
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt tmp;
            menai_bigint_init(&tmp);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_not(vs, &tmp, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp);
                goto error;
            }

            menai_bigint_final(vs, &tmp);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_ADD: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (menai_integer_is_inline(a) && menai_integer_is_inline(b)) {
                /*
                 * Two inline integers are within +/-2^60, so their sum is within +/-2^61
                 * and the int64_t scratch cannot overflow.  A sum that leaves the
                 * inline integer range is the only case that needs a boxed integer.
                 */
                int64_t lr = menai_inline_integer_value(a) + menai_inline_integer_value(b);
                if (MENAI_LIKELY(menai_integer_fits_inline(lr))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(lr);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, lr);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_add(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_SUB: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (menai_integer_is_inline(a) && menai_integer_is_inline(b)) {
                /*
                 * The difference of two inline integers is bounded by the same +/-2^61,
                 * so the int64_t scratch cannot overflow, and a difference that
                 * leaves the inline integer range is the only case that needs a boxed
                 * integer.
                 */
                int64_t lr = menai_inline_integer_value(a) - menai_inline_integer_value(b);
                if (MENAI_LIKELY(menai_integer_fits_inline(lr))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(lr);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, lr);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_sub(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_MUL: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (menai_integer_is_inline(a) && menai_integer_is_inline(b)) {
                int64_t la = menai_inline_integer_value(a);
                int64_t lb = menai_inline_integer_value(b);
                int64_t lr;
                if (!_menai_mul_overflow(la, lb, &lr)) {
                    if (MENAI_LIKELY(menai_integer_fits_inline(lr))) {
                        menai_value_release(vs, frame_regs[dest]);
                        frame_regs[dest] = menai_make_inline_integer(lr);
                        break;
                    }

                    MenaiValue *r = alloc_menai_integer_from_int64(vs, lr);
                    if (MENAI_UNLIKELY(!r)) {
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = (MenaiValue *)r;
                    break;
                }
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_mul(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_DIV: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                int64_t la = menai_inline_integer_value(a);
                int64_t lb = menai_inline_integer_value(b);
                if (MENAI_UNLIKELY(lb == 0)) {
                    vm_err = MENAI_ERR_DIVISION_BY_ZERO;
                    goto error;
                }

                /* Floor division: round toward negative infinity. */
                int64_t lq = la / lb;
                int64_t lr = la % lb;
                if (lr != 0 && ((lr < 0) != (lb < 0))) {
                    lq--;
                }

                /* MENAI_INLINE_INTEGER_MIN / -1 is the only quotient that leaves the range. */
                if (MENAI_LIKELY(menai_integer_fits_inline(lq))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(lq);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, lq);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(menai_integer_is_zero(b))) {
                vm_err = MENAI_ERR_DIVISION_BY_ZERO;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_floordiv(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_MOD: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                int64_t la = menai_inline_integer_value(a);
                int64_t lb = menai_inline_integer_value(b);
                if (MENAI_UNLIKELY(lb == 0)) {
                    vm_err = MENAI_ERR_MODULO_BY_ZERO;
                    goto error;
                }

                /* Floor modulo: result takes sign of divisor. */
                int64_t lr = la % lb;
                if (lr != 0 && ((lr < 0) != (lb < 0))) {
                    lr += lb;
                }

                /* The result has the divisor's sign and a smaller magnitude. */
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(lr);
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(menai_integer_is_zero(b))) {
                vm_err = MENAI_ERR_MODULO_BY_ZERO;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_mod(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_EXPN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int b_is_neg = menai_integer_sign(b) < 0;
            if (MENAI_UNLIKELY(b_is_neg)) {
                vm_err = MENAI_ERR_NEGATIVE_EXPONENT;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_pow(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_OR: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                /*
                 * A bit operation on two inline integers cannot leave the inline integer range: if
                 * either operand is negative the result has bits 61-63 set and is
                 * therefore no less than MENAI_INLINE_INTEGER_MIN, and if neither is, the
                 * result has none of those bits set and is no greater than
                 * MENAI_INLINE_INTEGER_MAX.
                 */
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(menai_inline_integer_value(a) | menai_inline_integer_value(b));
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_or(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (!r) {
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_AND: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(menai_inline_integer_value(a) & menai_inline_integer_value(b));
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_and(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_XOR: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(menai_inline_integer_value(a) ^ menai_inline_integer_value(b));
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_xor(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_SHIFT_LEFT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                int64_t inline_shift = menai_inline_integer_value(b);
                if (MENAI_UNLIKELY(inline_shift < 0)) {
                    vm_err = MENAI_ERR_NEGATIVE_SHIFT;
                    goto error;
                }

                int64_t lr;
                if (inline_shift < (int64_t)(sizeof(int64_t) * 8) &&
                        !_menai_shl_overflow(menai_inline_integer_value(a), inline_shift, &lr)) {
                    if (MENAI_LIKELY(menai_integer_fits_inline(lr))) {
                        menai_value_release(vs, frame_regs[dest]);
                        frame_regs[dest] = menai_make_inline_integer(lr);
                        break;
                    }

                    MenaiValue *r = alloc_menai_integer_from_int64(vs, lr);
                    if (MENAI_UNLIKELY(!r)) {
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = (MenaiValue *)r;
                    break;
                }
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t shift;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &shift) < 0)) {
                vm_err = MENAI_ERR_SHIFT_TOO_LARGE;
                goto error;
            }

            if (MENAI_UNLIKELY(shift < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SHIFT;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_shift_left(vs, &av, (ssize_t)shift, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            menai_bigint_final(vs, &av);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_BIT_SHIFT_RIGHT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                int64_t la = menai_inline_integer_value(a);
                int64_t inline_shift = menai_inline_integer_value(b);
                if (MENAI_UNLIKELY(inline_shift < 0)) {
                    vm_err = MENAI_ERR_NEGATIVE_SHIFT;
                    goto error;
                }

                int64_t lr;
                if (inline_shift >= (int64_t)(sizeof(int64_t) * 8)) {
                    /* Arithmetic shift saturates: 0 for non-negative, -1 for negative. */
                    lr = la < 0 ? -1L : 0L;
                } else if (la >= 0) {
                    lr = la >> inline_shift;
                } else {
                    /*
                     * Floor toward negative infinity without relying on the
                     * implementation-defined behaviour of >> on signed values.
                     */
                    lr = (int64_t)~((~(uint64_t)la) >> inline_shift);
                }

                /* Shifting right cannot increase the magnitude, so lr is an inline integer. */
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(lr);
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t shift;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &shift) < 0)) {
                vm_err = MENAI_ERR_SHIFT_TOO_LARGE;
                goto error;
            }

            if (MENAI_UNLIKELY(shift < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SHIFT;
                goto error;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_shift_right(vs, &av, (ssize_t)shift, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            menai_bigint_final(vs, &av);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_MIN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *val = menai_inline_integer_value(a) <= menai_inline_integer_value(b) ? (MenaiValue *)a : (MenaiValue *)b;
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *val = menai_bigint_le(pa, pb) ? (MenaiValue *)a : (MenaiValue *)b;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_MAX: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);

            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b))) {
                MenaiValue *val = menai_inline_integer_value(a) >= menai_inline_integer_value(b) ? (MenaiValue *)a : (MenaiValue *)b;
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            const MenaiBigInt *ma = menai_integer_is_big(a) ? &menai_integer_boxed(a)->big : NULL;
            const MenaiBigInt *mb = menai_integer_is_big(b) ? &menai_integer_boxed(b)->big : NULL;

            MenaiBigInt tmp_a;
            menai_bigint_init(&tmp_a);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp_a);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt tmp_b;
            menai_bigint_init(&tmp_b);
            vm_err = menai_integer_to_menai_bigint(vs, b, &tmp_b);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &tmp_a);
                goto error;
            }

            const MenaiBigInt *pa = !menai_integer_is_inline(a) ? ma : &tmp_a;
            const MenaiBigInt *pb = !menai_integer_is_inline(b) ? mb : &tmp_b;
            MenaiValue *val = menai_bigint_ge(pa, pb) ? (MenaiValue *)a : (MenaiValue *)b;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;

            menai_bigint_final(vs, &tmp_a);
            menai_bigint_final(vs, &tmp_b);
            break;
        }

        case OP_INTEGER_GCD: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            /* INT64_MIN has no positive counterpart in an int64_t, so its
             * magnitude is not representable and the fast path must not negate it. */
            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b) &&
                             menai_inline_integer_value(a) != INT64_MIN && menai_inline_integer_value(b) != INT64_MIN)) {
                uint64_t ua = menai_inline_integer_value(a) < 0 ? (uint64_t)(-menai_inline_integer_value(a)) : (uint64_t)menai_inline_integer_value(a);
                uint64_t ub = menai_inline_integer_value(b) < 0 ? (uint64_t)(-menai_inline_integer_value(b)) : (uint64_t)menai_inline_integer_value(b);

                while (ub != 0) {
                    uint64_t t = ua % ub;
                    ua = ub;
                    ub = t;
                }

                int64_t gcd = (int64_t)ua;
                if (MENAI_LIKELY(menai_integer_fits_inline(gcd))) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(gcd);
                    break;
                }

                MenaiValue *r = alloc_menai_integer_from_int64(vs, gcd);
                if (MENAI_UNLIKELY(!r)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_gcd(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_LCM: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            /* lcm(0, n) is 0 for every n, including the case where the other
             * argument is INT64_MIN and its magnitude is not representable. */
            if (MENAI_LIKELY(menai_integer_is_inline(a) && menai_integer_is_inline(b) &&
                             menai_inline_integer_value(a) != INT64_MIN && menai_inline_integer_value(b) != INT64_MIN)) {
                uint64_t ua = menai_inline_integer_value(a) < 0 ? (uint64_t)(-menai_inline_integer_value(a)) : (uint64_t)menai_inline_integer_value(a);
                uint64_t ub = menai_inline_integer_value(b) < 0 ? (uint64_t)(-menai_inline_integer_value(b)) : (uint64_t)menai_inline_integer_value(b);

                if (ua == 0 || ub == 0) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer(0);
                    break;
                }

                uint64_t x = ua;
                uint64_t y = ub;
                while (y != 0) {
                    uint64_t t = x % y;
                    x = y;
                    y = t;
                }

                /* Divide before multiplying so the product cannot overflow. */
                uint64_t lcm = (ua / x) * ub;
                if (lcm <= (uint64_t)MENAI_INLINE_INTEGER_MAX) {
                    menai_value_release(vs, frame_regs[dest]);
                    frame_regs[dest] = menai_make_inline_integer((int64_t)lcm);
                    break;
                }
            }

            MenaiBigInt av;
            menai_bigint_init(&av);
            vm_err = menai_integer_to_menai_bigint(vs, a, &av);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiBigInt bv;
            menai_bigint_init(&bv);
            vm_err = menai_integer_to_menai_bigint(vs, b, &bv);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_lcm(vs, &av, &bv, &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_bigint_final(vs, &av);
                menai_bigint_final(vs, &bv);
                goto error;
            }

            menai_bigint_final(vs, &av);
            menai_bigint_final(vs, &bv);
            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_TO_FLOAT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            double d;
            if (menai_integer_is_inline(a)) {
                d = (double)menai_inline_integer_value(a);
            } else {
                vm_err = menai_bigint_to_double(&menai_integer_boxed(a)->big, &d);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    goto error;
                }
            }

            if (MENAI_LIKELY(menai_float_fits_inline(d))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(d);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, d);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_TO_STRING: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t radix;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &radix) < 0)) {
                vm_err = MENAI_ERR_INVALID_RADIX;
                goto error;
            }

            if (MENAI_UNLIKELY(radix != 2 && radix != 8 && radix != 10 && radix != 16)) {
                vm_err = MENAI_ERR_INVALID_RADIX;
                goto error;
            }

            MenaiBigInt tmp;
            menai_bigint_init(&tmp);
            vm_err = menai_integer_to_menai_bigint(vs, a, &tmp);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiString *r = menai_bigint_to_menai_string(vs, &tmp, (int)radix);
            menai_bigint_final(vs, &tmp);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_INTEGER_CODEPOINT_TO_STRING: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t cp;
            if (MENAI_UNLIKELY(menai_integer_to_inline(a, &cp) < 0)) {
                vm_err = MENAI_ERR_INVALID_CODEPOINT;
                goto error;
            }

            if (MENAI_UNLIKELY(cp < 0 || cp > 0x10FFFF || (cp >= 0xD800 && cp <= 0xDFFF))) {
                vm_err = MENAI_ERR_INVALID_CODEPOINT;
                goto error;
            }

            MenaiString *r = alloc_menai_string(vs, 1);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            r->data[0] = (uint32_t)cp;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_P: {
            MenaiValue *v = operand(constants_items, frame_regs, src0, tag & 1);
            MenaiValue *bool_val = IS_MENAI_FLOAT(v) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_EQ_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_NEQ_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = !menai_float_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_LT_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_value(a) < menai_float_value(b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_GT_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_value(a) > menai_float_value(b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_LTE_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_value(a) <= menai_float_value(b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_GTE_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_value(a) >= menai_float_value(b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_NEG: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = -menai_float_value(a);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ABS: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_fabs(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ADD: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_float_value(a) + menai_float_value(b);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_SUB: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_float_value(a) - menai_float_value(b);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_MUL: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_float_value(a) * menai_float_value(b);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_DIV: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double bv = menai_float_value(b);
            if (MENAI_UNLIKELY(bv == 0.0)) {
                vm_err = MENAI_ERR_DIVISION_BY_ZERO;
                goto error;
            }

            double value = menai_float_value(a) / bv;
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_FLOOR_DIV: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double bv = menai_float_value(b);
            if (MENAI_UNLIKELY(bv == 0.0)) {
                vm_err = MENAI_ERR_DIVISION_BY_ZERO;
                goto error;
            }

            double value = menai_floor(menai_float_value(a) / bv);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_MOD: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double bv = menai_float_value(b);
            if (MENAI_UNLIKELY(bv == 0.0)) {
                vm_err = MENAI_ERR_MODULO_BY_ZERO;
                goto error;
            }

            double value = menai_fmod(menai_float_value(a), bv);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_EXP: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_exp(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_EXPN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_pow(menai_float_value(a), menai_float_value(b));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_LOG: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < 0.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = v == 0.0 ? -menai_infinite() : menai_log(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_LOG10: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < 0.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = v == 0.0 ? -menai_infinite() : menai_log10(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_LOG2: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < 0.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = v == 0.0 ? -menai_infinite() : menai_log2(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_LOGN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double av = menai_float_value(a);
            double bv = menai_float_value(b);
            if (MENAI_UNLIKELY(bv <= 0.0 || bv == 1.0)) {
                vm_err = MENAI_ERR_INVALID_LOG_BASE;
                goto error;
            }

            if (MENAI_UNLIKELY(av < 0.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = av == 0.0 ? -menai_infinite() : menai_logn(av, bv);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_SIN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_sin(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_COS: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_cos(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_TAN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_tan(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_SQRT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < 0.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = menai_sqrt(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_FLOOR: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_floor(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_CEIL: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_ceil(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ROUND: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_round(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_MIN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double av = menai_float_value(a);
            double bv = menai_float_value(b);
            double value = av <= bv ? av : bv;
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_MAX: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double av = menai_float_value(a);
            double bv = menai_float_value(b);
            double value = av >= bv ? av : bv;
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ATAN2: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_atan2(menai_float_value(a), menai_float_value(b));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_COSH: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_cosh(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_SINH: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_sinh(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_TANH: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_tanh(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ASIN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < -1.0 || v > 1.0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            double value = menai_asin(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ACOS: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < -1.0 || v > 1.0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            double value = menai_acos(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_ATAN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_atan(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_HYPOT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_hypot(menai_float_value(a), menai_float_value(b));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_EXP2: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_exp2(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_CBRT: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_cbrt(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_EXPM1: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_expm1(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_LOG1P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double v = menai_float_value(a);
            if (MENAI_UNLIKELY(v < -1.0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }

            double value = v == -1.0 ? -menai_infinite() : menai_log1p(v);
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_TRUNC: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_trunc(menai_float_value(a));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_COPYSIGN: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double value = menai_copysign(menai_float_value(a), menai_float_value(b));
            if (MENAI_LIKELY(menai_float_fits_inline(value))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(value);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, value);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_NAN_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_is_nan(menai_float_value(a)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_INF_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_is_inf(menai_float_value(a)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_FINITE_P: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiValue *bool_val = menai_float_is_finite(menai_float_value(a)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_FLOAT_MODF: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            double whole;
            double frac = menai_modf(menai_float_value(a), &whole);

            MenaiValue *r_frac;
            if (MENAI_LIKELY(menai_float_fits_inline(frac))) {
                r_frac = menai_make_inline_float(frac);
            } else {
                r_frac = alloc_menai_float(vs, frac);
                if (MENAI_UNLIKELY(!r_frac)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }
            }

            MenaiValue *r_whole;
            if (MENAI_LIKELY(menai_float_fits_inline(whole))) {
                r_whole = menai_make_inline_float(whole);
            } else {
                r_whole = alloc_menai_float(vs, whole);
                if (MENAI_UNLIKELY(!r_whole)) {
                    menai_value_release(vs, (MenaiValue *)r_frac);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }
            }

            MenaiList *head = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!head)) {
                menai_value_release(vs, (MenaiValue *)r_frac);
                menai_value_release(vs, (MenaiValue *)r_whole);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *tail = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!tail)) {
                menai_value_release(vs, (MenaiValue *)head);
                menai_value_release(vs, (MenaiValue *)r_frac);
                menai_value_release(vs, (MenaiValue *)r_whole);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *nil = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)nil);
            tail->head = (MenaiValue *)r_whole;
            tail->tail = nil;
            tail->length = 1;

            head->head = (MenaiValue *)r_frac;
            head->tail = tail;
            head->length = 2;

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)head;
            break;
        }

        case OP_FLOAT_FREXP: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int exponent = 0;
            double mantissa = menai_frexp(menai_float_value(a), &exponent);

            /* |mantissa| is in [0.5, 1), which is always inside the inline window. */
            MenaiValue *r_mantissa = menai_make_inline_float(mantissa);

            /* frexp's exponent is in [-1073, 1024], so it is always an inline integer. */
            MenaiValue *r_exponent = menai_make_inline_integer(exponent);

            MenaiList *head = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!head)) {
                menai_value_release(vs, (MenaiValue *)r_mantissa);
                menai_value_release(vs, (MenaiValue *)r_exponent);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *tail = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!tail)) {
                menai_value_release(vs, (MenaiValue *)head);
                menai_value_release(vs, (MenaiValue *)r_mantissa);
                menai_value_release(vs, (MenaiValue *)r_exponent);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *nil = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)nil);
            tail->head = (MenaiValue *)r_exponent;
            tail->tail = nil;
            tail->length = 1;

            head->head = (MenaiValue *)r_mantissa;
            head->tail = tail;
            head->length = 2;

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)head;
            break;
        }

        case OP_FLOAT_LDEXP: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int64_t exp_l;
            vm_err = menai_integer_to_int64(b, &exp_l);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            /*
             * An exponent outside the int range is saturated rather than
             * rejected, so that it overflows to infinity or underflows to zero
             * like any other out-of-range exponent.  Saturating also keeps the
             * cast to int well defined.  ldexp's overflow to infinity is a
             * normal result here, so errno is deliberately not consulted: glibc
             * sets ERANGE for it while macOS's libm does not.
             */
            int exp = exp_l > INT_MAX ? INT_MAX : (exp_l < INT_MIN ? INT_MIN : (int)exp_l);
            double result = menai_ldexp(menai_float_value(a), exp);

            if (MENAI_LIKELY(menai_float_fits_inline(result))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(result);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, result);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_TO_INTEGER: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiBigInt res;
            menai_bigint_init(&res);
            vm_err = menai_bigint_from_double(vs, menai_trunc(menai_float_value(a)), &res);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            MenaiValue *r = alloc_menai_integer_from_bigint(vs, res);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_FLOAT_TO_STRING: {
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FLOAT;
                goto error;
            }

            MenaiString *r = alloc_menai_string_from_float(vs, menai_float_value(a));
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_MAKE_CLOSURE: {
            /*
             * MAKE_CLOSURE dest, src0:
             * src0 is the index into code_objects of the child CodeObject.
             * Creates a MenaiFunction with capture slots initialised to None,
             * ready for PATCH_CLOSURE to fill in.
             */
            if (MENAI_UNLIKELY(src0 >= (int)frame->nchildren)) {
                vm_err = MENAI_ERR_CLOSURE_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiFunction *func = alloc_menai_function(vs, frame->children[src0]);
            if (MENAI_UNLIKELY(!func)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)func;
            break;
        }

        case OP_PATCH_CLOSURE: {
            /*
             * PATCH_CLOSURE src0, src1, src2:
             * src0 = closure register, src1 = capture slot index, src2 = value register.
             */
            MenaiValue *closure_value = frame_regs[src0];
            if (MENAI_UNLIKELY(!IS_MENAI_FUNCTION(closure_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_FUNCTION;
                goto error;
            }

            MenaiFunction *closure = (MenaiFunction *)closure_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            if (MENAI_UNLIKELY(src1 >= closure->ncap)) {
                vm_err = MENAI_ERR_CLOSURE_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiValue *old = closure->captures[src1];
            menai_value_release(vs, old);

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *val = operand(constants_items, frame_regs, src2, tag & 4);
            menai_value_retain(val);
            closure->captures[src1] = val;
            break;
        }

        case OP_STRING_P: {
            MenaiValue *v = operand(constants_items, frame_regs, src0, tag & 1);
            MenaiValue *bool_val = IS_MENAI_STRING(v) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = menai_string_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = !menai_string_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_LT_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = menai_string_compare(a, b) < 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_GT_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = menai_string_compare(a, b) > 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_LTE_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = menai_string_compare(a, b) <= 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_GTE_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            MenaiValue *bool_val = menai_string_compare(a, b) >= 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_STRING_UPCASE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            ssize_t upcase_len = menai_string_upcase_length(a);
            MenaiString *r = alloc_menai_string(vs, upcase_len);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_string_upcase(a, r);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_DOWNCASE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            MenaiString *r = alloc_menai_string(vs, a->length);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_string_downcase(a, r);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TRIM: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            MenaiString *r = alloc_menai_string_from_trim(vs, a);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TRIM_LEFT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            MenaiString *r = alloc_menai_string_from_trim_left(vs, a);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TRIM_RIGHT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            MenaiString *r = alloc_menai_string_from_trim_right(vs, a);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_CONCAT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;

            /*
             * Append in place when nothing else can observe the receiver.  The
             * conditions are OP_VECTOR_WITH's: dest == src0 so the write consumes
             * the single reference, a count of one, and a value that owns its data.
             * The ownership test keeps the fast path's requirement explicit: a
             * view borrows its codepoints from its owner, so that storage is not
             * this value's to extend.  A view is always allocated exactly tight,
             * so an append to one would copy on growth in any case; the test
             * states the invariant instead of depending on that coincidence.
             *
             * `b != a` completes the source test.  A source that pointed into the
             * receiver would dangle after a growth step; a view of the receiver
             * already raises its count above one, but the receiver itself is a
             * legal source.
             *
             * The cached hash must be cleared: a string is hashable, and a hash is
             * observed by a dict or set without retaining the value, so a stale one
             * would survive the mutation.  See ADR-0065.
             */
            if ((tag & 1) == 0 && dest == src0 && !a->owner && b != a &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_string_append_slot(vs, &frame_regs[dest], b->data, b->length) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiString *r = alloc_menai_string(vs, a->length + b->length);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            ssize_t la = a->length;
            memcpy(r->data, a->data, (size_t)la * sizeof(uint32_t));
            ssize_t lb = b->length;
            memcpy(r->data + la, b->data, (size_t)lb * sizeof(uint32_t));
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_PREFIX_P: {
            MenaiValue *s_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(s_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *s = (MenaiString *)s_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *p_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(p_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *p = (MenaiString *)p_value;
            ssize_t plen = p->length;

            int match = 0;
            if (plen <= s->length) {
                match = (memcmp(s->data, p->data, (size_t)plen * sizeof(uint32_t)) == 0);
            }

            MenaiValue *bool_val = match ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_SUFFIX_P: {
            MenaiValue *s_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(s_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *s = (MenaiString *)s_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *su_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(su_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *su = (MenaiString *)su_value;
            ssize_t slen = s->length;
            ssize_t sulen = su->length;

            int match = 0;
            if (sulen <= slen) {
                match = (memcmp(s->data + (slen - sulen), su->data, (size_t)sulen * sizeof(uint32_t)) == 0);
            }

            MenaiValue *bool_val = match ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRING_NTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t slen = a->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= slen)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiString *r = alloc_menai_string(vs, 1);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            r->data[0] = a->data[idx];
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_WITH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *idx_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(idx_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *ch_value = operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(ch_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *ch = (MenaiString *)ch_value;

            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(idx_val, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t slen = a->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= slen)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(ch->length != 1)) {
                vm_err = MENAI_ERR_NOT_SINGLE_CHAR_STRING;
                goto error;
            }

            /*
             * Write in place when nothing else can observe the receiver.  The
             * conditions are OP_STRING_CONCAT's and OP_VECTOR_WITH's: dest == src0
             * so the write consumes the single reference, a count of one, and a
             * value that owns its data rather than being a view.
             *
             * Two conditions the neighbours need are absent, and deliberately.
             * The length does not change, so this never reallocates and cap is
             * irrelevant: the whole operation is one indexed store.  And the
             * replacement is a codepoint copied by value out of ch, not a
             * retained reference, so ch aliasing the receiver is harmless --
             * unlike OP_VECTOR_WITH, which must exclude val == v because
             * retaining a reference to the container being written would build a
             * cycle no reference count can reclaim.
             *
             * The cached hash must be cleared: a string is hashable, and a hash is
             * observed by a dict or set without retaining the value, so a stale
             * one would survive the mutation.  See ADR-0073.
             */
            if ((tag & 1) == 0 && dest == src0 && !a->owner &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                a->data[idx] = ch->data[0];
                a->hash = -1;

                /*
                 * The reference stays in the register: this instruction consumed
                 * it and produced the same object, so there is no destination to
                 * release and no new value to store.
                 */
                break;
            }

            MenaiString *r = alloc_menai_string(vs, slen);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            memcpy(r->data, a->data, (size_t)slen * sizeof(uint32_t));
            r->data[idx] = ch->data[0];

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_SLICE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *c = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(c))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t start;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &start) < 0)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            ssize_t end;
            if (MENAI_UNLIKELY(menai_integer_to_inline(c, &end) < 0)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            ssize_t slen = a->length;
            if (MENAI_UNLIKELY(start < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(end < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(start > slen)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(end > slen)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(start > end)) {
                vm_err = MENAI_ERR_SLICE_START_AFTER_END;
                goto error;
            }

            MenaiString *r = alloc_menai_string_from_slice(vs, a, start, end);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_REPLACE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *c_value = operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(c_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *c = (MenaiString *)c_value;
            MenaiString *r = alloc_menai_string_from_replace(vs, a, b, c);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_INDEX: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            ssize_t idx = menai_string_find(a, b);
            if (idx == -1) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)idx);
            break;
        }

        case OP_STRING_INDEX_ANY: {
            MenaiValue *s_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(s_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *s = (MenaiString *)s_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *ranges_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(ranges_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *ranges = (MenaiVector *)ranges_value;
            ssize_t nranges = ranges->length;

            /*
             * A caller that builds a character set always has at least one
             * range, so an empty vector is a bug in the caller rather than
             * "matches nothing": answering #none would hide it.  The ranges
             * travel as flat inclusive (lo, hi) pairs, so the count is even.
             */
            if (MENAI_UNLIKELY(nranges == 0 || (nranges % 2) != 0)) {
                vm_err = MENAI_ERR_INVALID_RANGES;
                goto error;
            }

            /*
             * Validate every range and, in the same pass, build the ASCII
             * membership mask the scan uses when the whole set lies in ASCII.
             * Only the part of a range below 0x80 sets a bit, so a later
             * non-ASCII range leaves the mask unused rather than wrong.
             */
            uint64_t ascii_mask[2] = {0, 0};
            bool ascii_only = true;
            for (ssize_t i = 0; i < nranges; i += 2) {
                MenaiValue *lo_val = ranges->data[i];
                MenaiValue *hi_val = ranges->data[i + 1];
                if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(lo_val) || !IS_MENAI_INTEGER(hi_val))) {
                    vm_err = MENAI_ERR_INVALID_RANGES;
                    goto error;
                }

                int64_t lo = 0;
                int64_t hi = 0;
                if (MENAI_UNLIKELY(menai_integer_to_int64(lo_val, &lo) < 0 ||
                        menai_integer_to_int64(hi_val, &hi) < 0 ||
                        lo < 0 || lo > hi || hi > 0x10FFFF)) {
                    vm_err = MENAI_ERR_INVALID_RANGES;
                    goto error;
                }

                if (hi >= 0x80) {
                    ascii_only = false;
                }

                int64_t ascii_hi = hi < 0x80 ? hi : 0x7F;
                for (int64_t c = lo; c <= ascii_hi; c++) {
                    ascii_mask[c >> 6] |= (uint64_t)1 << (c & 63);
                }
            }

            ssize_t slen = s->length;
            ssize_t found = -1;

            if (ascii_only) {
                for (ssize_t i = 0; i < slen; i++) {
                    uint32_t c = s->data[i];
                    if (c < 0x80 && (ascii_mask[c >> 6] & ((uint64_t)1 << (c & 63))) != 0) {
                        found = i;
                        break;
                    }
                }
            } else {
                /*
                 * A non-ASCII set is rare, so this path compares against the
                 * ranges directly rather than building a mask over the whole
                 * codepoint space.  Scanning each range only up to the best
                 * index found so far keeps the total work near one pass: every
                 * later scan is bounded by the answer the earlier ones found.
                 */
                ssize_t best = slen;
                for (ssize_t i = 0; i < nranges && best > 0; i += 2) {
                    int64_t lo = 0;
                    int64_t hi = 0;
                    if (MENAI_UNLIKELY(menai_integer_to_int64(ranges->data[i], &lo) < 0 ||
                            menai_integer_to_int64(ranges->data[i + 1], &hi) < 0)) {
                        vm_err = MENAI_ERR_INVALID_RANGES;
                        goto error;
                    }

                    for (ssize_t j = 0; j < best; j++) {
                        int64_t c = (int64_t)s->data[j];
                        if (c >= lo && c <= hi) {
                            best = j;
                            break;
                        }
                    }
                }

                found = (best == slen) ? -1 : best;
            }

            if (found < 0) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)found);
            break;
        }

        case OP_STRING_TO_INTEGER_CODEPOINT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            ssize_t slen = a->length;
            if (MENAI_UNLIKELY(slen != 1)) {
                vm_err = MENAI_ERR_NOT_SINGLE_CHAR_STRING;
                goto error;
            }

            int64_t codepoint = (int64_t)a->data[0];
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(codepoint);
            break;
        }

        case OP_STRING_TO_INTEGER: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t radix;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &radix) < 0)) {
                vm_err = MENAI_ERR_INVALID_RADIX;
                goto error;
            }

            if (MENAI_UNLIKELY(radix != 2 && radix != 8 && radix != 10 && radix != 16)) {
                vm_err = MENAI_ERR_INVALID_RADIX;
                goto error;
            }

            char buf[64];
            int ok = menai_string_trim_ascii(vs, a, buf, sizeof(buf));
            if (MENAI_UNLIKELY(ok < 0)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }
            if (!ok) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            MenaiBigInt sti_tmp;
            menai_bigint_init(&sti_tmp);
            int sti_ok = menai_bigint_from_string(vs, buf, (int)radix, &sti_tmp);
            if (sti_ok < 0) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            MenaiValue *r = alloc_menai_integer_from_bigint(vs, sti_tmp);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TO_FLOAT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;

            double dv;
            int ok = menai_string_to_double(vs, a, &dv);
            if (MENAI_UNLIKELY(ok < 0)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }
            if (!ok) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            if (MENAI_LIKELY(menai_float_fits_inline(dv))) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_float(dv);
                break;
            }

            MenaiValue *r = alloc_menai_float(vs, dv);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TO_LIST: {
            /* src0=string, src1=delimiter string */
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *a = (MenaiString *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;
            ssize_t alen = a->length;
            ssize_t blen = b->length;
            const uint32_t *adata = a->data;
            const uint32_t *bdata = b->data;
            if (blen == 0) {
                /* Split into individual codepoints */
                MenaiList *r_stl = menai_empty_list(vs);
                menai_value_retain((MenaiValue *)r_stl);
                for (ssize_t i = alen - 1; i >= 0; i--) {
                    MenaiString *r = alloc_menai_string(vs, 1);
                    if (MENAI_UNLIKELY(!r)) {
                        menai_value_release(vs, (MenaiValue *)r_stl);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }
                    r->data[0] = adata[i];
                    MenaiList *cell = alloc_menai_list(vs);
                    if (MENAI_UNLIKELY(!cell)) {
                        menai_value_release(vs, (MenaiValue *)r);
                        menai_value_release(vs, (MenaiValue *)r_stl);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    cell->head = (MenaiValue *)r;
                    cell->tail = r_stl;
                    cell->length = r_stl->length + 1;
                    r_stl = cell;
                }

                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)r_stl;
                break;
            }

            /* Split on delimiter — find occurrences and build list */
            MenaiList *r_parts = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r_parts);
            ssize_t seg_start = 0;
            for (ssize_t i = 0; i <= alen; ) {
                int match = (i <= alen - blen) &&
                    (memcmp(adata + i, bdata, (size_t)blen * sizeof(uint32_t)) == 0);
                if (match || i == alen) {
                    ssize_t seg_len = i - seg_start;
                    MenaiString *p = alloc_menai_string(vs, seg_len);
                    if (MENAI_UNLIKELY(!p)) {
                        menai_value_release(vs, (MenaiValue *)r_parts);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    memcpy(p->data, adata + seg_start, seg_len * sizeof(uint32_t));
                    MenaiList *cell = alloc_menai_list(vs);
                    if (MENAI_UNLIKELY(!cell)) {
                        menai_value_release(vs, (MenaiValue *)p);
                        menai_value_release(vs, (MenaiValue *)r_parts);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    cell->head = (MenaiValue *)p;
                    cell->tail = r_parts;
                    cell->length = r_parts->length + 1;
                    r_parts = cell;
                    if (match) {
                        seg_start = i + blen;
                        i += blen;
                    } else {
                        break;
                    }
                } else {
                    i++;
                }
            }

            /* Reverse to get correct order */
            MenaiList *result = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)result);
            MenaiList *cur = r_parts;
            while (cur->head) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)result);
                    menai_value_release(vs, (MenaiValue *)r_parts);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->tail = result;
                cell->length = result->length + 1;
                result = cell;
                cur = cur->tail;
            }

            menai_value_release(vs, (MenaiValue *)r_parts);
            r_parts = result;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r_parts;
            break;
        }

        case OP_BYTES_P: {
            MenaiValue *bool_val = IS_MENAI_BYTES(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = menai_bytes_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = !menai_bytes_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_BYTES_NTH: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *idx_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(idx_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t offset;
            if (MENAI_UNLIKELY(menai_integer_to_inline(idx_val, &offset) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t blen = b->length;
            if (MENAI_UNLIKELY(offset < 0 || offset >= blen)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            int64_t byte = (int64_t)b->data[offset];
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(byte);
            break;
        }

        case OP_BYTES_APPEND_U8: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(v))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            long val;
            if (MENAI_UNLIKELY(menai_integer_to_long(v, &val) < 0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(val < 0 || val > 255)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            uint8_t byte = (uint8_t)val;

            /*
             * Append in place when nothing else can observe the bytes.  The
             * conditions are OP_VECTOR_WITH's: dest == src0 so the write consumes
             * the single reference, a count of one, and a value that owns its data
             * (a slice view's pointer targets its owner's storage).  An append
             * also changes the length, so unlike vector-with it needs room;
             * menai_bytes_reserve grows the buffer geometrically when it is full.
             *
             * The cached hash must be cleared: bytes are hashable, and a hash is
             * observed by a dict or set without retaining the value, so a stale
             * one would survive a mutation.  See ADR-0064.
             */
            if ((tag & 1) == 0 && dest == src0 && !b->owner &&
                    menai_get_pool_header((void *)b)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], &byte, 1) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiBytes *r = alloc_menai_bytes_from_append_u8(vs, b, (uint8_t)val);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_TO_BYTES: {
            MenaiValue *lst_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(lst_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *lst = (MenaiList *)lst_value;
            ssize_t n = lst->length;
            MenaiBytes *mb = alloc_menai_bytes(vs, n);
            if (MENAI_UNLIKELY(!mb)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *cur = lst;
            ssize_t i = 0;
            while (cur->head) {
                MenaiValue *elem = cur->head;
                if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(elem))) {
                    vm_err = MENAI_ERR_LIST_ELEMENTS_NOT_INTEGERS;
                    menai_value_release(vs, (MenaiValue *)mb);
                    goto error;
                }

                long val;
                if (MENAI_UNLIKELY(menai_integer_to_long((MenaiValue *)elem, &val) < 0)) {
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                    menai_value_release(vs, (MenaiValue *)mb);
                    goto error;
                }

                if (MENAI_UNLIKELY(val < 0 || val > 255)) {
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                    menai_value_release(vs, (MenaiValue *)mb);
                    goto error;
                }

                mb->inline_data[i] = (uint8_t)val;
                i++;
                cur = cur->tail;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)mb;
            break;
        }

        case OP_BYTES_SLICE: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *start_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(start_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *end_val = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(end_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t blen = b->length;

            ssize_t start;
            if (MENAI_UNLIKELY(menai_integer_to_inline(start_val, &start) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t end;
            if (MENAI_UNLIKELY(menai_integer_to_inline(end_val, &end) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            if (MENAI_UNLIKELY(start < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(end < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(start > blen)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(end > blen)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(start > end)) {
                vm_err = MENAI_ERR_SLICE_START_AFTER_END;
                goto error;
            }

            MenaiBytes *r = alloc_menai_bytes_from_slice(vs, b, start, end);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRING_TO_BYTES: {
            MenaiValue *s_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(s_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *s = (MenaiString *)s_value;
            ssize_t slen = s->length;
            const uint32_t *cp = s->data;

            /* Encode UTF-32 codepoints to UTF-8 bytes */
            ssize_t nbytes = 0;
            for (ssize_t i = 0; i < slen; i++) {
                uint32_t c = cp[i];
                if (c < 0x80) {
                    nbytes += 1;
                } else if (c < 0x800) {
                    nbytes += 2;
                } else if (c < 0x10000) {
                    nbytes += 3;
                } else {
                    nbytes += 4;
                }
            }

            MenaiBytes *mb = alloc_menai_bytes(vs, nbytes);
            if (MENAI_UNLIKELY(!mb)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            ssize_t pos = 0;
            for (ssize_t i = 0; i < slen; i++) {
                uint32_t c = cp[i];
                if (c < 0x80) {
                    mb->inline_data[pos++] = (uint8_t)c;
                } else if (c < 0x800) {
                    mb->inline_data[pos++] = (uint8_t)(0xC0 | (c >> 6));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | (c & 0x3F));
                } else if (c < 0x10000) {
                    mb->inline_data[pos++] = (uint8_t)(0xE0 | (c >> 12));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | ((c >> 6) & 0x3F));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | (c & 0x3F));
                } else {
                    mb->inline_data[pos++] = (uint8_t)(0xF0 | (c >> 18));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | ((c >> 12) & 0x3F));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | ((c >> 6) & 0x3F));
                    mb->inline_data[pos++] = (uint8_t)(0x80 | (c & 0x3F));
                }
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)mb;
            break;
        }

        case OP_BYTES_TO_STRING: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            ssize_t nbytes = b->length;
            const uint8_t *data = b->data;

            /* Decode UTF-8 to UTF-32 codepoints */
            ssize_t ncp = 0;
            ssize_t i = 0;
            while (i < nbytes) {
                uint8_t c = data[i];
                if (c < 0x80) {
                    i += 1;
                } else if ((c & 0xE0) == 0xC0) {
                    if (MENAI_UNLIKELY(i + 2 > nbytes || (data[i+1] & 0xC0) != 0x80)) {
                        vm_err = MENAI_ERR_INVALID_UTF8;
                        goto error;
                    }
                    i += 2;
                } else if ((c & 0xF0) == 0xE0) {
                    if (MENAI_UNLIKELY(i + 3 > nbytes || (data[i+1] & 0xC0) != 0x80 || (data[i+2] & 0xC0) != 0x80)) {
                        vm_err = MENAI_ERR_INVALID_UTF8;
                        goto error;
                    }
                    i += 3;
                } else if ((c & 0xF8) == 0xF0) {
                    if (MENAI_UNLIKELY(i + 4 > nbytes || (data[i+1] & 0xC0) != 0x80 || (data[i+2] & 0xC0) != 0x80 || (data[i+3] & 0xC0) != 0x80)) {
                        vm_err = MENAI_ERR_INVALID_UTF8;
                        goto error;
                    }
                    i += 4;
                } else {
                    vm_err = MENAI_ERR_INVALID_UTF8;
                    goto error;
                }
                ncp++;
            }

            /*
             * The counting pass validated the encoding and gives the exact result
             * length, so allocate the string before decoding and fill it directly.
             * A staging buffer would copy every codepoint a second time, and its
             * only purpose is a length this pass already knows.
             */
            MenaiString *result = alloc_menai_string(vs, ncp);
            if (MENAI_UNLIKELY(!result)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            i = 0;
            ssize_t cp_idx = 0;
            uint32_t *out = result->data;
            while (i < nbytes) {
                uint8_t c = data[i];
                if (c < 0x80) {
                    out[cp_idx++] = c;
                    i += 1;
                } else if ((c & 0xE0) == 0xC0) {
                    out[cp_idx++] = ((uint32_t)(c & 0x1F) << 6) | (data[i+1] & 0x3F);
                    i += 2;
                } else if ((c & 0xF0) == 0xE0) {
                    out[cp_idx++] = ((uint32_t)(c & 0x0F) << 12) | ((uint32_t)(data[i+1] & 0x3F) << 6) | (data[i+2] & 0x3F);
                    i += 3;
                } else {
                    out[cp_idx++] = ((uint32_t)(c & 0x07) << 18) | ((uint32_t)(data[i+1] & 0x3F) << 12) | ((uint32_t)(data[i+2] & 0x3F) << 6) | (data[i+3] & 0x3F);
                    i += 4;
                }
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        case OP_BYTES_TO_LIST: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            ssize_t nbytes = b->length;
            MenaiList *result = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)result);
            const uint8_t *data = b->data;
            for (ssize_t i = nbytes - 1; i >= 0; i--) {
                MenaiValue *ival = menai_make_inline_integer((int64_t)data[i]);
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, ival);
                    menai_value_release(vs, (MenaiValue *)result);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                cell->head = ival;
                cell->tail = result;
                cell->length = result->length + 1;
                result = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        case OP_BYTES_TO_STRING_HEX: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            ssize_t nbytes = b->length;
            const uint8_t *data = b->data;

            /* Two codepoints per byte, known before the first byte is read. */
            MenaiString *result = alloc_menai_string(vs, nbytes * 2);
            if (MENAI_UNLIKELY(!result)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            static const uint32_t hex_chars[] = {
                '0', '1', '2', '3', '4', '5', '6', '7',
                '8', '9', 'a', 'b', 'c', 'd', 'e', 'f'
            };

            uint32_t *cp_buf = result->data;
            for (ssize_t i = 0; i < nbytes; i++) {
                cp_buf[i * 2] = hex_chars[(data[i] >> 4) & 0xF];
                cp_buf[i * 2 + 1] = hex_chars[data[i] & 0xF];
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        case OP_STRING_HEX_TO_BYTES: {
            MenaiValue *s_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(s_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *s = (MenaiString *)s_value;
            ssize_t slen = s->length;
            const uint32_t *cp = s->data;

            if (MENAI_UNLIKELY(slen % 2 != 0)) {
                vm_err = MENAI_ERR_HEX_EVEN_LENGTH;
                goto error;
            }

            ssize_t nbytes = slen / 2;
            MenaiBytes *mb = alloc_menai_bytes(vs, nbytes);
            if (MENAI_UNLIKELY(!mb)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < nbytes; i++) {
                uint32_t hi = cp[i * 2];
                uint32_t lo = cp[i * 2 + 1];

                int hi_val = -1;
                if (hi >= '0' && hi <= '9') {
                    hi_val = hi - '0';
                } else if (hi >= 'a' && hi <= 'f') {
                    hi_val = hi - 'a' + 10;
                } else if (hi >= 'A' && hi <= 'F') {
                    hi_val = hi - 'A' + 10;
                }

                int lo_val = -1;
                if (lo >= '0' && lo <= '9') {
                    lo_val = lo - '0';
                } else if (lo >= 'a' && lo <= 'f') {
                    lo_val = lo - 'a' + 10;
                } else if (lo >= 'A' && lo <= 'F') {
                    lo_val = lo - 'A' + 10;
                }

                if (MENAI_UNLIKELY(hi_val < 0 || lo_val < 0)) {
                    vm_err = MENAI_ERR_INVALID_HEX_CHAR;
                    menai_value_release(vs, (MenaiValue *)mb);
                    goto error;
                }

                mb->inline_data[i] = (uint8_t)((hi_val << 4) | lo_val);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)mb;
            break;
        }

        case OP_BYTES_HASH_SHA2_256: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            uint8_t digest[32];
            menai_sha2_256(b->data, (size_t)b->length, digest);
            MenaiBytes *r = alloc_menai_bytes_from_raw(vs, digest, 32);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_BYTES_HASH_SHA2_512: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            uint8_t digest[64];
            menai_sha2_512(b->data, (size_t)b->length, digest);
            MenaiBytes *r = alloc_menai_bytes_from_raw(vs, digest, 64);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_BYTES_HASH_SHA2_512_256: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            uint8_t digest[32];
            menai_sha2_512_256(b->data, (size_t)b->length, digest);
            MenaiBytes *r = alloc_menai_bytes_from_raw(vs, digest, 32);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_BYTES_HASH_SHA3_256: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            uint8_t digest[32];
            menai_sha3_256(b->data, (size_t)b->length, digest);
            MenaiBytes *r = alloc_menai_bytes_from_raw(vs, digest, 32);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_BYTES_CRC32: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            uint32_t crc = menai_crc32(b->data, (size_t)b->length);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)crc);
            break;
        }

        case OP_BYTES_CONCAT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;

            /*
             * Append in place when nothing else can observe the receiver.  The
             * conditions are OP_STRING_CONCAT's: dest == src0 so the write
             * consumes the single reference, a count of one, and a value that
             * owns its data (a slice view's pointer targets its owner's
             * storage).
             *
             * `b != a` is the self-reference test every two-operand operation
             * needs: both operands may read the same register, so a count of
             * one does not exclude them being the same value, and a source that
             * pointed into the receiver would dangle after a growth step.  A
             * view of the receiver retains it, so the count test already
             * excludes one.
             *
             * The cached hash must be cleared: bytes are hashable, and a hash is
             * observed by a dict or set without retaining the value, so a stale
             * one would survive the mutation.  See ADR-0064.
             */
            if ((tag & 1) == 0 && dest == src0 && !a->owner && b != a &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], b->data, b->length) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiBytes *r = alloc_menai_bytes_from_concat(vs, a, b);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_BYTES_INDEX: {
            MenaiValue *haystack_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(haystack_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *haystack = (MenaiBytes *)haystack_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *needle_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(needle_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *needle = (MenaiBytes *)needle_value;
            ssize_t nlen = needle->length;
            ssize_t hlen = haystack->length;
            if (nlen == 0) {
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = menai_make_inline_integer(0);
                break;
            }

            if (nlen > hlen) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            const uint8_t *nd = needle->data;
            const uint8_t *hd = haystack->data;
            ssize_t limit = hlen - nlen;
            ssize_t found = -1;
            for (ssize_t i = 0; i <= limit; i++) {
                if (memcmp(hd + i, nd, (size_t)nlen) == 0) {
                    found = i;
                    break;
                }
            }

            if (found == -1) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)found);
            break;
        }

        case OP_BYTES_INDEX_INT: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *byte_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(byte_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            long target;
            if (MENAI_UNLIKELY(menai_integer_to_long(byte_val, &target) < 0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(target < 0 || target > 255)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            ssize_t blen = b->length;
            const uint8_t *data = b->data;
            ssize_t found = -1;
            for (ssize_t i = 0; i < blen; i++) {
                if (data[i] == (uint8_t)target) {
                    found = i;
                    break;
                }
            }

            if (found == -1) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)found);
            break;
        }

        case OP_BYTES_LT_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = menai_bytes_compare(a, b) < 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_GT_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = menai_bytes_compare(a, b) > 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_LTE_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = menai_bytes_compare(a, b) <= 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_GTE_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *a = (MenaiBytes *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            MenaiValue *bool_val = menai_bytes_compare(a, b) >= 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_BYTES_NTH_I8: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t offset;
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t blen = b->length;
            if (MENAI_UNLIKELY(offset < 0 || offset >= blen)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            int8_t val = (int8_t)b->data[offset];
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)val);
            break;
        }

        /* Multi-byte read helpers using a shared pattern.  Each reads N bytes
         * at the given offset, assembles them in the specified endianness,
         * and returns an integer.  */
#define BYTES_NTH_MULTI(opcode_name, width, is_signed, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            ssize_t offset; \
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            ssize_t blen = b->length; \
            if (MENAI_UNLIKELY(offset < 0 || offset + (width) > blen)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            const uint8_t *d = b->data + offset; \
            unsigned long long uval = menai_bytes_decode_u64(d, (width), le); \
\
            if (is_signed) { \
                long long sval; \
                if ((width) == 8) { \
                    /* Full 64-bit width already occupies every bit; no \
                     * extension mask is needed (and shifting a 64-bit \
                     * value left by 64 would itself be undefined behavior). */ \
                    sval = (long long)uval; \
                } else { \
                    unsigned long long sign_bit = 1ULL << ((width) * 8 - 1); \
                    if (uval & sign_bit) { \
                        sval = (long long)(uval | ~(~0ULL >> (64 - (width) * 8))); \
                    } else { \
                        sval = (long long)uval; \
                    } \
                } \
\
                int64_t val64 = (int64_t)sval; \
                if (MENAI_LIKELY(menai_integer_fits_inline(val64))) { \
                    menai_value_release(vs, frame_regs[dest]); \
                    frame_regs[dest] = menai_make_inline_integer(val64); \
                } else { \
                    MenaiValue *r = alloc_menai_integer_from_int64(vs, val64); \
                    if (MENAI_UNLIKELY(!r)) { \
                        vm_err = MENAI_ERR_NOMEM; \
                        goto error; \
                    } \
\
                    menai_value_release(vs, frame_regs[dest]); \
                    frame_regs[dest] = (MenaiValue *)r; \
                } \
            } else { \
                if (uval > (unsigned long long)LONG_MAX) { \
                    /* Value exceeds LONG_MAX; would misrepresent as \
                     * negative (or wrap) if narrowed to long. */ \
                    MenaiBigInt big; \
                    menai_bigint_init(&big); \
                    vm_err = menai_bigint_from_uint64(vs, (unsigned long long)uval, &big); \
                    if (MENAI_UNLIKELY(vm_err < 0)) { \
                        goto error; \
                    } \
\
                    MenaiValue *r = alloc_menai_integer_from_bigint(vs, big); \
                    if (MENAI_UNLIKELY(!r)) { \
                        vm_err = MENAI_ERR_NOMEM; \
                        goto error; \
                    } \
\
                    menai_value_release(vs, frame_regs[dest]); \
                    frame_regs[dest] = (MenaiValue *)r; \
                } else { \
                    int64_t val64 = (int64_t)uval; \
                    if (MENAI_LIKELY(menai_integer_fits_inline(val64))) { \
                        menai_value_release(vs, frame_regs[dest]); \
                        frame_regs[dest] = menai_make_inline_integer(val64); \
                    } else { \
                        MenaiValue *r = alloc_menai_integer_from_int64(vs, val64); \
                        if (MENAI_UNLIKELY(!r)) { \
                            vm_err = MENAI_ERR_NOMEM; \
                            goto error; \
                        } \
\
                        menai_value_release(vs, frame_regs[dest]); \
                        frame_regs[dest] = (MenaiValue *)r; \
                    } \
                } \
            } \
            break; \
        }

        BYTES_NTH_MULTI(OP_BYTES_NTH_U16_LE, 2, 0, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U24_LE, 3, 0, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U32_LE, 4, 0, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U64_LE, 8, 0, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U16_BE, 2, 0, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U24_BE, 3, 0, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U32_BE, 4, 0, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_U64_BE, 8, 0, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I16_LE, 2, 1, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I24_LE, 3, 1, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I32_LE, 4, 1, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I64_LE, 8, 1, 1)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I16_BE, 2, 1, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I24_BE, 3, 1, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I32_BE, 4, 1, 0)
        BYTES_NTH_MULTI(OP_BYTES_NTH_I64_BE, 8, 1, 0)

#undef BYTES_NTH_MULTI

        /*
         * Floating-point read helpers.  Each reads N bytes at the given offset,
         * assembles them in the specified endianness as the IEEE-754 bit pattern,
         * and bit-casts to a MenaiFloat.  memcpy is used for the bit-cast to
         * avoid strict-aliasing undefined behaviour.
         */
#define BYTES_NTH_FLOAT(opcode_name, width, ctype, uint_bits_t, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            ssize_t offset; \
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            ssize_t blen = b->length; \
            if (MENAI_UNLIKELY(offset < 0 || offset + (width) > blen)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            const uint8_t *d = b->data + offset; \
            uint_bits_t bits = (uint_bits_t)menai_bytes_decode_u64(d, (width), le); \
\
            ctype fval; \
            memcpy(&fval, &bits, sizeof(ctype)); \
            double value = (double)fval; \
            if (MENAI_LIKELY(menai_float_fits_inline(value))) { \
                menai_value_release(vs, frame_regs[dest]); \
                frame_regs[dest] = menai_make_inline_float(value); \
            } else { \
                MenaiValue *r = alloc_menai_float(vs, value); \
                if (MENAI_UNLIKELY(!r)) { \
                    vm_err = MENAI_ERR_NOMEM; \
                    goto error; \
                } \
\
                menai_value_release(vs, frame_regs[dest]); \
                frame_regs[dest] = (MenaiValue *)r; \
            } \
            break; \
        }

        BYTES_NTH_FLOAT(OP_BYTES_NTH_F32_LE, 4, float, uint32_t, 1)
        BYTES_NTH_FLOAT(OP_BYTES_NTH_F32_BE, 4, float, uint32_t, 0)
        BYTES_NTH_FLOAT(OP_BYTES_NTH_F64_LE, 8, double, uint64_t, 1)
        BYTES_NTH_FLOAT(OP_BYTES_NTH_F64_BE, 8, double, uint64_t, 0)

#undef BYTES_NTH_FLOAT

        /*
         * Multi-byte append helpers using a shared pattern.  Each takes bytes
         * and an integer value, encodes the value into N bytes in the specified
         * endianness, appends them, and returns the new bytes.
         * For signed variants the value range check uses the signed range.
         */
#define BYTES_APPEND_MULTI(opcode_name, width, is_signed, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(v))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            long long val; \
            if (is_signed) { \
                if (MENAI_UNLIKELY(menai_integer_to_long_long(v, &val) < 0)) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
\
                if ((width) < (int)sizeof(long long)) { \
                   long long max_val = (long long)((1ULL << ((width) * 8 - 1)) - 1); \
                   if (MENAI_UNLIKELY(val < -max_val - 1 || val > max_val)) { \
                       vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                       goto error; \
                   } \
                } \
                unsigned long long uval = (unsigned long long)val; \
                uint8_t enc[8]; \
                menai_bytes_encode_u64(enc, uval, (width), le); \
                if ((tag & 1) == 0 && dest == src0 && !b->owner && \
                        menai_get_pool_header((void *)b)->ob_refcnt == 1) { \
                    if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], enc, (width)) < 0)) { \
                        vm_err = MENAI_ERR_NOMEM; \
                        goto error; \
                    } \
                    break; \
                } \
                MenaiBytes *r = alloc_menai_bytes_from_append_multi(vs, b, uval, (width), le); \
                if (MENAI_UNLIKELY(!r)) { \
                    vm_err = MENAI_ERR_NOMEM; \
                    goto error; \
                } \
\
                menai_value_release(vs, frame_regs[dest]); \
                frame_regs[dest] = (MenaiValue *)r; \
            } else { \
                uint64_t uval_ull; \
                if (MENAI_UNLIKELY(menai_integer_to_uint64(v, &uval_ull) < 0)) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
\
                if (MENAI_UNLIKELY((width) < (int)sizeof(uint64_t) && uval_ull > (~0ULL >> (64 - (width) * 8)))) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
\
                uint8_t enc[8]; \
                menai_bytes_encode_u64(enc, uval_ull, (width), le); \
                if ((tag & 1) == 0 && dest == src0 && !b->owner && \
                        menai_get_pool_header((void *)b)->ob_refcnt == 1) { \
                    if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], enc, (width)) < 0)) { \
                        vm_err = MENAI_ERR_NOMEM; \
                        goto error; \
                    } \
                    break; \
                } \
                MenaiBytes *r = alloc_menai_bytes_from_append_multi(vs, b, uval_ull, (width), le); \
                if (MENAI_UNLIKELY(!r)) { \
                    vm_err = MENAI_ERR_NOMEM; \
                    goto error; \
                } \
\
                menai_value_release(vs, frame_regs[dest]); \
                frame_regs[dest] = (MenaiValue *)r; \
            } \
            break; \
        }

        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U16_LE, 2, 0, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U16_BE, 2, 0, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U24_LE, 3, 0, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U24_BE, 3, 0, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U32_LE, 4, 0, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U32_BE, 4, 0, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U64_LE, 8, 0, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_U64_BE, 8, 0, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I8, 1, 1, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I16_LE, 2, 1, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I16_BE, 2, 1, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I24_LE, 3, 1, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I24_BE, 3, 1, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I32_LE, 4, 1, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I32_BE, 4, 1, 0)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I64_LE, 8, 1, 1)
        BYTES_APPEND_MULTI(OP_BYTES_APPEND_I64_BE, 8, 1, 0)

#undef BYTES_APPEND_MULTI

        /*
         * Floating-point append helpers.  Each takes bytes and a float value,
         * encodes the IEEE-754 bit pattern into N bytes in the specified
         * endianness, appends them, and returns the new bytes.
         */
#define BYTES_APPEND_FLOAT(opcode_name, width, ctype, uint_bits_t, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(v))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_FLOAT; \
                goto error; \
            } \
\
            ctype fval = (ctype)menai_float_value(v); \
            uint_bits_t bits = 0; \
            memcpy(&bits, &fval, sizeof(ctype)); \
\
            MenaiBytes *r = alloc_menai_bytes_from_append_multi(vs, b, (unsigned long long)bits, (width), le); \
            if (MENAI_UNLIKELY(!r)) { \
                vm_err = MENAI_ERR_NOMEM; \
                goto error; \
            } \
\
            menai_value_release(vs, frame_regs[dest]); \
            frame_regs[dest] = (MenaiValue *)r; \
            break; \
        }

        BYTES_APPEND_FLOAT(OP_BYTES_APPEND_F32_LE, 4, float, uint32_t, 1)
        BYTES_APPEND_FLOAT(OP_BYTES_APPEND_F32_BE, 4, float, uint32_t, 0)
        BYTES_APPEND_FLOAT(OP_BYTES_APPEND_F64_LE, 8, double, uint64_t, 1)
        BYTES_APPEND_FLOAT(OP_BYTES_APPEND_F64_BE, 8, double, uint64_t, 0)

#undef BYTES_APPEND_FLOAT

        /*
         * Multi-byte write helpers.  Each takes bytes, offset, and integer value,
         * writes the encoded value at the offset, and returns the new bytes.
         * For signed variants the value range check uses the signed range.
         */
#define BYTES_WITH_MULTI(opcode_name, width, is_signed, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            int src2 = (int)(word & FIELD_MASK); \
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(v))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            ssize_t offset; \
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            ssize_t blen = b->length; \
            if (MENAI_UNLIKELY(offset < 0 || offset + (width) > blen)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            uint64_t uval_ull; \
            if (is_signed) { \
                long long val; \
                if (MENAI_UNLIKELY(menai_integer_to_long_long(v, &val) < 0)) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
\
                if ((width) < (int)sizeof(long long)) { \
                    long long max_val = (long long)((1ULL << ((width) * 8 - 1)) - 1); \
                    if (MENAI_UNLIKELY(val < -max_val - 1 || val > max_val)) { \
                        vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                        goto error; \
                    } \
                } \
                uval_ull = (uint64_t)val; \
            } else { \
                if (MENAI_UNLIKELY(menai_integer_to_uint64(v, &uval_ull) < 0)) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
\
                if ((width) < (int)sizeof(unsigned long long) && \
                        uval_ull > (~0ULL >> (64 - (width) * 8))) { \
                    vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE; \
                    goto error; \
                } \
            } \
            if ((tag & 1) == 0 && dest == src0 && !b->owner && \
                    menai_get_pool_header((void *)b)->ob_refcnt == 1) { \
                menai_bytes_encode_u64(b->inline_data + offset, uval_ull, (width), le); \
                b->hash = -1; \
                break; \
            } \
            MenaiBytes *r = alloc_menai_bytes_from_write_multi(vs, b, offset, uval_ull, (width), le); \
            if (MENAI_UNLIKELY(!r)) { \
                vm_err = MENAI_ERR_NOMEM; \
                goto error; \
            } \
\
            menai_value_release(vs, frame_regs[dest]); \
            frame_regs[dest] = (MenaiValue *)r; \
            break; \
        }

        BYTES_WITH_MULTI(OP_BYTES_WITH_U8, 1, 0, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U16_LE, 2, 0, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U16_BE, 2, 0, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U24_LE, 3, 0, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U24_BE, 3, 0, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U32_LE, 4, 0, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U32_BE, 4, 0, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U64_LE, 8, 0, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_U64_BE, 8, 0, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I8, 1, 1, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I16_LE, 2, 1, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I16_BE, 2, 1, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I24_LE, 3, 1, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I24_BE, 3, 1, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I32_LE, 4, 1, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I32_BE, 4, 1, 0)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I64_LE, 8, 1, 1)
        BYTES_WITH_MULTI(OP_BYTES_WITH_I64_BE, 8, 1, 0)

#undef BYTES_WITH_MULTI

        /*
         * Floating-point write helpers.  Each takes bytes, offset, and a float
         * value, writes the encoded IEEE-754 bit pattern at the offset, and
         * returns the new bytes.
         */
#define BYTES_WITH_FLOAT(opcode_name, width, ctype, uint_bits_t, le) \
        case opcode_name: { \
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1); \
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_BYTES; \
                goto error; \
            } \
\
            MenaiBytes *b = (MenaiBytes *)b_value; \
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK); \
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2); \
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_INTEGER; \
                goto error; \
            } \
\
            int src2 = (int)(word & FIELD_MASK); \
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4); \
            if (MENAI_UNLIKELY(!IS_MENAI_FLOAT(v))) { \
                vm_err = MENAI_ERR_TYPE_MISMATCH; \
                vm_expected_type = MENAI_OPT_FLOAT; \
                goto error; \
            } \
\
            ssize_t offset; \
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            ssize_t blen = b->length; \
            if (MENAI_UNLIKELY(offset < 0 || offset + (width) > blen)) { \
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS; \
                goto error; \
            } \
\
            ctype fval = (ctype)menai_float_value(v); \
            uint_bits_t bits = 0; \
            memcpy(&bits, &fval, sizeof(ctype)); \
\
            if ((tag & 1) == 0 && dest == src0 && !b->owner && \
                    menai_get_pool_header((void *)b)->ob_refcnt == 1) { \
                menai_bytes_encode_u64(b->inline_data + offset, (unsigned long long)bits, (width), le); \
                b->hash = -1; \
                break; \
            } \
            MenaiBytes *r = alloc_menai_bytes_from_write_multi(vs, b, offset, (unsigned long long)bits, (width), le); \
            if (MENAI_UNLIKELY(!r)) { \
                vm_err = MENAI_ERR_NOMEM; \
                goto error; \
            } \
\
            menai_value_release(vs, frame_regs[dest]); \
            frame_regs[dest] = (MenaiValue *)r; \
            break; \
        }

        BYTES_WITH_FLOAT(OP_BYTES_WITH_F32_LE, 4, float, uint32_t, 1)
        BYTES_WITH_FLOAT(OP_BYTES_WITH_F32_BE, 4, float, uint32_t, 0)
        BYTES_WITH_FLOAT(OP_BYTES_WITH_F64_LE, 8, double, uint64_t, 1)
        BYTES_WITH_FLOAT(OP_BYTES_WITH_F64_BE, 8, double, uint64_t, 0)

#undef BYTES_WITH_FLOAT

        /*
         * LEB128 read (unsigned).  Returns a two-element list (value next-offset).
         */
        case OP_BYTES_NTH_ULEB128: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t offset;
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t blen = b->length;
            if (MENAI_UNLIKELY(offset < 0 || offset >= blen)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            const uint8_t *d = b->data;
            unsigned long long result = 0;
            int shift = 0;
            ssize_t pos = offset;
            int byte;
            do {
                if (MENAI_UNLIKELY(pos >= blen)) {
                    vm_err = MENAI_ERR_TRUNCATED_LEB128;
                    goto error;
                }

                byte = d[pos];
                result |= ((unsigned long long)(byte & 0x7F)) << shift;
                shift += 7;
                pos++;
            } while (byte & 0x80);

            MenaiValue *val_result;
            if ((long long)result < 0) {
                /* Value exceeds LONG_MAX — use bigint path */
                MenaiBigInt big;
                menai_bigint_init(&big);
                vm_err = menai_bigint_from_uint64(vs, result, &big);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    goto error;
                }
                val_result = alloc_menai_integer_from_bigint(vs, big);
                if (MENAI_UNLIKELY(!val_result)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }
            } else {
                int64_t value = (int64_t)result;
                if (MENAI_LIKELY(menai_integer_fits_inline(value))) {
                    val_result = menai_make_inline_integer(value);
                } else {
                    val_result = alloc_menai_integer_from_int64(vs, value);
                    if (MENAI_UNLIKELY(!val_result)) {
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }
                }
            }

            MenaiValue *next_off = menai_make_inline_integer((int64_t)pos);
            MenaiList *inner = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!inner)) {
                menai_value_release(vs, (MenaiValue *)val_result);
                menai_value_release(vs, (MenaiValue *)next_off);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            inner->head = (MenaiValue *)next_off;
            inner->tail = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)inner->tail);
            inner->length = 1;

            MenaiList *lst = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!lst)) {
                menai_value_release(vs, (MenaiValue *)inner);
                menai_value_release(vs, (MenaiValue *)val_result);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            lst->head = (MenaiValue *)val_result;
            lst->tail = inner;
            lst->length = 2;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)lst;
            break;
        }

        /*
         * LEB128 append (unsigned).  Encodes value as unsigned LEB128 and appends.
         */
        case OP_BYTES_APPEND_ULEB128: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(v))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            uint64_t uval;
            if (MENAI_UNLIKELY(menai_integer_to_uint64(v, &uval) < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_ARGUMENT;
                goto error;
            }
            uint8_t buf[10];
            int nbytes = 0;
            do {
                buf[nbytes++] = (uint8_t)(uval & 0x7F);
                uval >>= 7;
            } while (uval != 0);

            for (int i = 0; i < nbytes - 1; i++) {
                buf[i] |= 0x80;
            }

            if ((tag & 1) == 0 && dest == src0 && !b->owner &&
                    menai_get_pool_header((void *)b)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], buf, nbytes) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiBytes *result = b;
            menai_value_retain((MenaiValue *)result);
            for (int i = 0; i < nbytes; i++) {
                MenaiBytes *next = alloc_menai_bytes_from_append_u8(vs, result, buf[i]);
                menai_value_release(vs, (MenaiValue *)result);
                if (MENAI_UNLIKELY(!next)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                result = next;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        /*
         * LEB128 read (signed).  Returns a two-element list (value next-offset).
         */
        case OP_BYTES_NTH_SLEB128: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *off_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(off_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t offset;
            if (MENAI_UNLIKELY(menai_integer_to_inline(off_val, &offset) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t blen = b->length;
            if (MENAI_UNLIKELY(offset < 0 || offset >= blen)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            const uint8_t *d = b->data;
            long long result = 0;
            int shift = 0;
            ssize_t pos = offset;
            int byte;
            do {
                if (MENAI_UNLIKELY(pos >= blen)) {
                    vm_err = MENAI_ERR_TRUNCATED_LEB128;
                    goto error;
                }

                byte = d[pos];
                result |= ((long long)(byte & 0x7F)) << shift;
                shift += 7;
                pos++;
            } while (byte & 0x80);

            /* Sign extend if the sign bit is set */
            if (shift < 64 && (byte & 0x40)) {
                result |= (long long)(-1LL) << shift;
            }

            int64_t value = (int64_t)result;
            MenaiValue *val_result;
            if (MENAI_LIKELY(menai_integer_fits_inline(value))) {
                val_result = menai_make_inline_integer(value);
            } else {
                val_result = alloc_menai_integer_from_int64(vs, value);
                if (MENAI_UNLIKELY(!val_result)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }
            }

            MenaiValue *next_off = menai_make_inline_integer((int64_t)pos);
            MenaiList *inner = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!inner)) {
                menai_value_release(vs, (MenaiValue *)val_result);
                menai_value_release(vs, (MenaiValue *)next_off);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            inner->head = (MenaiValue *)next_off;
            inner->tail = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)inner->tail);
            inner->length = 1;

            MenaiList *lst = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!lst)) {
                menai_value_release(vs, (MenaiValue *)inner);
                menai_value_release(vs, (MenaiValue *)val_result);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            lst->head = (MenaiValue *)val_result;
            lst->tail = inner;
            lst->length = 2;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)lst;
            break;
        }

        /*
         * LEB128 append (signed).  Encodes value as signed LEB128 and appends.
         */
        case OP_BYTES_APPEND_SLEB128: {
            MenaiValue *b_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_BYTES(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_BYTES;
                goto error;
            }

            MenaiBytes *b = (MenaiBytes *)b_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *v = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(v))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            long long val;
            if (MENAI_UNLIKELY(menai_integer_to_long_long(v, &val) < 0)) {
                vm_err = MENAI_ERR_OVERFLOW;
                goto error;
            }

            uint8_t buf[10];
            int nbytes = 0;
            int more = 1;
            while (more) {
                uint8_t byte = (uint8_t)(val & 0x7F);
                val >>= 7;
                if ((val == 0 && !(byte & 0x40)) || (val == -1 && (byte & 0x40))) {
                    more = 0;
                } else {
                    byte |= 0x80;
                }

                buf[nbytes++] = byte;
            }

            if ((tag & 1) == 0 && dest == src0 && !b->owner &&
                    menai_get_pool_header((void *)b)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_bytes_append_slot(vs, &frame_regs[dest], buf, nbytes) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiBytes *result = b;
            menai_value_retain((MenaiValue *)result);
            for (int i = 0; i < nbytes; i++) {
                MenaiBytes *next = alloc_menai_bytes_from_append_u8(vs, result, buf[i]);
                menai_value_release(vs, (MenaiValue *)result);
                if (MENAI_UNLIKELY(!next)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                result = next;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        case OP_LOAD_EMPTY_VECTOR: {
            MenaiValue *val = (MenaiValue *)vs->empty_vector;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_MAKE_VECTOR: {
            /*
             * MAKE_VECTOR src0:
             * src0 = element count.
             * Elements are staged in the outgoing zone, which begins at the
             * frame's local_count.
             */
            int n = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
            int base = frame->local_count;
            MenaiVector *r = alloc_menai_vector(vs, n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            /*
             * The staged element is handed over rather than copied: the outgoing
             * slot is dead once this instruction has read it, so the vector
             * takes over its reference and the slot is cleared.  Retaining
             * instead would leave a reference in the zone that nothing reads
             * again, costing a retain here and a release when the slot is next
             * staged into.
             */
            for (int i = 0; i < n; i++) {
                r->inline_data[i] = frame_regs[base + i];
                frame_regs[base + i] = menai_none();
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_VECTOR_FILL: {
            MenaiValue *count_val = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(count_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *elem = operand(constants_items, frame_regs, src1, tag & 2);
            ssize_t n;
            if (MENAI_UNLIKELY(menai_integer_to_inline(count_val, &n) < 0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(n < 0)) {
                vm_err = MENAI_ERR_VALUE_OUT_OF_RANGE;
                goto error;
            }

            /*
             * One allocation of exactly the final size: the elements are written
             * straight into it, so building n copies costs n stores rather than
             * a list of n cells and a conversion.  Each slot holds its own
             * reference, which the finaliser releases one at a time.
             */
            MenaiVector *r = alloc_menai_vector(vs, n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < n; i++) {
                menai_value_retain(elem);
                r->inline_data[i] = elem;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_VECTOR_P: {
            MenaiValue *bool_val = IS_MENAI_VECTOR(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_VECTOR_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *b = (MenaiVector *)b_value;
            MenaiValue *bool_val = menai_vector_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_VECTOR_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *b = (MenaiVector *)b_value;
            MenaiValue *bool_val = !menai_vector_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_VECTOR_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_VECTOR_NTH: {
            MenaiValue *v_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(v_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *v = (MenaiVector *)v_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *idx_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(idx_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(idx_val, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t vlen = v->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= vlen)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiValue *val = v->data[idx];
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_VECTOR_WITH: {
            MenaiValue *v_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(v_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *v = (MenaiVector *)v_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *idx_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(idx_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *val = operand(constants_items, frame_regs, src2, tag & 4);
            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(idx_val, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t vlen = v->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= vlen)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            /*
             * Replacing the element in place is unobservable only when nothing
             * else can see the vector, which needs all of:
             *
             *   - The result goes back into the register the vector came from,
             *     so that write consumes the single reference.  A count of one
             *     is not enough on its own.  In
             *
             *         (let ((a (vector 1 2 3)))
             *           (list a (vector-with a 0 8)))
             *
             *     a has one reference, held by the register that is still live
             *     below this instruction, and writing through it would change
             *     the value the program goes on to read as a.  Only the slot
             *     allocator knows when a reference is being consumed, and
             *     dest == src0 is the runtime-visible form of that.
             *
             *   - v owns its element array.  Writing through a slice view's data
             *     pointer would corrupt the vector it views, and a view can be
             *     uniquely owned.
             *
             *   - v has exactly one reference.  Every holder retains it —
             *     registers, the constant pool, closure captures and container
             *     elements alike — so a count of one means no other holder.
             *
             *   - val is not v itself, which would build a cyclic value that no
             *     reference count could reclaim.
             *
             * The tag test comes first because a constant src0 holds a pool
             * index, and comparing that index against dest would be meaningless.
             */
            if ((tag & 1) == 0 && dest == src0 && !v->owner &&
                    val != (MenaiValue *)v &&
                    menai_get_pool_header((void *)v)->ob_refcnt == 1) {
                /*
                 * Retain before release: val may be the element being displaced,
                 * or another element of the same vector, and either would be
                 * freed by the release below if its reference were dropped first.
                 */
                menai_value_retain(val);
                if (v->data[idx]) {
                    menai_value_release(vs, v->data[idx]);
                }

                v->data[idx] = val;

                /*
                 * The reference stays in the register: this instruction consumed
                 * it and produced the same object, so there is no destination to
                 * release and no new value to store.
                 */
                break;
            }

            MenaiVector *r = alloc_menai_vector_from_set(vs, v, idx, val);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < vlen; i++) {
                menai_value_retain(r->inline_data[i]);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_VECTOR_SLICE: {
            MenaiValue *v_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(v_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *v = (MenaiVector *)v_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *start_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(start_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *end_val = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(end_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t vlen = v->length;

            ssize_t start;
            if (MENAI_UNLIKELY(menai_integer_to_inline(start_val, &start) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            ssize_t end;
            if (MENAI_UNLIKELY(menai_integer_to_inline(end_val, &end) < 0)) {
                vm_err = MENAI_ERR_OFFSET_OUT_OF_BOUNDS;
                goto error;
            }

            if (MENAI_UNLIKELY(start < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(end < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(start > vlen)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(end > vlen)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(start > end)) {
                vm_err = MENAI_ERR_SLICE_START_AFTER_END;
                goto error;
            }

            MenaiVector *r = alloc_menai_vector_from_slice(vs, v, start, end);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_VECTOR_CONCAT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *b = (MenaiVector *)b_value;

            /*
             * Append in place when nothing else can observe the receiver.  The
             * conditions are OP_STRING_CONCAT's and OP_BYTES_CONCAT's: dest ==
             * src0 so the write consumes the single reference, a count of one,
             * and a value that owns its element array (a slice view's pointer
             * targets its owner's storage).
             *
             * `b != a` is the self-reference test every two-operand operation
             * needs: both operands may read the same register, so a count of one
             * does not exclude them being the same value.  Appending a vector to
             * itself has to read every element it writes, and a growth step
             * would move the storage out from under the source.  A vector also
             * cannot contain itself, so no cycle can arise from the copy.
             *
             * A vector is not hashable, so unlike bytes and strings there is no
             * cached hash to clear.
             */
            if ((tag & 1) == 0 && dest == src0 && !a->owner && b != a &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                if (MENAI_UNLIKELY(menai_vector_append_slot(vs, &frame_regs[dest], b) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                break;
            }

            MenaiVector *r = alloc_menai_vector_from_concat(vs, a, b);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            ssize_t la = a->length;
            ssize_t lb = b->length;
            for (ssize_t i = 0; i < la; i++) {
                menai_value_retain(r->inline_data[i]);
            }

            for (ssize_t i = 0; i < lb; i++) {
                menai_value_retain(r->inline_data[la + i]);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_VECTOR_EMPTY_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            MenaiValue *bool_val = a->length == 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_VECTOR_MEMBER_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            int found = 0;
            for (ssize_t i = 0; i < a->length; i++) {
                if (menai_value_equal(a->data[i], item)) {
                    found = 1;
                    break;
                }
            }

            MenaiValue *bool_val = found ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_VECTOR_INDEX: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            ssize_t found = -1;
            for (ssize_t i = 0; i < a->length; i++) {
                if (menai_value_equal(a->data[i], item)) {
                    found = i;
                    break;
                }
            }

            if (found == -1) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)found);
            break;
        }

        case OP_VECTOR_TO_LIST: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_VECTOR(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_VECTOR;
                goto error;
            }

            MenaiVector *a = (MenaiVector *)a_value;
            ssize_t n = a->length;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (ssize_t i = n - 1; i >= 0; i--) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(a->data[i]);
                cell->head = a->data[i];
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_TO_VECTOR: {
            MenaiValue *lst_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(lst_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *lst = (MenaiList *)lst_value;
            ssize_t n = lst->length;
            MenaiVector *r = alloc_menai_vector(vs, n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiList *cur = lst;
            ssize_t i = 0;
            while (cur->head) {
                menai_value_retain(cur->head);
                r->inline_data[i] = cur->head;
                i++;
                cur = cur->tail;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_P: {
            MenaiValue *bool_val = IS_MENAI_LIST(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_LIST_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *b = (MenaiList *)b_value;
            MenaiValue *bool_val = menai_list_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_LIST_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *b = (MenaiList *)b_value;
            MenaiValue *bool_val = !menai_list_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_LIST_NULL_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int is_null = (a->length == 0);
            MenaiValue *bool_val = is_null ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_LIST_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_LIST_FIRST: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            if (MENAI_UNLIKELY(!a->head)) {
                vm_err = MENAI_ERR_EMPTY_LIST;
                goto error;
            }

            MenaiValue *val = a->head;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LIST_REST: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            if (MENAI_UNLIKELY(!a->head)) {
                vm_err = MENAI_ERR_EMPTY_LIST;
                goto error;
            }

            MenaiList *r = a->tail;
            menai_value_retain((MenaiValue *)r);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_LAST: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            ssize_t n = a->length;
            if (MENAI_UNLIKELY(n == 0)) {
                vm_err = MENAI_ERR_EMPTY_LIST;
                goto error;
            }

            MenaiList *cur = a;
            while (--n) {
                cur = cur->tail;
            }

            MenaiValue *val = cur->head;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LIST_NTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t n = a->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= n)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiList *cur = a;
            for (ssize_t i = 0; i < idx; i++) {
                cur = cur->tail;
            }

            MenaiValue *val = cur->head;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_LIST_PREPEND: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            MenaiList *r = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            /*
             * The new cell takes the accumulator's reference over rather than
             * taking one of its own and having the slot release the old one,
             * which is what dest == src0 makes possible: the write consumes the
             * reference the slot held.  In
             *
             *     (fold-list (lambda (acc x) (list-prepend acc x)) (list) lst)
             *
             * the emitter writes the result straight back into the accumulator,
             * so that is the shape every fold that builds a list has, and the
             * retain and release it avoids cancel exactly.
             *
             * It is a transfer of this reference, not a claim of uniqueness, so
             * it holds even when something else also holds the list.  The tag
             * test comes first because a constant src0 holds a pool index, and
             * comparing that index against dest would be meaningless.
             */
            if ((tag & 1) == 0 && dest == src0) {
                menai_value_retain(item);
                r->head = item;
                r->tail = a;
                r->length = a->length + 1;

                frame_regs[dest] = (MenaiValue *)r;
                break;
            }

            menai_value_retain(item);
            r->head = item;
            r->tail = a;
            menai_value_retain((MenaiValue *)a);
            r->length = a->length + 1;

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_APPEND: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);

            /* Walk a forwards, copy each cell, then append item at the end */
            MenaiList *cur = a;
            MenaiList *first = NULL;
            MenaiList *prev = NULL;
            ssize_t remaining = a->length + 1;
            while (cur->head) {
                MenaiList *cell = alloc_menai_list(vs);
                if (!cell) {
                    if (first) {
                        menai_value_release(vs, (MenaiValue *)first);
                    }

                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->length = remaining;
                if (prev) {
                    prev->tail = cell;
                } else {
                    first = cell;
                }

                prev = cell;
                cur = cur->tail;
                remaining--;
            }

            MenaiList *last = alloc_menai_list(vs);
            if (!last) {
                if (first) {
                    menai_value_release(vs, (MenaiValue *)first);
                }

                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_retain(item);
            last->head = item;
            last->tail = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)last->tail);
            last->length = 1;
            if (prev) {
                prev->tail = last;
            } else {
                first = last;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)first;
            break;
        }

        case OP_LIST_WITH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *idx_val = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(idx_val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *val = operand(constants_items, frame_regs, src2, tag & 4);

            ssize_t idx;
            if (MENAI_UNLIKELY(menai_integer_to_inline(idx_val, &idx) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t n = a->length;
            if (MENAI_UNLIKELY(idx < 0 || idx >= n)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            /*
             * There is no in-place path: the cells after idx are shared with the
             * source, so the result's spine is never uniquely owned and writing
             * through it would be observable via a.  Copy the idx cells before
             * the target, put val in a fresh cell, and share a's tail from
             * idx + 1 on.  See ADR-0073.
             *
             * a stays reachable for the whole walk: the register that holds it is
             * released only after the new spine is complete.
             */
            MenaiList *cur = a;
            MenaiList *first = NULL;
            MenaiList *prev = NULL;
            ssize_t remaining = n;
            for (ssize_t i = 0; i < idx; i++) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    if (first) {
                        menai_value_release(vs, (MenaiValue *)first);
                    }

                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->length = remaining;
                if (prev) {
                    prev->tail = cell;
                } else {
                    first = cell;
                }

                prev = cell;
                cur = cur->tail;
                remaining--;
            }

            MenaiList *replaced = alloc_menai_list(vs);
            if (MENAI_UNLIKELY(!replaced)) {
                if (first) {
                    menai_value_release(vs, (MenaiValue *)first);
                }

                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_retain(val);
            replaced->head = val;
            replaced->tail = cur->tail;
            menai_value_retain((MenaiValue *)cur->tail);
            replaced->length = remaining;
            if (prev) {
                prev->tail = replaced;
            } else {
                first = replaced;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)first;
            break;
        }

        case OP_LIST_REVERSE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            MenaiList *cur = a;
            while (cur->head) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
                cur = cur->tail;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_CONCAT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *b = (MenaiList *)b_value;

            /* Walk a forwards, copy each cell, then chain b at the end */
            MenaiList *cur = a;
            MenaiList *first = NULL;
            MenaiList *prev = NULL;
            ssize_t remaining = a->length + b->length;
            while (cur->head) {
                MenaiList *cell = alloc_menai_list(vs);
                if (!cell) {
                    if (first) {
                        menai_value_release(vs, (MenaiValue *)first);
                    }
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->length = remaining;
                if (prev) {
                    prev->tail = cell;
                } else {
                    first = cell;
                }

                prev = cell;
                cur = cur->tail;
                remaining--;
            }

            menai_value_retain((MenaiValue *)b);
            if (prev) {
                prev->tail = b;
            } else {
                first = b;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)first;
            break;
        }

        case OP_LIST_MEMBER_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            int mem_found = 0;
            MenaiList *cur = a;
            while (cur->head) {
                int eq = menai_value_equal(cur->head, item);
                if (eq) {
                    mem_found = 1;
                    break;
                }

                cur = cur->tail;
            }

            MenaiValue *bool_val = mem_found ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_LIST_INDEX: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            ssize_t found = -1;
            ssize_t i = 0;
            MenaiList *cur = a;
            while (cur->head) {
                int eq = menai_value_equal(cur->head, item);
                if (eq) {
                    found = i;
                    break;
                }

                i++;
                cur = cur->tail;
            }

            if (found == -1) {
                MenaiValue *val = menai_none();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer((int64_t)found);
            break;
        }

        case OP_LIST_SLICE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *c = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(c))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t start;
            if (MENAI_UNLIKELY(menai_integer_to_inline(b, &start) < 0)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            ssize_t end;
            if (MENAI_UNLIKELY(menai_integer_to_inline(c, &end) < 0)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            ssize_t n = a->length;
            if (MENAI_UNLIKELY(start < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(end < 0)) {
                vm_err = MENAI_ERR_NEGATIVE_SLICE_INDEX;
                goto error;
            }

            if (MENAI_UNLIKELY(start > n)) {
                vm_err = MENAI_ERR_SLICE_START_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(end > n)) {
                vm_err = MENAI_ERR_SLICE_END_OUT_OF_RANGE;
                goto error;
            }

            if (MENAI_UNLIKELY(start > end)) {
                vm_err = MENAI_ERR_SLICE_START_AFTER_END;
                goto error;
            }

            /* Traverse to start, then take (end-start) elements */
            MenaiList *cur = a;
            for (ssize_t i = 0; i < start; i++) {
                cur = cur->tail;
            }

            MenaiList *first = NULL;
            MenaiList *prev = NULL;
            ssize_t remaining = end - start;
            for (ssize_t i = start; i < end; i++) {
                MenaiList *cell = alloc_menai_list(vs);
                if (!cell) {
                    if (first) {
                        menai_value_release(vs, (MenaiValue *)first);
                    }

                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(cur->head);
                cell->head = cur->head;
                cell->length = remaining;
                if (prev) {
                    prev->tail = cell;
                } else {
                    first = cell;
                }

                prev = cell;
                cur = cur->tail;
                remaining--;
            }

            if (!first) {
                first = menai_empty_list(vs);
                menai_value_retain((MenaiValue *)first);
            } else {
                prev->tail = menai_empty_list(vs);
                menai_value_retain((MenaiValue *)prev->tail);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)first;
            break;
        }

        case OP_LIST_WITHOUT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            MenaiList *first = NULL;
            MenaiList *prev = NULL;
            ssize_t kept = 0;
            MenaiList *cur = a;
            while (cur->head) {
                MenaiValue *e = cur->head;
                int eq = menai_value_equal(e, item);
                if (!eq) {
                    MenaiList *cell = alloc_menai_list(vs);
                    if (!cell) {
                        if (first) {
                            menai_value_release(vs, (MenaiValue *)first);
                        }

                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    menai_value_retain(e);
                    cell->head = e;
                    if (prev) {
                        prev->tail = cell;
                    } else {
                        first = cell;
                    }

                    prev = cell;
                    kept++;
                }

                cur = cur->tail;
            }

            /* Set lengths and tail now that we know the total count */
            ssize_t remaining = kept;
            cur = first;
            while (cur) {
                cur->length = remaining;
                remaining--;
                if (!cur->tail) {
                    cur->tail = menai_empty_list(vs);
                    menai_value_retain((MenaiValue *)cur->tail);
                    break;
                }
                cur = cur->tail;
            }

            if (!first) {
                first = menai_empty_list(vs);
                menai_value_retain((MenaiValue *)first);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)first;
            break;
        }

        case OP_LIST_TO_STRING: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRING(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRING;
                goto error;
            }

            MenaiString *b = (MenaiString *)b_value;

            /* Validate all elements are strings first. */
            ssize_t n = a->length;
            MenaiList *cur = a;
            while (cur->head) {
                if (MENAI_UNLIKELY(!IS_MENAI_STRING(cur->head))) {
                    vm_err = MENAI_ERR_LIST_TO_STRING_NOT_STRINGS;
                    goto error;
                }
                cur = cur->tail;
            }

            /*
             * A single element needs no separator and no copy: return it.  This
             * is the shape (list->string (map-list ...)) takes for a node with
             * one child, which a recursive encoder reaches once per level, and
             * copying there would copy the child's whole output twice for
             * nothing.  The element is immutable, so returning it is safe; the
             * extra reference stops the in-place append path from growing it.
             */
            if (n == 1) {
                MenaiValue *elem = a->head;
                menai_value_retain(elem);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = elem;
                break;
            }

            /* Compute total output length. */
            ssize_t sep_len = b->length;
            const uint32_t *sep_data = b->data;
            ssize_t total = (n > 0) ? (n - 1) * sep_len : 0;
            cur = a;
            while (cur->head) {
                MenaiString *elem = (MenaiString *)cur->head;
                total += elem->length;
                cur = cur->tail;
            }

            /*
             * Fill the result directly.  A staging buffer would copy the whole
             * concatenation into it and then copy it again into the string; the
             * elements stay reachable through `a` in its register, so they
             * cannot be collected while the result is being filled.
             */
            MenaiString *r = alloc_menai_string(vs, total);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            uint32_t *dst = r->data;
            cur = a;
            bool first = true;
            while (cur->head) {
                if (!first && sep_len > 0) {
                    memcpy(dst, sep_data, (size_t)sep_len * sizeof(uint32_t));
                    dst += sep_len;
                }

                MenaiString *elem = (MenaiString *)cur->head;
                ssize_t elen = elem->length;
                if (elen > 0) {
                    memcpy(dst, elem->data, (size_t)elen * sizeof(uint32_t));
                    dst += elen;
                }
                first = false;
                cur = cur->tail;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_LIST_TO_SET: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_LIST(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_LIST;
                goto error;
            }

            MenaiList *a = (MenaiList *)a_value;
            ssize_t n = a->length;
            MenaiSet *r = alloc_menai_set(vs, n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            vm_err = menai_ht_init(vs, &r->ht, n);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                goto error;
            }

            ssize_t out = 0;
            MenaiList *cur = a;
            while (cur->head) {
                MenaiValue *elem = cur->head;
                hash_t h = menai_value_hash(elem);
                if (h == -1) {
                    for (ssize_t k = 0; k < out; k++) {
                        menai_value_release(vs, (MenaiValue *)nelems[k]);
                    }

                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_UNHASHABLE_KEY;
                    goto error;
                }

                ssize_t existing = menai_ht_lookup(&r->ht, elem, h);
                if (existing < 0) {
                    menai_ht_insert(&r->ht, elem, h, out);
                    menai_value_retain(elem);
                    MenaiSetElement *se = alloc_menai_set_element(vs, elem, h);
                    if (!se) {
                        menai_value_release(vs, elem);
                        for (ssize_t k = 0; k < out; k++) {
                            menai_value_release(vs, (MenaiValue *)nelems[k]);
                        }

                        menai_value_release(vs, (MenaiValue *)r);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }

                    nelems[out] = se;
                    out++;
                }

                cur = cur->tail;
            }

            r->length = out;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_DICT_P: {
            MenaiValue *bool_val = IS_MENAI_DICT(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_DICT_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *b = (MenaiDict *)b_value;
            MenaiValue *bool_val = menai_dict_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_DICT_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *b = (MenaiDict *)b_value;
            MenaiValue *bool_val = !menai_dict_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_DICT_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_DICT_KEYS: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            ssize_t n = a->length;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (ssize_t i = n - 1; i >= 0; i--) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                MenaiValue *key = a->elements[i]->key;
                menai_value_retain(key);
                cell->head = key;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_DICT_VALUES: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            ssize_t n = a->length;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (ssize_t i = n - 1; i >= 0; i--) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                MenaiValue *value = a->elements[i]->value;
                menai_value_retain(value);
                cell->head = value;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_DICT_HAS_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *key = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(key);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            int has = (menai_ht_lookup(&a->ht, key, h) >= 0);
            MenaiValue *bool_val = has ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_DICT_GET: {
            /* src0=dict, src1=key, src2=default */
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *key = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(key);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t idx = menai_ht_lookup(&a->ht, key, h);
            if (idx < 0) {
                int src2 = (int)(word & FIELD_MASK);
                MenaiValue *val = operand(constants_items, frame_regs, src2, tag & 4);
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            MenaiValue *val = a->elements[idx]->value;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_DICT_WITH: {
            /* src0=dict, src1=key, src2=value */
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *key = operand(constants_items, frame_regs, src1, tag & 2);
            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *val = operand(constants_items, frame_regs, src2, tag & 4);
            hash_t h = menai_value_hash(key);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t replace_idx = menai_ht_lookup(&a->ht, key, h);
            ssize_t n = a->length;

            /*
             * Update in place when nothing else can observe the dictionary.  The
             * conditions are the same as OP_VECTOR_WITH's, minus the ownership test
             * (a dictionary has no slice views): dest == src0 so the write consumes
             * the single reference, and the count is one.  The value must not be the
             * dictionary itself, which would build a cycle; the key cannot be,
             * because a dictionary is unhashable and the hash test above rejects it.
             * See ADR-0063.
             */
            int exclusive = (tag & 1) == 0 && dest == src0 &&
                menai_get_pool_header((void *)a)->ob_refcnt == 1 &&
                val != (MenaiValue *)a;

            if (exclusive && replace_idx >= 0) {
                MenaiDictElement *old = a->elements[replace_idx];

                /*
                 * Elements are shared between dictionary versions, so replace one
                 * only if this element is unshared too.  Mutating it keeps the hash
                 * table slot valid without any work: the slot borrows the element's
                 * key, which is unchanged, and its index does not move.
                 */
                if (menai_get_pool_header((void *)old)->ob_refcnt == 1) {
                    menai_value_retain(val);
                    menai_value_release(vs, old->value);
                    old->value = val;
                    break;
                }

                menai_value_retain(key);
                menai_value_retain(val);
                MenaiDictElement *elem = alloc_menai_dict_element(vs, key, val, h);
                if (MENAI_UNLIKELY(!elem)) {
                    menai_value_release(vs, key);
                    menai_value_release(vs, val);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_ht_replace_key(&a->ht, h, replace_idx, key);
                a->elements[replace_idx] = elem;
                menai_value_release(vs, (MenaiValue *)old);
                break;
            }

            if (exclusive && replace_idx < 0 && n < a->cap) {
                /*
                 * Growing the table is fallible, so do it before the dictionary is
                 * changed.  It either succeeds, or leaves the table untouched and the
                 * error path releases an unchanged dictionary.
                 */
                if (MENAI_UNLIKELY(menai_ht_ensure(vs, &a->ht, n + 1) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(key);
                menai_value_retain(val);
                MenaiDictElement *elem = alloc_menai_dict_element(vs, key, val, h);
                if (MENAI_UNLIKELY(!elem)) {
                    menai_value_release(vs, key);
                    menai_value_release(vs, val);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                a->elements[n] = elem;
                a->length = n + 1;
                menai_ht_insert(&a->ht, elem->key, h, n);
                break;
            }

            ssize_t new_n = (replace_idx >= 0) ? n : n + 1;

            /*
             * A uniquely-owned dictionary that is out of room is grown geometrically,
             * so a sequence of appends copies 2n element pointers in total rather than
             * rebuilding at every step.  A shared dictionary gets a tight copy, so
             * slack is never carried by a value that will not be mutated again.
             */
            ssize_t new_cap = (exclusive && replace_idx < 0) ? new_n * 2 : new_n;
            MenaiDict *result = alloc_menai_dict(vs, new_cap);
            if (MENAI_UNLIKELY(!result)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiDictElement **nelems = result->elements;

            /* Create the new element for the set/updated entry. */
            menai_value_retain(key);
            menai_value_retain(val);
            MenaiDictElement *new_elem = alloc_menai_dict_element(vs, key, val, h);
            if (MENAI_UNLIKELY(!new_elem)) {
                menai_value_release(vs, key);
                menai_value_release(vs, val);
                menai_value_release(vs, (MenaiValue *)result);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            if (replace_idx >= 0) {
                for (ssize_t i = 0; i < n; i++) {
                    if (i == replace_idx) {
                        nelems[i] = new_elem;
                    } else {
                        MenaiDictElement *elem = a->elements[i];
                        menai_value_retain((MenaiValue *)elem);
                        nelems[i] = elem;
                    }
                }
            } else {
                for (ssize_t i = 0; i < n; i++) {
                    MenaiDictElement *elem = a->elements[i];
                    menai_value_retain((MenaiValue *)elem);
                    nelems[i] = elem;
                }

                nelems[n] = new_elem;
            }

            if (menai_ht_init(vs, &result->ht, new_n) < 0) {
                result->length = new_n;
                menai_value_release(vs, (MenaiValue *)result);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < new_n; i++) {
                menai_ht_insert(&result->ht, nelems[i]->key, nelems[i]->hash, i);
            }

            result->length = new_n;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)result;
            break;
        }

        case OP_DICT_WITHOUT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *key = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(key);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t remove_idx = menai_ht_lookup(&a->ht, key, h);
            if (remove_idx < 0) {
                MenaiValue *val = (MenaiValue *)a;
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            ssize_t n = a->length;
            ssize_t new_n = n - 1;

            /*
             * Remove in place when nothing else can observe the dictionary: the
             * entries after the removed one shift down, so every stored index
             * changes and the table has to be rebuilt, but that rebuild reuses the
             * existing slot array and the capacity does not change.
             */
            if ((tag & 1) == 0 && dest == src0 &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                /*
                 * Take the removed element before shifting, so it is the one
                 * released rather than whatever ends up in its slot.  The table
                 * borrows its key, so clear it before the release can run a
                 * finalizer.
                 */
                MenaiDictElement *removed = a->elements[remove_idx];
                menai_ht_clear(&a->ht);

                for (ssize_t i = remove_idx; i < new_n; i++) {
                    a->elements[i] = a->elements[i + 1];
                }

                a->elements[new_n] = NULL;
                a->length = new_n;
                menai_value_release(vs, (MenaiValue *)removed);

                for (ssize_t i = 0; i < new_n; i++) {
                    menai_ht_insert(&a->ht, a->elements[i]->key, a->elements[i]->hash, i);
                }

                break;
            }

            MenaiDict *r = alloc_menai_dict(vs, new_n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiDictElement **nelems = r->elements;

            for (ssize_t i = 0, j = 0; i < n; i++) {
                if (i == remove_idx) {
                    continue;
                }

                MenaiDictElement *elem = a->elements[i];
                menai_value_retain((MenaiValue *)elem);
                nelems[j] = elem;
                j++;
            }

            if (menai_ht_init(vs, &r->ht, new_n) < 0) {
                r->length = new_n;
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < new_n; i++) {
                menai_ht_insert(&r->ht, nelems[i]->key, nelems[i]->hash, i);
            }

            r->length = new_n;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_DICT_MERGE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *a = (MenaiDict *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_DICT(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_DICT;
                goto error;
            }

            MenaiDict *b = (MenaiDict *)b_value;
            ssize_t na = a->length;
            ssize_t nb = b->length;
            ssize_t cap = na + nb;

            /*
             * Merge into a when nothing else can observe it and it has room for the
             * worst case, which is every one of b's entries being new.  b must not be
             * a itself: a count of one does not exclude that, because both operands
             * may read the same register.  See ADR-0063.
             */
            int exclusive = (tag & 1) == 0 && dest == src0 &&
                menai_get_pool_header((void *)a)->ob_refcnt == 1 &&
                b != a;

            if (exclusive && a->cap >= cap) {
                /*
                 * Sizing the table for the worst case is the only fallible step, so it
                 * happens before any entry is touched.  Over-sizing is harmless.
                 */
                if (MENAI_UNLIKELY(menai_ht_ensure(vs, &a->ht, cap) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                ssize_t n = na;
                for (ssize_t i = 0; i < nb; i++) {
                    MenaiDictElement *elem = b->elements[i];
                    ssize_t idx = menai_ht_lookup(&a->ht, elem->key, elem->hash);
                    menai_value_retain((MenaiValue *)elem);

                    if (idx >= 0) {
                        /*
                         * b overrides a.  Share b's element and re-point the slot at
                         * its key before the old element can be freed, because the slot
                         * borrows that key.
                         */
                        MenaiDictElement *old = a->elements[idx];
                        a->elements[idx] = elem;
                        menai_ht_replace_key(&a->ht, elem->hash, idx, elem->key);
                        menai_value_release(vs, (MenaiValue *)old);
                    } else {
                        a->elements[n] = elem;
                        menai_ht_insert(&a->ht, elem->key, elem->hash, n);
                        n++;
                    }
                }

                a->length = n;
                break;
            }

            /*
             * A uniquely-owned dictionary that is out of room is given headroom, so a
             * fold of merges does not rebuild from scratch at every step.
             */
            MenaiDict *r = alloc_menai_dict(vs, exclusive ? cap * 2 : cap);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiDictElement **nelems = r->elements;

            ssize_t out = 0;

            /* Add a's entries, using b's value where b overrides */
            for (ssize_t i = 0; i < na; i++) {
                MenaiDictElement *elem = a->elements[i];
                ssize_t bi = menai_ht_lookup(&b->ht, elem->key, elem->hash);
                if (bi >= 0) {
                    /*
                     * b overrides a — share b's element directly.  It has the
                     * same key and hash (we just looked it up), and b's value.
                     */
                    elem = b->elements[bi];
                }

                menai_value_retain((MenaiValue *)elem);
                nelems[out] = elem;
                out++;
            }

            /* Add b's entries not in a */
            for (ssize_t i = 0; i < nb; i++) {
                MenaiDictElement *elem = b->elements[i];
                ssize_t ai = menai_ht_lookup(&a->ht, elem->key, elem->hash);
                if (ai < 0) {
                    /* b's entry not in a — share b's element directly */
                    menai_value_retain((MenaiValue *)elem);
                    nelems[out] = elem;
                    out++;
                }
            }

            if (menai_ht_init(vs, &r->ht, out) < 0) {
                r->length = out;
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < out; i++) {
                MenaiDictElement *elem = nelems[i];
                menai_ht_insert(&r->ht, elem->key, elem->hash, i);
            }

            r->length = out;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_P: {
            MenaiValue *bool_val = IS_MENAI_SET(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SET_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *b = (MenaiSet *)b_value;
            MenaiValue *bool_val = menai_set_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SET_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *b = (MenaiSet *)b_value;
            MenaiValue *bool_val = !menai_set_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SET_LENGTH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int64_t len = (int64_t)a->length;
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = menai_make_inline_integer(len);
            break;
        }

        case OP_SET_MEMBER_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(item);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t idx = menai_ht_lookup(&a->ht, item, h);
            MenaiValue *bool_val = idx >= 0 ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SET_WITH: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(item);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t existing = menai_ht_lookup(&a->ht, item, h);
            if (existing >= 0) {
                MenaiValue *val = (MenaiValue *)a;
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = (MenaiValue *)val;
                break;
            }

            ssize_t n = a->length;

            /*
             * Add in place when nothing else can observe the set.  A set has no
             * element it can hold itself — elements must be hashable and a set is not,
             * so the hash test above already excludes self-reference.  See ADR-0063.
             */
            int exclusive = (tag & 1) == 0 && dest == src0 &&
                menai_get_pool_header((void *)a)->ob_refcnt == 1;

            if (exclusive && n < a->cap) {
                if (MENAI_UNLIKELY(menai_ht_ensure(vs, &a->ht, n + 1) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                menai_value_retain(item);
                MenaiSetElement *elem = alloc_menai_set_element(vs, item, h);
                if (MENAI_UNLIKELY(!elem)) {
                    menai_value_release(vs, item);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                a->elements[n] = elem;
                a->length = n + 1;
                menai_ht_insert(&a->ht, elem->value, h, n);
                break;
            }

            /*
             * A uniquely-owned set that is out of room is grown geometrically, so a
             * sequence of additions copies 2n element pointers in total rather than
             * rebuilding at every step.  A shared set gets a tight copy.
             */
            ssize_t new_cap = exclusive ? (n + 1) * 2 : n + 1;
            MenaiSet *r = alloc_menai_set(vs, new_cap);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            for (ssize_t i = 0; i < n; i++) {
                MenaiSetElement *elem = a->elements[i];
                menai_value_retain((MenaiValue *)elem);
                nelems[i] = elem;
            }

            menai_value_retain(item);
            MenaiSetElement *new_elem = alloc_menai_set_element(vs, item, h);
            if (MENAI_UNLIKELY(!new_elem)) {
                menai_value_release(vs, item);
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            nelems[n] = new_elem;
            r->length = n + 1;
            vm_err = menai_ht_init(vs, &r->ht, n + 1);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < n + 1; i++) {
                menai_ht_insert(&r->ht, nelems[i]->value, nelems[i]->hash, i);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_WITHOUT: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *item = operand(constants_items, frame_regs, src1, tag & 2);
            hash_t h = menai_value_hash(item);
            if (MENAI_UNLIKELY(h == -1)) {
                vm_err = MENAI_ERR_UNHASHABLE_KEY;
                goto error;
            }

            ssize_t remove_idx = menai_ht_lookup(&a->ht, item, h);
            if (remove_idx < 0) {
                MenaiValue *val = (MenaiValue *)a;
                menai_value_retain(val);
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = val;
                break;
            }

            ssize_t n = a->length;
            ssize_t new_n = n - 1;

            /*
             * Remove in place when nothing else can observe the set: the elements
             * after the removed one shift down, so every stored index changes and the
             * table is rebuilt in its existing allocation.
             */
            if ((tag & 1) == 0 && dest == src0 &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                MenaiSetElement *removed = a->elements[remove_idx];
                menai_ht_clear(&a->ht);

                for (ssize_t i = remove_idx; i < new_n; i++) {
                    a->elements[i] = a->elements[i + 1];
                }

                a->elements[new_n] = NULL;
                a->length = new_n;
                menai_value_release(vs, (MenaiValue *)removed);

                for (ssize_t i = 0; i < new_n; i++) {
                    menai_ht_insert(&a->ht, a->elements[i]->value, a->elements[i]->hash, i);
                }

                break;
            }

            MenaiSet *r = alloc_menai_set(vs, new_n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            for (ssize_t i = 0, j = 0; i < n; i++) {
                if (i == remove_idx) {
                    continue;
                }

                MenaiSetElement *elem = a->elements[i];
                menai_value_retain((MenaiValue *)elem);
                nelems[j] = elem;
                j++;
            }

            r->length = new_n;
            vm_err = menai_ht_init(vs, &r->ht, new_n);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < new_n; i++) {
                menai_ht_insert(&r->ht, nelems[i]->value, nelems[i]->hash, i);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_UNION: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *b = (MenaiSet *)b_value;
            ssize_t na = a->length;
            ssize_t nb = b->length;
            ssize_t cap = na + nb;

            /*
             * Add b's members into a when nothing else can observe a and it has room
             * for the worst case.  b must not be a itself, since both operands may
             * read the same register.  See ADR-0063.
             */
            int exclusive = (tag & 1) == 0 && dest == src0 &&
                menai_get_pool_header((void *)a)->ob_refcnt == 1 &&
                b != a;

            if (exclusive && a->cap >= cap) {
                if (MENAI_UNLIKELY(menai_ht_ensure(vs, &a->ht, cap) < 0)) {
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                ssize_t n = na;
                for (ssize_t i = 0; i < nb; i++) {
                    MenaiSetElement *elem = b->elements[i];
                    if (menai_ht_lookup(&a->ht, elem->value, elem->hash) < 0) {
                        menai_value_retain((MenaiValue *)elem);
                        a->elements[n] = elem;
                        menai_ht_insert(&a->ht, elem->value, elem->hash, n);
                        n++;
                    }
                }

                a->length = n;
                break;
            }

            MenaiSet *r = alloc_menai_set(vs, exclusive ? cap * 2 : cap);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            ssize_t out = 0;
            for (ssize_t i = 0; i < na; i++) {
                MenaiSetElement *elem = a->elements[i];
                menai_value_retain((MenaiValue *)elem);
                nelems[out] = elem;
                out++;
            }

            for (ssize_t i = 0; i < nb; i++) {
                MenaiSetElement *elem = b->elements[i];
                ssize_t in_a = menai_ht_lookup(&a->ht, elem->value, elem->hash);
                if (in_a < 0) {
                    menai_value_retain((MenaiValue *)elem);
                    nelems[out] = elem;
                    out++;
                }
            }

            r->length = out;
            vm_err = menai_ht_init(vs, &r->ht, out);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < out; i++) {
                menai_ht_insert(&r->ht, nelems[i]->value, nelems[i]->hash, i);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_INTERSECTION: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *b = (MenaiSet *)b_value;
            ssize_t na = a->length;

            /*
             * Intersect into a when nothing else can observe it.  The result is never
             * larger than a, so this needs no capacity and cannot fail part-way: the
             * surviving members are compacted down and the table is rebuilt in its
             * existing allocation, because every stored index changes.
             */
            if ((tag & 1) == 0 && dest == src0 && b != a &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                /*
                 * Clear before releasing anything: the table borrows the keys of the
                 * members being dropped.
                 */
                menai_ht_clear(&a->ht);

                ssize_t out = 0;
                for (ssize_t i = 0; i < na; i++) {
                    MenaiSetElement *elem = a->elements[i];
                    if (menai_ht_lookup(&b->ht, elem->value, elem->hash) >= 0) {
                        a->elements[out] = elem;
                        out++;
                    } else {
                        menai_value_release(vs, (MenaiValue *)elem);
                    }
                }

                for (ssize_t i = out; i < na; i++) {
                    a->elements[i] = NULL;
                }

                a->length = out;
                for (ssize_t i = 0; i < out; i++) {
                    menai_ht_insert(&a->ht, a->elements[i]->value, a->elements[i]->hash, i);
                }

                break;
            }

            MenaiSet *r = alloc_menai_set(vs, na);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            ssize_t out = 0;
            for (ssize_t i = 0; i < na; i++) {
                MenaiSetElement *elem = a->elements[i];
                ssize_t in_b = menai_ht_lookup(&b->ht, elem->value, elem->hash);
                if (in_b >= 0) {
                    menai_value_retain((MenaiValue *)elem);
                    nelems[out] = elem;
                    out++;
                }
            }

            r->length = out;
            vm_err = menai_ht_init(vs, &r->ht, out);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < out; i++) {
                menai_ht_insert(&r->ht, nelems[i]->value, nelems[i]->hash, i);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_DIFFERENCE: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *b = (MenaiSet *)b_value;
            ssize_t na = a->length;

            /*
             * Subtract in place when nothing else can observe a.  Like intersection the
             * result is never larger than a, so no capacity is needed: the surviving
             * members are compacted down and the table is rebuilt in its existing
             * allocation.
             */
            if ((tag & 1) == 0 && dest == src0 && b != a &&
                    menai_get_pool_header((void *)a)->ob_refcnt == 1) {
                menai_ht_clear(&a->ht);

                ssize_t out = 0;
                for (ssize_t i = 0; i < na; i++) {
                    MenaiSetElement *elem = a->elements[i];
                    if (menai_ht_lookup(&b->ht, elem->value, elem->hash) < 0) {
                        a->elements[out] = elem;
                        out++;
                    } else {
                        menai_value_release(vs, (MenaiValue *)elem);
                    }
                }

                for (ssize_t i = out; i < na; i++) {
                    a->elements[i] = NULL;
                }

                a->length = out;
                for (ssize_t i = 0; i < out; i++) {
                    menai_ht_insert(&a->ht, a->elements[i]->value, a->elements[i]->hash, i);
                }

                break;
            }

            MenaiSet *r = alloc_menai_set(vs, na);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiSetElement **nelems = r->elements;
            ssize_t out = 0;
            for (ssize_t i = 0; i < na; i++) {
                MenaiSetElement *elem = a->elements[i];
                ssize_t in_b = menai_ht_lookup(&b->ht, elem->value, elem->hash);
                if (in_b < 0) {
                    menai_value_retain((MenaiValue *)elem);
                    nelems[out] = elem;
                    out++;
                }
            }

            r->length = out;
            vm_err = menai_ht_init(vs, &r->ht, out);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (ssize_t i = 0; i < out; i++) {
                menai_ht_insert(&r->ht, nelems[i]->value, nelems[i]->hash, i);
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_SET_SUBSET_P: {
            MenaiValue *superset_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(superset_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *superset = (MenaiSet *)superset_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *subset_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(subset_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *subset = (MenaiSet *)subset_value;
            if (subset->length > superset->length) {
                MenaiValue *bool_val = menai_boolean_false();
                menai_value_release(vs, frame_regs[dest]);
                frame_regs[dest] = bool_val;
                break;
            }

            int is_subset = 1;
            for (ssize_t i = 0; i < subset->length; i++) {
                MenaiSetElement *elem = subset->elements[i];
                ssize_t idx = menai_ht_lookup(&superset->ht, elem->value, elem->hash);
                if (idx < 0) {
                    is_subset = 0;
                    break;
                }
            }

            MenaiValue *bool_val = is_subset ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_SET_TO_LIST: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_SET(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SET;
                goto error;
            }

            MenaiSet *a = (MenaiSet *)a_value;
            ssize_t set_n = a->length;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (ssize_t i = set_n - 1; i >= 0; i--) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                MenaiSetElement *elem = a->elements[i];
                menai_value_retain(elem->value);
                cell->head = elem->value;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_RANGE: {
            /* src0=start, src1=end, src2=step — all integers */
            MenaiValue *a = (MenaiValue *)operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(a))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b = (MenaiValue *)operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(b))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *c = (MenaiValue *)operand(constants_items, frame_regs, src2, tag & 4);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(c))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            int64_t start, end, step;
            vm_err = menai_integer_to_int64(a, &start);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            vm_err = menai_integer_to_int64(b, &end);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            vm_err = menai_integer_to_int64(c, &step);
            if (MENAI_UNLIKELY(vm_err < 0)) {
                goto error;
            }

            if (MENAI_UNLIKELY(step == 0)) {
                vm_err = MENAI_ERR_RANGE_ZERO_STEP;
                goto error;
            }

            /* Compute length */
            ssize_t n = 0;
            if (step > 0 && end > start) {
                n = (end - start + step - 1) / step;
            } else if (step < 0 && end < start) {
                n = (start - end - step - 1) / (-step);
            }

            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            int64_t val = start + (int64_t)(n - 1) * step;
            for (ssize_t i = 0; i < n; i++) {
                MenaiValue *mi;
                if (MENAI_LIKELY(menai_integer_fits_inline(val))) {
                    mi = menai_make_inline_integer(val);
                } else {
                    mi = alloc_menai_integer_from_int64(vs, val);
                    if (MENAI_UNLIKELY(!mi)) {
                        menai_value_release(vs, (MenaiValue *)r);
                        vm_err = MENAI_ERR_NOMEM;
                        goto error;
                    }
                }

                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)mi);
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                cell->head = (MenaiValue *)mi;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
                val -= step;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_MAKE_LIST: {
            /*
             * MAKE_LIST src0:
             * src0 = element count.
             * Elements are staged in the outgoing zone, which begins at the
             * frame's local_count.
             */
            int n = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
            int base = frame->local_count;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (int i = n - 1; i >= 0; i--) {
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                cell->head = frame_regs[base + i];
                frame_regs[base + i] = menai_none();
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_MAKE_SET: {
            /*
             * MAKE_SET src0:
             * src0 = element count.
             * Elements are staged in the outgoing zone, which begins at the
             * frame's local_count.
             *
             * Duplicate elements are silently dropped, keeping the first
             * occurrence, matching the documented set semantics.
             */
            int n = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
            int base = frame->local_count;
            MenaiSet *r = alloc_menai_set(vs, n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            if (n > 0) {
                vm_err = menai_ht_init(vs, &r->ht, n);
                if (MENAI_UNLIKELY(vm_err < 0)) {
                    r->length = 0;
                    menai_value_release(vs, (MenaiValue *)r);
                    goto error;
                }
            }

            ssize_t out = 0;
            for (int i = 0; i < n; i++) {
                MenaiValue *elem = frame_regs[base + i];
                hash_t h = menai_value_hash(elem);
                if (MENAI_UNLIKELY(h == -1)) {
                    vm_err = MENAI_ERR_UNHASHABLE_KEY;
                    r->length = out;
                    menai_value_release(vs, (MenaiValue *)r);
                    goto error;
                }

                if (menai_ht_lookup(&r->ht, elem, h) >= 0) {
                    /*
                     * Duplicate element: keep the first occurrence only, and
                     * drop the reference the outgoing slot held, because no
                     * collection is going to take it over.
                     */
                    frame_regs[base + i] = menai_none();
                    menai_value_release(vs, elem);
                    continue;
                }

                MenaiSetElement *se = alloc_menai_set_element(vs, elem, h);
                if (!se) {
                    r->length = out;
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                frame_regs[base + i] = menai_none();
                r->elements[out] = se;
                menai_ht_insert(&r->ht, elem, h, out);
                out++;
            }

            r->length = out;

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_MAKE_DICT: {
            /*
             * MAKE_DICT src0:
             * src0 = pair count.
             * Pairs are interleaved as k0, v0, k1, v1, ... in the outgoing zone,
             * which begins at the frame's local_count.
             *
             * Duplicate keys are collapsed last-wins: a later pair with a key
             * already present replaces the earlier value but keeps the earlier
             * position.  Duplicate constant keys are rejected at compile time;
             * this is the runtime backstop for keys that are not constant.
             */
            int n = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
            int base = frame->local_count;
            MenaiDict *r = alloc_menai_dict(vs, (ssize_t)n);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            MenaiDictElement **elems = r->elements;

            if (menai_ht_init(vs, &r->ht, (ssize_t)n) < 0) {
                r->length = 0;
                menai_value_release(vs, (MenaiValue *)r);
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            ssize_t out = 0;
            for (int i = 0; i < n; i++) {
                MenaiValue *k = frame_regs[base + i * 2];
                MenaiValue *v = frame_regs[base + i * 2 + 1];
                hash_t h = menai_value_hash(k);
                if (MENAI_UNLIKELY(h == -1)) {
                    vm_err = MENAI_ERR_UNHASHABLE_KEY;
                    r->length = out;
                    menai_value_release(vs, (MenaiValue *)r);
                    goto error;
                }

                MenaiDictElement *elem = alloc_menai_dict_element(vs, k, v, h);
                if (!elem) {
                    r->length = out;
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                /*
                 * The element owns the two staged references now, so the
                 * outgoing slots are cleared.  k and v stay valid as C locals
                 * because the element holds them until it is released.
                 */
                frame_regs[base + i * 2] = menai_none();
                frame_regs[base + i * 2 + 1] = menai_none();

                ssize_t existing = menai_ht_lookup(&r->ht, k, h);
                if (existing >= 0) {
                    /* Key already present — replace its value, keep its position. */
                    menai_value_release(vs, (MenaiValue *)elems[existing]);
                    elems[existing] = elem;

                    /*
                     * The hash table slot for this key holds a borrowed
                     * reference to the old element's key, which was just
                     * released.  Re-point it at the replacement element's key
                     * so the slot does not dangle.
                     */
                    menai_ht_replace_key(&r->ht, h, existing, elem->key);
                } else {
                    elems[out] = elem;
                    menai_ht_insert(&r->ht, elem->key, elem->hash, out);
                    out++;
                }
            }

            r->length = out;

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_MAKE_STRUCT: {
            /*
             * MAKE_STRUCT src0:
             * src0 = field count.
             * The outgoing zone begins at the frame's local_count: slot 0 holds
             * the MenaiStructType descriptor and slot j + 1 holds field j.
             *
             * The field slots are handed over, as in the other MAKE_* opcodes.
             * Slot 0 is not: the constructor retains the type descriptor
             * itself, so the reference staged from the constant pool stays
             * where it is.
             */
            int base = frame->local_count;
            /*
             * The descriptor is staged in the outgoing zone rather than in an
             * operand position, so the generated contract check cannot cover
             * it: the staged slot is read here.
             */
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(frame_regs[base]))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                goto error;
            }

            MenaiStructType *struct_type = (MenaiStructType *)frame_regs[base];
            int n_fields = (int)((word >> SRC0_SHIFT) & FIELD_MASK);
            MenaiStruct *instance = alloc_menai_struct(vs, struct_type, n_fields);
            if (MENAI_UNLIKELY(!instance)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            for (int i = 0; i < n_fields; i++) {
                instance->items[i] = frame_regs[base + 1 + i];
                frame_regs[base + 1 + i] = menai_none();
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)instance;
            break;
        }

        case OP_MAKE_ENUM: {
            /*
             * MAKE_ENUM src0, src1:
             * src0 = the MenaiEnumType descriptor: a register, or a constant-pool
             *        index when the fold pass has folded it (tag bit 0).
             * src1 = compile-time variant index.
             *
             * Nothing is marshalled into the outgoing zone: the type descriptor
             * is the only operand and the variant index is an immediate.
             */
            MenaiValue *enum_type_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(enum_type_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *enum_type = (MenaiEnumType *)enum_type_value;
            int variant_index = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiEnum *instance = alloc_menai_enum(vs, enum_type, variant_index);
            if (MENAI_UNLIKELY(!instance)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)instance;
            break;
        }

        case OP_STRUCT_P: {
            MenaiValue *bool_val = IS_MENAI_STRUCT(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCT_IS_INSTANCE_P: {
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *sval = (MenaiStruct *)sval_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *stype_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(stype_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *stype = (MenaiStructType *)stype_value;
            int tag_a = ((MenaiStructType *)sval->struct_type)->tag;
            int tag_b = stype->tag;
            MenaiValue *bool_val = tag_a == tag_b ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCT_GET: {
            /* src1 holds a MenaiSymbol field name */
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *sval = (MenaiStruct *)sval_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *field_sym_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(field_sym_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *field_sym = (MenaiSymbol *)field_sym_value;
            MenaiStructType *stype = sval->struct_type;
            MenaiString *field_name = field_sym->name;
            hash_t h = menai_string_hash(field_name);
            int fi = (int)menai_ht_lookup(&stype->field_ht, (MenaiValue *)field_name, h);
            if (MENAI_UNLIKELY(fi < 0)) {
                vm_err = MENAI_ERR_STRUCT_FIELD_NOT_FOUND;
                goto error;
            }

            MenaiValue *fv = sval->items[fi];
            menai_value_retain(fv);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = fv;
            break;
        }

        case OP_STRUCT_GET_INDEXED: {
            /* src1 holds a MenaiInteger field index */
            MenaiValue *val = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(val))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *fidx = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(fidx))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t fi;
            if (MENAI_UNLIKELY(menai_integer_to_inline(fidx, &fi) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t nf = ((MenaiStruct *)val)->nfields;
            if (MENAI_UNLIKELY(fi < 0 || fi >= nf)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            MenaiValue *fv = ((MenaiStruct *)val)->items[fi];
            menai_value_retain(fv);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = fv;
            break;
        }

        case OP_STRUCT_WITH: {
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *sval = (MenaiStruct *)sval_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *field_sym_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_SYMBOL(field_sym_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_SYMBOL;
                goto error;
            }

            MenaiSymbol *field_sym = (MenaiSymbol *)field_sym_value;
            MenaiStructType *stype = sval->struct_type;
            MenaiString *field_name = field_sym->name;
            hash_t h = menai_string_hash(field_name);
            int fi = (int)menai_ht_lookup(&stype->field_ht, (MenaiValue *)field_name, h);
            if (MENAI_UNLIKELY(fi < 0)) {
                vm_err = MENAI_ERR_STRUCT_FIELD_NOT_FOUND;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *new_val = operand(constants_items, frame_regs, src2, tag & 4);

            /*
             * Replace the field in place when nothing else can observe the struct: no
             * field count changes, so no capacity is involved.  See
             * menai_struct_set_exclusive for the conditions.
             */
            if ((tag & 1) == 0 && dest == src0 &&
                    menai_get_pool_header((void *)sval)->ob_refcnt == 1 &&
                    new_val != (MenaiValue *)sval) {
                menai_struct_set_exclusive(vs, sval, fi, new_val);
                break;
            }

            MenaiStruct *r = alloc_menai_struct_from_set_operation(vs, sval, fi, new_val);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRUCT_WITH_INDEXED: {
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *sval = (MenaiStruct *)sval_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *index_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_INTEGER(index_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_INTEGER;
                goto error;
            }

            ssize_t fi;
            if (MENAI_UNLIKELY(menai_integer_to_inline(index_value, &fi) < 0)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            ssize_t nf = sval->nfields;
            if (MENAI_UNLIKELY(fi < 0 || fi >= nf)) {
                vm_err = MENAI_ERR_INDEX_OUT_OF_RANGE;
                goto error;
            }

            int src2 = (int)(word & FIELD_MASK);
            MenaiValue *new_val = operand(constants_items, frame_regs, src2, tag & 4);

            /*
             * Replace the field in place when nothing else can observe the struct: no
             * field count changes, so no capacity is involved.  See
             * menai_struct_set_exclusive for the conditions.
             */
            if ((tag & 1) == 0 && dest == src0 &&
                    menai_get_pool_header((void *)sval)->ob_refcnt == 1 &&
                    new_val != (MenaiValue *)sval) {
                menai_struct_set_exclusive(vs, sval, (int)fi, new_val);
                break;
            }

            MenaiStruct *r = alloc_menai_struct_from_set_operation(vs, sval, fi, new_val);
            if (MENAI_UNLIKELY(!r)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRUCT_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *a = (MenaiStruct *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *b = (MenaiStruct *)b_value;
            MenaiValue *bool_val = menai_struct_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCT_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *a = (MenaiStruct *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *b = (MenaiStruct *)b_value;
            MenaiValue *bool_val = !menai_struct_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCT_TYPE: {
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCT(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCT;
                goto error;
            }

            MenaiStruct *sval = (MenaiStruct *)sval_value;
            MenaiValue *val = (MenaiValue *)sval->struct_type;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_STRUCTTYPE_NAME: {
            MenaiValue *sval_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(sval_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *sval = (MenaiStructType *)sval_value;
            MenaiValue *val = (MenaiValue *)sval->name;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_STRUCTTYPE_FIELDS: {
            MenaiValue *st_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(st_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *st = (MenaiStructType *)st_value;
            int n = st->nfields;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (int i = n - 1; i >= 0; i--) {
                MenaiSymbol *sym = alloc_menai_symbol(vs, st->fields[i].name);
                if (MENAI_UNLIKELY(!sym)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }
                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)sym);
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                cell->head = (MenaiValue *)sym;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        case OP_STRUCTTYPE_P: {
            MenaiValue *bool_val = IS_MENAI_STRUCTTYPE(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCTTYPE_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *a = (MenaiStructType *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *b = (MenaiStructType *)b_value;
            MenaiValue *bool_val = menai_structtype_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_STRUCTTYPE_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *a = (MenaiStructType *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_STRUCTTYPE(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_STRUCTTYPE;
                goto error;
            }

            MenaiStructType *b = (MenaiStructType *)b_value;
            MenaiValue *bool_val = !menai_structtype_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUM_P: {
            MenaiValue *bool_val = IS_MENAI_ENUM(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUM_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *a = (MenaiEnum *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *b = (MenaiEnum *)b_value;
            MenaiValue *bool_val = menai_enum_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUM_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *a = (MenaiEnum *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *b = (MenaiEnum *)b_value;
            MenaiValue *bool_val = !menai_enum_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUM_VARIANT: {
            MenaiValue *e_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(e_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *e = (MenaiEnum *)e_value;
            MenaiEnumType *et = e->enum_type;
            MenaiSymbol *sym = alloc_menai_symbol(vs, et->variants[e->variant_index].name);
            if (MENAI_UNLIKELY(!sym)) {
                vm_err = MENAI_ERR_NOMEM;
                goto error;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)sym;
            break;
        }

        case OP_ENUM_TYPE: {
            MenaiValue *e_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(e_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *e = (MenaiEnum *)e_value;
            MenaiValue *val = (MenaiValue *)e->enum_type;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        /*
         * Variant indices are meaningful only relative to their enum type, so
         * the two enum types are compared by tag.
         */
        case OP_ENUM_IS_INSTANCE_P: {
            MenaiValue *e_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUM(e_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUM;
                goto error;
            }

            MenaiEnum *e = (MenaiEnum *)e_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *etype_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(etype_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *etype = (MenaiEnumType *)etype_value;
            int tag_a = ((MenaiEnumType *)e->enum_type)->tag;
            int tag_b = etype->tag;
            MenaiValue *bool_val = tag_a == tag_b ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUMTYPE_P: {
            MenaiValue *bool_val = IS_MENAI_ENUMTYPE(operand(constants_items, frame_regs, src0, tag & 1)) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUMTYPE_EQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *a = (MenaiEnumType *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *b = (MenaiEnumType *)b_value;
            MenaiValue *bool_val = menai_enumtype_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUMTYPE_NEQ_P: {
            MenaiValue *a_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(a_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *a = (MenaiEnumType *)a_value;
            int src1 = (int)((word >> SRC1_SHIFT) & FIELD_MASK);
            MenaiValue *b_value = operand(constants_items, frame_regs, src1, tag & 2);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(b_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *b = (MenaiEnumType *)b_value;
            MenaiValue *bool_val = !menai_enumtype_equal(a, b) ? menai_boolean_true() : menai_boolean_false();
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = bool_val;
            break;
        }

        case OP_ENUMTYPE_NAME: {
            MenaiValue *ev_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(ev_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *ev = (MenaiEnumType *)ev_value;
            MenaiValue *val = (MenaiValue *)ev->name;
            menai_value_retain(val);
            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = val;
            break;
        }

        case OP_ENUMTYPE_VARIANTS: {
            MenaiValue *et_value = operand(constants_items, frame_regs, src0, tag & 1);
            if (MENAI_UNLIKELY(!IS_MENAI_ENUMTYPE(et_value))) {
                vm_err = MENAI_ERR_TYPE_MISMATCH;
                vm_expected_type = MENAI_OPT_ENUMTYPE;
                goto error;
            }

            MenaiEnumType *et = (MenaiEnumType *)et_value;
            int n = et->nvariants;
            MenaiList *r = menai_empty_list(vs);
            menai_value_retain((MenaiValue *)r);
            for (int i = n - 1; i >= 0; i--) {
                MenaiSymbol *sym = alloc_menai_symbol(vs, et->variants[i].name);
                if (MENAI_UNLIKELY(!sym)) {
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                MenaiList *cell = alloc_menai_list(vs);
                if (MENAI_UNLIKELY(!cell)) {
                    menai_value_release(vs, (MenaiValue *)sym);
                    menai_value_release(vs, (MenaiValue *)r);
                    vm_err = MENAI_ERR_NOMEM;
                    goto error;
                }

                cell->head = (MenaiValue *)sym;
                cell->tail = r;
                cell->length = r->length + 1;
                r = cell;
            }

            menai_value_release(vs, frame_regs[dest]);
            frame_regs[dest] = (MenaiValue *)r;
            break;
        }

        default:
            vm_err = MENAI_ERR_UNIMPLEMENTED_OPCODE;
            goto error;
        }

        continue;

error:
        /*
         * Capture the call stack backtrace before releasing frames.
         * Walk from the current (deepest) frame up to the sentinel,
         * recording function name, source line, and source file from
         * each frame's code object.  The strings are copied onto the state's
         * allocator because the code objects are released below and the bridge
         * runs after execute_loop returns; the bridge returns them with
         * menai_vm_mem_free after converting them to Python objects.
         */
        vs->error.backtrace_count = 0;
        for (int d = frame_depth; d >= 1 && vs->error.backtrace_count < MENAI_MAX_BACKTRACE; d--) {
            MenaiCodeObject *co = frames[d].code_obj;
            if (co) {
                int bt_idx = vs->error.backtrace_count;
                vs->error.backtrace_names[bt_idx] = menai_vm_strdup(vs, co->name);
                vs->error.backtrace_lines[bt_idx] = co->source_line;
                vs->error.backtrace_files[bt_idx] = menai_vm_strdup(vs, co->source_file);
                vs->error.backtrace_count++;
            }
        }

        /*
         * Capture a register snapshot of each live frame, before the frames
         * are released.  Each register value is retained so it survives until
         * the bridge converts it; the bridge releases it afterwards.  This lets
         * our caller inspect the exact register contents that led to the failure,
         * which the error code alone does not reveal.
         */
        vs->error.frame_dump_count = 0;
        for (int d = frame_depth; d >= 1 && vs->error.frame_dump_count < MENAI_MAX_ERROR_FRAMES; d--) {
            Frame *f = &frames[d];
            if (!f->code_obj) {
                continue;
            }

            int dump_idx = vs->error.frame_dump_count;
            MenaiErrorFrameDump *dump = &vs->error.frame_dump[dump_idx];
            dump->name = menai_vm_strdup(vs, f->code_obj->name);
            dump->ip = (d == frame_depth) ? cur_ip : f->ip;
            dump->reg_count = f->local_count;
            dump->regs = NULL;
            if (f->local_count > 0) {
                dump->regs = (MenaiValue **)menai_pool_alloc(vs, (size_t)f->local_count * sizeof(MenaiValue *));
                if (!dump->regs) {
                    /* Out of memory: drop the dump rather than fail the error. */
                    menai_vm_mem_free(vs, dump->name);
                    dump->name = NULL;
                    dump->reg_count = 0;
                    continue;
                }

                for (int r = 0; r < f->local_count; r++) {
                    MenaiValue *v = f->frame_regs[r];
                    menai_value_retain(v);
                    dump->regs[r] = v;
                }
            }

            vs->error.frame_dump_count++;
        }

        /* Release all live frames above the sentinel. */
        for (int d = frame_depth; d >= 1; d--) {
            if (frames[d].code_obj) {
                menai_code_object_release(vs, frames[d].code_obj);
            }
        }

        vs->error.code = vm_err;
        vs->error.opcode = opcode;
        vs->error.ip = cur_ip;
        vs->error.call_depth = frame_depth;
        vs->error.user_value = vm_user_value;
        vs->error.expected_type = vm_expected_type;
        vs->error.arity_expected = vm_arity_expected;
        vs->error.arity_actual = vm_arity_actual;
        vs->error.arity_callee = menai_vm_strdup(vs, vm_arity_callee);
        return NULL;
    }
}

/*
 * menai_vm_clear_cancel — atomically clear the cancellation flag.
 *
 * Called at the start of a new evaluation so that a cancellation requested
 * while no evaluation was in flight does not affect the next one.
 */
void
menai_vm_clear_cancel(MenaiVMState *vs)
{
    vs->_cancel_flag = 0;
}

/*
 * menai_vm_cancel — atomically set the cancellation flag in the VM state.
 * Thread-safe: may be called from a different thread while the VM is
 * executing (the GIL is released during execution).
 */
void
menai_vm_cancel(MenaiVMState *vs)
{
    vs->_cancel_flag = 1;
}

/*
 * error_reset — return the error record to its initial state, releasing what
 * the last run left in it.
 *
 * The record owns everything it holds: the raised value, the callee name, the
 * backtrace strings, the register snapshots and their frame names.  Releasing
 * them here is what makes a run that is never inspected leak nothing, and what
 * makes a double release impossible: a consumer that takes something out of
 * the record clears the slot it took it from.
 */
static void
error_reset(MenaiVMState *vs)
{
    MenaiVMError *err = &vs->error;

    if (err->user_value != NULL) {
        menai_value_release(vs, err->user_value);
    }

    menai_vm_mem_free(vs, err->arity_callee);

    for (int i = 0; i < err->backtrace_count; i++) {
        menai_vm_mem_free(vs, (char *)err->backtrace_names[i]);
        menai_vm_mem_free(vs, (char *)err->backtrace_files[i]);
    }

    for (int i = 0; i < err->frame_dump_count; i++) {
        MenaiErrorFrameDump *dump = &err->frame_dump[i];
        if (dump->regs != NULL) {
            for (int r = 0; r < dump->reg_count; r++) {
                menai_value_release(vs, dump->regs[r]);
            }

            menai_pool_free(vs, dump->regs);
        }

        menai_vm_mem_free(vs, dump->name);
    }

    err->code = MENAI_OK;
    err->opcode = 0;
    err->ip = 0;
    err->call_depth = 0;
    err->user_value = NULL;
    err->expected_type = MENAI_OPT_UNRESTRICTED;
    err->arity_expected = -1;
    err->arity_actual = -1;
    err->arity_callee = NULL;
    err->backtrace_count = 0;
    err->frame_dump_count = 0;
}

/*
 * run_native — allocate the register file, enter the loop and tear down.
 *
 * The register file, its publication on the state, the release of every slot
 * and the final collection are the same for a program and for a host call;
 * only the frame the loop starts in differs.  Returns a new reference to the
 * result, or NULL on error, in which case vs->error is filled in.
 */
static MenaiValue *
run_native(MenaiVMState *vs, MenaiCodeObject *code, const MenaiValue *const *entry_args,
           size_t entry_nargs, MenaiFunction *entry_function)
{
    error_reset(vs);

    if (entry_function == NULL) {
        /* Size and zero the trace arrays for this code tree (no-op if disabled). */
        if (MENAI_UNLIKELY(menai_vm_prepare_trace(vs, code) != MENAI_OK)) {
            vs->error.code = MENAI_ERR_NOMEM;
            return NULL;
        }

    } else if (MENAI_UNLIKELY(reserve_trace(vs, code) != MENAI_OK)) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    size_t needed = (size_t)code->local_count + code->outgoing_arg_slots;
    if (entry_nargs > needed) {
        /* A variadic callee's excess arguments occupy slots of their own. */
        needed = entry_nargs;
    }

    size_t num_regs = INITIAL_REG_CAPACITY;
    if (needed > num_regs) {
        num_regs = needed;
    }
    MenaiValue **regs = (MenaiValue **)menai_pool_alloc(vs, num_regs * sizeof(MenaiValue *));
    if (MENAI_UNLIKELY(!regs)) {
        vs->error.code = MENAI_ERR_NOMEM;
        return NULL;
    }

    for (size_t i = 0; i < num_regs; i++) {
        regs[i] = menai_none();
    }

    /*
     * Publish the register file on the VM state so that alloc_menai_function
     * can trigger periodic GC using these registers as roots.  Cleared after
     * execute_loop returns, before the register file is released and freed.
     */
    vs->regs = regs;
    vs->num_regs = num_regs;

    MenaiValue *result = execute_loop(vs, code, entry_args, entry_nargs, entry_function);

    regs = vs->regs;
    num_regs = vs->num_regs;
    vs->regs = NULL;

    MENAI_GC_LOG(
        "TEARDOWN after execute_loop registry_count=%zd threshold=%zd num_regs=%zu\n",
        vs->_closure_registry_count, vs->_gc_threshold, num_regs);

    for (size_t i = 0; i < num_regs; i++) {
        menai_value_release(vs, regs[i]);
    }

    menai_pool_free(vs, regs);

    MENAI_GC_LOG(
        "TEARDOWN after reg release registry_count=%zd (pre final GC)\n",
        vs->_closure_registry_count);

    menai_closure_gc_collect(vs, result);

    MENAI_GC_LOG(
        "TEARDOWN after final GC registry_count=%zd\n",
        vs->_closure_registry_count);

    return result;
}

/*
 * menai_vm_execute_native — native entry point for a program.
 *
 * Executes code with no arguments.  Returns a new reference to the result, or
 * NULL on error.  On error, vs->error is filled in.
 */
MenaiValue *
menai_vm_execute_native(MenaiVMState *vs, MenaiCodeObject *code)
{
    return run_native(vs, code, NULL, 0, NULL);
}

/*
 * menai_vm_call_native — native entry point for a call.
 *
 * Calls a function value with arguments the embedder supplied.  The arity is
 * checked here rather than left to the frame setup, because a refusal must
 * report itself through vs->error rather than reach an assertion inside the
 * loop.  Returns a new reference to the result, or NULL on error.
 */
MenaiValue *
menai_vm_call_native(MenaiVMState *vs, MenaiValue *function, const MenaiValue *const *args, size_t nargs)
{
    error_reset(vs);

    if (!IS_MENAI_FUNCTION(function)) {
        vs->error.code = MENAI_ERR_NOT_CALLABLE;
        return NULL;
    }

    MenaiFunction *callee = (MenaiFunction *)function;
    MenaiCodeObject *code = callee->bytecode;

    int expected = code->is_variadic ? code->param_count - 1 : code->param_count;
    if ((int)nargs != expected && !(code->is_variadic && (int)nargs > expected)) {
        vs->error.code = MENAI_ERR_ARITY_MISMATCH;
        vs->error.arity_expected = expected;
        vs->error.arity_actual = (int)nargs;
        return NULL;
    }

    return run_native(vs, code, args, nargs, callee);
}
