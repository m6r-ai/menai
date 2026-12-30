/*
 * menai_vm_c.h
 */
#ifndef MENAI_VM_C_H
#define MENAI_VM_C_H

#include <limits.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifndef NDEBUG
#include <assert.h>
#elif !defined(assert)
/*
 * A shipped image does not abort (ADR-0091 D6) and a freestanding environment
 * need not provide <assert.h>, so with NDEBUG the assert() the sources use
 * becomes the no-op the standard says it is.
 */
#define assert(condition) ((void)0)
#endif

#ifndef _MSC_VER
#include <sys/types.h>
#endif

#include "menai_vm.h"

#ifdef MENAI_DEBUG_MAGIC
#include <stdio.h>
#include <stdlib.h>
#endif

#ifdef _MSC_VER

typedef ptrdiff_t ssize_t;
#define SSIZE_MAX PTRDIFF_MAX

/* MSVC deprecates strdup (POSIX) in favour of _strdup. */
#define strdup _strdup

#endif

/*
 * Every target the VM supports has 64-bit pointers.  A MenaiValue is a tagged
 * word whose 61-bit inline integer payload fills the whole space above the tag,
 * so a 32-bit build would truncate every one of them rather than fail; ssize_t is
 * assumed to be as wide as int64_t wherever the two are used together.  Both
 * assumptions are checked here instead of being left to the build matrix.
 */
_Static_assert(sizeof(void *) == 8, "the C VM requires 64-bit pointers for tagged inline integers");
_Static_assert(sizeof(ssize_t) == sizeof(int64_t), "ssize_t and int64_t must be the same width");

/*
 * menai_strlen — strlen, for a core that links no libc beyond the freestanding
 * subset (ADR-0091 D6).  The compiler lowers memcpy, memset, memmove and
 * memcmp itself and the freestanding environment supplies them; strlen is a
 * plain call, so the core carries its own.
 */
static inline size_t
menai_strlen(const char *s)
{
    const char *p = s;
    while (*p != '\0') {
        p++;
    }

    return (size_t)(p - s);
}

/*
 * Branch prediction hints.
 *
 * MENAI_LIKELY is for a test that normally succeeds as part of doing work: the
 * inline integer fast paths in the arithmetic opcodes are the whole of its use.
 *
 * MENAI_UNLIKELY is for a test whose true edge leaves the opcode without doing
 * its work, which is every error and exceptional path: allocation failure, an
 * arity or type mismatch, a range, slice, radix or offset violation, a division
 * by zero, an unhashable key.  A branch nested inside an already-cold block is
 * not a candidate; the outer test is the one that costs.
 *
 * They are enabled for GCC only.  Clang defines __GNUC__ for compatibility, so
 * the test has to exclude it by name: with the hints enabled clang compiles this
 * VM slower on the benchmark corpus, because it feeds the probabilities to its
 * block placer and execute_loop grows by 4-5% at -O2.  A compiler that defines
 * neither __GNUC__ nor __clang__ gets the plain expression.
 */
#if defined(__GNUC__) && !defined(__clang__)
#define MENAI_LIKELY(x) __builtin_expect(!!(x), 1)
#define MENAI_UNLIKELY(x) __builtin_expect(!!(x), 0)
#else
#define MENAI_LIKELY(x) (x)
#define MENAI_UNLIKELY(x) (x)
#endif

/*
 * Host byte order detection.
 *
 * MENAI_LITTLE_ENDIAN is defined to 1 on a little-endian host and 0 on a
 * big-endian host.  GCC and Clang expose __BYTE_ORDER__; MSVC only targets
 * little-endian platforms.
 */
#if defined(__BYTE_ORDER__) && defined(__ORDER_BIG_ENDIAN__)
#if __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
#define MENAI_LITTLE_ENDIAN 0
#else
#define MENAI_LITTLE_ENDIAN 1
#endif
#elif defined(_MSC_VER)
#define MENAI_LITTLE_ENDIAN 1
#else
#error "Cannot determine host byte order; define MENAI_LITTLE_ENDIAN"
#endif

/*
 * Byte-swap primitives.
 *
 * These unconditionally reverse the byte order of the argument.  GCC and
 * Clang lower __builtin_bswap* to a single instruction; MSVC does the same
 * for _byteswap_*.
 */
static inline uint16_t
menai_bswap16(uint16_t v)
{
#if defined(__GNUC__) || defined(__clang__)
    return __builtin_bswap16(v);
#else
    return _byteswap_ushort(v);
#endif
}

static inline uint32_t
menai_bswap32(uint32_t v)
{
#if defined(__GNUC__) || defined(__clang__)
    return __builtin_bswap32(v);
#else
    return _byteswap_ulong(v);
#endif
}

static inline uint64_t
menai_bswap64(uint64_t v)
{
#if defined(__GNUC__) || defined(__clang__)
    return __builtin_bswap64(v);
#else
    return _byteswap_uint64(v);
#endif
}

/*
 * Byte-swap a 24-bit value held in the low three bytes of a uint32_t.
 * There is no single-instruction swap for 24 bits; reversing the low three
 * bytes of a 32-bit swap and shifting down gives the same result.
 */
static inline uint32_t
menai_bswap24(uint32_t v)
{
    return menai_bswap32(v) >> 8;
}

/*
 * Endian conversion helpers.
 *
 * Each converts between the named byte order and host order.  They are
 * correct on both little- and big-endian hosts: a conversion swaps only when
 * the named order differs from the host order.
 */
static inline uint16_t
menai_u16_le_to_host(uint16_t v)
{
#if MENAI_LITTLE_ENDIAN
    return v;
#else
    return menai_bswap16(v);
#endif
}

static inline uint16_t
menai_u16_be_to_host(uint16_t v)
{
#if MENAI_LITTLE_ENDIAN
    return menai_bswap16(v);
#else
    return v;
#endif
}

static inline uint16_t
menai_u16_host_to_le(uint16_t v)
{
    return menai_u16_le_to_host(v);
}

static inline uint16_t
menai_u16_host_to_be(uint16_t v)
{
    return menai_u16_be_to_host(v);
}

static inline uint32_t
menai_u24_le_to_host(uint32_t v)
{
#if MENAI_LITTLE_ENDIAN
    return v;
#else
    return menai_bswap24(v);
#endif
}

static inline uint32_t
menai_u24_be_to_host(uint32_t v)
{
#if MENAI_LITTLE_ENDIAN
    return menai_bswap24(v);
#else
    return v;
#endif
}

static inline uint32_t
menai_u24_host_to_le(uint32_t v)
{
    return menai_u24_le_to_host(v);
}

static inline uint32_t
menai_u24_host_to_be(uint32_t v)
{
    return menai_u24_be_to_host(v);
}

static inline uint32_t
menai_u32_le_to_host(uint32_t v)
{
#if MENAI_LITTLE_ENDIAN
    return v;
#else
    return menai_bswap32(v);
#endif
}

static inline uint32_t
menai_u32_be_to_host(uint32_t v)
{
#if MENAI_LITTLE_ENDIAN
    return menai_bswap32(v);
#else
    return v;
#endif
}

static inline uint32_t
menai_u32_host_to_le(uint32_t v)
{
    return menai_u32_le_to_host(v);
}

static inline uint32_t
menai_u32_host_to_be(uint32_t v)
{
    return menai_u32_be_to_host(v);
}

static inline uint64_t
menai_u64_le_to_host(uint64_t v)
{
#if MENAI_LITTLE_ENDIAN
    return v;
#else
    return menai_bswap64(v);
#endif
}

static inline uint64_t
menai_u64_be_to_host(uint64_t v)
{
#if MENAI_LITTLE_ENDIAN
    return menai_bswap64(v);
#else
    return v;
#endif
}

static inline uint64_t
menai_u64_host_to_le(uint64_t v)
{
    return menai_u64_le_to_host(v);
}

static inline uint64_t
menai_u64_host_to_be(uint64_t v)
{
    return menai_u64_be_to_host(v);
}

/*
 * menai_bytes_decode_u64 — read `width` bytes at src as an unsigned integer
 * in the requested byte order.  width must be 1, 2, 3, 4 or 8; le selects
 * little-endian (non-zero) or big-endian (zero).  Correct on both host orders.
 */
static inline unsigned long long
menai_bytes_decode_u64(const uint8_t *src, int width, int le)
{
    switch (width) {
    case 1:
        return (unsigned long long)src[0];
    case 2: {
        uint16_t v;
        memcpy(&v, src, sizeof(v));
        return (unsigned long long)(le ? menai_u16_le_to_host(v) : menai_u16_be_to_host(v));
    }
    case 3: {
        uint32_t v;
#if MENAI_LITTLE_ENDIAN
        v = (uint32_t)src[0] | ((uint32_t)src[1] << 8) | ((uint32_t)src[2] << 16);
#else
        v = ((uint32_t)src[0] << 16) | ((uint32_t)src[1] << 8) | (uint32_t)src[2];
#endif
        return (unsigned long long)(le ? menai_u24_le_to_host(v) : menai_u24_be_to_host(v));
    }
    case 4: {
        uint32_t v;
        memcpy(&v, src, sizeof(v));
        return (unsigned long long)(le ? menai_u32_le_to_host(v) : menai_u32_be_to_host(v));
    }
    case 8: {
        uint64_t v;
        memcpy(&v, src, sizeof(v));
        return (unsigned long long)(le ? menai_u64_le_to_host(v) : menai_u64_be_to_host(v));
    }
    default:
        return 0;
    }
}

/*
 * menai_bytes_encode_u64 — write `value` into `width` bytes at dest in the
 * requested byte order.  width must be 1, 2, 3, 4 or 8; le selects
 * little-endian (non-zero) or big-endian (zero).  Correct on both host orders.
 */
static inline void
menai_bytes_encode_u64(uint8_t *dest, unsigned long long value, int width, int le)
{
    switch (width) {
    case 1:
        dest[0] = (uint8_t)value;
        break;
    case 2: {
        uint16_t v = (uint16_t)value;
        v = le ? menai_u16_host_to_le(v) : menai_u16_host_to_be(v);
        memcpy(dest, &v, sizeof(v));
        break;
    }
    case 3: {
        uint32_t v = (uint32_t)value;
        v = le ? menai_u24_host_to_le(v) : menai_u24_host_to_be(v);
#if MENAI_LITTLE_ENDIAN
        dest[0] = (uint8_t)v;
        dest[1] = (uint8_t)(v >> 8);
        dest[2] = (uint8_t)(v >> 16);
#else
        dest[0] = (uint8_t)(v >> 16);
        dest[1] = (uint8_t)(v >> 8);
        dest[2] = (uint8_t)v;
#endif
        break;
    }
    case 4: {
        uint32_t v = (uint32_t)value;
        v = le ? menai_u32_host_to_le(v) : menai_u32_host_to_be(v);
        memcpy(dest, &v, sizeof(v));
        break;
    }
    case 8: {
        uint64_t v = (uint64_t)value;
        v = le ? menai_u64_host_to_le(v) : menai_u64_host_to_be(v);
        memcpy(dest, &v, sizeof(v));
        break;
    }
    }
}

/*
 * MenaiType — the type tag for a Menai value.  uint16_t is sufficient for
 * the current types and leaves room for future additions.  The values are
 * chosen to be distinct and non-zero so that a zeroed ob_type is
 * unambiguously not a valid type.  Note that the allocator does not write
 * ob_type on free, so ob_type == 0 does not by itself detect use-after-free;
 * MENAI_DEBUG_MAGIC is the mechanism that does.
 */
typedef uint16_t MenaiType;

/*
 * MenaiPoolHeader — hidden header prepended to every block allocated through
 * the pool allocator (menai_pool_alloc).  Stored immediately before the
 * user-visible pointer.
 *
 * `bucket` serves two purposes, because the block's size must be recoverable
 * when the block is freed and there is no room for a separate size field:
 *
 *   bucket >= 0   a pooled block; its size is 1 << (bucket + MENAI_POOL_LOG_MIN_SIZE).
 *                 menai_pool_free routes it back to that free-list.
 *   bucket <= -2  an out-of-pool block; its size class is (-bucket - 2), so its
 *                 size is 1 << (-bucket - 2).  menai_pool_free returns it to malloc.
 *
 * The size is rounded up to a power of two in the out-of-pool case.  That is an
 * approximation, which is all the allocation budget needs: the budget exists to
 * stop a runaway program exhausting the process, not to account exactly.
 *
 * When a block is in the free-list, the link is threaded through the first
 * sizeof(void *) bytes of the user data area (not the header).
 *
 * Padded to sizeof(void *) so the user-visible pointer remains properly
 * aligned for any type.
 */
