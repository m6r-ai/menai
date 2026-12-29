/*
 * menai_vm_artifact.c — the compiled-artefact codec of ADR-0092.
 *
 * The layout is specified in docs/artefact_format.md.  The decoder is total:
 * it bounds every read, bounds the counts that size work, refuses a cycle,
 * refuses unknown kinds and trailing bytes, and refuses a unit table that is
 * not the canonical walk of ADR-0028.  See ADR-0091 for why a successful
 * decode is not a trust verdict.
 */

#include <stdarg.h>
#include <string.h>

#include "menai_vm_c.h"
#include "menai_vm_artifact.h"
#include "menai_vm_opcodes.h"

#define ART_HEADER_SIZE 40
#define ART_MAX_COUNT ((uint64_t)1 << 28)
#define ART_MAX_VALUE_DEPTH 32
#define ART_MAX_CHILD_DEPTH 4096

static int
art_fail(MenaiArtifactError *error, const char *fmt, ...)
{
    if (error != NULL) {
        va_list args;
        va_start(args, fmt);
        menai_vm_vfmt(error->message, sizeof error->message, fmt, args);
        va_end(args);
    }

    return -1;
}

static void *
art_calloc(MenaiVMState *vs, size_t count, size_t size)
{
    void *block = menai_vm_mem_alloc(vs, count * size);
    if (block != NULL) {
        memset(block, 0, count * size);
    }

    return block;
}

typedef struct {
    uint8_t *data;
    size_t length;
    size_t capacity;
    MenaiVMState *vs;
} ArtifactBuf;

static int
buf_reserve(ArtifactBuf *buf, size_t extra, MenaiArtifactError *error)
{
    if (extra > SIZE_MAX - buf->length) {
        return art_fail(error, "artefact is larger than a size_t");
    }

    size_t needed = buf->length + extra;
    if (needed <= buf->capacity) {
        return 0;
    }

    size_t capacity = buf->capacity ? buf->capacity : 256;
    while (capacity < needed) {
        if (capacity > SIZE_MAX / 2) {
            capacity = needed;
            break;
        }

        capacity *= 2;
    }

    uint8_t *grown = (uint8_t *)menai_vm_mem_resize(buf->vs, buf->data, capacity);
    if (grown == NULL) {
        return art_fail(error, "out of memory");
    }

    buf->data = grown;
    buf->capacity = capacity;
    return 0;
}

static int
buf_raw(ArtifactBuf *buf, const void *data, size_t n, MenaiArtifactError *error)
{
    if (buf_reserve(buf, n, error) < 0) {
        return -1;
    }

    if (n > 0) {
        memcpy(buf->data + buf->length, data, n);
    }

    buf->length += n;
    return 0;
}

static int
buf_u8(ArtifactBuf *buf, uint8_t value, MenaiArtifactError *error)
{
    return buf_raw(buf, &value, 1, error);
}

static int
buf_u16(ArtifactBuf *buf, uint16_t value, MenaiArtifactError *error)
{
    uint8_t bytes[2] = { (uint8_t)(value >> 8), (uint8_t)value };
    return buf_raw(buf, bytes, sizeof bytes, error);
}

static int
buf_u32(ArtifactBuf *buf, uint32_t value, MenaiArtifactError *error)
{
    uint8_t bytes[4];
    for (int i = 0; i < 4; i++) {
        bytes[i] = (uint8_t)(value >> (24 - 8 * i));
    }

    return buf_raw(buf, bytes, sizeof bytes, error);
}

static int
buf_u64(ArtifactBuf *buf, uint64_t value, MenaiArtifactError *error)
{
    uint8_t bytes[8];
    for (int i = 0; i < 8; i++) {
        bytes[i] = (uint8_t)(value >> (56 - 8 * i));
    }

    return buf_raw(buf, bytes, sizeof bytes, error);
}

static int
buf_i64(ArtifactBuf *buf, int64_t value, MenaiArtifactError *error)
{
    return buf_u64(buf, (uint64_t)value, error);
}

typedef struct {
    const uint8_t *data;
    size_t length;
    size_t pos;
    MenaiArtifactError *error;
    MenaiVMState *vs;
} ArtifactReader;

static int
art_take(ArtifactReader *r, size_t n, const uint8_t **out)
{
    if (n > r->length - r->pos) {
        return art_fail(r->error, "artefact ends at byte %zu; %zu more bytes needed", r->pos, n);
    }

    *out = r->data + r->pos;
    r->pos += n;
    return 0;
}

static int
art_u8(ArtifactReader *r, uint8_t *out)
{
    const uint8_t *p;
    if (art_take(r, 1, &p) < 0) {
        return -1;
    }

    *out = p[0];
    return 0;
}

static int
art_u32(ArtifactReader *r, uint32_t *out)
{
    const uint8_t *p;
    if (art_take(r, 4, &p) < 0) {
        return -1;
    }

    *out = ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
    return 0;
}

static int
art_u64(ArtifactReader *r, uint64_t *out)
{
    const uint8_t *p;
    if (art_take(r, 8, &p) < 0) {
        return -1;
    }

    uint64_t value = 0;
    for (int i = 0; i < 8; i++) {
        value = (value << 8) | (uint64_t)p[i];
    }

    *out = value;
    return 0;
}

static int
art_i64(ArtifactReader *r, int64_t *out)
{
    uint64_t value;
    if (art_u64(r, &value) < 0) {
        return -1;
    }

    *out = (int64_t)value;
    return 0;
}

static int
art_count(ArtifactReader *r, size_t unit, size_t *out)
{
    uint64_t value;
    if (art_u64(r, &value) < 0) {
        return -1;
    }

    if (value > ART_MAX_COUNT) {
        return art_fail(r->error, "count %llu exceeds the %llu this decoder accepts",
                        (unsigned long long)value, (unsigned long long)ART_MAX_COUNT);
    }

    if (unit > 0 && value > (uint64_t)((r->length - r->pos) / unit)) {
        return art_fail(r->error, "count %llu exceeds the %zu bytes that remain",
                        (unsigned long long)value, r->length - r->pos);
    }

    *out = (size_t)value;
    return 0;
}

uint32_t
menai_artifact_opcode_digest(MenaiVMState *vs)
{
    size_t size = 0;
    for (int i = 0; i < MENAI_OPCODE_COUNT; i++) {
        size += menai_strlen(MENAI_OPCODE_NAMES[i]) + 1;
    }

    uint8_t *flat = (uint8_t *)menai_vm_mem_alloc(vs, size);
    if (flat == NULL) {
        return 0;
    }

    size_t at = 0;
    for (int i = 0; i < MENAI_OPCODE_COUNT; i++) {
        size_t n = menai_strlen(MENAI_OPCODE_NAMES[i]) + 1;
        memcpy(flat + at, MENAI_OPCODE_NAMES[i], n);
        at += n;
    }

    uint32_t digest = menai_crc32(flat, size);
    menai_vm_mem_free(vs, flat);
    return digest;
}

static MenaiValue *art_read_value(MenaiVMState *vs, ArtifactReader *r, MenaiCodeObject **units,
                                  size_t unit_count, int depth);

static int
art_utf8(ArtifactReader *r, const char **data_out, size_t *length_out)
{
    size_t n;
    if (art_count(r, 1, &n) < 0) {
        return -1;
    }

    const uint8_t *p;
    if (art_take(r, n, &p) < 0) {
        return -1;
    }

    *data_out = (const char *)p;
    *length_out = n;
    return 0;
}

static char *
art_dup_string(ArtifactReader *r)
{
    const char *data;
    size_t n;
    if (art_utf8(r, &data, &n) < 0) {
        return NULL;
    }

    char *copy = (char *)menai_vm_mem_alloc(r->vs, n + 1);
    if (copy == NULL) {
        art_fail(r->error, "out of memory");
        return NULL;
    }

    memcpy(copy, data, n);
    copy[n] = '\0';
    return copy;
}

static MenaiString *
art_read_menai_string(MenaiVMState *vs, ArtifactReader *r)
{
    const char *data;
    size_t n;
    if (art_utf8(r, &data, &n) < 0) {
        return NULL;
    }

    MenaiString *s = alloc_menai_string_from_utf8(vs, data, (ssize_t)n);
    if (s == NULL) {
        art_fail(r->error, "out of memory");
    }

    return s;
}

static MenaiValue *
art_read_integer(MenaiVMState *vs, ArtifactReader *r)
{
    uint8_t sign;
    if (art_u8(r, &sign) < 0) {
        return NULL;
    }

    if (sign > 2) {
        art_fail(r->error, "invalid integer sign %u", sign);
        return NULL;
    }

    uint32_t limb_count;
    if (art_u32(r, &limb_count) < 0) {
        return NULL;
    }

    if (limb_count > (r->length - r->pos) / 4) {
        art_fail(r->error, "integer names %u limbs, more than the bytes that remain", limb_count);
        return NULL;
    }

    uint32_t *digits = NULL;
    if (limb_count > 0) {
        digits = (uint32_t *)menai_pool_alloc(vs, (size_t)limb_count * sizeof(uint32_t));
        if (digits == NULL) {
            art_fail(r->error, "out of memory");
            return NULL;
        }
    }

    for (uint32_t i = 0; i < limb_count; i++) {
        if (art_u32(r, &digits[i]) < 0) {
            menai_pool_free(vs, digits);
            return NULL;
        }
    }

    MenaiBigInt big;
    big.digits = digits;
    big.length = (ssize_t)limb_count;
    big.sign = sign == 2 ? -1 : (sign == 1 ? 1 : 0);
    menai_bigint_normalize(vs, &big);

    MenaiValue *value = alloc_menai_integer_from_bigint(vs, big);
    if (value == NULL) {
        art_fail(r->error, "out of memory");
    }

    return value;
}