typedef struct {
    int16_t bucket;                     /* pool bucket index, or a negative size class */
    MenaiType ob_type;                  /* Only used for reference counted objects */
    uint32_t ob_refcnt;                 /* Only used for reference counted objects */
} MenaiPoolHeader;

/*
 * Magic-field use-after-free detection.
 *
 * When MENAI_DEBUG_MAGIC is defined, every MenaiValue and MenaiCodeObject
 * carries a uint32_t ob_magic field set to MENAI_MAGIC_ALIVE at allocation
 * and cleared to 0 in the finalizer before the block is freed or returned
 * to the pool.  MENAI_CHECK_MAGIC aborts if the field does not match,
 * catching use-after-free and double-free at the point of access.
 *
 * When MENAI_DEBUG_MAGIC is not defined the field, the setter, and the
 * check macro all compile away to nothing — zero overhead, no struct
 * layout change.
 */
#ifdef MENAI_DEBUG_MAGIC
#define MENAI_MAGIC_ALIVE 0x4d454e41u  /* "MENA" */
#define MENAI_CHECK_MAGIC(ptr) \
    do { \
        if ((ptr)->ob_magic != MENAI_MAGIC_ALIVE) { \
            fprintf(stderr, "MENAI: bad magic 0x%08x at %s:%d (use-after-free?)\n", \
                    (unsigned)(ptr)->ob_magic, __FILE__, __LINE__); \
            abort(); \
        } \
    } while (0)
#define MENAI_SET_MAGIC(ptr) ((ptr)->ob_magic = MENAI_MAGIC_ALIVE)
#define MENAI_CLEAR_MAGIC(ptr) ((ptr)->ob_magic = 0)
#define MENAI_MAGIC_FIELD uint32_t ob_magic;
#else
#define MENAI_CHECK_MAGIC(ptr) ((void)0)
#define MENAI_SET_MAGIC(ptr) ((void)0)
#define MENAI_CLEAR_MAGIC(ptr) ((void)0)
#define MENAI_MAGIC_FIELD
#endif

/*
 * GC / teardown tracing.
 *
 * MENAI_DEBUG_GC logs the closure collector's entry state, every value it
 * frees in Phase 4, and the register-release/collection ordering in the
 * per-execution teardown.  It exists to diagnose lifetime bugs that only
 * surface when a MenaiVMState is reused across many execute() calls, where
 * the registry and _gc_threshold persist between executions and the
 * mid-execution collector fires on a code path the fresh-VM tests never take.
 */
#ifdef MENAI_DEBUG_GC
#define MENAI_GC_LOG(...) fprintf(stderr, __VA_ARGS__)
#else
#define MENAI_GC_LOG(...) ((void)0)
#endif

#ifdef MENAI_DEBUG_LEAKS
/*
 * Leak detector — chained hash set of all live MenaiValue * pointers.
 *
 * When MENAI_DEBUG_LEAKS is defined, menai_value_alloc registers every block it
 * returns and menai_value_free unregisters it.  At VM teardown, any pointer still
 * in the set (excluding known singletons) is a leak.
 *
 * Uses chained hashing (one malloc'd node per entry) rather than open
 * addressing so that deletion is O(1) — unlink a node from its bucket.
 * The extra allocation per entry is irrelevant for a debug-only tool.
 */
typedef struct MenaiLeakNode {
    void *ptr;                          /* tracked pointer */
    struct MenaiLeakNode *next;         /* next node in the same bucket */
} MenaiLeakNode;

typedef struct {
    MenaiLeakNode **buckets;            /* array of bucket heads; NULL = empty bucket */
    ssize_t bucket_count;               /* power of 2, or 0 */
    ssize_t count;                      /* number of live entries */
} MenaiLeakSet;
#endif

#define MENAITYPE_NONE 0x0001
#define MENAITYPE_BOOLEAN 0x0002
#define MENAITYPE_FUNCTION 0x0003
#define MENAITYPE_SYMBOL 0x0004
#define MENAITYPE_STRING 0x0005
#define MENAITYPE_INTEGER 0x0006
#define MENAITYPE_FLOAT 0x0007
#define MENAITYPE_LIST 0x0009
#define MENAITYPE_DICT 0x000a
#define MENAITYPE_SET 0x000b
#define MENAITYPE_STRUCT 0x000c
#define MENAITYPE_STRUCTTYPE 0x000d
#define MENAITYPE_BYTES 0x000e
#define MENAITYPE_DICT_ELEMENT 0x000f
#define MENAITYPE_SET_ELEMENT 0x0010
#define MENAITYPE_VECTOR 0x0011
#define MENAITYPE_ENUMTYPE 0x0013

/*
 * Immediate value tags.
 *
 * A MenaiValue * is a machine word that is either a pointer to a pool block or
 * an immediate.  A pool pointer always has its low three bits clear: the pool
 * prepends sizeof(MenaiPoolHeader) (8 bytes) to a block of at least
 * MENAI_POOL_MIN_SIZE bytes, and malloc returns storage aligned for any type,
 * so the user-visible pointer is 8-byte aligned.  Those three bits carry the
 * tag.  Tag zero means "heap object"; every other tag means the word is an
 * immediate whose entire meaning is the word itself.
 *
 * Immediates are pure data.  They are never allocated, never owned, and never
 * reference counted, so storing one in a register slot needs no retain and
 * overwriting one needs no release.  Each immediate value has exactly one
 * encoding, which makes word identity value equality for the immediate types.
 *
 * The tag describes the representation, so it is not a MENAITYPE_* type id.
 * MENAITYPE_NONE, MENAITYPE_BOOLEAN and the enum value have no heap
 * representation at all: no object of any of those types is ever allocated.
 */
#define MENAI_TAG_MASK ((uintptr_t)0x0007)

#define MENAI_TAG_POINTER ((uintptr_t)0x0000)
#define MENAI_TAG_NONE ((uintptr_t)0x0001)
#define MENAI_TAG_BOOLEAN ((uintptr_t)0x0002)
#define MENAI_TAG_INLINE_INTEGER ((uintptr_t)0x0004)
#define MENAI_TAG_INLINE_FLOAT ((uintptr_t)0x0005)
#define MENAI_TAG_INLINE_ENUM ((uintptr_t)0x0006)

/*
 * A boolean's value is the single payload bit above its tag: clear for #false,
 * set for #true.  The tag alone is therefore #false's whole word, the tag names
 * one type rather than two, and one xor with the payload bit negates.  A
 * second tag would spend one of the eight tag values on a one-bit value.
 */
#define MENAI_BOOLEAN_VALUE ((uintptr_t)0x0008)
#define MENAI_BOOLEAN_TRUE ((uintptr_t)(MENAI_TAG_BOOLEAN | MENAI_BOOLEAN_VALUE))

/*
 * Inline integers — integers whose value fits in the 61 bits above the tag.
 *
 * The tag occupies the low MENAI_TAG_BITS bits of a value word, so the payload is
 * stored as a signed value shifted up by that much: extracting it is an arithmetic
 * right shift and building it is a left shift.
 * An integer outside the range is a boxed MenaiInteger holding a MenaiBigInt, and
 * no value is ever representable both ways: the allocator checks the range before
 * deciding, so representation is a function of value.  That is what keeps hashing
 * and equality consistent across the two representations.
 *
 * The range uses the whole payload on every target.  A tagged word is
 * pointer-sized and every supported platform has 64-bit pointers, so the range is
 * the same everywhere and does not depend on the width of a C long.  Bounding it
 * by a 32-bit long would box values the word can already represent.
 */
#define MENAI_TAG_BITS 3

#define MENAI_INLINE_INTEGER_MIN (-(((int64_t)1) << 60))
#define MENAI_INLINE_INTEGER_MAX ((((int64_t)1) << 60) - 1)

typedef struct MenaiBigInt MenaiBigInt;
typedef struct MenaiBytes MenaiBytes;
typedef struct MenaiCodeObject MenaiCodeObject;
typedef struct MenaiJumpTable MenaiJumpTable;

/*
 * One dense integer jump table (SWITCH_INTEGER).  targets[i] is the instruction
 * index jumped to when the scrutinee equals min + i; values outside
 * [min, min + count) or bignums dispatch to default_target.
 */
struct MenaiJumpTable {
    long long min;
    int default_target;
    int count;
    int *targets;
};
typedef struct MenaiDict MenaiDict;
typedef struct MenaiDictElement MenaiDictElement;
typedef struct MenaiEnumType MenaiEnumType;
typedef struct MenaiFloat MenaiFloat;
typedef struct MenaiFunction MenaiFunction;
typedef struct MenaiInteger MenaiInteger;
typedef struct MenaiList MenaiList;
typedef struct MenaiSet MenaiSet;
typedef struct MenaiSetElement MenaiSetElement;
typedef struct MenaiString MenaiString;
typedef struct MenaiStruct MenaiStruct;
typedef struct MenaiStructType MenaiStructType;
typedef struct MenaiSymbol MenaiSymbol;
typedef struct MenaiValue MenaiValue;
typedef struct MenaiVector MenaiVector;

/*
 * Immediate value constructors and accessors.  See the MENAI_TAG_* comment.
 *
 * The macros rather than functions are deliberate: they are compile-time
 * constants, and every use site is a hot path that must not pay a call.
 */
#define MENAI_IMM_NONE ((MenaiValue *)(uintptr_t)MENAI_TAG_NONE)
#define MENAI_IMM_FALSE ((MenaiValue *)(uintptr_t)MENAI_TAG_BOOLEAN)
#define MENAI_IMM_TRUE ((MenaiValue *)(uintptr_t)MENAI_BOOLEAN_TRUE)

static inline uintptr_t
menai_tag(MenaiValue *val)
{
    return (uintptr_t)val & MENAI_TAG_MASK;
}

static inline int
menai_is_immediate(MenaiValue *val)
{
    return menai_tag(val) != MENAI_TAG_POINTER;
}

/*
 * Boolean predicates.  Each returns 1 exactly when val is that boolean, and 0
 * for the other boolean or for any non-boolean value.
 */
static inline int
menai_is_true(MenaiValue *val)
{
    return (uintptr_t)val == MENAI_BOOLEAN_TRUE;
}

static inline int
menai_is_false(MenaiValue *val)
{
    return (uintptr_t)val == MENAI_TAG_BOOLEAN;
}

/*
 * Inline integer accessors.  An integer is either an inline integer in
 * [MENAI_INLINE_INTEGER_MIN, MENAI_INLINE_INTEGER_MAX] or a boxed MenaiInteger
 * holding a MenaiBigInt.  The two predicates answer different questions and must not
 * be confused: menai_integer_is_inline tests the word, and is what an opcode asks
 * about an operand, while menai_integer_fits_inline tests a C int64_t, and is what
 * an opcode asks about a value it is about to build.  The payload is int64_t
 * because it is 61 bits wide on every target, not a C long.
 */
static inline int
menai_integer_is_inline(MenaiValue *val)
{
    return menai_tag(val) == MENAI_TAG_INLINE_INTEGER;
}

static inline int64_t
menai_inline_integer_value(MenaiValue *val)
{
    return ((int64_t)((intptr_t)val)) >> MENAI_TAG_BITS;
}

static inline MenaiValue *
menai_make_inline_integer(int64_t n)
{
    return (MenaiValue *)(((uintptr_t)(intptr_t)n << MENAI_TAG_BITS) | MENAI_TAG_INLINE_INTEGER);
}

static inline int
menai_integer_fits_inline(int64_t n)
{
    return n >= MENAI_INLINE_INTEGER_MIN && n <= MENAI_INLINE_INTEGER_MAX;
}

typedef int64_t hash_t;
typedef uint64_t uhash_t;

typedef struct {
    MenaiValue *key;     /* borrowed ref to MenaiValue *; NULL = empty slot */
    hash_t hash;         /* cached hash of key */
    ssize_t index;       /* index into the owning dict/set's element arrays */
} MenaiHashSlot;

/*
 * MenaiHashTable — open-addressing hash table
 *
 * Maps MenaiValue *keys to ssize_t indices.  Used as the internal
 * acceleration structure for MenaiDict (key -> entry index) and MenaiSet
 * (element -> entry index, for membership testing).
 *
 * Invariants:
 *   - slot_count is always a power of 2 (or 0 for an empty table).
 *   - slot_count is sized so that n <= slot_count * MENAI_HT_MAX_LOAD at construction.
 *   - A slot is empty when its key pointer is NULL.
 *   - Keys are borrowed from the elements array; a slot whose element is replaced
 *     must have its index or key updated by the caller (menai_ht_replace_key), and a
 *     table whose elements shift must be rebuilt (menai_ht_clear then re-insert).
 *   - There is no deletion: removing an element rebuilds the table.
 */
typedef struct {
    MenaiHashSlot *slots;
    ssize_t slot_count;                  /* power of 2; 0 means uninitialised */
} MenaiHashTable;

struct MenaiCodeObject {
    MENAI_MAGIC_FIELD

    size_t ob_refcnt;
    uint64_t *instrs;                    /* packed instruction words */
    int code_len;                        /* number of instructions */

    MenaiValue **constants;              /* fast constant pool */
    ssize_t nconst;

    MenaiJumpTable *jump_tables;         /* dense integer switch tables (SWITCH_INTEGER) */
    int njt;                             /* number of jump tables */

    MenaiCodeObject **children;          /* child code objects, one per closure */
    ssize_t nchildren;

    int param_count;
    int local_count;
    int outgoing_arg_slots;
    int is_variadic;
    ssize_t ncap;                        /* number of free variables (capture slots) */

    char **param_names;                  /* parameter name strings, parallel to param_count */
    ssize_t nparam_names;                /* number of elements in param_names */
    char **capture_names;                /* capture name strings, parallel to ncap */
    ssize_t ncapture_names;              /* number of elements in capture_names */

    char *name;                          /* function name for error messages, or NULL */
    int source_line;                     /* source line where this function is defined, or 0 */
    char *source_file;                   /* source file name, or NULL */

    /*
     * Trace ordinals — assigned by the bridge during conversion, in the
     * canonical walk order defined by menai_render.menai_render_walk.  The C
     * tracer attributes execution counts to these ordinals; the Python
     * renderers resolve them back to code objects and instruction indices.
     */
    int code_ordinal;                    /* 0-based position of this code object in walk order */
    int instr_base;                      /* global instruction ordinal of instruction 0 */
};

/*
 * Sign-magnitude arbitrary-precision integer.
 */
struct MenaiBigInt {
    uint32_t *digits;  /* little-endian base-2^32 magnitude; NULL when zero */
    ssize_t length;    /* number of valid digits; 0 when zero */
    int sign;          /* -1, 0, or 1 */
};

/*
 * One entry in the MenaiStructType field-index table.
 * name is an owned MenaiString *; index is the 0-based field position.
 */
typedef struct {
    MenaiString *name;
    int index;
} MenaiFieldEntry;

/*
 * MenaiBytes — immutable sequence of bytes (octets, 0–255).
 *
 * Owners store data inline via a flexible array member.  Slice views allocate
 * only the header (sizeof(MenaiBytes)), point data into the owner's inline
 * buffer at an offset, and retain the owner — exactly the same structural
 * sharing pattern as MenaiList.  Views never form chains: all views point
 * directly at the root owner.
 *
 * cap is the number of bytes inline_data can hold and may exceed length, the
 * same way MenaiDict's cap may exceed its length: an append that can be done in
 * place uses the spare room and grows geometrically, so a sequence of appends
 * is linear.  Slack is only ever requested by the in-place path, so shared
 * bytes are still allocated tight.
 */
struct MenaiBytes {
    MENAI_MAGIC_FIELD
    ssize_t length;                     /* logical byte count */
    ssize_t cap;                        /* bytes available in inline_data, >= length */
    hash_t hash;                        /* cached hash; -1 = not yet computed */
    MenaiBytes *owner;                  /* non-NULL when this is a slice view */
    uint8_t *data;                      /* points to inline_data for owners, into owner for views */
    uint8_t inline_data[];              /* FAM — storage for owning bytes */
};

struct MenaiDict {
    MENAI_MAGIC_FIELD
    MenaiDictElement **elements;        /* array of shared, ref-counted entries */
    MenaiHashTable ht;                  /* pure-C hash table for O(1) key lookup */
    ssize_t length;
    ssize_t cap;                        /* slots available in inline_data, >= length */
    MenaiDictElement *inline_data[];    /* FAM: elements[0..cap-1] */
};

struct MenaiDictElement {
    MENAI_MAGIC_FIELD
    MenaiValue *key;
    MenaiValue *value;
    hash_t hash;
};

/*
 * MenaiFloat — the boxed float, used only outside the inline window.
 *
 * A float whose exponent is in [MENAI_FLOAT_EXP_BASE, MENAI_FLOAT_EXP_MAX] is an
 * inline immediate and never reaches this struct.  Zero, denormals, NaN, the
 * infinities and magnitudes outside the window are boxed here instead.  Read a
 * float through menai_float_value either way; the struct is only for the boxed
 * case.
 */
struct MenaiFloat {
    MENAI_MAGIC_FIELD
    double value;
};

/*
 * gc_mark values on a MenaiFunction.
 *
 * A closure is UNMARKED (0) until the trace reaches it, when it becomes
 * MARKED (1).  Phase 2 of the collector tags the closures the trace did not
 * reach as DEAD (2) so the edge-breaking and orphan-detachment passes can
 * recognise them.  FREED (3) is set by the closure finalizer immediately
 * before the closure is destroyed, so that a dead entry already destroyed by
 * an earlier finalizer is skipped rather than destroyed a second time.
 */
#define MENAI_GC_MARK_UNMARKED 0
#define MENAI_GC_MARK_MARKED 1
#define MENAI_GC_MARK_DEAD 2
#define MENAI_GC_MARK_FREED 3

struct MenaiFunction {
    MENAI_MAGIC_FIELD
    ssize_t ncap;                       /* number of captured values */
    MenaiCodeObject *bytecode;          /* retained — owns all frame metadata */
    ssize_t registry_index;             /* index in _closure_registry, or -1 */

    uint8_t gc_mark;                    /* GC mark bit — init to 0 at allocation */

    /*
     * Inline capture array — ncap elements follow immediately.
     * gc_mark must precede the FAM so it lives in the fixed-size header.
     */
    MenaiValue *captures[1];            /* flexible array member (C99 [1] for MSVC compat) */
};

/*
 * MenaiInteger — the boxed integer, used only outside the inline integer range.
 *
 * Every integer in [MENAI_INLINE_INTEGER_MIN, MENAI_INLINE_INTEGER_MAX] is an inline
 * immediate and never reaches this struct, and every integer outside that range is a
 * bignum.  So a MenaiInteger is exactly a wrapper around a MenaiBigInt, which owns
 * its digit array.  There is no second boxed form: a wider inline integer would only
 * add a representation to test for, for values the inline range already covers almost
 * entirely.
 *
 * The ob_type is always &MenaiInteger_Type.
 */
struct MenaiInteger {
    MENAI_MAGIC_FIELD
    MenaiBigInt big;
};

struct MenaiList {
    MENAI_MAGIC_FIELD
    MenaiValue *head;                   /* element at this position (NULL for empty list sentinel) */
    MenaiList *tail;                    /* rest of the list (NULL for empty list sentinel) */
    ssize_t length;                     /* cached length for O(1) list-length; 0 for empty sentinel */
};

struct MenaiSet {
    MENAI_MAGIC_FIELD
    MenaiSetElement **elements;         /* array of shared, ref-counted entries */
    MenaiHashTable ht;                  /* pure-C hash table for O(1) membership; separate allocation */
    ssize_t length;                     /* number of live elements */
    ssize_t cap;                        /* slots available in inline_data, >= length */
    MenaiSetElement *inline_data[];     /* FAM: elements[0..cap-1] */
};

struct MenaiSetElement {
    MENAI_MAGIC_FIELD
    MenaiValue *value;
    hash_t hash;
};

/*
 * MenaiString — immutable sequence of Unicode codepoints, stored as UTF-32.
 *
 * Owners store codepoints inline via a flexible array member.  Slice views
 * allocate only the header (sizeof(MenaiString)), point data into the owner's
 * inline buffer at an offset, and retain the owner — exactly the same structural
 * sharing pattern as MenaiBytes.  Views never form chains: all views point
 * directly at the root owner.
 *
 * cap is the number of codepoints inline_data can hold and may exceed length, the
 * same way MenaiDict's cap may exceed its length: an append that can be done in
 * place uses the spare room and grows geometrically, so a sequence of appends is
 * linear.  Slack is only ever requested by the in-place path, so a shared string
 * is still allocated tight, and a view's cap always equals its length.
 */
struct MenaiString {
    MENAI_MAGIC_FIELD
    ssize_t length;                     /* logical codepoint count */
    ssize_t cap;                        /* codepoints available in inline_data, >= length */
    hash_t hash;                        /* cached hash; -1 = not yet computed */
    MenaiString *owner;                 /* non-NULL when this is a slice view */
    uint32_t *data;                     /* points to inline_data for owners, into owner for views */
    uint32_t inline_data[];             /* FAM — storage for owning strings */
};

struct MenaiStruct {
    MENAI_MAGIC_FIELD
    int nfields;                        /* number of fields */
    MenaiStructType *struct_type;       /* owned reference to MenaiStructType */
    MenaiValue *items[1];               /* inline field values, nfields entries */
};

struct MenaiStructType {
    MENAI_MAGIC_FIELD
    MenaiString *name;                  /* owned MenaiString * — struct type name */
    int tag;                            /* unique integer tag */
    int nfields;                        /* number of fields */
    MenaiHashTable field_ht;            /* name -> index hash table; keys are borrowed from fields[] */
    MenaiFieldEntry fields[];           /* inline field-index table, nfields entries */
};

struct MenaiEnumType {
    MENAI_MAGIC_FIELD
    MenaiString *name;                  /* owned MenaiString * — enum type name */
    int tag;                            /* unique integer tag */
    int nvariants;                      /* number of variants */
    MenaiHashTable variant_ht;          /* name -> index hash table; keys are borrowed from variants[] */
    MenaiFieldEntry variants[];         /* inline variant-index table, nvariants entries */
};

struct MenaiSymbol {
    MENAI_MAGIC_FIELD
    MenaiString *name;                  /* owned MenaiString * */
};

/*
 * MenaiValue — the minimal struct that every heap object can be safely cast to.
 *
 * A MenaiValue * is a tagged word, not necessarily an address: see the
 * MENAI_TAG_* comment.  Casting a value to this or any other Menai struct is
 * only valid once the tag has been tested and found to be MENAI_TAG_POINTER.
 */
struct MenaiValue {
    MENAI_MAGIC_FIELD

#ifndef MENAI_DEBUG_MAGIC
    uint8_t _placeholder;               /* We can't have an empty structure */
#endif
};

/*
 * MenaiVector — immutable contiguous array of MenaiValue pointers with
 * O(1) random access.  Owners store element pointers inline via a flexible
 * array member.  Slice views allocate only the header (sizeof(MenaiVector)),
 * point data into the owner's inline buffer at an offset, and retain the
 * owner — exactly the same structural sharing pattern as MenaiBytes.
 *
 * cap is the number of element slots inline_data can hold and may exceed length,
 * the same way MenaiBytes' cap may exceed its length: a concatenation that can be
 * done in place uses the spare room and grows geometrically, so a sequence of
 * concatenations is linear.  Slack is only ever requested by the in-place path,
 * so a shared vector is still allocated tight, and a view's cap always equals its
 * length.
 */
struct MenaiVector {
    MENAI_MAGIC_FIELD
    ssize_t length;                     /* logical element count */
    ssize_t cap;                        /* element slots available in inline_data, >= length */
    MenaiVector *owner;                 /* non-NULL when this is a slice view */
    MenaiValue **data;                  /* points to inline_data for owners, into owner for views */
    MenaiValue *inline_data[];          /* FAM — storage for owning vectors */
};

/*
 * The MENAI_ERR_* codes are defined in menai_vm.h, because a host comparing
 * what menai_vm_error_code returns has to be able to name them.  A leaf module
 * returns one as a negative value, the VM propagates it to the error label,
 * and the error label assembles the MenaiVMError struct below.  A
 * pointer-returning function reports failure as NULL; the only failure it has
 * is allocation (MENAI_ERR_NOMEM), so the code is implicit.
 */