static MenaiValue *
art_read_value(MenaiVMState *vs, ArtifactReader *r, MenaiCodeObject **units,
               size_t unit_count, int depth)
{
    if (depth > ART_MAX_VALUE_DEPTH) {
        art_fail(r->error, "constant nests too deeply to decode");
        return NULL;
    }

    uint8_t kind;
    if (art_u8(r, &kind) < 0) {
        return NULL;
    }

    switch (kind) {
    case 0:
        return menai_none();

    case 1: {
        uint8_t flag;
        if (art_u8(r, &flag) < 0) {
            return NULL;
        }

        return menai_boolean(flag);
    }

    case 2:
        return art_read_integer(vs, r);

    case 3: {
        uint64_t bits;
        if (art_u64(r, &bits) < 0) {
            return NULL;
        }

        double value;
        memcpy(&value, &bits, sizeof value);
        MenaiValue *f = alloc_menai_float(vs, value);
        if (f == NULL) {
            art_fail(r->error, "out of memory");
        }

        return f;
    }

    case 4: {
        MenaiString *s = art_read_menai_string(vs, r);
        return (MenaiValue *)s;
    }

    case 5: {
        MenaiString *name = art_read_menai_string(vs, r);
        if (name == NULL) {
            return NULL;
        }

        MenaiSymbol *sym = alloc_menai_symbol(vs, name);
        menai_value_release(vs, (MenaiValue *)name);
        if (sym == NULL) {
            art_fail(r->error, "out of memory");
        }

        return (MenaiValue *)sym;
    }

    case 6: {
        size_t n;
        if (art_count(r, 1, &n) < 0) {
            return NULL;
        }

        const uint8_t *p;
        if (art_take(r, n, &p) < 0) {
            return NULL;
        }

        MenaiBytes *b = alloc_menai_bytes_from_raw(vs, p, (ssize_t)n);
        if (b == NULL) {
            art_fail(r->error, "out of memory");
        }

        return (MenaiValue *)b;
    }

    case 7: {
        size_t count;
        if (art_count(r, 1, &count) < 0) {
            return NULL;
        }

        MenaiValue **items = NULL;
        if (count > 0) {
            items = (MenaiValue **)art_calloc(vs, count, sizeof(MenaiValue *));
            if (items == NULL) {
                art_fail(r->error, "out of memory");
                return NULL;
            }
        }

        size_t built = 0;
        for (size_t i = 0; i < count; i++) {
            MenaiValue *item = art_read_value(vs, r, units, unit_count, depth + 1);
            if (item == NULL) {
                for (size_t j = 0; j < built; j++) {
                    menai_value_release(vs, items[j]);
                }

                menai_vm_mem_free(vs, items);
                return NULL;
            }

            items[built++] = item;
        }

        MenaiList *lst = menai_empty_list(vs);
        menai_value_retain((MenaiValue *)lst);
        for (size_t i = count; i > 0; i--) {
            MenaiList *cell = alloc_menai_list(vs);
            if (cell == NULL) {
                for (size_t j = 0; j < built; j++) {
                    menai_value_release(vs, items[j]);
                }

                menai_vm_mem_free(vs, items);
                menai_value_release(vs, (MenaiValue *)lst);
                art_fail(r->error, "out of memory");
                return NULL;
            }

            cell->head = items[i - 1];
            cell->tail = lst;
            cell->length = lst->length + 1;
            lst = cell;
        }

        menai_vm_mem_free(vs, items);
        return (MenaiValue *)lst;
    }

    case 8: {
        size_t count;
        if (art_count(r, 1, &count) < 0) {
            return NULL;
        }

        MenaiVector *v = alloc_menai_vector(vs, (ssize_t)count);
        if (v == NULL) {
            art_fail(r->error, "out of memory");
            return NULL;
        }

        for (size_t i = 0; i < count; i++) {
            MenaiValue *item = art_read_value(vs, r, units, unit_count, depth + 1);
            if (item == NULL) {
                v->length = (ssize_t)i;
                menai_value_release(vs, (MenaiValue *)v);
                return NULL;
            }

            v->inline_data[i] = item;
        }

        return (MenaiValue *)v;
    }

    case 9: {
        size_t count;
        if (art_count(r, 2, &count) < 0) {
            return NULL;
        }

        MenaiDict *d = alloc_menai_dict(vs, (ssize_t)count);
        if (d == NULL) {
            art_fail(r->error, "out of memory");
            return NULL;
        }

        MenaiDictElement **elements = d->elements;
        size_t built = 0;
        for (size_t i = 0; i < count; i++) {
            MenaiValue *key = art_read_value(vs, r, units, unit_count, depth + 1);
            if (key == NULL) {
                goto dict_fail;
            }

            MenaiValue *value = art_read_value(vs, r, units, unit_count, depth + 1);
            if (value == NULL) {
                menai_value_release(vs, key);
                goto dict_fail;
            }

            hash_t h = menai_value_hash(key);
            if (h == -1) {
                menai_value_release(vs, key);
                menai_value_release(vs, value);
                art_fail(r->error, "dict key is not hashable");
                goto dict_fail;
            }

            MenaiDictElement *element = alloc_menai_dict_element(vs, key, value, h);
            if (element == NULL) {
                menai_value_release(vs, key);
                menai_value_release(vs, value);
                art_fail(r->error, "out of memory");
                goto dict_fail;
            }

            elements[built++] = element;
        }

        if (menai_ht_init(vs, &d->ht, (ssize_t)count) < 0) {
            art_fail(r->error, "out of memory");
            goto dict_fail;
        }

        for (size_t i = 0; i < count; i++) {
            menai_ht_insert(&d->ht, elements[i]->key, elements[i]->hash, (ssize_t)i);
        }

        d->length = (ssize_t)count;
        return (MenaiValue *)d;

    dict_fail:
        for (size_t j = 0; j < built; j++) {
            menai_value_release(vs, (MenaiValue *)elements[j]);
        }

        menai_value_free(vs, (MenaiValue *)d);
        return NULL;
    }

    case 10: {
        size_t count;
        if (art_count(r, 1, &count) < 0) {
            return NULL;
        }

        MenaiSet *s = alloc_menai_set(vs, (ssize_t)count);
        if (s == NULL) {
            art_fail(r->error, "out of memory");
            return NULL;
        }

        MenaiSetElement **elements = s->elements;
        size_t built = 0;
        for (size_t i = 0; i < count; i++) {
            MenaiValue *item = art_read_value(vs, r, units, unit_count, depth + 1);
            if (item == NULL) {
                goto set_fail;
            }

            hash_t h = menai_value_hash(item);
            if (h == -1) {
                menai_value_release(vs, item);
                art_fail(r->error, "set member is not hashable");
                goto set_fail;
            }

            MenaiSetElement *element = alloc_menai_set_element(vs, item, h);
            if (element == NULL) {
                menai_value_release(vs, item);
                art_fail(r->error, "out of memory");
                goto set_fail;
            }

            elements[built++] = element;
        }

        s->length = (ssize_t)count;
        if (menai_ht_init(vs, &s->ht, (ssize_t)count) < 0) {
            art_fail(r->error, "out of memory");
            goto set_fail;
        }

        for (size_t i = 0; i < count; i++) {
            menai_ht_insert(&s->ht, elements[i]->value, elements[i]->hash, (ssize_t)i);
        }

        return (MenaiValue *)s;

    set_fail:
        for (size_t j = 0; j < built; j++) {
            menai_value_release(vs, (MenaiValue *)elements[j]);
        }

        menai_value_free(vs, (MenaiValue *)s);
        return NULL;
    }

    case 11:
    case 12: {
        uint32_t tag;
        if (art_u32(r, &tag) < 0) {
            return NULL;
        }

        MenaiString *name = art_read_menai_string(vs, r);
        if (name == NULL) {
            return NULL;
        }

        size_t count;
        if (art_count(r, 1, &count) < 0) {
            menai_value_release(vs, (MenaiValue *)name);
            return NULL;
        }

        /*
         * A variant index is stored in the 12-bit field of an enum value, so
         * an enum type with more variants than that could not be encoded.
         */
        if (kind == 12 && count > (size_t)MENAI_ENUM_VARIANT_LIMIT) {
            art_fail(r->error, "enum type has %llu variants, more than the %d a value can encode",
                     (unsigned long long)count, MENAI_ENUM_VARIANT_LIMIT);
            menai_value_release(vs, (MenaiValue *)name);
            return NULL;
        }

        MenaiString **names = NULL;
        if (count > 0) {
            names = (MenaiString **)art_calloc(vs, count, sizeof(MenaiString *));
            if (names == NULL) {
                menai_value_release(vs, (MenaiValue *)name);
                art_fail(r->error, "out of memory");
                return NULL;
            }
        }

        size_t built = 0;
        for (size_t i = 0; i < count; i++) {
            MenaiString *field = art_read_menai_string(vs, r);
            if (field == NULL) {
                goto names_fail;
            }

            names[built++] = field;
        }

        if (kind == 11) {
            MenaiStructType *st = alloc_menai_structtype(vs, name, (int)tag, names, (ssize_t)count);
            for (size_t i = 0; i < built; i++) {
                menai_value_release(vs, (MenaiValue *)names[i]);
            }

            menai_vm_mem_free(vs, names);
            menai_value_release(vs, (MenaiValue *)name);
            return (MenaiValue *)st;
        }

        MenaiEnumType *et = alloc_menai_enumtype(vs, name, (int)tag, names, (ssize_t)count);
        for (size_t i = 0; i < built; i++) {
            menai_value_release(vs, (MenaiValue *)names[i]);
        }

        menai_vm_mem_free(vs, names);
        menai_value_release(vs, (MenaiValue *)name);
        return (MenaiValue *)et;

    names_fail:
        for (size_t j = 0; j < built; j++) {
            menai_value_release(vs, (MenaiValue *)names[j]);
        }

        menai_vm_mem_free(vs, names);
        menai_value_release(vs, (MenaiValue *)name);
        return NULL;
    }

    case 13: {
        uint64_t index;
        if (art_u64(r, &index) < 0) {
            return NULL;
        }

        if (index >= unit_count) {
            art_fail(r->error, "function constant names unit %llu, table holds %zu",
                     (unsigned long long)index, unit_count);
            return NULL;
        }

        MenaiFunction *f = alloc_menai_function(vs, units[index]);
        if (f == NULL) {
            art_fail(r->error, "out of memory");
        }

        return (MenaiValue *)f;
    }

    default:
        art_fail(r->error, "unknown constant kind %u", kind);
        return NULL;
    }
}

static int
art_walk_order(MenaiCodeObject *co, MenaiCodeObject **units, size_t unit_count, size_t *next,
               int *next_instr, int *seen, ArtifactReader *r)
{
    size_t index = unit_count;
    for (size_t i = 0; i < unit_count; i++) {
        if (units[i] == co) {
            index = i;
            break;
        }
    }

    if (index == unit_count) {
        return art_fail(r->error, "a code object is not in the table");
    }

    if (seen[index]) {
        return art_fail(r->error, "code objects form a cycle");
    }

    if (index != *next) {
        return art_fail(r->error, "unit table is not in the canonical walk order");
    }

    seen[index] = 1;
    *next += 1;

    /*
     * The ordinals the tracer indexes by, assigned here because this walk is
     * the canonical one (ADR-0028): the unit table is required to be in the
     * same order, so this object's index is its code ordinal and the running
     * sum of the lengths of the objects before it is the ordinal of its first
     * instruction.  The bridge's conversion assigns the same two numbers to
     * the same tree; without them here, a decoded program would report every
     * instruction as ordinal 0.
     */
    co->code_ordinal = (int)index;
    co->instr_base = *next_instr;
    *next_instr += co->code_len;

    for (ssize_t i = 0; i < co->nchildren; i++) {
        if (art_walk_order(co->children[i], units, unit_count, next, next_instr, seen, r) < 0) {
            return -1;
        }
    }

    return 0;
}