/*
 * MenaiVMError — structured error record produced by the VM.
 *
 * The VM fills this at the error label in execute_loop, capturing the
 * error code and execution context (opcode, instruction pointer, call
 * depth).  The bridge reads it after execution returns and translates
 * it into a Python exception.
 *
 * user_value is set for MENAI_ERR_USER_ERROR and MENAI_ERR_UNDEFINED_VARIABLE.
 * It is a retained MenaiValue *, owned by the record: a consumer (the bridge,
 * or a host through menai_vm_error_value) reads it and the record releases it
 * when the next run resets it.  A consumer that releases it itself must clear
 * the slot, which is what the bridge does.
 *
 * arity_expected and arity_actual are set for MENAI_ERR_ARITY_MISMATCH and
 * MENAI_ERR_STRUCT_ARITY_MISMATCH.  They carry the parameter count the callee
 * declared and the number of arguments the caller supplied, so the bridge can
 * report which call was wrong and by how much.  Both are -1 when the error is
 * not an arity error.  arity_callee is a strdup'd copy of the callee's name
 * (the code object's name), or NULL when unavailable.  It is owned by the error
 * struct and freed by the bridge after translation, because the code objects
 * are released before the bridge runs and a borrowed pointer would dangle.
 *
 * backtrace_names, backtrace_lines, and backtrace_files capture the call
 * stack at error time.  backtrace_count is the number of valid entries
 * (0..MENAI_MAX_BACKTRACE).  The strings are borrowed from the frame
 * code objects and are valid only until the bridge reads them — they are
 * NOT retained and must be copied (strdup) by the bridge if it needs them
 * to survive beyond the immediate translation.
 */
#define MENAI_MAX_BACKTRACE 64

/*
 * MenaiErrorFrameDump — a snapshot of one frame's registers at error time.
 *
 * Captured by the VM at the error label, before frames are released, so that
 * Python can inspect the exact register contents that led to a failure.  This
 * is what makes "cannot call non-function value", "undefined variable", and
 * similar register-level errors diagnosable: the error code alone says what
 * went wrong, but not which value was in the offending register.
 *
 * name is a strdup'd copy of the frame's code-object name (the code objects
 * are released before the bridge runs, so a borrowed pointer would dangle).
 * The bridge frees it after conversion.
 *
 * regs holds a retained MenaiValue * for each register slot in the frame
 * (0..reg_count-1).  The bridge converts them to Python objects and releases
 * them.  reg_count is the frame's local_count at error time.
 */
#define MENAI_MAX_ERROR_FRAMES 64

typedef struct {
    char *name;                 /* strdup'd; bridge frees */
    int ip;                     /* instruction pointer within the frame */
    int reg_count;              /* number of captured registers */
    MenaiValue **regs;          /* retained; bridge converts then releases */
} MenaiErrorFrameDump;

typedef struct {
    int code;               /* MENAI_ERR_* code */
    int opcode;             /* opcode that was executing (0 if unknown) */
    int ip;                 /* instruction pointer (0 if unknown) */
    int call_depth;         /* call stack depth at time of error */
    MenaiValue *user_value;    /* retained MenaiValue *; the record owns it */

    /*
     * Operand type a MENAI_ERR_TYPE_MISMATCH raise required, as a MENAI_OPT_*
     * identifier, or MENAI_OPT_UNRESTRICTED when the raise was not an operand
     * check (a guard opcode reports its own expectation from its identity).
     */
    int expected_type;

    /* Arity diagnostics (MENAI_ERR_ARITY_MISMATCH / STRUCT_ARITY_MISMATCH). */
    int arity_expected;     /* callee's declared parameter count, or -1 */
    int arity_actual;       /* arguments supplied by the caller, or -1 */
    char *arity_callee;     /* strdup'd; bridge frees */

    /* Call stack backtrace (borrowed strings, valid only during translation). */
    int backtrace_count;
    const char *backtrace_names[MENAI_MAX_BACKTRACE];    /* function names */
    int backtrace_lines[MENAI_MAX_BACKTRACE];            /* source lines (0 if unknown) */
    const char *backtrace_files[MENAI_MAX_BACKTRACE];    /* source files (NULL if unknown) */

    /*
     * Register snapshots for the call stack (deepest frame first, matching
     * backtrace order).  frame_dump_count is the number of valid entries.
     * Populated at error time only; always 0 on a successful execute.
     */
    int frame_dump_count;
    MenaiErrorFrameDump frame_dump[MENAI_MAX_ERROR_FRAMES];
} MenaiVMError;

/*
 * MenaiValidationError — structured validation error record produced by
 * menai_validate.  Matches the Python ValidationErrorType enum.
 *
 * error_type is one of the MenaiValidationErrorType constants below.
 * message is composed in place, with no allocation: the record owns it and
 * the caller has nothing to free.  A message longer than the record is
 * truncated, which takes a code object far beyond anything the validator
 * accepts.
 * instruction_index is the 0-based instruction index, or -1 if N/A.
 * opcode is the decoded opcode value, or -1 if N/A.
 */
#define MENAI_VALIDATION_MESSAGE_MAX 256

typedef enum {
    MENAI_VERR_INVALID_JUMP_TARGET = 0,
    MENAI_VERR_INDEX_OUT_OF_BOUNDS,
    MENAI_VERR_MISSING_RETURN,
    MENAI_VERR_INVALID_OPCODE,
    MENAI_VERR_INVALID_VARIABLE_ACCESS,
    MENAI_VERR_UNINITIALIZED_VARIABLE
} MenaiValidationErrorType;

typedef struct {
    int error_type;            /* MenaiValidationErrorType */
    char message[MENAI_VALIDATION_MESSAGE_MAX];
    int instruction_index;     /* 0-based, or -1 */
    int opcode;                /* decoded opcode, or -1 */
} MenaiValidationError;

/*
 * menai_validate — validate a code object and all its children recursively.
 * Returns MENAI_OK (0) if valid, or a negative error code if invalid.
 * On error, out_err (if non-NULL) is filled with details.
 */
int menai_validate(MenaiVMState *vs, MenaiCodeObject *co, MenaiValidationError *out_err);

/*
 * Fast type-check macros.
 *
 * None, the booleans, an enum value and the inline integer and float forms are
 * immediates, so testing them is a tag comparison and never touches memory.
 * Every other type is a heap object, and the tag test has to come first: an
 * immediate must not be passed to menai_get_pool_header, because the eight
 * bytes below it are not a pool header.
 */
#define IS_MENAI_NONE(o) (menai_tag(o) == MENAI_TAG_NONE)
#define IS_MENAI_BOOLEAN(o) (menai_tag(o) == MENAI_TAG_BOOLEAN)
#define IS_MENAI_INTEGER(o) (menai_tag(o) == MENAI_TAG_INLINE_INTEGER || (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_INTEGER))
#define IS_MENAI_FLOAT(o) (menai_tag(o) == MENAI_TAG_INLINE_FLOAT || (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_FLOAT))
#define IS_MENAI_STRING(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_STRING)
#define IS_MENAI_SYMBOL(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_SYMBOL)
#define IS_MENAI_LIST(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_LIST)
#define IS_MENAI_DICT(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_DICT)
#define IS_MENAI_SET(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_SET)
#define IS_MENAI_FUNCTION(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_FUNCTION)
#define IS_MENAI_STRUCTTYPE(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_STRUCTTYPE)
#define IS_MENAI_STRUCT(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_STRUCT)
#define IS_MENAI_BYTES(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_BYTES)
#define IS_MENAI_VECTOR(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_VECTOR)
#define IS_MENAI_ENUM(o) (menai_tag(o) == MENAI_TAG_INLINE_ENUM)
#define IS_MENAI_ENUMTYPE(o) (!menai_is_immediate(o) && (menai_get_pool_header(o))->ob_type == MENAITYPE_ENUMTYPE)

/*
 * Pool allocator constants.
 */
#define MENAI_POOL_LOG_MIN_SIZE 5
#define MENAI_POOL_MIN_SIZE (1 << MENAI_POOL_LOG_MIN_SIZE)
#define MENAI_POOL_MAX_SIZE 4096
#define MENAI_POOL_NUM_BUCKETS 8
#define MENAI_POOL_MAX_DEPTH GC_THRESHOLD

/*
 * Default allocation budget for one VM instance, in bytes.  A pure Menai
 * program that tries to hold more than this live fails with MENAI_ERR_NOMEM
 * rather than exhausting the process.  The value is deliberately generous: it
 * is a backstop against unbounded allocation, not a working-set target.
 */
#define MENAI_DEFAULT_BYTE_BUDGET ((size_t)8 * 1024 * 1024 * 1024)

/*
 * OP_MAX — upper bound for opcode values, used to size profiling arrays.
 * The highest current opcode is 306; 512 gives headroom.
 */
#define OP_MAX 512

/*
 * MenaiProfileData — per-instance opcode profiling counters.
 *
 * Collected in C with zero Python overhead during execution (the GIL is
 * released).  Exported to Python via the bridge after execution completes.
 *
 * opcode_counts[opcode]  — number of times each opcode was executed.
 * total_instructions     — sum of all opcode_counts.
 * enabled                — 0 = profiling off, 1 = counting.
 */
typedef struct {
    uint64_t opcode_counts[OP_MAX];
    uint64_t total_instructions;
    int enabled;
} MenaiProfileData;

/*
 * MenaiTraceData — per-instance instruction and call tracing counters.
 *
 * Where MenaiProfileData records how many times each *kind* of opcode ran,
 * MenaiTraceData records how many times each *individual* instruction ran,
 * plus how many times each code object was called.  This is what allows a
 * hot spot to be attributed to a specific instruction and function.
 *
 * instr_counts[i]  — executions of the instruction with global ordinal i.
 * call_counts[c]   — calls to the code object with code ordinal c.
 * n_instr          — length of instr_counts (total instructions in the tree).
 * n_code           — length of call_counts (total code objects in the tree).
 * enabled          — 0 = tracing off, 1 = counting.
 *
 * The arrays are sized to the converted code tree and reallocated only when
 * that size changes.  They are zeroed at the start of every execute call so
 * that a trace reflects a single run.  Both arrays are owned by the VM state
 * and freed at teardown; they are never shared across VM instances.
 */
typedef struct {
    uint64_t *instr_counts;
    uint64_t *call_counts;
    size_t n_instr;
    size_t n_code;
    int enabled;
} MenaiTraceData;

/*
 * Threshold at which we start to run the garbage collector.
 */
#define GC_THRESHOLD 4096

/*
 * Heap bucket allocation tracker.
 */
typedef struct {
    void *head;
    int depth;
} BucketEntry;

/*
 * The largest enumtype tag the dense part of the state's enum type registry
 * indexes.  The compiler assigns tags densely from zero, so every tag a
 * compiled program has is below it; a sparse tag is held in the registry's
 * list instead.
 */
#define MENAI_ENUMTYPE_BY_TAG_LIMIT 1024

/*
 * MenaiVMState — per-instance VM state.
 *
 * Owns all mutable state that must not be shared across VM instances:
 * the pool allocator free-lists and singleton values.  Each MenaiVM Python
 * object allocates one MenaiVMState and passes it
 * explicitly to every function that needs it.
 */
typedef struct MenaiVMState {
    /* Pool allocator — per-instance free lists */
    BucketEntry pool[MENAI_POOL_NUM_BUCKETS];

    /*
     * Allocation accounting.  _bytes_in_use is the total size of the blocks
     * currently obtained from malloc by the pool allocator, including blocks
     * sitting on a free-list (they are still resident and will be reused
     * without a fresh malloc).  Blocks served from a free-list are neither
     * checked nor charged, so the figure tracks resident memory rather than
     * allocation churn.
     *
     * _byte_budget is the ceiling: an allocation that would take _bytes_in_use
     * past it is refused, so the VM reports MENAI_ERR_NOMEM instead of letting
     * the process be killed.  Without a budget a pure Menai program can
     * allocate without bound, and on macOS the resulting exhaustion faults
     * inside malloc rather than returning NULL, which takes the process down.
     */
    size_t _bytes_in_use;
    size_t _byte_budget;

    /* The allocator this state was created with (default: the C library's). */
    MenaiAllocator allocator;

    /*
     * Register file for the current execution.  Set by menai_vm_execute_native
     * before calling execute_loop and cleared on return.  When the registry
     * count exceeds _gc_threshold, alloc_menai_function triggers a collection
     * using these registers as additional roots.
     */
    MenaiValue **regs;
    size_t num_regs;

    /*
     * Singletons — per-instance
     */
    MenaiList *empty_list;
    MenaiDict *empty_dict;
    MenaiSet *empty_set;
    MenaiVector *empty_vector;

    volatile int _cancel_flag;

    /* Instructions the current execution may still run; UINT64_MAX = no budget. */
    uint64_t _instruction_budget;

    /*
     * Closure cycle collector registry — tracks all live MenaiFunction pointers.
     */
    MenaiFunction **_closure_registry;
    ssize_t _closure_registry_count;
    ssize_t _closure_registry_capacity;
    int _gc_in_progress;
    ssize_t _gc_threshold;

    /*
     * Enum type registry — every MenaiEnumType descriptor the state has built.
     * A tag below MENAI_ENUMTYPE_BY_TAG_LIMIT indexes _enumtype_by_tag; the
     * rest are in the sparse list.  See menai_enumtype_register.
     */
    MenaiEnumType *_enumtype_by_tag[MENAI_ENUMTYPE_BY_TAG_LIMIT];
    MenaiEnumType **_enumtype_sparse;
    ssize_t _enumtype_sparse_count;
    ssize_t _enumtype_sparse_capacity;

    /*
     * VM instruction profiler data.
     */
    MenaiProfileData _profile;

    /*
     * VM instruction and call tracer data.
     */
    MenaiTraceData _trace;

    /*
     * VM error status.
     */
    MenaiVMError error;

    /* Timing data — last execute call's conversion, execution and result times in nanoseconds. */
    uint64_t _convert_time_ns;
    uint64_t _execute_time_ns;
    uint64_t _result_time_ns;

#ifdef MENAI_DEBUG_LEAKS
    MenaiLeakSet _leak_set;
#endif
} MenaiVMState;

MenaiVMState *menai_vm_state_alloc(void);
MenaiVMState *menai_vm_state_alloc_with(const MenaiAllocator *allocator);
void menai_vm_state_free(MenaiVMState *vs);

#ifdef MENAI_DEBUG_LEAKS
void menai_leak_set_init(MenaiLeakSet *ls);
void menai_leak_set_final(MenaiLeakSet *ls);
void menai_leak_set_add(MenaiLeakSet *ls, void *ptr);
void menai_leak_set_remove(MenaiLeakSet *ls, void *ptr);
void menai_leak_set_report(MenaiVMState *vs);
#endif

void *menai_pool_alloc(MenaiVMState *vs, size_t size);
void menai_pool_free(MenaiVMState *vs, void *ptr);

/*
 * The state's allocator, for what is not a pool block: code objects, the
 * validator's working arrays, description text.  menai_vm_mem_alloc does not
 * zero the memory; the caller does when it needs to.
 */
void *menai_vm_mem_alloc(MenaiVMState *vs, size_t size);
void *menai_vm_mem_resize(MenaiVMState *vs, void *pointer, size_t size);
void menai_vm_mem_free(MenaiVMState *vs, void *pointer);
char *menai_vm_strdup(MenaiVMState *vs, const char *text);

/*
 * The VM's own formatter (menai_vm_format.c).  Truncates to the buffer and
 * NUL-terminates it; the return value is the length the full output would have
 * had.  The specifiers are the closed set the call sites use, not printf's.
 */
size_t menai_vm_fmt(char *buf, size_t size, const char *fmt, ...);
size_t menai_vm_vfmt(char *buf, size_t size, const char *fmt, va_list args);

/*
 * The VM's own decimal conversion for float (menai_vm_decimal.c): shortest
 * round-trip out, correctly-rounded in, both agreeing with Python's repr and
 * float (ADR-0082 D2).
 */
int menai_double_to_text(double v, char *buf, size_t bufsz);
int menai_double_from_text(const char *s, double *out);
int menai_string_to_double(MenaiVMState *vs, MenaiString *s, double *out);
int menai_string_trim_ascii(MenaiVMState *vs, MenaiString *s, char *buf, size_t buf_size);

/*
 * The language's transcendentals (menai_vm_transcendental.c, ADR-0093).  Each
 * is the implementation the language specifies rather than the host's math
 * library, and each is bounded as its documentation states.
 */
double menai_exp(double x);
double menai_log(double x);
double menai_log2(double x);
double menai_log10(double x);
double menai_log1p(double x);
double menai_logn(double a, double b);
double menai_exp2(double x);
double menai_expm1(double x);
double menai_pow(double x, double y);
double menai_sinh(double x);
double menai_cosh(double x);
double menai_tanh(double x);
double menai_hypot(double x, double y);
double menai_cbrt(double x);
double menai_sin(double x);
double menai_cos(double x);
double menai_tan(double x);
double menai_asin(double x);
double menai_acos(double x);
double menai_atan(double x);
double menai_atan2(double y, double x);

/*
 * The IEEE-754-pinned float operations (menai_vm_exact.c): exact, and here
 * rather than delegated so that a host with no C library has them.
 */
double menai_fabs(double x);
double menai_copysign(double x, double y);
double menai_trunc(double x);
double menai_floor(double x);
double menai_ceil(double x);
double menai_round(double x);
double menai_fmod(double x, double y);
double menai_modf(double x, double *integral);
double menai_frexp(double x, int *exponent);
double menai_ldexp(double x, int exponent);
double menai_sqrt(double x);
int menai_float_is_nan(double x);
int menai_float_is_inf(double x);
int menai_float_is_finite(double x);
double menai_infinite(void);

/*
 * menai_pool_block_size — recover the size of a block from its header.
 *
 * Returns the total block size in bytes, header included.  For an out-of-pool
 * block this is the power-of-two size class the block was charged to the
 * allocation budget at, which may exceed the size actually requested.
 */
static inline size_t
menai_pool_block_size(const MenaiPoolHeader *hdr)
{
    if (hdr->bucket >= 0) {
        return (size_t)1 << (hdr->bucket + MENAI_POOL_LOG_MIN_SIZE);
    }

    return (size_t)1 << (-hdr->bucket - 2);
}

/*
 * menai_pool_size_class — the size class of an out-of-pool block of `total`
 * bytes: the smallest c such that 1 << c >= total.  Encoded in the header as
 * bucket = -(c + 2), which is always <= -2 for total >= 1.
 */
static inline int
menai_pool_size_class(size_t total)
{
    int c = 0;
    size_t block = 1;
    while (block < total) {
        block <<= 1;
        c++;
    }

    return c;
}

static inline MenaiPoolHeader *
menai_get_pool_header(void *user_ptr)
{
    return (MenaiPoolHeader *)((char *)user_ptr - sizeof(MenaiPoolHeader));
}

/*
 * menai_value_alloc — outer wrapper for MenaiValue-based objects.  Calls
 * menai_pool_alloc, then registers with the leak detector (when enabled).
 * Callers are responsible for setting the magic field via MENAI_SET_MAGIC.
 */
static inline void *
menai_value_alloc(MenaiVMState *vs, MenaiType type, size_t size)
{
    void *ptr = menai_pool_alloc(vs, size);
    if (ptr) {
#ifdef MENAI_DEBUG_LEAKS
        menai_leak_set_add(&vs->_leak_set, ptr);
#endif

        MenaiPoolHeader *ph = menai_get_pool_header(ptr);
        ph->ob_refcnt = 1;
	ph->ob_type = type;
    }

    return ptr;
}

void menai_value_free(MenaiVMState *vs, MenaiValue *v);

/*
 * menai_value_free_cell — return a value's cell to the pool.
 *
 * Runs the debug bookkeeping and frees the cell.  The caller must already have
 * released the cell's contents (via the type's finalizer).  This is shared by
 * menai_value_free and by finalizers that free additional cells, such as
 * menai_list_final freeing the cells of a list's tail chain.
 */
static inline void
menai_value_free_cell(MenaiVMState *vs, MenaiValue *v)
{
    MENAI_CLEAR_MAGIC(v);

#ifdef MENAI_DEBUG_LEAKS
    menai_leak_set_remove(&vs->_leak_set, v);
#endif

    menai_pool_free(vs, v);
}

/*
 * menai_value_retain — claim an interest in val.
 *
 * Retaining an immediate is a no-op: an immediate has no refcount, no owner,
 * and nothing to free.  The tag test is one predictable branch and replaces a
 * header load, so the pair below is cheaper than it was for the immediate
 * types and unchanged for everything else.
 */
static inline void
menai_value_retain(MenaiValue *val)
{
    if (menai_is_immediate(val)) {
        return;
    }

    MENAI_CHECK_MAGIC(val);
    MenaiPoolHeader *ph = menai_get_pool_header(val);
    ph->ob_refcnt++;
}

/*
 * menai_value_release — relinquish an interest in val.
 *
 * val must not be NULL.  When ob_refcnt reaches zero, we call the registered destructor.
 */
static inline void
menai_value_release(MenaiVMState *vs, MenaiValue *val)
{
    if (menai_is_immediate(val)) {
        return;
    }

    MENAI_CHECK_MAGIC(val);
    MenaiPoolHeader *ph = menai_get_pool_header(val);
    if (--ph->ob_refcnt == 0) {
        menai_value_free(vs, val);
    }
}
/*
 * menai_hash_double — hash a C double without any Python API calls.
 *
 * Reinterprets the IEEE 754 bit pattern as a uint64_t via memcpy (safe
 * under strict aliasing rules) then applies a finalisation mix so that
 * nearby values produce well-distributed hashes.  The result is mapped away
 * from -1 (the CPython "error" sentinel).
 *
 * Two normalisations make the hash agree with the equality predicate rather
 * than with the bit pattern:
 *
 *   - every NaN hashes to one pattern, because NaN is unequal to everything
 *     including itself, so no two NaNs can require different buckets;
 *   - both zeros hash to +0.0, because IEEE equality says 0.0 == -0.0 and a
 *     hash that disagreed would make a dict or set miss a key that compares
 *     equal.  The sign of zero is preserved in the value itself, so
 *     float-copysign, division and printing still observe it.
 *
 * This is a Menai-internal hash — it does not need to match Python's
 * float hash, because Menai floats and integers are never equal and are
 * never mixed in the same dict or set.
 */
static inline hash_t
menai_hash_double(double v)
{
    uint64_t bits;
    if (v != v) {
        bits = 0x7FF8000000000000ULL;
    } else if (v == 0.0) {
        bits = 0;
    } else {
        memcpy(&bits, &v, sizeof(bits));
    }

    /* Finalisation mix from SplitMix64 */
    bits ^= bits >> 30;
    bits *= 0xbf58476d1ce4e5b9ULL;
    bits ^= bits >> 27;
    bits *= 0x94d049bb133111ebULL;
    bits ^= bits >> 31;
    hash_t h = (hash_t)(bits & (uint64_t)PTRDIFF_MAX);
    return h == -1 ? -2 : h;
}

/*
 * menai_hash_bytes — hash a byte buffer.
 *
 * Consumes the input eight bytes at a time with a multiply-xor mix, then
 * folds in the byte length and applies a SplitMix64 finalisation.  This is
 * the same finalisation menai_hash_double uses, so all Menai-internal hashes
 * share one avalanche step.
 *
 * The length is folded in so that inputs differing only by trailing zero
 * bytes hash differently, which matters for bytes values.
 *
 * This is a Menai-internal hash.  It is never compared against a Python hash
 * and never persisted, so its exact value is an implementation detail; only
 * determinism within a single table matters.
 *
 * The result is mapped away from -1 (the "unhashable" sentinel).
 */