int
menai_artifact_decode(MenaiVMState *vs, const uint8_t *data, size_t length,
                      MenaiCodeObject **out, MenaiArtifactError *error)
{
    ArtifactReader r;

    if (out != NULL) {
        *out = NULL;
    }

    if (length < ART_HEADER_SIZE) {
        return art_fail(error, "artefact is %zu bytes, shorter than its %d-byte header",
                        length, ART_HEADER_SIZE);
    }

    r.data = data;
    r.length = length;
    r.pos = 0;
    r.error = error;
    r.vs = vs;

    const uint8_t *p;
    if (art_take(&r, 4, &p) < 0) {
        return -1;
    }

    if (memcmp(p, "MNAR", 4) != 0) {
        return art_fail(error, "not a Menai artefact");
    }

    uint32_t format_version;
    if (art_u32(&r, &format_version) < 0) {
        return -1;
    }

    uint16_t flags = (uint16_t)(format_version >> 16);
    format_version &= 0xFFFFu;

    if (format_version != MENAI_ARTIFACT_FORMAT_VERSION) {
        return art_fail(error, "artefact format version %u, this build reads %d",
                        format_version, MENAI_ARTIFACT_FORMAT_VERSION);
    }

    uint32_t version_word;
    if (art_u32(&r, &version_word) < 0) {
        return -1;
    }

    uint16_t language_version = (uint16_t)(version_word >> 16);
    uint16_t opcode_count = (uint16_t)version_word;
    if (language_version != MENAI_ARTIFACT_LANGUAGE_VERSION) {
        return art_fail(error, "artefact language version %u, this build implements %d",
                        language_version, MENAI_ARTIFACT_LANGUAGE_VERSION);
    }

    if (opcode_count != MENAI_OPCODE_COUNT) {
        return art_fail(error, "artefact has %u opcodes, this build has %d",
                        opcode_count, MENAI_OPCODE_COUNT);
    }

    uint32_t digest;
    if (art_u32(&r, &digest) < 0) {
        return -1;
    }

    if (digest != menai_artifact_opcode_digest(vs)) {
        return art_fail(error, "artefact opcode table differs from this build's");
    }

    if (art_take(&r, 16, &p) < 0) {
        return -1;
    }

    size_t unit_count;
    if (art_count(&r, 1, &unit_count) < 0) {
        return -1;
    }

    if (unit_count == 0) {
        return art_fail(error, "artefact contains no code objects");
    }

    MenaiCodeObject **units = (MenaiCodeObject **)art_calloc(vs, unit_count, sizeof(MenaiCodeObject *));
    uint64_t **child_lists = (uint64_t **)art_calloc(vs, unit_count, sizeof(uint64_t *));
    size_t *child_counts = (size_t *)art_calloc(vs, unit_count, sizeof(size_t));
    if (units == NULL || child_lists == NULL || child_counts == NULL) {
        menai_vm_mem_free(vs, units);
        menai_vm_mem_free(vs, child_lists);
        menai_vm_mem_free(vs, child_counts);
        return art_fail(error, "out of memory");
    }

    size_t built_units = 0;

    for (size_t i = 0; i < unit_count; i++) {
        MenaiCodeObject *co = (MenaiCodeObject *)art_calloc(vs, 1, sizeof(MenaiCodeObject));
        if (co == NULL) {
            art_fail(error, "out of memory");
            goto fail;
        }

        co->ob_refcnt = 1;
        MENAI_SET_MAGIC(co);
        units[i] = co;
        built_units = i + 1;

        size_t instruction_count;
        if (art_count(&r, 8, &instruction_count) < 0) {
            goto fail;
        }

        if (instruction_count > 0) {
            co->instrs = (uint64_t *)art_calloc(vs, instruction_count, sizeof(uint64_t));
            if (co->instrs == NULL) {
                art_fail(error, "out of memory");
                goto fail;
            }
        }

        co->code_len = (int)instruction_count;
        for (size_t j = 0; j < instruction_count; j++) {
            if (art_u64(&r, &co->instrs[j]) < 0) {
                goto fail;
            }
        }

        size_t table_count;
        if (art_count(&r, 24, &table_count) < 0) {
            goto fail;
        }

        if (table_count > (size_t)INT32_MAX) {
            art_fail(error, "too many jump tables");
            goto fail;
        }

        if (table_count > 0) {
            co->jump_tables = (MenaiJumpTable *)art_calloc(vs, table_count, sizeof(MenaiJumpTable));
            if (co->jump_tables == NULL) {
                art_fail(error, "out of memory");
                goto fail;
            }
        }

        co->njt = (int)table_count;
        for (size_t j = 0; j < table_count; j++) {
            MenaiJumpTable *table = &co->jump_tables[j];
            int64_t minimum;
            int64_t default_target;
            if (art_i64(&r, &minimum) < 0 || art_i64(&r, &default_target) < 0) {
                goto fail;
            }

            table->min = minimum;
            table->default_target = (int)default_target;

            size_t entry_count;
            if (art_count(&r, 8, &entry_count) < 0) {
                goto fail;
            }

            if (entry_count > 0) {
                table->targets = (int *)art_calloc(vs, entry_count, sizeof(int));
                if (table->targets == NULL) {
                    art_fail(error, "out of memory");
                    goto fail;
                }
            }

            table->count = (int)entry_count;
            for (size_t k = 0; k < entry_count; k++) {
                int64_t target;
                if (art_i64(&r, &target) < 0) {
                    goto fail;
                }

                table->targets[k] = (int)target;
            }
        }

        size_t child_count;
        if (art_count(&r, 8, &child_count) < 0) {
            goto fail;
        }

        if (child_count > 0) {
            child_lists[i] = (uint64_t *)art_calloc(vs, child_count, sizeof(uint64_t));
            if (child_lists[i] == NULL) {
                art_fail(error, "out of memory");
                goto fail;
            }
        }

        child_counts[i] = child_count;
        for (size_t j = 0; j < child_count; j++) {
            if (art_u64(&r, &child_lists[i][j]) < 0) {
                goto fail;
            }
        }

        size_t param_count;
        size_t local_count;
        size_t outgoing;
        size_t capture_count;
        uint8_t variadic;
        if (art_count(&r, 0, &param_count) < 0 || art_count(&r, 0, &local_count) < 0 ||
                art_count(&r, 0, &outgoing) < 0 || art_count(&r, 0, &capture_count) < 0 ||
                art_u8(&r, &variadic) < 0) {
            goto fail;
        }

        co->param_count = (int)param_count;
        co->local_count = (int)local_count;
        co->outgoing_arg_slots = (int)outgoing;
        co->ncap = (ssize_t)capture_count;
        co->is_variadic = variadic ? 1 : 0;
    }

    for (size_t i = 0; i < unit_count; i++) {
        MenaiCodeObject *co = units[i];
        size_t child_count = child_counts[i];
        if (child_count == 0) {
            continue;
        }

        co->children = (MenaiCodeObject **)art_calloc(vs, child_count, sizeof(MenaiCodeObject *));
        if (co->children == NULL) {
            art_fail(error, "out of memory");
            goto fail;
        }

        for (size_t j = 0; j < child_count; j++) {
            uint64_t child = child_lists[i][j];
            if (child >= unit_count) {
                art_fail(error, "unit %zu names child %llu, table holds %zu",
                         i, (unsigned long long)child, unit_count);
                goto fail;
            }

            co->children[j] = units[child];
            menai_code_object_retain(units[child]);
            co->nchildren = (ssize_t)j + 1;
        }
    }

    if ((flags & 0x0001u) != 0) {
        for (size_t i = 0; i < unit_count; i++) {
            MenaiCodeObject *co = units[i];

            co->name = art_dup_string(&r);
            if (co->name == NULL) {
                goto fail;
            }

            co->source_file = art_dup_string(&r);
            if (co->source_file == NULL) {
                goto fail;
            }

            uint64_t source_line;
            if (art_u64(&r, &source_line) < 0) {
                goto fail;
            }

            co->source_line = (int)source_line;

            if (co->param_count > 0) {
                co->param_names = (char **)art_calloc(vs, (size_t)co->param_count, sizeof(char *));
                if (co->param_names == NULL) {
                    art_fail(error, "out of memory");
                    goto fail;
                }

                for (int j = 0; j < co->param_count; j++) {
                    char *name = art_dup_string(&r);
                    if (name == NULL) {
                        goto fail;
                    }

                    co->param_names[j] = name;
                    co->nparam_names = (ssize_t)j + 1;
                }
            }

            if (co->ncap > 0) {
                co->capture_names = (char **)art_calloc(vs, (size_t)co->ncap, sizeof(char *));
                if (co->capture_names == NULL) {
                    art_fail(error, "out of memory");
                    goto fail;
                }

                for (ssize_t j = 0; j < co->ncap; j++) {
                    char *name = art_dup_string(&r);
                    if (name == NULL) {
                        goto fail;
                    }

                    co->capture_names[j] = name;
                    co->ncapture_names = j + 1;
                }
            }
        }
    }

    for (size_t i = 0; i < unit_count; i++) {
        MenaiCodeObject *co = units[i];
        size_t constant_count;
        if (art_count(&r, 1, &constant_count) < 0) {
            goto fail;
        }

        if (constant_count > 0) {
            co->constants = (MenaiValue **)art_calloc(vs, constant_count, sizeof(MenaiValue *));
            if (co->constants == NULL) {
                art_fail(error, "out of memory");
                goto fail;
            }
        }

        for (size_t j = 0; j < constant_count; j++) {
            MenaiValue *value = art_read_value(vs, &r, units, unit_count, 0);
            if (value == NULL) {
                goto fail;
            }

            co->constants[j] = value;
            co->nconst = (ssize_t)j + 1;
        }
    }

    if (r.pos != r.length) {
        art_fail(error, "%zu bytes remain after the last code object", r.length - r.pos);
        goto fail;
    }

    {
        int *seen = (int *)art_calloc(vs, unit_count, sizeof(int));
        if (seen == NULL) {
            art_fail(error, "out of memory");
            goto fail;
        }

        size_t next = 0;
        int next_instr = 0;
        int walk_status = art_walk_order(units[0], units, unit_count, &next, &next_instr, seen, &r);
        menai_vm_mem_free(vs, seen);
        if (walk_status < 0) {
            goto fail;
        }

        if (next != unit_count) {
            art_fail(error, "artefact holds %zu units but %zu are reachable from the root",
                     unit_count, next);
            goto fail;
        }
    }

    for (size_t i = 0; i < unit_count; i++) {
        menai_vm_mem_free(vs, child_lists[i]);
    }

    menai_vm_mem_free(vs, child_lists);
    menai_vm_mem_free(vs, child_counts);

    MenaiCodeObject *root = units[0];
    units[0] = NULL;
    for (size_t i = 1; i < unit_count; i++) {
        menai_code_object_release(vs, units[i]);
    }

    menai_vm_mem_free(vs, units);

    if (out != NULL) {
        *out = root;
    } else {
        menai_code_object_release(vs, root);
    }

    return 0;

fail:
    for (size_t i = 0; i < built_units; i++) {
        if (units[i] != NULL) {
            menai_code_object_release(vs, units[i]);
        }
    }

    for (size_t i = 0; i < unit_count; i++) {
        menai_vm_mem_free(vs, child_lists[i]);
    }

    menai_vm_mem_free(vs, child_lists);
    menai_vm_mem_free(vs, child_counts);
    menai_vm_mem_free(vs, units);
    return -1;
}

typedef struct {
    MenaiCodeObject **items;
    size_t count;
    size_t capacity;
} CodeList;

static int
code_list_add(MenaiVMState *vs, CodeList *list, MenaiCodeObject *co, MenaiArtifactError *error)
{
    if (list->count == list->capacity) {
        size_t capacity = list->capacity ? list->capacity * 2 : 64;
        MenaiCodeObject **grown = (MenaiCodeObject **)menai_vm_mem_resize(vs, list->items, capacity * sizeof(MenaiCodeObject *));
        if (grown == NULL) {
            return art_fail(error, "out of memory");
        }

        list->items = grown;
        list->capacity = capacity;
    }

    list->items[list->count++] = co;
    return 0;
}

static int
code_list_walk(MenaiVMState *vs, CodeList *list, MenaiCodeObject *co, int depth, MenaiArtifactError *error)
{
    if (depth > ART_MAX_CHILD_DEPTH) {
        return art_fail(error, "code objects nest too deeply");
    }

    if (code_list_add(vs, list, co, error) < 0) {
        return -1;
    }

    for (ssize_t i = 0; i < co->nchildren; i++) {
        if (code_list_walk(vs, list, co->children[i], depth + 1, error) < 0) {
            return -1;
        }
    }

    return 0;
}

static ssize_t
code_list_index(const CodeList *list, const MenaiCodeObject *co)
{
    for (size_t i = 0; i < list->count; i++) {
        if (list->items[i] == co) {
            return (ssize_t)i;
        }
    }

    return -1;
}

static int
buf_menai_string(ArtifactBuf *buf, MenaiString *s, MenaiArtifactError *error)
{
    size_t bytes = 0;
    for (ssize_t i = 0; i < s->length; i++) {
        uint32_t cp = s->data[i];
        bytes += cp < 0x80 ? 1 : cp < 0x800 ? 2 : cp < 0x10000 ? 3 : 4;
    }

    if (buf_u64(buf, (uint64_t)bytes, error) < 0) {
        return -1;
    }

    if (buf_reserve(buf, bytes, error) < 0) {
        return -1;
    }

    uint8_t *at = buf->data + buf->length;
    for (ssize_t i = 0; i < s->length; i++) {
        uint32_t cp = s->data[i];
        if (cp < 0x80) {
            *at++ = (uint8_t)cp;
        } else if (cp < 0x800) {
            *at++ = (uint8_t)(0xC0 | (cp >> 6));
            *at++ = (uint8_t)(0x80 | (cp & 0x3F));
        } else if (cp < 0x10000) {
            *at++ = (uint8_t)(0xE0 | (cp >> 12));
            *at++ = (uint8_t)(0x80 | ((cp >> 6) & 0x3F));
            *at++ = (uint8_t)(0x80 | (cp & 0x3F));
        } else {
            *at++ = (uint8_t)(0xF0 | (cp >> 18));
            *at++ = (uint8_t)(0x80 | ((cp >> 12) & 0x3F));
            *at++ = (uint8_t)(0x80 | ((cp >> 6) & 0x3F));
            *at++ = (uint8_t)(0x80 | (cp & 0x3F));
        }
    }

    buf->length += bytes;
    return 0;
}

static int
buf_cstring(ArtifactBuf *buf, const char *s, MenaiArtifactError *error)
{
    size_t n = s ? menai_strlen(s) : 0;
    if (buf_u64(buf, (uint64_t)n, error) < 0) {
        return -1;
    }

    return buf_raw(buf, s ? s : "", n, error);
}