static inline hash_t
menai_hash_bytes(const void *data, size_t nbytes)
{
    const unsigned char *p = (const unsigned char *)data;
    uint64_t h = 0x9e3779b97f4a7c15ULL;
    size_t total = nbytes;

    while (nbytes >= 8) {
        uint64_t w;
        memcpy(&w, p, sizeof(w));
        h ^= w;
        h *= 0xbf58476d1ce4e5b9ULL;
        h ^= h >> 29;
        p += 8;
        nbytes -= 8;
    }

    /*
     * Tail: fewer than eight bytes remain.  Assemble them into a word so the
     * remaining bytes get the same mixing as the bulk rather than a
     * byte-at-a-time loop.
     */
    if (nbytes > 0) {
        uint64_t w = 0;
        for (size_t i = 0; i < nbytes; i++) {
            w |= (uint64_t)p[i] << (i * 8);
        }

        h ^= w;
        h *= 0xbf58476d1ce4e5b9ULL;
        h ^= h >> 29;
    }

    /* Fold in the length, then finalise. */
    h ^= (uint64_t)total;
    h ^= h >> 30;
    h *= 0xbf58476d1ce4e5b9ULL;
    h ^= h >> 27;
    h *= 0x94d049bb133111ebULL;
    h ^= h >> 31;

    hash_t result = (hash_t)(h & (uint64_t)PTRDIFF_MAX);
    return result == -1 ? -2 : result;
}

hash_t menai_value_hash(MenaiValue *val);
int menai_value_equal(MenaiValue *a, MenaiValue *b);

#define MENAI_HT_MAX_LOAD_NUM 2   /* load factor numerator   */
#define MENAI_HT_MAX_LOAD_DEN 3   /* load factor denominator */

int menai_ht_init(MenaiVMState *vs, MenaiHashTable *ht, ssize_t n);
int menai_ht_ensure(MenaiVMState *vs, MenaiHashTable *ht, ssize_t n);
void menai_ht_clear(MenaiHashTable *ht);
ssize_t menai_ht_lookup(const MenaiHashTable *ht, MenaiValue *key, hash_t hash);
void menai_ht_insert(MenaiHashTable *ht, MenaiValue *key, hash_t hash, ssize_t index);
void menai_ht_replace_key(MenaiHashTable *ht, hash_t hash, ssize_t index, MenaiValue *new_key);

static inline void
menai_ht_final(MenaiVMState *vs, MenaiHashTable *ht)
{
    menai_pool_free(vs, ht->slots);
    ht->slots = NULL;
    ht->slot_count = 0;
}

/*
 * menai_code_object_retain — increment the reference count.
 */
static inline void
menai_code_object_retain(MenaiCodeObject *co)
{
    MENAI_CHECK_MAGIC(co);
    co->ob_refcnt++;
}

void menai_code_object_final(MenaiVMState *vs, MenaiCodeObject *co);

static inline void
menai_code_object_release(MenaiVMState *vs, MenaiCodeObject *co)
{
    MENAI_CHECK_MAGIC(co);
    if (--co->ob_refcnt == 0) {
        menai_code_object_final(vs, co);
    }
}

static inline void
menai_bigint_init(MenaiBigInt *a)
{
    a->digits = NULL;
    a->length = 0;
    a->sign = 0;
}

void menai_bigint_final(MenaiVMState *vs, MenaiBigInt *a);
void menai_bigint_normalize(MenaiVMState *vs, MenaiBigInt *a);
int menai_bigint_copy(MenaiVMState *vs, const MenaiBigInt *src, MenaiBigInt *dst);
int menai_bigint_from_long(MenaiVMState *vs, long v, MenaiBigInt *a);
int menai_bigint_from_int64(MenaiVMState *vs, int64_t v, MenaiBigInt *a);
int menai_bigint_from_uint64(MenaiVMState *vs, uint64_t v, MenaiBigInt *a);
int menai_bigint_from_string(MenaiVMState *vs, const char *s, int base, MenaiBigInt *a);
int menai_bigint_from_double(MenaiVMState *vs, double v, MenaiBigInt *a);
int menai_bigint_to_int64(const MenaiBigInt *a, int64_t *out);
int menai_bigint_to_double(const MenaiBigInt *a, double *out);
int menai_bigint_to_uint64(const MenaiBigInt *a, uint64_t *out);
MenaiString *menai_bigint_to_menai_string(MenaiVMState *vs, const MenaiBigInt *a, int base);
hash_t menai_bigint_hash(const MenaiBigInt *a);
int menai_bigint_add(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_sub(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_mul(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_floordiv(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_mod(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_divmod(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *quotient, MenaiBigInt *remainder);
int menai_bigint_neg(MenaiVMState *vs, const MenaiBigInt *a, MenaiBigInt *result);
int menai_bigint_abs(MenaiVMState *vs, const MenaiBigInt *a, MenaiBigInt *result);
int menai_bigint_gcd(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_lcm(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_pow(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *exp, MenaiBigInt *result);
int menai_bigint_and(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_or(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_xor(MenaiVMState *vs, const MenaiBigInt *a, const MenaiBigInt *b, MenaiBigInt *result);
int menai_bigint_not(MenaiVMState *vs, const MenaiBigInt *a, MenaiBigInt *result);
int menai_bigint_shift_left(MenaiVMState *vs, const MenaiBigInt *a, ssize_t shift, MenaiBigInt *result);
int menai_bigint_shift_right(MenaiVMState *vs, const MenaiBigInt *a, ssize_t shift, MenaiBigInt *result);
int menai_bigint_eq(const MenaiBigInt *a, const MenaiBigInt *b);
int menai_bigint_ne(const MenaiBigInt *a, const MenaiBigInt *b);
int menai_bigint_lt(const MenaiBigInt *a, const MenaiBigInt *b);
int menai_bigint_gt(const MenaiBigInt *a, const MenaiBigInt *b);
int menai_bigint_le(const MenaiBigInt *a, const MenaiBigInt *b);
int menai_bigint_ge(const MenaiBigInt *a, const MenaiBigInt *b);

/*
 * Boolean accessors.  Booleans are immediates, so these are constants rather
 * than per-instance singletons: there is nothing to allocate, nothing to
 * retain, and no VM state to consult.
 */
static inline MenaiValue *
menai_boolean_true(void)
{
    return MENAI_IMM_TRUE;
}

static inline MenaiValue *
menai_boolean_false(void)
{
    return MENAI_IMM_FALSE;
}

/*
 * The boolean a C condition denotes: any non-zero flag is #true and zero is
 * #false.  Callers that already hold one boolean value use menai_boolean_true or
 * menai_boolean_false directly; this is for a condition they have computed.
 */
static inline MenaiValue *
menai_boolean(int flag)
{
    return flag ? MENAI_IMM_TRUE : MENAI_IMM_FALSE;
}

/*
 * Both operands must be booleans.  Each boolean has exactly one immediate
 * encoding, so comparing the words compares the values.
 */
static inline hash_t
menai_boolean_hash(MenaiValue *b)
{
    return (uintptr_t)b == MENAI_BOOLEAN_TRUE ? 1 : 0;
}

static inline int
menai_boolean_equal(MenaiValue *a, MenaiValue *b)
{
    return (uintptr_t)a == (uintptr_t)b;
}

MenaiBytes *alloc_menai_bytes(MenaiVMState *vs, ssize_t n);
MenaiBytes *menai_bytes_reserve(MenaiVMState *vs, MenaiBytes *b, ssize_t extra);
int menai_bytes_append_slot(MenaiVMState *vs, MenaiValue **slot, const uint8_t *src, ssize_t n);

static inline void
menai_bytes_final(MenaiVMState *vs, MenaiBytes *self)
{
    if (self->owner) {
        /* View — release the backing owner; do not touch the data array. */
        menai_value_release(vs, (MenaiValue *)self->owner);
        return;
    }
}

MenaiBytes *alloc_menai_bytes_from_raw(MenaiVMState *vs, const uint8_t *src, ssize_t n);
MenaiBytes *alloc_menai_bytes_from_slice(MenaiVMState *vs, MenaiBytes *b, ssize_t start, ssize_t end);
MenaiBytes *alloc_menai_bytes_from_concat(MenaiVMState *vs, MenaiBytes *a, MenaiBytes *b);
MenaiBytes *alloc_menai_bytes_from_append_u8(MenaiVMState *vs, MenaiBytes *b, uint8_t value);
MenaiBytes *alloc_menai_bytes_from_append_multi(MenaiVMState *vs, MenaiBytes *b, unsigned long long value, int width, int le);
MenaiBytes *alloc_menai_bytes_from_write_multi(MenaiVMState *vs, MenaiBytes *b, ssize_t offset, unsigned long long value, int width, int le);
int menai_bytes_equal(MenaiBytes *a, MenaiBytes *b);
int menai_bytes_compare(MenaiBytes *a, MenaiBytes *b);
hash_t menai_bytes_hash(MenaiBytes *b);

void menai_sha2_256(const uint8_t *data, size_t len, uint8_t *out);
void menai_sha2_512(const uint8_t *data, size_t len, uint8_t *out);
void menai_sha2_512_256(const uint8_t *data, size_t len, uint8_t *out);
void menai_sha3_256(const uint8_t *data, size_t len, uint8_t *out);
uint32_t menai_crc32(const uint8_t *data, size_t len);

MenaiDict *alloc_menai_dict(MenaiVMState *vs, ssize_t cap);

MenaiDictElement *alloc_menai_dict_element(MenaiVMState *vs, MenaiValue *key, MenaiValue *value, hash_t hash);

static inline void
menai_dict_element_final(MenaiVMState *vs, MenaiDictElement *self)
{
    if (self->key) {
        menai_value_release(vs, self->key);
    }

    if (self->value) {
        menai_value_release(vs, self->value);
    }
}

static inline void
menai_dict_final(MenaiVMState *vs, MenaiDict *self)
{
    ssize_t n = self->length;
    for (ssize_t i = 0; i < n; i++) {
        if (self->elements[i]) {
            menai_value_release(vs, (MenaiValue *)self->elements[i]);
        }
    }

    menai_ht_final(vs, &self->ht);
}

static inline int
menai_dict_equal(MenaiDict *a, MenaiDict *b)
{
    if (a->length != b->length) {
        return 0;
    }

    for (ssize_t i = 0; i < a->length; i++) {
        ssize_t bi = menai_ht_lookup(&b->ht, a->elements[i]->key, a->elements[i]->hash);
        if (bi < 0) {
            return 0;
        }

        if (!menai_value_equal(a->elements[i]->value, b->elements[bi]->value)) {
            return 0;
        }
    }

    return 1;
}

/*
 * Float construction.  This decides the representation from the value alone, so a
 * value is never represented both ways.  An opcode's hot path tests
 * menai_float_fits_inline itself and builds the immediate with menai_make_inline_float,
 * reaching this only for the value that does not fit; every other caller may hand it
 * any double.  See the inline-float comment below.
 */
MenaiValue *alloc_menai_float(MenaiVMState *vs, double value);

/*
 * Inline floats.
 *
 * A double is sign(1) + exponent(11) + mantissa(52).  A value word has 61 bits
 * above the tag, so keeping the full 52-bit mantissa leaves 9 bits for sign and
 * exponent — one short of a full exponent.  The inline form therefore covers 256
 * consecutive exponents, at full double precision: the same width as the binary32
 * exponent range, without giving up a mantissa bit.
 *
 * Layout is sign | (exponent - MENAI_FLOAT_EXP_BASE) | mantissa, shifted up by the
 * tag.  The base is chosen so the window is the binary32 normal range, roughly
 * [2^-126, 2^129).  Zero, denormals, NaN, infinities and anything outside the
 * window stay boxed MenaiFloat values.
 *
 * The window is deliberately not an aligned 256-exponent block.  Storing the low
 * eight exponent bits would only allow windows starting at a multiple of 256, and
 * then no single window holds both 1.5 and 3.0.  The base offset costs the same
 * bits and one subtraction.
 *
 * An opcode tests menai_float_fits_inline on its result and builds the immediate with
 * menai_make_inline_float, so the common case allocates nothing.  The test cannot be
 * skipped except where the result is bounded — frexp's mantissa is in [0.5, 1) —
 * because zero, denormals, NaN, the infinities and both ends of the range are all
 * ordinary results.
 *
 * menai_float_is_inline is the word test, and menai_float_fits_inline the value test,
 * mirroring menai_integer_is_inline and menai_integer_fits_inline: one asks what
 * representation an operand already has, the other whether a value being built fits
 * the inline form.
 */
#define MENAI_FLOAT_EXP_BITS 8
#define MENAI_FLOAT_MANT_BITS 52
#define MENAI_FLOAT_EXP_BASE 897
#define MENAI_FLOAT_EXP_MAX (MENAI_FLOAT_EXP_BASE + 255)
#define MENAI_FLOAT_EXP_FIELD 0x7ff
#define MENAI_FLOAT_MANT_MASK ((((uint64_t)1) << MENAI_FLOAT_MANT_BITS) - 1)

/* The raw IEEE 754 bit pattern of a double, via memcpy for strict aliasing. */
static inline uint64_t
menai_double_bits(double value)
{
    uint64_t bits;
    memcpy(&bits, &value, sizeof(bits));
    return bits;
}

static inline int
menai_float_fits_inline(double value)
{
    uint64_t exp = (menai_double_bits(value) >> MENAI_FLOAT_MANT_BITS) & MENAI_FLOAT_EXP_FIELD;

    /*
     * exp == 0x7ff is NaN or infinity, which no 256-exponent window can hold;
     * exp == 0 is zero or a denormal, which the window starts above.
     */
    return exp >= MENAI_FLOAT_EXP_BASE && exp <= MENAI_FLOAT_EXP_MAX;
}

static inline MenaiValue *
menai_make_inline_float(double value)
{
    uint64_t bits = menai_double_bits(value);
    uint64_t sign = (bits >> 63) & 1;
    uint64_t exp = (bits >> MENAI_FLOAT_MANT_BITS) & MENAI_FLOAT_EXP_FIELD;
    uint64_t mant = bits & MENAI_FLOAT_MANT_MASK;

    uint64_t payload = (sign << (MENAI_FLOAT_EXP_BITS + MENAI_FLOAT_MANT_BITS))
        | ((exp - MENAI_FLOAT_EXP_BASE) << MENAI_FLOAT_MANT_BITS)
        | mant;

    return (MenaiValue *)((payload << MENAI_TAG_BITS) | MENAI_TAG_INLINE_FLOAT);
}

static inline double
menai_inline_float_value(MenaiValue *val)
{
    uint64_t payload = ((uint64_t)(uintptr_t)val) >> MENAI_TAG_BITS;

    uint64_t sign = (payload >> (MENAI_FLOAT_EXP_BITS + MENAI_FLOAT_MANT_BITS)) & 1;
    uint64_t exp = ((payload >> MENAI_FLOAT_MANT_BITS) & 0xff) + MENAI_FLOAT_EXP_BASE;
    uint64_t mant = payload & MENAI_FLOAT_MANT_MASK;

    uint64_t bits = (sign << 63) | (exp << MENAI_FLOAT_MANT_BITS) | mant;

    double value;
    memcpy(&value, &bits, sizeof(value));
    return value;
}

static inline int
menai_float_is_inline(MenaiValue *val)
{
    return menai_tag(val) == MENAI_TAG_INLINE_FLOAT;
}

/* Either representation as a double.  A caller must know the value is a float. */
static inline double
menai_float_value(MenaiValue *val)
{
    if (menai_float_is_inline(val)) {
        return menai_inline_float_value(val);
    }

    return ((MenaiFloat *)val)->value;
}

static inline void
menai_float_final(MenaiVMState *vs, MenaiFloat *self)
{
}

static inline hash_t
menai_float_hash(MenaiValue *f)
{
    return menai_hash_double(menai_float_value(f));
}

static inline int
menai_float_equal(MenaiValue *a, MenaiValue *b)
{
    return menai_float_value(a) == menai_float_value(b);
}

/*
 * Inline enum accessors.
 *
 * A bare-tag enum value is a pair of integers, the enum type's tag and the
 * variant's dense index, so it is an immediate: there is no boxed form.  The
 * type tag sits above the variant index and the tag bits sit below both.  The
 * variant index is 12 bits, the width of the MAKE_ENUM instruction field that
 * carries it, and an enum type with more variants than that is refused at
 * construction so a value cannot be truncated here.  The type tag is stored
 * and read back through uint32_t so that any int the descriptor holds encodes
 * and decodes unchanged.
 */
#define MENAI_ENUM_VARIANT_BITS 12
#define MENAI_ENUM_VARIANT_LIMIT (((int)1) << MENAI_ENUM_VARIANT_BITS)
#define MENAI_ENUM_VARIANT_MASK ((((uint64_t)1) << MENAI_ENUM_VARIANT_BITS) - 1)
#define MENAI_ENUM_TYPE_TAG_SHIFT (MENAI_TAG_BITS + MENAI_ENUM_VARIANT_BITS)

static inline MenaiValue *
menai_make_inline_enum(int enum_type_tag, int variant_index)
{
    uint64_t payload = ((uint64_t)(uint32_t)enum_type_tag << MENAI_ENUM_VARIANT_BITS)
        | ((uint64_t)(uint32_t)variant_index & MENAI_ENUM_VARIANT_MASK);

    return (MenaiValue *)((payload << MENAI_TAG_BITS) | MENAI_TAG_INLINE_ENUM);
}

static inline int
menai_inline_enum_variant(MenaiValue *val)
{
    return (int)(((uint64_t)(uintptr_t)val >> MENAI_TAG_BITS) & MENAI_ENUM_VARIANT_MASK);
}

static inline int
menai_inline_enum_type_tag(MenaiValue *val)
{
    return (int)(uint32_t)((uint64_t)(uintptr_t)val >> MENAI_ENUM_TYPE_TAG_SHIFT);
}

MenaiFunction *alloc_menai_function(MenaiVMState *vs, MenaiCodeObject *co);

static inline void
menai_function_final(MenaiVMState *vs, MenaiFunction *self)
{
    /*
     * Remove from the closure registry (swap-with-last).  Removal is O(1) via
     * registry_index: swap the last entry into this slot and fix its index.
     *
     * The membership test — registry[idx] == self — is what makes this safe to
     * run during a collection.  Phase 2 compacts the registry and gives every
     * dead closure registry_index == -1, so a closure being freed by the sweep
     * from the dead array fails the test and the compacted registry is left
     * untouched.  A closure that reaches refcnt 0 during Phase 4 as a side
     * effect of another finalizer, however, is a *live* survivor that Phase 2
     * kept in the registry with a valid index; it must be removed here or it
     * remains as a dangling entry that the next collection traces and frees a
     * second time.  Guarding on _gc_in_progress instead of on membership would
     * skip exactly that case and leave the dangling survivor behind.
     *
     * When self is already the last entry there is nothing to swap in: the
     * decrement alone removes it.  Skipping the swap in that case is
     * load-bearing, not an optimisation.  Writing the last entry back into
     * its own slot would store self into the slot being vacated, leaving a
     * freed closure in the registry with a valid-looking registry_index; the
     * next collection would then trace freed memory.
     */
    ssize_t idx = self->registry_index;
    if (idx >= 0 && idx < vs->_closure_registry_count &&
        vs->_closure_registry[idx] == self) {
        ssize_t last = --vs->_closure_registry_count;
        if (idx != last) {
            MenaiFunction *moved = vs->_closure_registry[last];
            vs->_closure_registry[idx] = moved;
            moved->registry_index = idx;
        }
    }

    /*
     * Tag the closure as freed before destroying it.  A closure in the
     * collector's dead array can be destroyed here — recursively, when an
     * earlier entry's finalizer releases a reference to it — and the sweep
     * must skip its own dead entry rather than destroy it a second time.
     */
    self->gc_mark = MENAI_GC_MARK_FREED;

    menai_code_object_release(vs, self->bytecode);
    ssize_t ncap = self->ncap;
    for (ssize_t i = 0; i < ncap; i++) {
        if (self->captures[i]) {
            menai_value_release(vs, self->captures[i]);
        }
    }
}

static inline int
menai_function_equal(MenaiValue *a, MenaiValue *b)
{
    return a == b;
}

/*
 * Integer construction.
 *
 * A value that is in the inline range is built with menai_make_inline_integer at the
 * point of use, which is most of them: a byte, a codepoint, a length, an arity and a
 * bit operation on two inline integers cannot leave the range.  Say that at the call
 * site rather than routing the value through a constructor, which reads as an
 * allocation that does not happen.  A value that may not be in the range is tested
 * with menai_integer_fits_inline and built on the inline path or handed to a
 * constructor, exactly as an opcode does for a float.
 *
 * These two are for a value that may not fit.  They return a MenaiValue * rather than
 * a MenaiInteger * because the result may be the inline form: both decide from the
 * value alone and build the immediate when it fits.  They are the single point that
 * chooses a representation, so no value ever exists in both forms, and hashing,
 * equality and the type predicates all rely on that.  A caller that needs a typed
 * MenaiInteger * is therefore a caller doing something wrong, because it can only be
 * right for a value already known to be out of range.
 */
MenaiValue *alloc_menai_integer_from_int64(MenaiVMState *vs, int64_t n);
MenaiValue *alloc_menai_integer_from_bigint(MenaiVMState *vs, MenaiBigInt src);

static inline void
menai_integer_final(MenaiVMState *vs, MenaiInteger *self)
{
    menai_bigint_final(vs, &self->big);
}

static inline hash_t
menai_integer_hash(MenaiValue *val)
{
    if (menai_integer_is_inline(val)) {
        hash_t h = (hash_t)menai_inline_integer_value(val);
        return h == -1 ? -2 : h;
    }

    return menai_bigint_hash(&((MenaiInteger *)val)->big);
}

static inline int
menai_integer_equal(MenaiValue *a, MenaiValue *b)
{
    int a_fix = menai_integer_is_inline(a);
    int b_fix = menai_integer_is_inline(b);

    if (a_fix || b_fix) {
        /*
         * An inline integer's encoding is canonical, so word identity is value equality.
         * An inline integer never equals a boxed integer, because representation is a
         * function of value and equal values cannot be stored two ways.
         */
        return a_fix && b_fix && (uintptr_t)a == (uintptr_t)b;
    }

    return menai_bigint_eq(&((MenaiInteger *)a)->big, &((MenaiInteger *)b)->big);
}

MenaiList *alloc_menai_list(MenaiVMState *vs);

static inline MenaiList *
menai_empty_list(MenaiVMState *vs)
{
    return vs->empty_list;
}

/*
 * menai_list_final — free a list and the cells of its tail chain.
 *
 * Unlike the other finalizers, which release a value's contents and leave the
 * cell itself to menai_value_free, a list's contents include further cells: the
 * tail is the next cons cell.  Releasing the tail would re-enter the finalizer
 * once per element, so freeing a long list would recurse one C stack frame per
 * element and overflow the stack.  This finalizer therefore walks the chain
 * iteratively and frees every cell it solely owns, including the cell it was
 * given.  menai_value_free must not free a list cell after calling this.
 *
 * A tail with other owners is released normally; that may recurse, but only
 * through sharing, so the depth is bounded by the amount of sharing rather than
 * by list length.  Releasing a head may recurse through nesting, not length.
 */
static inline void
menai_list_final(MenaiVMState *vs, MenaiList *self)
{
    MenaiList *cell = self;

    while (cell != NULL) {
        MenaiValue *head = cell->head;
        MenaiList *tail = cell->tail;

        /*
         * Detach the cell's references before freeing it so that nothing can
         * observe them again and so this cell is not released a second time.
         */
        cell->head = NULL;
        cell->tail = NULL;

        if (head != NULL) {
            menai_value_release(vs, head);
        }

        if (tail == NULL) {
            menai_value_free_cell(vs, (MenaiValue *)cell);
            return;
        }

        MenaiPoolHeader *tph = menai_get_pool_header((void *)tail);
        if (tph->ob_refcnt != 1) {
            /* Shared tail — release it (recursion bounded by sharing). */
            menai_value_free_cell(vs, (MenaiValue *)cell);
            menai_value_release(vs, (MenaiValue *)tail);
            return;
        }

        /* Sole owner — free this cell and adopt the tail. */
        menai_value_free_cell(vs, (MenaiValue *)cell);
        cell = tail;
    }
}

static inline int
menai_list_equal(MenaiList *a, MenaiList *b)
{
    if (a->length != b->length) {
        return 0;
    }

    while (a->head) {
        if (!menai_value_equal(a->head, b->head)) {
            return 0;
        }

        a = a->tail;
        b = b->tail;
    }

    return 1;
}

/*
 * None is an immediate: there is no none object, only the none word.
 */
static inline MenaiValue *
menai_none(void)
{
    return MENAI_IMM_NONE;
}

static inline hash_t
menai_none_hash(void)
{
    return (hash_t)0x4e6f6e65UL;
}

MenaiSet *alloc_menai_set(MenaiVMState *vs, ssize_t cap);

MenaiSetElement *alloc_menai_set_element(MenaiVMState *vs, MenaiValue *value, hash_t hash);

static inline void
menai_set_element_final(MenaiVMState *vs, MenaiSetElement *self)
{
    if (self->value) {
        menai_value_release(vs, self->value);
    }
}

static inline void
menai_set_final(MenaiVMState *vs, MenaiSet *self)
{
    ssize_t n = self->length;
    for (ssize_t i = 0; i < n; i++) {
        if (self->elements[i]) {
            menai_value_release(vs, (MenaiValue *)self->elements[i]);
        }
    }

    menai_ht_final(vs, &self->ht);
}

static inline int
menai_set_equal(MenaiSet *a, MenaiSet *b)
{
    if (a->length != b->length) {
        return 0;
    }

    for (ssize_t i = 0; i < a->length; i++) {
        if (menai_ht_lookup(&b->ht, a->elements[i]->value, a->elements[i]->hash) == -1) {
            return 0;
        }
    }

    return 1;
}

MenaiString *alloc_menai_string(MenaiVMState *vs, ssize_t len);
MenaiString *alloc_menai_string_from_slice(MenaiVMState *vs, MenaiString *s, ssize_t start, ssize_t end);
int menai_string_append_slot(MenaiVMState *vs, MenaiValue **slot, const uint32_t *src, ssize_t n);

static inline void
menai_string_final(MenaiVMState *vs, MenaiString *self)
{
    if (self->owner) {
        /* View — release the backing owner; do not touch the data array. */
        menai_value_release(vs, (MenaiValue *)self->owner);
        return;
    }
}

MenaiString *alloc_menai_string_from_utf8(MenaiVMState *vs, const char *utf8, ssize_t nbytes);
char *alloc_utf8_from_menai_string(MenaiVMState *vs, MenaiString *s, ssize_t *out_nbytes);
int menai_string_compare(MenaiString *a, MenaiString *b);
hash_t menai_string_hash(MenaiString *s);
ssize_t menai_string_upcase_length(MenaiString *s);
void menai_string_upcase(MenaiString *s, MenaiString *r);
void menai_string_downcase(MenaiString *s, MenaiString *r);
MenaiString *alloc_menai_string_from_trim(MenaiVMState *vs, MenaiString *s);
MenaiString *alloc_menai_string_from_trim_left(MenaiVMState *vs, MenaiString *s);
MenaiString *alloc_menai_string_from_trim_right(MenaiVMState *vs, MenaiString *s);
ssize_t menai_string_find(MenaiString *haystack, MenaiString *needle);
MenaiString *alloc_menai_string_from_replace(MenaiVMState *vs, MenaiString *s, MenaiString *from, MenaiString *to);
MenaiString *alloc_menai_string_from_float(MenaiVMState *vs, double v);

static inline int
menai_string_equal(MenaiString *a, MenaiString *b)
{
    ssize_t la = a->length;
    if (la != b->length) {
        return 0;
    }

    return memcmp(a->data, b->data, (size_t)la * sizeof(uint32_t)) == 0;
}

MenaiStruct *alloc_menai_struct(MenaiVMState *vs, MenaiStructType *struct_type, ssize_t nfields);

MenaiStruct *alloc_menai_struct_from_set_operation(MenaiVMState *vs, MenaiStruct *src, ssize_t field_index, MenaiValue *new_val);

static inline void
menai_struct_final(MenaiVMState *vs, MenaiStruct *self)
{
    menai_value_release(vs, (MenaiValue *)self->struct_type);
    int n = self->nfields;
    for (int i = 0; i < n; i++) {
        if (self->items[i]) {
            menai_value_release(vs, self->items[i]);
        }
    }
}

/*
 * menai_struct_set_exclusive — replace one field in place when the struct is
 * uniquely owned.
 *
 * A struct has a fixed field count, so unlike a dictionary it needs no capacity:
 * only the slot changes.  The conditions are the same as the collection updates
 * (see ADR-0063): the caller establishes that the destination is the source
 * register, so this write consumes the single reference, and new_val must not be
 * self, which would build a cycle no reference count could reclaim.
 *
 * struct is hashable when its fields are, so the uniqueness test also guarantees
 * that no enclosing struct already used as a dict key or set member can have its
 * cached hash invalidated: a container retains the struct, which would put the
 * count above one.
 *
 * index must be within [0, struct->nfields), which the caller has already checked.
 */
static inline void
menai_struct_set_exclusive(MenaiVMState *vs, MenaiStruct *self, int index, MenaiValue *new_val)
{
    /*
     * Retain before release: new_val may be the field being displaced, or another
     * field of the same struct, and either would be freed by the release below if
     * its reference were dropped first.
     */
    menai_value_retain(new_val);
    if (self->items[index]) {
        menai_value_release(vs, self->items[index]);
    }

    self->items[index] = new_val;
}

static inline int
menai_struct_equal(MenaiStruct *a, MenaiStruct *b)
{
    if (((MenaiStructType *)a->struct_type)->tag != ((MenaiStructType *)b->struct_type)->tag) {
        return 0;
    }

    int n = a->nfields;
    if (n != b->nfields) {
        return 0;
    }

    for (int i = 0; i < n; i++) {
        if (!menai_value_equal(a->items[i], b->items[i])) {
            return 0;
        }
    }

    return 1;
}

static inline hash_t
menai_struct_hash(MenaiStruct *s)
{
    int tag = ((MenaiStructType *)s->struct_type)->tag;
    int n = s->nfields;
    uhash_t acc = 0x345678UL ^ (uhash_t)tag;
    for (int i = 0; i < n; i++) {
        hash_t fh = menai_value_hash(s->items[i]);
        if (fh == -1) {
            return -1;
        }

        acc = acc * 1000003UL ^ (uhash_t)fh;
    }

    acc ^= (uhash_t)n;
    return (hash_t)(acc == (uhash_t)-1 ? (uhash_t)-2 : acc);
}

MenaiStructType *alloc_menai_structtype(MenaiVMState *vs, MenaiString *name, int tag, MenaiString **field_names, ssize_t nfields);

static inline void
menai_structtype_final(MenaiVMState *vs, MenaiStructType *self)
{
    menai_ht_final(vs, &self->field_ht);
    menai_value_release(vs, (MenaiValue *)self->name);
    int n = self->nfields;
    for (int i = 0; i < n; i++) {
        menai_value_release(vs, (MenaiValue *)self->fields[i].name);
    }
}

static inline int
menai_structtype_equal(MenaiStructType *a, MenaiStructType *b)
{
    return a->tag == b->tag;
}

static inline hash_t
menai_structtype_hash(MenaiStructType *st)
{
    return (hash_t)st->tag;
}

/*
 * An enum value is an immediate, so equality is word identity and is decided
 * by menai_value_equal's immediate path.  The hash mixes the same two integers
 * the boxed value exposed, so a dict or set keyed on a variant behaves as it
 * did before.
 */
static inline hash_t
menai_enum_hash(MenaiValue *val)
{
    uhash_t acc = 0x345678UL ^ (uhash_t)menai_inline_enum_type_tag(val);
    acc = acc * 1000003UL ^ (uhash_t)menai_inline_enum_variant(val);
    return (hash_t)(acc == (uhash_t)-1 ? (uhash_t)-2 : acc);
}

MenaiEnumType *alloc_menai_enumtype(MenaiVMState *vs, MenaiString *name, int tag, MenaiString **variant_names, ssize_t nvariants);

/*
 * The enum type registry.  An enum value carries its type's tag rather than a
 * pointer, so a descriptor is resolved from the tag through this table, which
 * owns a reference to every descriptor the state has built.  That is what lets
 * enum-type and enum-variant work after the code object that carried the type
 * in its constant pool has been released.  A tag already present is replaced,
 * because every execute rebuilds the constant pool's descriptors.
 *
 * The compiler assigns tags densely from zero, so a tag below
 * MENAI_ENUMTYPE_BY_TAG_LIMIT indexes a dense array directly and anything else
 * is found by scanning the small list of sparse tags.
 */
int menai_enumtype_register(MenaiVMState *vs, MenaiEnumType *enum_type);
MenaiEnumType *menai_enumtype_lookup(MenaiVMState *vs, int tag);
void menai_enumtype_registry_free(MenaiVMState *vs);

static inline void
menai_enumtype_final(MenaiVMState *vs, MenaiEnumType *self)
{
    menai_ht_final(vs, &self->variant_ht);
    menai_value_release(vs, (MenaiValue *)self->name);
    int n = self->nvariants;
    for (int i = 0; i < n; i++) {
        menai_value_release(vs, (MenaiValue *)self->variants[i].name);
    }
}

static inline int
menai_enumtype_equal(MenaiEnumType *a, MenaiEnumType *b)
{
    return a->tag == b->tag;
}

static inline hash_t
menai_enumtype_hash(MenaiEnumType *et)
{
    return (hash_t)et->tag;
}

MenaiSymbol *alloc_menai_symbol(MenaiVMState *vs, MenaiString *name);

static inline void
menai_symbol_final(MenaiVMState *vs, MenaiSymbol *self)
{
    menai_value_release(vs, (MenaiValue *)self->name);
}

static inline int
menai_symbol_equal(MenaiSymbol *a, MenaiSymbol *b)
{
    return menai_string_equal(a->name, b->name);
}

static inline hash_t
menai_symbol_hash(MenaiSymbol *sym)
{
    return menai_string_hash(sym->name);
}

MenaiVector *alloc_menai_vector(MenaiVMState *vs, ssize_t n);
MenaiVector *menai_vector_reserve(MenaiVMState *vs, MenaiVector *v, ssize_t extra);
int menai_vector_append_slot(MenaiVMState *vs, MenaiValue **slot, MenaiVector *b);

static inline void
menai_vector_final(MenaiVMState *vs, MenaiVector *self)
{
    if (self->owner) {
        /* View — release the backing owner; do not touch the element array. */
        menai_value_release(vs, (MenaiValue *)self->owner);
        return;
    }

    /* Owner — release all element references. */
    for (ssize_t i = 0; i < self->length; i++) {
        if (self->data[i]) {
            menai_value_release(vs, self->data[i]);
        }
    }
}

MenaiVector *alloc_menai_vector_from_slice(MenaiVMState *vs, MenaiVector *v, ssize_t start, ssize_t end);
MenaiVector *alloc_menai_vector_from_concat(MenaiVMState *vs, MenaiVector *a, MenaiVector *b);
MenaiVector *alloc_menai_vector_from_set(MenaiVMState *vs, MenaiVector *v, ssize_t index, MenaiValue *val);

static inline int
menai_vector_equal(MenaiVector *a, MenaiVector *b)
{
    ssize_t la = a->length;
    if (la != b->length) {
        return 0;
    }

    for (ssize_t i = 0; i < la; i++) {
        if (!menai_value_equal(a->data[i], b->data[i])) {
            return 0;
        }
    }

    return 1;
}

int menai_vm_bridge_init(void);

MenaiValue *menai_vm_execute_native(MenaiVMState *vs, MenaiCodeObject *code);

MenaiValue *menai_vm_call_native(MenaiVMState *vs, MenaiValue *function,
                                 const MenaiValue *const *args, size_t nargs);

void menai_vm_clear_cancel(MenaiVMState *vs);

void menai_vm_cancel(MenaiVMState *vs);

void menai_vm_enable_profiling(MenaiVMState *vs);

void menai_vm_get_profile_data(MenaiVMState *vs, uint64_t *out_counts, uint64_t *out_total_instr);

int menai_vm_prepare_trace(MenaiVMState *vs, MenaiCodeObject *code);

void menai_vm_get_trace_data(MenaiVMState *vs, uint64_t **out_instr, size_t *out_n_instr, uint64_t **out_calls, size_t *out_n_code);

void menai_code_object_count(MenaiCodeObject *co, size_t *out_instr, size_t *out_code);

void menai_closure_gc_collect(MenaiVMState *vs, MenaiValue *extra_root);

/*
 * Periodic GC during execution — traces live registers as roots.
 * vs->regs[0..vs->num_regs-1] are traced; unused slots hold the none
 * singleton (a leaf type, skipped by the marker at negligible cost).
 */
void menai_closure_gc_collect_during(MenaiVMState *vs);

void menai_closure_registry_free(MenaiVMState *vs);

#endif /* MENAI_VM_C_H */