static int
encode_value(MenaiVMState *vs, const CodeList *units, MenaiValue *value, ArtifactBuf *buf,
             int depth, MenaiArtifactError *error)
{
    (void)vs;

    if (depth > ART_MAX_VALUE_DEPTH) {
        return art_fail(error, "constant nests too deeply to encode");
    }

    if (IS_MENAI_NONE(value)) {
        return buf_u8(buf, 0, error);
    }

    if (IS_MENAI_BOOLEAN(value)) {
        if (buf_u8(buf, 1, error) < 0) {
            return -1;
        }

        return buf_u8(buf, menai_is_true(value) ? 1 : 0, error);
    }

    if (IS_MENAI_INTEGER(value)) {
        if (buf_u8(buf, 2, error) < 0) {
            return -1;
        }

        if (menai_integer_is_inline(value)) {
            int64_t n = menai_inline_integer_value(value);
            if (n == 0) {
                return buf_u8(buf, 0, error) | buf_u32(buf, 0, error);
            }

            if (buf_u8(buf, n > 0 ? 1 : 2, error) < 0) {
                return -1;
            }

            uint64_t mag = n > 0 ? (uint64_t)n : (uint64_t)(-(n + 1)) + 1;
            uint32_t low = (uint32_t)(mag & 0xFFFFFFFFu);
            uint32_t high = (uint32_t)(mag >> 32);
            if (high == 0) {
                if (buf_u32(buf, 1, error) < 0) {
                    return -1;
                }

                return buf_u32(buf, low, error);
            }

            if (buf_u32(buf, 2, error) < 0) {
                return -1;
            }

            if (buf_u32(buf, low, error) < 0) {
                return -1;
            }

            return buf_u32(buf, high, error);
        }

        MenaiInteger *boxed = (MenaiInteger *)value;
        uint8_t sign = boxed->big.sign > 0 ? 1 : (boxed->big.sign < 0 ? 2 : 0);
        if (buf_u8(buf, sign, error) < 0) {
            return -1;
        }

        if (buf_u32(buf, (uint32_t)boxed->big.length, error) < 0) {
            return -1;
        }

        for (ssize_t i = 0; i < boxed->big.length; i++) {
            if (buf_u32(buf, boxed->big.digits[i], error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_FLOAT(value)) {
        if (buf_u8(buf, 3, error) < 0) {
            return -1;
        }

        double d = menai_float_value(value);
        uint64_t bits;
        memcpy(&bits, &d, sizeof bits);
        if (d != d) {
            bits = 0x7FF8000000000000ULL;
        }

        return buf_u64(buf, bits, error);
    }

    if (IS_MENAI_STRING(value)) {
        if (buf_u8(buf, 4, error) < 0) {
            return -1;
        }

        return buf_menai_string(buf, (MenaiString *)value, error);
    }

    if (IS_MENAI_SYMBOL(value)) {
        if (buf_u8(buf, 5, error) < 0) {
            return -1;
        }

        return buf_menai_string(buf, ((MenaiSymbol *)value)->name, error);
    }

    if (IS_MENAI_BYTES(value)) {
        MenaiBytes *b = (MenaiBytes *)value;
        if (buf_u8(buf, 6, error) < 0) {
            return -1;
        }

        if (buf_u64(buf, (uint64_t)b->length, error) < 0) {
            return -1;
        }

        return buf_raw(buf, b->data, (size_t)b->length, error);
    }

    if (IS_MENAI_LIST(value)) {
        MenaiList *l = (MenaiList *)value;
        if (buf_u8(buf, 7, error) < 0) {
            return -1;
        }

        if (buf_u64(buf, (uint64_t)l->length, error) < 0) {
            return -1;
        }

        for (MenaiList *cell = l; cell != NULL && cell->length > 0; cell = cell->tail) {
            if (encode_value(vs, units, cell->head, buf, depth + 1, error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_VECTOR(value)) {
        MenaiVector *v = (MenaiVector *)value;
        if (buf_u8(buf, 8, error) < 0) {
            return -1;
        }

        if (buf_u64(buf, (uint64_t)v->length, error) < 0) {
            return -1;
        }

        for (ssize_t i = 0; i < v->length; i++) {
            if (encode_value(vs, units, v->data[i], buf, depth + 1, error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_DICT(value)) {
        MenaiDict *d = (MenaiDict *)value;
        if (buf_u8(buf, 9, error) < 0) {
            return -1;
        }

        if (buf_u64(buf, (uint64_t)d->length, error) < 0) {
            return -1;
        }

        for (ssize_t i = 0; i < d->length; i++) {
            if (encode_value(vs, units, d->elements[i]->key, buf, depth + 1, error) < 0) {
                return -1;
            }

            if (encode_value(vs, units, d->elements[i]->value, buf, depth + 1, error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_SET(value)) {
        MenaiSet *s = (MenaiSet *)value;
        if (buf_u8(buf, 10, error) < 0) {
            return -1;
        }

        ArtifactBuf *members = (ArtifactBuf *)art_calloc(vs, (size_t)(s->length > 0 ? s->length : 1), sizeof(ArtifactBuf));

        for (ssize_t i = 0; i < s->length; i++) {
            members[i].vs = vs;
        }
        if (members == NULL) {
            return art_fail(error, "out of memory");
        }

        for (ssize_t i = 0; i < s->length; i++) {
            if (encode_value(vs, units, s->elements[i]->value, &members[i], depth + 1, error) < 0) {
                for (ssize_t j = 0; j <= i; j++) {
                    menai_vm_mem_free(vs, members[j].data);
                }

                menai_vm_mem_free(vs, members);
                return -1;
            }
        }

        for (ssize_t i = 1; i < s->length; i++) {
            for (ssize_t j = i; j > 0; j--) {
                ArtifactBuf left = members[j - 1];
                ArtifactBuf right = members[j];
                size_t common = left.length < right.length ? left.length : right.length;
                int cmp = common ? memcmp(left.data, right.data, common) : 0;
                if (cmp == 0) {
                    cmp = left.length < right.length ? -1 : (left.length > right.length ? 1 : 0);
                }

                if (cmp <= 0) {
                    break;
                }

                members[j - 1] = right;
                members[j] = left;
            }
        }

        int status = buf_u64(buf, (uint64_t)s->length, error);
        for (ssize_t i = 0; i < s->length && status == 0; i++) {
            status = buf_raw(buf, members[i].data, members[i].length, error);
        }

        for (ssize_t i = 0; i < s->length; i++) {
            menai_vm_mem_free(vs, members[i].data);
        }

        menai_vm_mem_free(vs, members);
        return status;
    }

    if (IS_MENAI_STRUCTTYPE(value)) {
        MenaiStructType *st = (MenaiStructType *)value;
        if (buf_u8(buf, 11, error) < 0 || buf_u32(buf, (uint32_t)st->tag, error) < 0 ||
                buf_menai_string(buf, st->name, error) < 0 ||
                buf_u64(buf, (uint64_t)st->nfields, error) < 0) {
            return -1;
        }

        for (int i = 0; i < st->nfields; i++) {
            if (buf_menai_string(buf, st->fields[i].name, error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_ENUMTYPE(value)) {
        MenaiEnumType *et = (MenaiEnumType *)value;
        if (buf_u8(buf, 12, error) < 0 || buf_u32(buf, (uint32_t)et->tag, error) < 0 ||
                buf_menai_string(buf, et->name, error) < 0 ||
                buf_u64(buf, (uint64_t)et->nvariants, error) < 0) {
            return -1;
        }

        for (int i = 0; i < et->nvariants; i++) {
            if (buf_menai_string(buf, et->variants[i].name, error) < 0) {
                return -1;
            }
        }

        return 0;
    }

    if (IS_MENAI_FUNCTION(value)) {
        MenaiFunction *f = (MenaiFunction *)value;
        ssize_t index = code_list_index(units, f->bytecode);
        if (index < 0) {
            return art_fail(error, "a function constant names a code object that is not in the table");
        }

        if (buf_u8(buf, 13, error) < 0) {
            return -1;
        }

        return buf_u64(buf, (uint64_t)index, error);
    }

    return art_fail(error, "a value of type %u cannot be encoded as a constant",
                    menai_is_immediate(value) ? 0u : menai_get_pool_header(value)->ob_type);
}

int
menai_artifact_encode(MenaiVMState *vs, MenaiCodeObject *code, uint8_t **out, size_t *out_length,
                      int diagnostics, MenaiArtifactError *error)
{
    CodeList units = { NULL, 0, 0 };
    ArtifactBuf buf = { NULL, 0, 0, vs };

    if (out != NULL) {
        *out = NULL;
    }

    if (out_length != NULL) {
        *out_length = 0;
    }

    if (code_list_walk(vs, &units, code, 0, error) < 0) {
        menai_vm_mem_free(vs, units.items);
        return -1;
    }

    int status = 0;

    status |= buf_raw(&buf, "MNAR", 4, error);
    status |= buf_u16(&buf, MENAI_ARTIFACT_FORMAT_VERSION, error);
    status |= buf_u16(&buf, diagnostics ? 1 : 0, error);
    status |= buf_u16(&buf, MENAI_ARTIFACT_LANGUAGE_VERSION, error);
    status |= buf_u16(&buf, (uint16_t)MENAI_OPCODE_COUNT, error);
    status |= buf_u32(&buf, menai_artifact_opcode_digest(vs), error);

    static const uint8_t compiler_digest[16] = {
        0x6d, 0x65, 0x6e, 0x61, 0x69, 0x2f, 0x63, 0x2f, 0x31, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
    };
    status |= buf_raw(&buf, compiler_digest, sizeof compiler_digest, error);
    status |= buf_u64(&buf, (uint64_t)units.count, error);

    for (size_t i = 0; i < units.count && status == 0; i++) {
        MenaiCodeObject *co = units.items[i];
        status |= buf_u64(&buf, (uint64_t)co->code_len, error);
        for (int j = 0; j < co->code_len && status == 0; j++) {
            status |= buf_u64(&buf, co->instrs[j], error);
        }

        status |= buf_u64(&buf, (uint64_t)co->njt, error);
        for (int j = 0; j < co->njt && status == 0; j++) {
            MenaiJumpTable *table = &co->jump_tables[j];
            status |= buf_i64(&buf, (int64_t)table->min, error);
            status |= buf_i64(&buf, (int64_t)table->default_target, error);
            status |= buf_u64(&buf, (uint64_t)table->count, error);
            for (int k = 0; k < table->count && status == 0; k++) {
                status |= buf_i64(&buf, (int64_t)table->targets[k], error);
            }
        }

        status |= buf_u64(&buf, (uint64_t)co->nchildren, error);
        for (ssize_t j = 0; j < co->nchildren && status == 0; j++) {
            ssize_t index = code_list_index(&units, co->children[j]);
            if (index < 0) {
                status = art_fail(error, "a child code object is not in the table");
                break;
            }

            status |= buf_u64(&buf, (uint64_t)index, error);
        }

        status |= buf_u64(&buf, (uint64_t)co->param_count, error);
        status |= buf_u64(&buf, (uint64_t)co->local_count, error);
        status |= buf_u64(&buf, (uint64_t)co->outgoing_arg_slots, error);
        status |= buf_u64(&buf, (uint64_t)co->ncap, error);
        status |= buf_u8(&buf, co->is_variadic ? 1 : 0, error);
    }

    if (diagnostics && status == 0) {
        for (size_t i = 0; i < units.count && status == 0; i++) {
            MenaiCodeObject *co = units.items[i];
            status |= buf_cstring(&buf, co->name, error);
            status |= buf_cstring(&buf, co->source_file, error);
            status |= buf_u64(&buf, (uint64_t)(co->source_line < 0 ? 0 : co->source_line), error);
            for (int j = 0; j < co->param_count && status == 0; j++) {
                const char *name = j < co->nparam_names ? co->param_names[j] : "";
                status |= buf_cstring(&buf, name, error);
            }

            for (ssize_t j = 0; j < co->ncap && status == 0; j++) {
                const char *name = j < co->ncapture_names ? co->capture_names[j] : "";
                status |= buf_cstring(&buf, name, error);
            }
        }
    }

    for (size_t i = 0; i < units.count && status == 0; i++) {
        MenaiCodeObject *co = units.items[i];
        status |= buf_u64(&buf, (uint64_t)co->nconst, error);
        for (ssize_t j = 0; j < co->nconst && status == 0; j++) {
            status = encode_value(vs, &units, co->constants[j], &buf, 0, error);
        }
    }

    menai_vm_mem_free(vs, units.items);

    if (status != 0) {
        menai_vm_mem_free(vs, buf.data);
        return -1;
    }

    if (out != NULL) {
        *out = buf.data;
    } else {
        menai_vm_mem_free(vs, buf.data);
    }

    if (out_length != NULL) {
        *out_length = buf.length;
    }

    return 0;
}
