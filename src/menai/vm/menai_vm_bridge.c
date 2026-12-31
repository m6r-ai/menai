/*
 * menai_vm_bridge.c — Python boundary layer for all Menai runtime value types.
 */
#define _POSIX_C_SOURCE 200809L
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <time.h>
#endif

#include "menai_vm_c.h"
#include "menai_vm_artifact.h"

/*
 * Portable monotonic timer returning elapsed nanoseconds.
 */
static uint64_t
perf_counter_ns(void)
{
#if defined(_WIN32)
    static LARGE_INTEGER freq = {0};
    LARGE_INTEGER counter;
    if (freq.QuadPart == 0) {
        QueryPerformanceFrequency(&freq);
    }
    QueryPerformanceCounter(&counter);
    return (uint64_t)((counter.QuadPart * 1000000000ULL) / freq.QuadPart);
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
#endif
}

/*
 * ConversionContext — maps a Python CodeObject to the native MenaiCodeObject
 * built for it during a single top-level conversion.
 *
 * A compiled program is a tree of CodeObjects in which a function constant
 * holds a reference to a CodeObject that is also a child of some parent.  The
 * VM executes functions reached through those constants, so without this map
 * the bridge would build a separate native code object for every function
 * constant — giving one logical function several native instances.  The
 * instruction tracer keys counts by the ordinal stamped on a native code
 * object, so duplicate instances would each be stamped from a fresh counter
 * and all counts would collapse onto ordinal 0.
 *
 * The map makes the executed tree and the walked tree the same object graph:
 * one native code object per logical CodeObject, stamped once.  Entries are
 * borrowed pointers valid only for the duration of the conversion.
 */
typedef struct {
    PyObject **py_codes;
    MenaiCodeObject **native_codes;
    size_t count;
    size_t capacity;
} ConversionContext;

/*
 * conversion_context_record — record that py_code converted to native.
 *
 * Grows the arrays by doubling.  Returns 0 on success, -1 on allocation
 * failure with a Python exception set.
 */
static int
conversion_context_record(ConversionContext *ctx, PyObject *py_code, MenaiCodeObject *native)
{
    if (ctx->count == ctx->capacity) {
        size_t new_capacity = ctx->capacity == 0 ? 64 : ctx->capacity * 2;
        PyObject **new_py = (PyObject **)realloc(ctx->py_codes, new_capacity * sizeof(PyObject *));
        if (!new_py) {
            PyErr_NoMemory();
            return -1;
        }

        ctx->py_codes = new_py;

        MenaiCodeObject **new_native = (MenaiCodeObject **)realloc(
            ctx->native_codes, new_capacity * sizeof(MenaiCodeObject *));
        if (!new_native) {
            PyErr_NoMemory();
            return -1;
        }

        ctx->native_codes = new_native;
        ctx->capacity = new_capacity;
    }

    ctx->py_codes[ctx->count] = py_code;
    ctx->native_codes[ctx->count] = native;
    ctx->count++;
    return 0;
}

/*
 * conversion_context_lookup — find the native code object for a Python one.
 *
 * Compares by identity: the same Python CodeObject always maps to the same
 * native code object.  Returns NULL when py_code was not converted in this
 * context.
 */
static MenaiCodeObject *
conversion_context_lookup(ConversionContext *ctx, PyObject *py_code)
{
    for (size_t i = 0; i < ctx->count; i++) {
        if (ctx->py_codes[i] == py_code) {
            return ctx->native_codes[i];
        }
    }

    return NULL;
}

/*
 * conversion_context_final — release the context's arrays.
 */
static void
conversion_context_final(ConversionContext *ctx)
{
    free(ctx->py_codes);
    free(ctx->native_codes);
    ctx->py_codes = NULL;
    ctx->native_codes = NULL;
    ctx->count = 0;
    ctx->capacity = 0;
}

static MenaiValue *slow_value_to_menai_value(MenaiVMState *vs, PyObject *src, ConversionContext *ctx);
static PyObject *menai_value_to_slow_value(MenaiVMState *vs, MenaiValue *val);
static void bridge_raise_validation_error(const MenaiValidationError *err);

/*
 * Module-level state fetched at init
 */
static PyObject *_VMRuntimeError_type = NULL;

/*
 * ValidationError and ValidationErrorType from menai.vm.menai_vm_errors.
 * Fetched once during bridge init for raising validation errors from C.
 */
static PyObject *_ValidationError_type = NULL;
static PyObject *_ValidationErrorType_enum = NULL;

/*
 * Slow-world type objects — fetched once at module init.
 * Used by slow_value_to_menai_value to identify slow objects by type.
 * Will be removed in Phase 2 when the compiler emits fast types directly.
 */
static PyTypeObject *Slow_NoneType = NULL;
static PyTypeObject *Slow_BooleanType = NULL;
static PyTypeObject *Slow_IntegerType = NULL;
static PyTypeObject *Slow_FloatType = NULL;
static PyTypeObject *Slow_StringType = NULL;
static PyTypeObject *Slow_SymbolType = NULL;
static PyTypeObject *Slow_ListType = NULL;
static PyTypeObject *Slow_DictType = NULL;
static PyTypeObject *Slow_SetType = NULL;
static PyTypeObject *Slow_FunctionType = NULL;
static PyTypeObject *Slow_CodeObjectType = NULL;
static PyObject *Slow_ArrayType = NULL;
static PyTypeObject *Slow_StructTypeType = NULL;
static PyTypeObject *Slow_StructType = NULL;
static PyTypeObject *Slow_BytesType = NULL;
static PyTypeObject *Slow_VectorType = NULL;
static PyTypeObject *Slow_EnumTypeType = NULL;
static PyTypeObject *Slow_EnumType = NULL;

/*
 * Conversion helpers — Python boundary only.
 * These are the sole Menai <-> Python conversion functions for types that
 * have both a native representation and a Python representation.
 */
static MenaiString *
alloc_menai_string_from_pyunicode(MenaiVMState *vs, PyObject *pystr)
{
    ssize_t nbytes;
    const char *utf8 = PyUnicode_AsUTF8AndSize(pystr, &nbytes);
    if (!utf8) {
        return NULL;
    }

    return alloc_menai_string_from_utf8(vs, utf8, nbytes);
}

static PyObject *
alloc_pyunicode_from_menai_string(MenaiVMState *vs, MenaiString *s)
{
    ssize_t nbytes;
    char *utf8 = alloc_utf8_from_menai_string(vs, s, &nbytes);
    if (!utf8) {
        return NULL;
    }

    PyObject *result = PyUnicode_FromStringAndSize(utf8, nbytes);
    menai_vm_mem_free(vs, utf8);
    return result;
}
/*
 * _read_int — read a named integer attribute from a Python object.
 */
static int
_read_int(PyObject *obj, const char *attr, int *out)
{
    PyObject *v = PyObject_GetAttrString(obj, attr);
    if (!v) {
        return -1;
    }

    long val = PyLong_AsLong(v);
    Py_DECREF(v);
    if (val == -1 && PyErr_Occurred()) {
        return -1;
    }

    *out = (int)val;
    return 0;
}

/*
 * _read_bool — read a named boolean attribute from a Python object.
 */
static int
_read_bool(PyObject *obj, const char *attr, int *out)
{
    PyObject *v = PyObject_GetAttrString(obj, attr);
    if (!v) {
        return -1;
    }

    int r = PyObject_IsTrue(v);
    Py_DECREF(v);
    if (r < 0) {
        return -1;
    }

    *out = r;
    return 0;
}

static char *
bridge_strdup(MenaiVMState *vs, const char *s)
{
    size_t n = strlen(s) + 1;
    char *copy = (char *)menai_vm_mem_alloc(vs, n);
    if (copy != NULL) {
        memcpy(copy, s, n);
    }

    return copy;
}

static void *
bridge_calloc(MenaiVMState *vs, size_t count, size_t size)
{
    void *block = menai_vm_mem_alloc(vs, count * size);
    if (block != NULL) {
        memset(block, 0, count * size);
    }

    return block;
}

/*
 * menai_code_object_from_python_rec — recursive worker for the conversion.
 *
 * Assigns each code object a code ordinal and an instruction base in the
 * canonical walk order defined by menai_render.menai_render_walk: depth-first,
 * parent before children, children in list order.  *next_code is the next code
 * ordinal and *next_instr is the next global instruction ordinal; both advance
 * as the tree is visited.  The parent's ordinal and base are assigned before
 * recursing into children, which is what makes this pre-order.
 */
static MenaiCodeObject *
menai_code_object_from_python_rec(MenaiVMState *vs, PyObject *py_code, int *next_code, int *next_instr, ConversionContext *ctx)
{
    MenaiCodeObject *co = (MenaiCodeObject *)menai_vm_mem_alloc(vs, sizeof(MenaiCodeObject));
    if (!co) {
        PyErr_NoMemory();
        return NULL;
    }

    memset(co, 0, sizeof(MenaiCodeObject));

    co->ob_refcnt = 1;
    MENAI_SET_MAGIC(co);

    co->code_ordinal = *next_code;
    co->instr_base = *next_instr;
    *next_code += 1;

    /*
     * Record this code object before recursing, so that a function constant
     * referring to it (directly or through a sibling) resolves to this same
     * native instance.
     */
    if (conversion_context_record(ctx, py_code, co) < 0) {
        goto fail;
    }

    /* Scalar fields */
    if (_read_int(py_code, "param_count", &co->param_count) < 0) {
        goto fail;
    }

    if (_read_int(py_code, "local_count", &co->local_count) < 0) {
        goto fail;
    }

    if (_read_int(py_code, "outgoing_arg_slots", &co->outgoing_arg_slots) < 0) {
        goto fail;
    }

    if (_read_bool(py_code, "is_variadic", &co->is_variadic) < 0) {
        goto fail;
    }

    /* name — optional, used only for error messages */
    PyObject *py_name = PyObject_GetAttrString(py_code, "name");
    if (py_name) {
        if (py_name != Py_None) {
            const char *s = PyUnicode_AsUTF8(py_name);
            if (s) {
                co->name = bridge_strdup(vs, s);
            }
        }

        Py_DECREF(py_name);
    } else {
        PyErr_Clear();
    }

    /* source_line — optional, used for error backtraces */
    if (_read_int(py_code, "source_line", &co->source_line) < 0) {
        goto fail;
    }

    /* source_file — optional, used for error backtraces */
    PyObject *py_source_file = PyObject_GetAttrString(py_code, "source_file");
    if (py_source_file) {
        if (py_source_file != Py_None) {
            const char *sf = PyUnicode_AsUTF8(py_source_file);
            if (sf) {
                co->source_file = bridge_strdup(vs, sf);
            }
        }

        Py_DECREF(py_source_file);
    } else {
        PyErr_Clear();
    }

    /* ncap — length of free_vars sequence */
    PyObject *fv = PyObject_GetAttrString(py_code, "free_vars");
    if (!fv) {
        goto fail;
    }

    PyObject *fv_seq = PySequence_Fast(fv, "free_vars must be a sequence");
    Py_DECREF(fv);
    if (!fv_seq) {
        goto fail;
    }

    co->ncap = PySequence_Fast_GET_SIZE(fv_seq);
    if (co->ncap > 0) {
        co->capture_names = (char **)bridge_calloc(vs, (size_t)co->ncap, sizeof(char *));
        if (!co->capture_names) {
            Py_DECREF(fv_seq);
            PyErr_NoMemory();
            goto fail;
        }

        for (ssize_t i = 0; i < co->ncap; i++) {
            const char *s = PyUnicode_AsUTF8(PySequence_Fast_GET_ITEM(fv_seq, i));
            if (!s) {
                Py_DECREF(fv_seq);
                goto fail;
            }

            co->capture_names[i] = bridge_strdup(vs, s);
            if (!co->capture_names[i]) {
                Py_DECREF(fv_seq);
                PyErr_NoMemory();
                goto fail;
            }

            co->ncapture_names = i + 1;
        }
    }

    Py_DECREF(fv_seq);

    /* param_names — strdup each parameter name string */
    PyObject *py_param_names = PyObject_GetAttrString(py_code, "param_names");
    if (!py_param_names) {
        goto fail;
    }

    PyObject *param_names_seq = PySequence_Fast(py_param_names, "param_names must be a sequence");
    Py_DECREF(py_param_names);
    if (!param_names_seq) {
        goto fail;
    }

    co->nparam_names = PySequence_Fast_GET_SIZE(param_names_seq);
    if (co->nparam_names > 0) {
        co->param_names = (char **)bridge_calloc(vs, (size_t)co->nparam_names, sizeof(char *));
        if (!co->param_names) {
            Py_DECREF(param_names_seq);
            PyErr_NoMemory();
            goto fail;
        }

        for (ssize_t i = 0; i < co->nparam_names; i++) {
            const char *s = PyUnicode_AsUTF8(PySequence_Fast_GET_ITEM(param_names_seq, i));
            if (!s) {
                Py_DECREF(param_names_seq);
                goto fail;
            }

            co->param_names[i] = bridge_strdup(vs, s);
            if (!co->param_names[i]) {
                Py_DECREF(param_names_seq);
                PyErr_NoMemory();
                goto fail;
            }
        }
    }

    Py_DECREF(param_names_seq);

    /* instructions — copy the packed array.array buffer */
    PyObject *instrs_obj = PyObject_GetAttrString(py_code, "instructions");
    if (!instrs_obj) {
        goto fail;
    }

    Py_buffer view;
    if (PyObject_GetBuffer(instrs_obj, &view, PyBUF_SIMPLE) < 0) {
        Py_DECREF(instrs_obj);
        goto fail;
    }

    co->code_len = (int)(view.len / sizeof(uint64_t));
    if (co->code_len > 0) {
        co->instrs = (uint64_t *)menai_vm_mem_alloc(vs, (size_t)view.len);
        if (!co->instrs) {
            PyBuffer_Release(&view);
            Py_DECREF(instrs_obj);
            PyErr_NoMemory();
            goto fail;
        }

        memcpy(co->instrs, view.buf, view.len);
    }

    PyBuffer_Release(&view);
    Py_DECREF(instrs_obj);

    /*
     * Advance the global instruction ordinal past this code object's own
     * instructions.  This happens before recursing into children, so a child's
     * base follows its parent's instructions — matching the Python walk.
     */
    *next_instr += co->code_len;

    /*
     * children — recurse first so that when we convert constants that are
     * functions, their children already exist and can be referenced.
     */
    PyObject *py_children = PyObject_GetAttrString(py_code, "code_objects");
    if (!py_children) {
        goto fail;
    }

    PyObject *children_seq = PySequence_Fast(py_children, "code_objects must be a sequence");
    Py_DECREF(py_children);
    if (!children_seq) {
        goto fail;
    }

    Py_ssize_t nchildren = PySequence_Fast_GET_SIZE(children_seq);
    if (nchildren > 0) {
        co->children = (MenaiCodeObject **)bridge_calloc(
            vs, (size_t)nchildren, sizeof(MenaiCodeObject *));
        if (!co->children) {
            Py_DECREF(children_seq);
            PyErr_NoMemory();
            goto fail;
        }

        /*
         * Publish each child only once it has been converted: the fail path
         * finalises this partially built code object, and the finaliser
         * releases exactly co->nchildren of them.
         */
        for (ssize_t i = 0; i < nchildren; i++) {
            co->children[i] = menai_code_object_from_python_rec(vs, PySequence_Fast_GET_ITEM(children_seq, i), next_code, next_instr, ctx);
            if (!co->children[i]) {
                Py_DECREF(children_seq);
                goto fail;
            }

            co->nchildren = i + 1;
        }
    }

    Py_DECREF(children_seq);

    /*
     * constants — convert each slow Python value to a fast MenaiValue *.
     */
    PyObject *py_constants = PyObject_GetAttrString(py_code, "constants");
    if (!py_constants) {
        goto fail;
    }

    PyObject *constants_seq = PySequence_Fast(py_constants, "constants must be a sequence");
    Py_DECREF(py_constants);
    if (!constants_seq) {
        goto fail;
    }

    Py_ssize_t nconst = PySequence_Fast_GET_SIZE(constants_seq);
    if (nconst > 0) {
        co->constants = (MenaiValue **)bridge_calloc(
            vs, (size_t)nconst, sizeof(MenaiValue *));
        if (!co->constants) {
            Py_DECREF(constants_seq);
            PyErr_NoMemory();
            goto fail;
        }

        /*
         * As for children: a constant is published only once it has been
         * converted, so a failure part way through leaves a code object the
         * finaliser can release safely.
         */
        for (ssize_t i = 0; i < nconst; i++) {
            PyObject *orig = PySequence_Fast_GET_ITEM(constants_seq, i);
            MenaiValue *fast = slow_value_to_menai_value(vs, orig, ctx);
            if (!fast) {
                Py_DECREF(constants_seq);
                goto fail;
            }

            co->constants[i] = fast;
            co->nconst = i + 1;
        }
    }

    Py_DECREF(constants_seq);

    /* jump_tables — sequence of (min, default_target, targets) for SWITCH_INTEGER */
    PyObject *py_jt = PyObject_GetAttrString(py_code, "jump_tables");
    if (!py_jt) {
        PyErr_Clear();
        return co;
    }

    PyObject *jt_seq = NULL;
    if (py_jt != Py_None) {
        jt_seq = PySequence_Fast(py_jt, "jump_tables must be a sequence");
        if (!jt_seq) {
            Py_DECREF(py_jt);
            goto fail;
        }
    }

    if (jt_seq && PySequence_Fast_GET_SIZE(jt_seq) > 0) {
        co->njt = (int)PySequence_Fast_GET_SIZE(jt_seq);
        co->jump_tables = (MenaiJumpTable *)bridge_calloc(
            vs, (size_t)co->njt, sizeof(MenaiJumpTable));
        if (!co->jump_tables) {
            Py_DECREF(jt_seq);
            Py_DECREF(py_jt);
            PyErr_NoMemory();
            goto fail;
        }

        for (int i = 0; i < co->njt; i++) {
            PyObject *entry = PySequence_Fast_GET_ITEM(jt_seq, i);
            if (!PyTuple_Check(entry) || PyTuple_GET_SIZE(entry) != 3) {
                Py_DECREF(jt_seq);
                Py_DECREF(py_jt);
                PyErr_SetString(PyExc_TypeError, "jump_tables entries must be 3-tuples");
                goto fail;
            }

            long long t_min = PyLong_AsLongLong(PyTuple_GET_ITEM(entry, 0));
            long t_default = PyLong_AsLong(PyTuple_GET_ITEM(entry, 1));
            PyObject *targets = PyTuple_GET_ITEM(entry, 2);
            if (PyErr_Occurred() || !PySequence_Check(targets)) {
                Py_DECREF(jt_seq);
                Py_DECREF(py_jt);
                if (!PyErr_Occurred()) {
                    PyErr_SetString(PyExc_TypeError, "jump table targets must be a sequence");
                }
                goto fail;
            }

            Py_ssize_t count = PySequence_Size(targets);
            co->jump_tables[i].min = t_min;
            co->jump_tables[i].default_target = (int)t_default;
            co->jump_tables[i].count = (int)count;
            co->jump_tables[i].targets = (int *)menai_vm_mem_alloc(
                vs, (size_t)count * sizeof(int));
            if (!co->jump_tables[i].targets) {
                Py_DECREF(jt_seq);
                Py_DECREF(py_jt);
                PyErr_NoMemory();
                goto fail;
            }

            for (Py_ssize_t j = 0; j < count; j++) {
                PyObject *t = PySequence_GetItem(targets, j);
                if (!t) {
                    Py_DECREF(jt_seq);
                    Py_DECREF(py_jt);
                    goto fail;
                }

                long v = PyLong_AsLong(t);
                Py_DECREF(t);
                if (PyErr_Occurred()) {
                    Py_DECREF(jt_seq);
                    Py_DECREF(py_jt);
                    goto fail;
                }

                co->jump_tables[i].targets[j] = (int)v;
            }
        }
    }

    Py_XDECREF(jt_seq);
    Py_DECREF(py_jt);

    return co;

fail:
    /*
     * co may be only partly built, so every count it carries must describe the
     * entries that were actually published: the finaliser releases all of them.
     */
    menai_code_object_release(vs, co);
    return NULL;
}

/*
 * menai_code_object_from_python — build a MenaiCodeObject tree from a Python
 * CodeObject.  All constants are converted to fast MenaiValues.  Returns a
 * new reference (ob_refcnt == 1), or NULL on error with a Python exception set.
 *
 * Assigns trace ordinals to every code object and instruction in the tree, in
 * the canonical walk order.  The ordinals are stable across conversions of the
 * same Python tree, which is what makes them usable as trace keys.
 */
static MenaiCodeObject *
menai_code_object_from_python(MenaiVMState *vs, PyObject *py_code)
{
    int next_code = 0;
    int next_instr = 0;
    ConversionContext ctx = {0};

    MenaiCodeObject *co = menai_code_object_from_python_rec(
        vs, py_code, &next_code, &next_instr, &ctx);

    conversion_context_final(&ctx);
    return co;
}

/*
 * slow_value_to_menai_value — convert one slow menai_value.py object to a fast
 * MenaiValue *.
 *
 * Returns a new reference, or NULL on error with a Python exception set.
 * src must be a slow menai_value.py object; passing a fast C value is a
 * programming error and will abort.
 */
static inline MenaiValue *
slow_none_to_fast(MenaiVMState *vs, PyObject *src)
{
    return menai_vm_value_none(vs);
}

static inline MenaiValue *
slow_boolean_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *bv = PyObject_GetAttrString(src, "value");
    if (!bv) {
        return NULL;
    }

    int b = PyObject_IsTrue(bv);
    Py_DECREF(bv);
    if (b < 0) {
        return NULL;
    }

    return menai_vm_value_boolean_new(vs, b);
}

static inline MenaiValue *
slow_integer_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *v = PyObject_GetAttrString(src, "value");
    if (!v) {
        return NULL;
    }

    if (!PyLong_Check(v)) {
        Py_DECREF(v);
        PyErr_SetString(PyExc_TypeError, "MenaiInteger requires an int");
        return NULL;
    }

    int overflow = 0;
    long long lv = PyLong_AsLongLongAndOverflow(v, &overflow);
    if (!overflow) {
        if (lv == -1 && PyErr_Occurred()) {
            Py_DECREF(v);
            return NULL;
        }

        Py_DECREF(v);
        return menai_vm_value_integer_new(vs, (int64_t)lv);
    }

    /*
     * A magnitude beyond int64 crosses as its decimal digits: the public
     * interface builds an integer from text in any of the four bases, and
     * narrows it to the inline form where it fits.
     */
    PyObject *text = PyObject_Str(v);
    Py_DECREF(v);
    if (text == NULL) {
        return NULL;
    }

    Py_ssize_t n = 0;
    const char *digits = PyUnicode_AsUTF8AndSize(text, &n);
    MenaiValue *result = digits != NULL
        ? menai_vm_value_integer_from_text(vs, digits, (size_t)n, 10)
        : NULL;
    Py_DECREF(text);
    return result;
}

static inline MenaiValue *
slow_float_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *v = PyObject_GetAttrString(src, "value");
    if (!v) {
        return NULL;
    }

    double d = PyFloat_AsDouble(v);
    Py_DECREF(v);
    if (d == -1.0 && PyErr_Occurred()) {
        return NULL;
    }

    return menai_vm_value_float_new(vs, d);
}

static inline MenaiValue *
slow_string_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *v = PyObject_GetAttrString(src, "value");
    if (!v) {
        return NULL;
    }

    Py_ssize_t n = 0;
    const char *utf8 = PyUnicode_AsUTF8AndSize(v, &n);
    MenaiValue *result = utf8 != NULL
        ? menai_vm_value_string_new(vs, utf8, (size_t)n)
        : NULL;
    Py_DECREF(v);
    return result;
}

static inline MenaiValue *
slow_bytes_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *v = PyObject_GetAttrString(src, "value");
    if (!v) {
        return NULL;
    }

    Py_ssize_t n;
    char *buf;
    if (PyBytes_AsStringAndSize(v, &buf, &n) < 0) {
        Py_DECREF(v);
        return NULL;
    }

    MenaiValue *result = menai_vm_value_bytes_new(vs, (const uint8_t *)buf, (size_t)n);
    Py_DECREF(v);
    return result;
}

/*
 * slow_sequence_to_fast_array — convert a list's or tuple's elements into an
 * array of new references, which the caller lends to a constructor and then
 * releases with slow_array_release.  Returns NULL with nothing allocated for an
 * empty sequence, and NULL with a Python exception set when a conversion fails.
 */
static MenaiValue **
slow_sequence_to_fast_array(MenaiVMState *vs, PyObject *elems, ConversionContext *ctx, size_t *out_n)
{
    if (!PyList_Check(elems) && !PyTuple_Check(elems)) {
        PyErr_SetString(PyExc_TypeError, "expected a list or tuple of values");
        return NULL;
    }

    Py_ssize_t n = PySequence_Fast_GET_SIZE(elems);
    *out_n = (size_t)n;
    if (n == 0) {
        return NULL;
    }

    MenaiValue **items = (MenaiValue **)menai_pool_alloc(vs, (size_t)n * sizeof(MenaiValue *));
    if (items == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    memset(items, 0, (size_t)n * sizeof(MenaiValue *));
    for (Py_ssize_t i = 0; i < n; i++) {
        items[i] = slow_value_to_menai_value(vs, PySequence_Fast_GET_ITEM(elems, i), ctx);
        if (items[i] == NULL) {
            for (Py_ssize_t j = 0; j < i; j++) {
                menai_value_release(vs, items[j]);
            }

            menai_pool_free(vs, items);
            return NULL;
        }
    }

    return items;
}

static void
slow_array_release(MenaiVMState *vs, MenaiValue **items, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        menai_value_release(vs, items[i]);
    }

    if (items != NULL) {
        menai_pool_free(vs, items);
    }
}

static inline MenaiValue *
slow_vector_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *elems = PyObject_GetAttrString(src, "elements");
    if (!elems) {
        return NULL;
    }

    size_t n = 0;
    MenaiValue **items = slow_sequence_to_fast_array(vs, elems, ctx, &n);
    Py_DECREF(elems);
    if (n > 0 && items == NULL) {
        return NULL;
    }

    MenaiValue *result = menai_vm_value_vector_new(vs, (const MenaiValue *const *)items, n);
    slow_array_release(vs, items, n);
    return result;
}

static inline MenaiValue *
slow_symbol_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *n = PyObject_GetAttrString(src, "name");
    if (!n) {
        return NULL;
    }

    Py_ssize_t length = 0;
    const char *utf8 = PyUnicode_AsUTF8AndSize(n, &length);
    MenaiValue *result = utf8 != NULL
        ? menai_vm_value_symbol_new(vs, utf8, (size_t)length)
        : NULL;
    Py_DECREF(n);
    return result;
}

static inline MenaiValue *
slow_list_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *elems = PyObject_GetAttrString(src, "elements");
    if (!elems) {
        return NULL;
    }

    size_t n = 0;
    MenaiValue **items = slow_sequence_to_fast_array(vs, elems, ctx, &n);
    Py_DECREF(elems);
    if (n > 0 && items == NULL) {
        return NULL;
    }

    MenaiValue *result = menai_vm_value_list_new(vs, (const MenaiValue *const *)items, n);
    slow_array_release(vs, items, n);
    return result;
}

static inline MenaiValue *
slow_dict_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *pairs = PyObject_GetAttrString(src, "pairs");
    if (!pairs) {
        return NULL;
    }

    Py_ssize_t n = PyTuple_GET_SIZE(pairs);
    if (n == 0) {
        Py_DECREF(pairs);
        return menai_vm_value_dict_new(vs, NULL, NULL, 0);
    }

    MenaiValue **keys = (MenaiValue **)menai_pool_alloc(vs, (size_t)n * sizeof(MenaiValue *));
    MenaiValue **values = (MenaiValue **)menai_pool_alloc(vs, (size_t)n * sizeof(MenaiValue *));
    if (keys == NULL || values == NULL) {
        if (keys != NULL) {
            menai_pool_free(vs, keys);
        }

        if (values != NULL) {
            menai_pool_free(vs, values);
        }

        Py_DECREF(pairs);
        PyErr_NoMemory();
        return NULL;
    }

    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *pair = PyTuple_GET_ITEM(pairs, i);
        keys[i] = slow_value_to_menai_value(vs, PyTuple_GET_ITEM(pair, 0), ctx);
        values[i] = keys[i] != NULL
            ? slow_value_to_menai_value(vs, PyTuple_GET_ITEM(pair, 1), ctx)
            : NULL;
        if (keys[i] == NULL || values[i] == NULL) {
            for (Py_ssize_t j = 0; j < i; j++) {
                menai_value_release(vs, keys[j]);
                menai_value_release(vs, values[j]);
            }

            if (keys[i] != NULL) {
                menai_value_release(vs, keys[i]);
            }

            menai_pool_free(vs, keys);
            menai_pool_free(vs, values);
            Py_DECREF(pairs);
            return NULL;
        }
    }

    Py_DECREF(pairs);

    MenaiValue *result = menai_vm_value_dict_new(vs, (const MenaiValue *const *)keys,
                                                 (const MenaiValue *const *)values, (size_t)n);
    if (result == NULL && menai_vm_error_code(vs) == MENAI_ERR_UNHASHABLE_KEY) {
        PyErr_SetString(PyExc_TypeError, "unhashable dict key");
    }

    for (Py_ssize_t i = 0; i < n; i++) {
        menai_value_release(vs, keys[i]);
        menai_value_release(vs, values[i]);
    }

    menai_pool_free(vs, keys);
    menai_pool_free(vs, values);
    return result;
}

static inline MenaiValue *
slow_set_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *elems = PyObject_GetAttrString(src, "elements");
    if (!elems) {
        return NULL;
    }

    size_t n = 0;
    MenaiValue **items = slow_sequence_to_fast_array(vs, elems, ctx, &n);
    Py_DECREF(elems);
    if (n > 0 && items == NULL) {
        return NULL;
    }

    MenaiValue *result = menai_vm_value_set_new(vs, (const MenaiValue *const *)items, n);
    if (result == NULL && menai_vm_error_code(vs) == MENAI_ERR_UNHASHABLE_KEY) {
        PyErr_SetString(PyExc_TypeError, "unhashable set element");
    }

    slow_array_release(vs, items, n);
    return result;
}

/*
 * slow_names_array — UTF-8 pointers for a tuple of Python strings, for the type
 * constructors, which copy the names they are given.
 *
 * Returns NULL for an empty tuple and NULL with an exception set on failure.
 * The pointers are borrowed from the Python strings, so the caller keeps the
 * tuple alive until the constructor has run.
 */
static const char **
slow_names_array(PyObject *names, size_t *out_n)
{
    Py_ssize_t n = PyTuple_GET_SIZE(names);
    *out_n = (size_t)n;
    if (n == 0) {
        return NULL;
    }

    const char **array = (const char **)PyMem_Malloc((size_t)n * sizeof(const char *));
    if (array == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    for (Py_ssize_t i = 0; i < n; i++) {
        array[i] = PyUnicode_AsUTF8(PyTuple_GET_ITEM(names, i));
        if (array[i] == NULL) {
            PyMem_Free(array);
            return NULL;
        }
    }

    return array;
}

static void
slow_names_array_release(const char **names)
{
    PyMem_Free(names);
}

static inline MenaiValue *
slow_structtype_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *name = PyObject_GetAttrString(src, "name");
    if (!name) {
        return NULL;
    }

    const char *name_utf8 = PyUnicode_AsUTF8(name);

    PyObject *tag = PyObject_GetAttrString(src, "tag");
    if (!tag || !name_utf8) {
        Py_XDECREF(tag);
        Py_DECREF(name);
        return NULL;
    }

    int tag_val = (int)PyLong_AsLong(tag);
    Py_DECREF(tag);
    if (PyErr_Occurred()) {
        Py_DECREF(name);
        return NULL;
    }

    PyObject *fn = PyObject_GetAttrString(src, "field_names");
    if (!fn) {
        Py_DECREF(name);
        return NULL;
    }

    PyObject *fn_tup = PySequence_Tuple(fn);
    Py_DECREF(fn);
    if (!fn_tup) {
        Py_DECREF(name);
        return NULL;
    }

    size_t nfields = 0;
    const char **field_names_arr = slow_names_array(fn_tup, &nfields);
    MenaiValue *result = field_names_arr != NULL || nfields == 0
        ? menai_vm_value_structtype_new(vs, name_utf8, tag_val, field_names_arr, nfields)
        : NULL;
    slow_names_array_release(field_names_arr);
    Py_DECREF(fn_tup);
    Py_DECREF(name);
    return result;
}

static inline MenaiValue *
slow_struct_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *st = PyObject_GetAttrString(src, "struct_type");
    if (!st) {
        return NULL;
    }

    MenaiStructType *fast_st = (MenaiStructType *)slow_value_to_menai_value(vs, st, ctx);
    Py_DECREF(st);
    if (!fast_st) {
        return NULL;
    }

    PyObject *fields = PyObject_GetAttrString(src, "fields");
    if (!fields) {
        menai_value_release(vs, (MenaiValue *)fast_st);
        return NULL;
    }

    size_t n = 0;
    MenaiValue **fast_arr = slow_sequence_to_fast_array(vs, fields, ctx, &n);
    Py_DECREF(fields);
    if (n > 0 && fast_arr == NULL) {
        menai_value_release(vs, (MenaiValue *)fast_st);
        return NULL;
    }

    MenaiValue *result = menai_vm_value_struct_new(vs, (MenaiValue *)fast_st,
                                                    (const MenaiValue *const *)fast_arr, n);
    slow_array_release(vs, fast_arr, n);
    menai_value_release(vs, (MenaiValue *)fast_st);
    return result;
}

static inline MenaiValue *
slow_enumtype_to_fast(MenaiVMState *vs, PyObject *src)
{
    PyObject *name = PyObject_GetAttrString(src, "name");
    if (!name) {
        return NULL;
    }

    const char *name_utf8 = PyUnicode_AsUTF8(name);

    PyObject *tag = PyObject_GetAttrString(src, "tag");
    if (!tag || !name_utf8) {
        Py_XDECREF(tag);
        Py_DECREF(name);
        return NULL;
    }

    long tag_val = PyLong_AsLong(tag);
    Py_DECREF(tag);
    if (tag_val == -1 && PyErr_Occurred()) {
        Py_DECREF(name);
        return NULL;
    }

    PyObject *vn_tup = PyObject_GetAttrString(src, "variant_names");
    if (!vn_tup) {
        Py_DECREF(name);
        return NULL;
    }

    size_t nvariants = 0;
    const char **variant_names_arr = slow_names_array(vn_tup, &nvariants);
    MenaiValue *result = variant_names_arr != NULL || nvariants == 0
        ? menai_vm_value_enumtype_new(vs, name_utf8, (int)tag_val, variant_names_arr, nvariants)
        : NULL;
    slow_names_array_release(variant_names_arr);
    Py_DECREF(vn_tup);
    Py_DECREF(name);
    return result;
}

static inline MenaiValue *
slow_enum_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *et = PyObject_GetAttrString(src, "enum_type");
    if (!et) {
        return NULL;
    }

    MenaiValue *fast_et = slow_value_to_menai_value(vs, et, ctx);
    if (!fast_et) {
        Py_DECREF(et);
        return NULL;
    }

    PyObject *vi = PyObject_GetAttrString(src, "variant_index");
    PyObject *names = vi != NULL ? PyObject_GetAttrString(et, "variant_names") : NULL;
    Py_DECREF(et);
    if (vi == NULL || names == NULL) {
        Py_XDECREF(vi);
        Py_XDECREF(names);
        menai_value_release(vs, fast_et);
        return NULL;
    }

    long variant_index = PyLong_AsLong(vi);
    Py_DECREF(vi);
    if ((variant_index == -1 && PyErr_Occurred())
        || variant_index < 0 || variant_index >= PyTuple_GET_SIZE(names)) {
        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_ValueError, "enum variant index out of range");
        }

        Py_DECREF(names);
        menai_value_release(vs, fast_et);
        return NULL;
    }

    /*
     * The interface names a variant rather than indexing it, so the name is
     * read from the enum type's own list of variant names.
     */
    const char *variant = PyUnicode_AsUTF8(PyTuple_GET_ITEM(names, variant_index));
    MenaiValue *result = variant != NULL
        ? menai_vm_value_enum_new(vs, fast_et, variant, strlen(variant))
        : NULL;
    Py_DECREF(names);
    menai_value_release(vs, fast_et);
    return result;
}

static inline MenaiValue *
slow_function_to_fast(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyObject *bc = PyObject_GetAttrString(src, "bytecode");
    if (!bc) {
        return NULL;
    }

    /*
     * A function's bytecode is also a child of some parent code object, so it
     * has normally already been converted in this context.  Reuse that native
     * code object rather than building a second instance for the same logical
     * function: the trace ordinals are stamped per native code object, and a
     * duplicate would be stamped from a fresh counter.
     *
     * When there is no context entry (a function value converted outside a
     * code-tree conversion, e.g. an injected value), fall back to converting
     * the bytecode as its own tree.
     */
    MenaiCodeObject *co = ctx ? conversion_context_lookup(ctx, bc) : NULL;
    if (co) {
        menai_code_object_retain(co);
        Py_DECREF(bc);

    } else {
        co = menai_code_object_from_python(vs, bc);
        Py_DECREF(bc);
        if (!co) {
            return NULL;
        }
    }

    PyObject *cap = PyObject_GetAttrString(src, "captured_values");
    if (!cap) {
        menai_code_object_release(vs, co);
        return NULL;
    }

    size_t ncap = 0;
    MenaiValue **captures = slow_sequence_to_fast_array(vs, cap, ctx, &ncap);
    Py_DECREF(cap);
    if (ncap > 0 && captures == NULL) {
        menai_code_object_release(vs, co);
        return NULL;
    }

    MenaiValue *result = menai_vm_value_function_new(vs, co,
                                                      (const MenaiValue *const *)captures, ncap);
    slow_array_release(vs, captures, ncap);
    menai_code_object_release(vs, co);
    return result;
}

static MenaiValue *
slow_value_to_menai_value_dispatch(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    PyTypeObject *t = Py_TYPE(src);

    if (t == Slow_NoneType) {
        return slow_none_to_fast(vs, src);
    }

    if (t == Slow_BooleanType) {
        return slow_boolean_to_fast(vs, src);
    }

    if (t == Slow_IntegerType) {
        return slow_integer_to_fast(vs, src);
    }

    if (t == Slow_FloatType) {
        return slow_float_to_fast(vs, src);
    }

    if (t == Slow_StringType) {
        return slow_string_to_fast(vs, src);
    }

    if (t == Slow_BytesType) {
        return slow_bytes_to_fast(vs, src);
    }

    if (t == Slow_VectorType) {
        return slow_vector_to_fast(vs, src, ctx);
    }

    if (t == Slow_SymbolType) {
        return slow_symbol_to_fast(vs, src);
    }

    if (t == Slow_ListType) {
        return slow_list_to_fast(vs, src, ctx);
    }

    if (t == Slow_DictType) {
        return slow_dict_to_fast(vs, src, ctx);
    }

    if (t == Slow_SetType) {
        return slow_set_to_fast(vs, src, ctx);
    }

    if (t == Slow_StructTypeType) {
        return slow_structtype_to_fast(vs, src);
    }

    if (t == Slow_StructType) {
        return slow_struct_to_fast(vs, src, ctx);
    }

    if (t == Slow_EnumTypeType) {
        return slow_enumtype_to_fast(vs, src);
    }

    if (t == Slow_EnumType) {
        return slow_enum_to_fast(vs, src, ctx);
    }

    if (t == Slow_FunctionType) {
        return slow_function_to_fast(vs, src, ctx);
    }

    PyErr_Format(PyExc_TypeError, "slow_value_to_menai_value: unexpected type %R", (PyObject *)t);
    return NULL;
}

/*
 * slow_value_to_menai_value — convert one slow value, guaranteeing that a NULL
 * return carries a Python exception.
 *
 * The conversion helpers build fast values with the VM's allocators, which
 * refuse an allocation that would take the state past its byte budget and
 * return NULL without setting a Python exception.  Each helper propagates that
 * NULL unchanged, so the exception is raised once here, at the single point
 * every conversion passes through.  Without it the NULL reaches the caller of
 * `execute`, which returns NULL with no exception set and CPython reports a
 * bare SystemError that names neither the budget nor the stage.
 */
static MenaiValue *
slow_value_to_menai_value(MenaiVMState *vs, PyObject *src, ConversionContext *ctx)
{
    MenaiValue *result = slow_value_to_menai_value_dispatch(vs, src, ctx);

    if (result == NULL && !PyErr_Occurred()) {
        /*
         * The allocator answers NULL both for a refused budget request and for
         * a failed malloc, and does not say which, so report the accounting
         * that would explain either.
         */
        PyErr_Format(
            PyExc_MemoryError,
            "value conversion ran out of memory (%zu of %zu budgeted bytes in use)",
            vs->_bytes_in_use, vs->_byte_budget);
    }

    return result;
}
/*
 * menai_value_to_slow_value — convert a fast MenaiValue * to its equivalent
 * slow menai_value.py Python object.
 *
 * This is the inverse of slow_value_to_menai_value.  It is used at the C VM
 * execute boundary to ensure all values returned to Python callers are proper
 * Python objects with the full MenaiValue interface (to_python, describe, etc.).
 *
 * Returns a new reference, or NULL on error with a Python exception set.
 */
static inline PyObject *
fast_none_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    return PyObject_CallNoArgs((PyObject *)Slow_NoneType);
}

static inline PyObject *
fast_boolean_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    int b = menai_vm_value_boolean(val);
    return PyObject_CallOneArg((PyObject *)Slow_BooleanType, b > 0 ? Py_True : Py_False);
}

static inline PyObject *
fast_integer_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    int64_t small = 0;
    PyObject *py_int;

    if (menai_vm_value_integer(val, &small) == 0) {
        py_int = PyLong_FromLongLong((long long)small);

    } else {
        /*
         * An integer that does not fit int64 crosses as its decimal digits:
         * the public interface reaches the magnitude through the VM's own
         * bignum conversion rather than through its limbs.
         */
        char *text = menai_vm_value_integer_text(vs, val);
        if (text == NULL) {
            PyErr_NoMemory();
            return NULL;
        }

        py_int = PyLong_FromString(text, NULL, 10);
        menai_vm_free(vs, text);
    }

    if (!py_int) {
        return NULL;
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_IntegerType, py_int);
    Py_DECREF(py_int);
    return result;
}

static inline PyObject *
fast_float_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    double number = 0.0;
    if (menai_vm_value_float(val, &number) < 0) {
        PyErr_SetString(PyExc_TypeError, "menai_value_to_slow_value: not a float");
        return NULL;
    }

    PyObject *py_float = PyFloat_FromDouble(number);
    if (!py_float) {
        return NULL;
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_FloatType, py_float);
    Py_DECREF(py_float);
    return result;
}

static inline PyObject *
fast_string_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t length = 0;
    char *utf8 = menai_vm_value_text(vs, val, &length);
    if (!utf8) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_str = PyUnicode_FromStringAndSize(utf8, (Py_ssize_t)length);
    menai_vm_free(vs, utf8);
    if (!py_str) {
        return NULL;
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_StringType, py_str);
    Py_DECREF(py_str);
    return result;
}

static inline PyObject *
fast_bytes_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    const uint8_t *data = NULL;
    size_t length = 0;
    if (menai_vm_value_bytes(val, &data, &length) < 0) {
        PyErr_SetString(PyExc_TypeError, "menai_value_to_slow_value: not bytes");
        return NULL;
    }

    PyObject *py_bytes = PyBytes_FromStringAndSize((const char *)data, (Py_ssize_t)length);
    if (!py_bytes) {
        return NULL;
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_BytesType, py_bytes);
    Py_DECREF(py_bytes);
    return result;
}

static inline PyObject *
fast_vector_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t n = menai_vm_value_length(val);
    PyObject *py_tuple = PyTuple_New((Py_ssize_t)n);
    if (!py_tuple) {
        return NULL;
    }

    for (size_t i = 0; i < n; i++) {
        PyObject *elem = menai_value_to_slow_value(vs, menai_vm_value_element(val, i));
        if (!elem) {
            Py_DECREF(py_tuple);
            return NULL;
        }

        PyTuple_SET_ITEM(py_tuple, (Py_ssize_t)i, elem);
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_VectorType, py_tuple);
    Py_DECREF(py_tuple);
    return result;
}

static inline PyObject *
fast_symbol_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t length = 0;
    char *utf8 = menai_vm_value_text(vs, val, &length);
    if (!utf8) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_str = PyUnicode_FromStringAndSize(utf8, (Py_ssize_t)length);
    menai_vm_free(vs, utf8);
    if (!py_str) {
        return NULL;
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_SymbolType, py_str);
    Py_DECREF(py_str);
    return result;
}

static inline PyObject *
fast_list_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t n = menai_vm_value_length(val);
    PyObject *py_tuple = PyTuple_New((Py_ssize_t)n);
    if (!py_tuple) {
        return NULL;
    }

    MenaiValue *cell = val;
    for (size_t i = 0; i < n; i++) {
        PyObject *elem = menai_value_to_slow_value(vs, menai_vm_value_list_head(cell));
        if (!elem) {
            Py_DECREF(py_tuple);
            return NULL;
        }

        PyTuple_SET_ITEM(py_tuple, (Py_ssize_t)i, elem);
        cell = menai_vm_value_list_tail(cell);
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_ListType, py_tuple);
    Py_DECREF(py_tuple);
    return result;
}

static inline PyObject *
fast_dict_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t n = menai_vm_value_length(val);
    PyObject *py_pairs = PyTuple_New((Py_ssize_t)n);
    if (!py_pairs) {
        return NULL;
    }

    for (size_t i = 0; i < n; i++) {
        PyObject *slow_key = menai_value_to_slow_value(vs, menai_vm_value_element(val, i));
        if (!slow_key) {
            Py_DECREF(py_pairs);
            return NULL;
        }

        PyObject *slow_val = menai_value_to_slow_value(vs, menai_vm_value_map_value(val, i));
        if (!slow_val) {
            Py_DECREF(slow_key);
            Py_DECREF(py_pairs);
            return NULL;
        }

        PyObject *pair = PyTuple_Pack(2, slow_key, slow_val);
        Py_DECREF(slow_key);
        Py_DECREF(slow_val);
        if (!pair) {
            Py_DECREF(py_pairs);
            return NULL;
        }

        PyTuple_SET_ITEM(py_pairs, (Py_ssize_t)i, pair);
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_DictType, py_pairs);
    Py_DECREF(py_pairs);
    return result;
}

static inline PyObject *
fast_set_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    size_t n = menai_vm_value_length(val);
    PyObject *py_tuple = PyTuple_New((Py_ssize_t)n);
    if (!py_tuple) {
        return NULL;
    }

    for (size_t i = 0; i < n; i++) {
        PyObject *elem = menai_value_to_slow_value(vs, menai_vm_value_element(val, i));
        if (!elem) {
            Py_DECREF(py_tuple);
            return NULL;
        }

        PyTuple_SET_ITEM(py_tuple, (Py_ssize_t)i, elem);
    }

    PyObject *result = PyObject_CallOneArg((PyObject *)Slow_SetType, py_tuple);
    Py_DECREF(py_tuple);
    return result;
}

static inline PyObject *
fast_structtype_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    char *name = menai_vm_value_type_name(vs, val);
    if (!name) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_name = PyUnicode_FromString(name);
    menai_vm_free(vs, name);
    if (!py_name) {
        return NULL;
    }

    PyObject *py_tag = PyLong_FromLong((long)menai_vm_value_type_tag(val));
    if (!py_tag) {
        Py_DECREF(py_name);
        return NULL;
    }

    size_t nfields = menai_vm_value_length(val);
    PyObject *py_fields = PyTuple_New((Py_ssize_t)nfields);
    if (!py_fields) {
        Py_DECREF(py_name);
        Py_DECREF(py_tag);
        return NULL;
    }

    for (size_t i = 0; i < nfields; i++) {
        char *field = menai_vm_value_type_member_name(vs, val, i);
        if (!field) {
            Py_DECREF(py_name);
            Py_DECREF(py_tag);
            Py_DECREF(py_fields);
            PyErr_NoMemory();
            return NULL;
        }

        PyObject *fname = PyUnicode_FromString(field);
        menai_vm_free(vs, field);
        if (!fname) {
            Py_DECREF(py_name);
            Py_DECREF(py_tag);
            Py_DECREF(py_fields);
            return NULL;
        }

        PyTuple_SET_ITEM(py_fields, (Py_ssize_t)i, fname);
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_StructTypeType, py_name, py_tag, py_fields, NULL);
    Py_DECREF(py_name);
    Py_DECREF(py_tag);
    Py_DECREF(py_fields);
    return result;
}

static inline PyObject *
fast_struct_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    PyObject *slow_st = menai_value_to_slow_value(vs, menai_vm_value_struct_type(vs, val));
    if (!slow_st) {
        return NULL;
    }

    size_t nfields = menai_vm_value_length(val);
    PyObject *py_fields = PyTuple_New((Py_ssize_t)nfields);
    if (!py_fields) {
        Py_DECREF(slow_st);
        return NULL;
    }

    for (size_t i = 0; i < nfields; i++) {
        PyObject *fval = menai_value_to_slow_value(vs, menai_vm_value_element(val, i));
        if (!fval) {
            Py_DECREF(slow_st);
            Py_DECREF(py_fields);
            return NULL;
        }

        PyTuple_SET_ITEM(py_fields, (Py_ssize_t)i, fval);
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_StructType, slow_st, py_fields, NULL);
    Py_DECREF(slow_st);
    Py_DECREF(py_fields);
    return result;
}

static inline PyObject *
fast_enumtype_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    char *name = menai_vm_value_type_name(vs, val);
    if (!name) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_name = PyUnicode_FromString(name);
    menai_vm_free(vs, name);
    if (!py_name) {
        return NULL;
    }

    PyObject *py_tag = PyLong_FromLong((long)menai_vm_value_type_tag(val));
    if (!py_tag) {
        Py_DECREF(py_name);
        return NULL;
    }

    size_t nvariants = menai_vm_value_length(val);
    PyObject *py_variants = PyTuple_New((Py_ssize_t)nvariants);
    if (!py_variants) {
        Py_DECREF(py_name);
        Py_DECREF(py_tag);
        return NULL;
    }

    for (size_t i = 0; i < nvariants; i++) {
        char *variant = menai_vm_value_type_member_name(vs, val, i);
        if (!variant) {
            Py_DECREF(py_name);
            Py_DECREF(py_tag);
            Py_DECREF(py_variants);
            PyErr_NoMemory();
            return NULL;
        }

        PyObject *vname = PyUnicode_FromString(variant);
        menai_vm_free(vs, variant);
        if (!vname) {
            Py_DECREF(py_name);
            Py_DECREF(py_tag);
            Py_DECREF(py_variants);
            return NULL;
        }

        PyTuple_SET_ITEM(py_variants, (Py_ssize_t)i, vname);
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_EnumTypeType, py_name, py_tag, py_variants, NULL);
    Py_DECREF(py_name);
    Py_DECREF(py_tag);
    Py_DECREF(py_variants);
    return result;
}

static inline PyObject *
fast_enum_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    PyObject *slow_et = menai_value_to_slow_value(vs, menai_vm_value_enum_type(vs, val));
    if (!slow_et) {
        return NULL;
    }

    PyObject *py_index = PyLong_FromLong((long)menai_vm_value_enum_variant(val));
    if (!py_index) {
        Py_DECREF(slow_et);
        return NULL;
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_EnumType, slow_et, py_index, NULL);
    Py_DECREF(slow_et);
    Py_DECREF(py_index);
    return result;
}

static inline PyObject *
fast_function_to_slow(MenaiVMState *vs, MenaiValue *val)
{
    MenaiCodeObject *co = menai_vm_value_function_code(vs, val);
    if (co == NULL) {
        PyErr_SetString(PyExc_TypeError, "menai_value_to_slow_value: not a function");
        return NULL;
    }

    size_t nparams = menai_vm_code_param_count(co);
    PyObject *py_params = PyTuple_New((Py_ssize_t)nparams);
    if (!py_params) {
        return NULL;
    }

    for (size_t i = 0; i < nparams; i++) {
        char *param = menai_vm_code_param_name(vs, co, i);
        PyObject *p = param != NULL
            ? PyUnicode_FromString(param)
            : (Py_INCREF(Py_None), Py_None);
        menai_vm_free(vs, param);
        if (!p) {
            Py_DECREF(py_params);
            return NULL;
        }

        PyTuple_SET_ITEM(py_params, (Py_ssize_t)i, p);
    }

    char *name = menai_vm_code_name(vs, co);
    PyObject *py_name = name != NULL ? PyUnicode_FromString(name) : (Py_INCREF(Py_None), Py_None);
    menai_vm_free(vs, name);
    if (!py_name) {
        Py_DECREF(py_params);
        return NULL;
    }

    PyObject *py_caps = PyList_New(0);
    if (!py_caps) {
        Py_DECREF(py_params);
        Py_DECREF(py_name);
        return NULL;
    }

    PyObject *py_variadic = menai_vm_code_is_variadic(co) ? Py_True : Py_False;
    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_FunctionType,
        py_params,
        py_name,
        Py_None,
        py_caps,
        py_variadic,
        NULL);
    Py_DECREF(py_params);
    Py_DECREF(py_name);
    Py_DECREF(py_caps);
    return result;
}

static PyObject *
menai_value_to_slow_value(MenaiVMState *vs, MenaiValue *val)
{
    switch (menai_vm_value_kind(val)) {
    case MENAI_KIND_NONE:
        return fast_none_to_slow(vs, val);

    case MENAI_KIND_BOOLEAN:
        return fast_boolean_to_slow(vs, val);

    case MENAI_KIND_INTEGER:
        return fast_integer_to_slow(vs, val);

    case MENAI_KIND_FLOAT:
        return fast_float_to_slow(vs, val);

    case MENAI_KIND_STRING:
        return fast_string_to_slow(vs, val);

    case MENAI_KIND_SYMBOL:
        return fast_symbol_to_slow(vs, val);

    case MENAI_KIND_BYTES:
        return fast_bytes_to_slow(vs, val);

    case MENAI_KIND_LIST:
        return fast_list_to_slow(vs, val);

    case MENAI_KIND_VECTOR:
        return fast_vector_to_slow(vs, val);

    case MENAI_KIND_DICT:
        return fast_dict_to_slow(vs, val);

    case MENAI_KIND_SET:
        return fast_set_to_slow(vs, val);

    case MENAI_KIND_STRUCT:
        return fast_struct_to_slow(vs, val);

    case MENAI_KIND_STRUCTTYPE:
        return fast_structtype_to_slow(vs, val);

    case MENAI_KIND_ENUM:
        return fast_enum_to_slow(vs, val);

    case MENAI_KIND_ENUMTYPE:
        return fast_enumtype_to_slow(vs, val);

    case MENAI_KIND_FUNCTION:
        return fast_function_to_slow(vs, val);
    }

    PyErr_SetString(PyExc_TypeError, "menai_value_to_slow_value: unknown value kind");
    return NULL;
}

/*
 * bridge_translate_error - package a MenaiVMError from the native VM
 * into a _MenaiVMRuntimeError sentinel exception.
 *
 * Must only be called when no Python exception is already set.
 *
 * The C VM sets a granular MENAI_ERR_* code at each error site and
 * fills a MenaiVMError struct with diagnostic context (opcode, ip,
 * call_depth).  This function packages all of that into a
 * _MenaiVMRuntimeError Python exception object.  The Python wrapper
 * (MenaiVM.execute) catches this sentinel and translates it into the
 * final user-facing exception using the error table in
 * menai_vm_errors.py.
 *
 * For MENAI_ERR_USER_ERROR and MENAI_ERR_UNDEFINED_VARIABLE, the relevant
 * value is carried in err->user_value (a retained MenaiValue *).  This
 * function converts it to a Python object and releases it after packaging.
 *
 * Everything the record holds is consumed here — the raised value, the callee
 * name, the backtrace strings, the register snapshots — and the slots they
 * came from are cleared, because the record is the state's and the next run
 * releases whatever is still in it (error_reset in menai_vm_c.c).  A slot
 * left set after its contents were freed here would be a double release.
 */
static void
bridge_translate_error(MenaiVMState *vs, MenaiVMError *err)
{
    /*
     * Construct _MenaiVMRuntimeError(code, opcode, ip, call_depth,
     * user_value, backtrace, frame_dump, expected_type, arity_expected,
     * arity_actual, arity_callee).
     */
    PyObject *py_user_val;
    PyObject *args;
    PyObject *exc;
    PyObject *py_frame_dump = NULL;

    /* Build backtrace as a list of (name, source_line, source_file) tuples. */
    PyObject *py_backtrace = PyList_New(0);
    if (!py_backtrace) {
        goto cleanup_bt_strings;
    }

    for (int i = 0; i < err->backtrace_count; i++) {
        PyObject *entry = PyTuple_New(3);
        if (!entry) {
            Py_DECREF(py_backtrace);
            goto cleanup_bt_strings;
        }

        PyTuple_SET_ITEM(entry, 0, err->backtrace_names[i]
            ? PyUnicode_FromString(err->backtrace_names[i])
            : (Py_INCREF(Py_None), Py_None));
        PyTuple_SET_ITEM(entry, 1, PyLong_FromLong(err->backtrace_lines[i]));
        PyTuple_SET_ITEM(entry, 2, err->backtrace_files[i]
            ? PyUnicode_FromString(err->backtrace_files[i])
            : (Py_INCREF(Py_None), Py_None));

        if (PyList_Append(py_backtrace, entry) < 0) {
            Py_DECREF(entry);
            Py_DECREF(py_backtrace);
            goto cleanup_bt_strings;
        }

        Py_DECREF(entry);
    }

    /*
     * Build the register dump as a list of (name, ip, [register values])
     * tuples, one per live frame (deepest first).  Each register value is
     * converted from its retained MenaiValue * and then released.
     */
    py_frame_dump = PyList_New(0);
    if (!py_frame_dump) {
        Py_DECREF(py_backtrace);
        goto cleanup_bt_strings;
    }

    for (int i = 0; i < err->frame_dump_count; i++) {
        const MenaiErrorFrameDump *dump = &err->frame_dump[i];
        PyObject *regs = PyList_New(dump->reg_count);
        if (!regs) {
            Py_DECREF(py_backtrace);
            Py_DECREF(py_frame_dump);
            goto cleanup_bt_strings;
        }

        for (int r = 0; r < dump->reg_count; r++) {
            PyObject *py_val = menai_value_to_slow_value(vs, dump->regs[r]);
            if (!py_val) {
                Py_DECREF(regs);
                Py_DECREF(py_backtrace);
                Py_DECREF(py_frame_dump);
                goto cleanup_bt_strings;
            }

            PyList_SET_ITEM(regs, r, py_val);
        }

        PyObject *entry = PyTuple_New(3);
        if (!entry) {
            Py_DECREF(regs);
            Py_DECREF(py_backtrace);
            Py_DECREF(py_frame_dump);
            goto cleanup_bt_strings;
        }

        PyTuple_SET_ITEM(entry, 0, dump->name
            ? PyUnicode_FromString(dump->name)
            : (Py_INCREF(Py_None), Py_None));
        PyTuple_SET_ITEM(entry, 1, PyLong_FromLong(dump->ip));
        PyTuple_SET_ITEM(entry, 2, regs);

        if (PyList_Append(py_frame_dump, entry) < 0) {
            Py_DECREF(entry);
            Py_DECREF(py_backtrace);
            Py_DECREF(py_frame_dump);
            goto cleanup_bt_strings;
        }

        Py_DECREF(entry);
    }

    if (err->user_value) {
        py_user_val = menai_value_to_slow_value(vs, err->user_value);
        menai_value_release(vs, err->user_value);
        err->user_value = NULL;
        if (!py_user_val) {
            Py_DECREF(py_backtrace);
            Py_DECREF(py_frame_dump);
            goto cleanup_bt_strings;
        }
    } else {
        py_user_val = Py_None;
        Py_INCREF(py_user_val);
    }

    args = Py_BuildValue("(iiiiNNNiiis)", err->code, err->opcode, err->ip, err->call_depth, py_user_val, py_backtrace, py_frame_dump, err->expected_type, err->arity_expected, err->arity_actual, err->arity_callee ? err->arity_callee : "");
    if (!args) {
        goto cleanup_bt_strings;
    }

    exc = PyObject_CallObject(_VMRuntimeError_type, args);
    Py_DECREF(args);
    if (!exc) {
        goto cleanup_bt_strings;
    }

    PyErr_SetObject((PyObject *)Py_TYPE(exc), exc);
    Py_DECREF(exc);

cleanup_bt_strings:
    /* Return the callee name the error struct owns to the state's allocator. */
    menai_vm_mem_free(vs, (char *)err->arity_callee);
    err->arity_callee = NULL;

    /* Return the backtrace strings the error struct owns. */
    for (int i = 0; i < err->backtrace_count; i++) {
        menai_vm_mem_free(vs, (char *)err->backtrace_names[i]);
        menai_vm_mem_free(vs, (char *)err->backtrace_files[i]);
    }

    err->backtrace_count = 0;

    /*
     * Release the retained register values and return the frame names the
     * error struct owns.
     */
    for (int i = 0; i < err->frame_dump_count; i++) {
        MenaiErrorFrameDump *dump = &err->frame_dump[i];
        if (dump->regs) {
            for (int r = 0; r < dump->reg_count; r++) {
                menai_value_release(vs, dump->regs[r]);
            }

            menai_pool_free(vs, dump->regs);
            dump->regs = NULL;
        }

        menai_vm_mem_free(vs, dump->name);
        dump->name = NULL;
    }

    err->frame_dump_count = 0;
}

/*
 * bridge_raise_validation_error — raise a Python ValidationError from a
 * MenaiValidationError struct produced by menai_validate.
 *
 * Maps the C MenaiValidationErrorType enum to the Python ValidationErrorType
 * enum, constructs a ValidationError dataclass instance, and sets it as the
 * current Python exception.  The record owns its message, so there is nothing
 * to free.
 *
 * Must only be called when no Python exception is already set.
 */
static void
bridge_raise_validation_error(const MenaiValidationError *err)
{
    if (!err || err->message[0] == '\0') {
        PyErr_SetString(PyExc_RuntimeError, "bytecode validation failed (no detail)");
        return;
    }

    /*
     * Map C error type enum to Python ValidationErrorType enum value.
     * The C enum (MenaiValidationErrorType) and Python enum (ValidationErrorType)
     * have the same ordering.
     */
    static const char *const err_type_names[] = {
        "INVALID_JUMP_TARGET",
        "INDEX_OUT_OF_BOUNDS",
        "MISSING_RETURN",
        "INVALID_OPCODE",
        "INVALID_VARIABLE_ACCESS",
        "UNINITIALIZED_VARIABLE",
    };

    int type_idx = err->error_type;
    if (type_idx < 0 || type_idx >= (int)(sizeof(err_type_names) / sizeof(err_type_names[0]))) {
        PyErr_SetString(PyExc_RuntimeError, "bytecode validation failed (unknown error type)");
        return;
    }

    PyObject *py_type_enum = PyObject_GetAttrString(_ValidationErrorType_enum, err_type_names[type_idx]);
    if (!py_type_enum) {
        return;
    }

    PyObject *py_msg = PyUnicode_FromString(err->message);
    if (!py_msg) {
        Py_DECREF(py_type_enum);
        return;
    }

    PyObject *py_instr_idx;
    if (err->instruction_index >= 0) {
        py_instr_idx = PyLong_FromLong(err->instruction_index);
    } else {
        py_instr_idx = Py_None;
        Py_INCREF(py_instr_idx);
    }

    PyObject *py_opcode;
    if (err->opcode >= 0) {
        py_opcode = PyLong_FromLong(err->opcode);
    } else {
        py_opcode = Py_None;
        Py_INCREF(py_opcode);
    }

    /*
     * Construct ValidationError(error_type=..., message=...,
     * instruction_index=..., opcode=..., context=None).
     */
    PyObject *kwargs = PyDict_New();
    if (!kwargs) {
        Py_DECREF(py_type_enum);
        Py_DECREF(py_msg);
        Py_DECREF(py_instr_idx);
        Py_DECREF(py_opcode);
        return;
    }

    PyDict_SetItemString(kwargs, "error_type", py_type_enum);
    PyDict_SetItemString(kwargs, "message", py_msg);
    PyDict_SetItemString(kwargs, "instruction_index", py_instr_idx);
    PyDict_SetItemString(kwargs, "opcode", py_opcode);

    Py_DECREF(py_type_enum);
    Py_DECREF(py_msg);
    Py_DECREF(py_instr_idx);
    Py_DECREF(py_opcode);

    PyObject *exc = PyObject_Call(_ValidationError_type, PyTuple_New(0), kwargs);
    Py_DECREF(kwargs);
    if (!exc) {
        return;
    }

    PyErr_SetObject((PyObject *)Py_TYPE(exc), exc);
    Py_DECREF(exc);
}

/*
 * bridge_validate — convert a Python CodeObject to native, run menai_validate,
 * and raise ValidationError on failure.  Returns 0 on success, -1 on error
 * (with a Python exception set).
 */
static int
bridge_validate(MenaiVMState *vs, PyObject *py_code)
{
    MenaiCodeObject *native_code = menai_code_object_from_python(vs, py_code);
    if (!native_code) {
        return -1;
    }

    MenaiValidationError verr;
    int rc = menai_validate(vs, native_code, &verr);
    menai_code_object_release(vs, native_code);

    if (rc != MENAI_OK) {
        if (!PyErr_Occurred()) {
            bridge_raise_validation_error(&verr);
        }
        return -1;
    }

    return 0;
}

/*
 * menai_vm_c_execute — the Python-callable entry point.
 *
 * Parses arguments (code, state_capsule),
 * converts the code tree, and calls menai_vm_execute_native to run the VM.
 * The result is converted back to a slow Python MenaiValue before returning.
 */
static PyObject *
menai_vm_c_execute(PyObject *self, PyObject *args)
{
    PyObject *code;
    PyObject *state_capsule = NULL;

    if (!PyArg_ParseTuple(args, "O|O", &code, &state_capsule)) {
        return NULL;
    }

    MenaiVMState *vs = NULL;
    if (state_capsule && state_capsule != Py_None) {
        vs = (MenaiVMState *)PyCapsule_GetPointer(state_capsule, "menai_vm_state");
        if (!vs) {
            return NULL;
        }
    }

    uint64_t _t0, _t1;

    _t0 = perf_counter_ns();
    MenaiCodeObject *native_code = menai_code_object_from_python(vs, code);
    if (!native_code) {
        /*
         * The conversion reports its own failures, so no exception here means
         * a path that returned NULL without one; CPython would then raise a
         * bare SystemError that says nothing about where the fault is.
         */
        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_RuntimeError, "execute: code conversion failed without an exception");
        }

        return NULL;
    }

    _t1 = perf_counter_ns();
    vs->_convert_time_ns = (uint64_t)(_t1 - _t0);

    /*
     * Validate bytecode before execution.  The C validator is the trust
     * boundary — this guarantees well-formedness regardless of how the
     * CodeObject was produced (compiler, deserialization, etc.).
     */
    MenaiValidationError verr;
    if (menai_validate(vs, native_code, &verr) != MENAI_OK) {
        menai_code_object_release(vs, native_code);
        bridge_raise_validation_error(&verr);
        return NULL;
    }

    MenaiValue *result;

    _t0 = perf_counter_ns();
    Py_BEGIN_ALLOW_THREADS
    result = menai_vm_execute_native(vs, native_code);
    Py_END_ALLOW_THREADS
    _t1 = perf_counter_ns();
    vs->_execute_time_ns = (uint64_t)(_t1 - _t0);

    _t0 = perf_counter_ns();

    menai_code_object_release(vs, native_code);

    MENAI_GC_LOG(
        "BRIDGE after code_object_release registry_count=%zd\n",
        vs->_closure_registry_count);

    if (result == NULL) {
        if (!PyErr_Occurred()) {
            bridge_translate_error(vs, &vs->error);
        }

        if (!PyErr_Occurred()) {
            /*
             * A NULL result with neither a Python exception nor a translated
             * VM error would surface as a bare SystemError.  Name the stage
             * and the VM's error record instead.
             */
            char message[160];
            snprintf(
                message, sizeof message,
                "execute: VM returned no result without an error record (code %d, bytes in use %zu of %zu)",
                (int)vs->error.code, vs->_bytes_in_use, vs->_byte_budget);
            PyErr_SetString(PyExc_RuntimeError, message);
        }

        return NULL;
    }

    PyObject *slow = menai_value_to_slow_value(vs, result);
    _t1 = perf_counter_ns();
    vs->_result_time_ns = (uint64_t)(_t1 - _t0);

    menai_value_release(vs, result);
    if (!slow && !PyErr_Occurred()) {
        PyErr_SetString(PyExc_RuntimeError, "execute: result conversion failed without an exception");
    }

    return slow;
}

int
menai_vm_bridge_init(void)
{
    /* Fetch slow-world types — needed by slow_value_to_menai_value. */
    PyObject *slow_mod = PyImport_ImportModule("menai.menai_value");
    if (!slow_mod) {
        return 0;
    }

    PyObject *none_type = PyObject_GetAttrString(slow_mod, "MenaiNone");
    if (!none_type) {
        goto fail;
    }

    Slow_NoneType = (PyTypeObject *)none_type;

    PyObject *boolean_type = PyObject_GetAttrString(slow_mod, "MenaiBoolean");
    if (!boolean_type) {
        goto fail;
    }

    Slow_BooleanType = (PyTypeObject *)boolean_type;

    PyObject *integer_type = PyObject_GetAttrString(slow_mod, "MenaiInteger");
    if (!integer_type) {
        goto fail;
    }

    Slow_IntegerType = (PyTypeObject *)integer_type;

    PyObject *float_type = PyObject_GetAttrString(slow_mod, "MenaiFloat");
    if (!float_type) {
        goto fail;
    }

    Slow_FloatType = (PyTypeObject *)float_type;

    PyObject *string_type = PyObject_GetAttrString(slow_mod, "MenaiString");
    if (!string_type) {
        goto fail;
    }

    Slow_StringType = (PyTypeObject *)string_type;

    PyObject *symbol_type = PyObject_GetAttrString(slow_mod, "MenaiSymbol");
    if (!symbol_type) {
        goto fail;
    }

    Slow_SymbolType = (PyTypeObject *)symbol_type;

    PyObject *list_type = PyObject_GetAttrString(slow_mod, "MenaiList");
    if (!list_type) {
        goto fail;
    }

    Slow_ListType = (PyTypeObject *)list_type;

    PyObject *dict_type = PyObject_GetAttrString(slow_mod, "MenaiDict");
    if (!dict_type) {
        goto fail;
    }

    Slow_DictType = (PyTypeObject *)dict_type;

    PyObject *set_type = PyObject_GetAttrString(slow_mod, "MenaiSet");
    if (!set_type) {
        goto fail;
    }

    Slow_SetType = (PyTypeObject *)set_type;

    PyObject *function_type = PyObject_GetAttrString(slow_mod, "MenaiFunction");
    if (!function_type) {
        goto fail;
    }

    Slow_FunctionType = (PyTypeObject *)function_type;

    PyObject *struct_type_type = PyObject_GetAttrString(slow_mod, "MenaiStructType");
    if (!struct_type_type) {
        goto fail;
    }

    Slow_StructTypeType = (PyTypeObject *)struct_type_type;

    PyObject *struct_type = PyObject_GetAttrString(slow_mod, "MenaiStruct");
    if (!struct_type) {
        goto fail;
    }

    Slow_StructType = (PyTypeObject *)struct_type;

    PyObject *bytes_type = PyObject_GetAttrString(slow_mod, "MenaiBytes");
    if (!bytes_type) {
        goto fail;
    }

    Slow_BytesType = (PyTypeObject *)bytes_type;

    PyObject *vector_type = PyObject_GetAttrString(slow_mod, "MenaiVector");
    if (!vector_type) {
        goto fail;
    }

    Slow_VectorType = (PyTypeObject *)vector_type;

    PyObject *enum_type_type = PyObject_GetAttrString(slow_mod, "MenaiEnumType");
    if (!enum_type_type) {
        goto fail;
    }

    Slow_EnumTypeType = (PyTypeObject *)enum_type_type;

    PyObject *enum_type = PyObject_GetAttrString(slow_mod, "MenaiEnum");
    if (!enum_type) {
        goto fail;
    }

    Slow_EnumType = (PyTypeObject *)enum_type;

    Py_DECREF(slow_mod);
    slow_mod = NULL;

    PyObject *bytecode_mod = PyImport_ImportModule("menai.bytecode.menai_bytecode");
    if (!bytecode_mod) {
        return 0;
    }

    PyObject *code_object_type = PyObject_GetAttrString(bytecode_mod, "CodeObject");
    Py_DECREF(bytecode_mod);
    if (!code_object_type) {
        return 0;
    }

    Slow_CodeObjectType = (PyTypeObject *)code_object_type;

    PyObject *array_mod = PyImport_ImportModule("array");
    if (!array_mod) {
        return 0;
    }

    Slow_ArrayType = PyObject_GetAttrString(array_mod, "array");
    Py_DECREF(array_mod);
    if (!Slow_ArrayType) {
        return 0;
    }

    return 1;

fail:
    Py_XDECREF(slow_mod);
    return 0;
}

/*
 * menai_vm_c_clear_cancel — Python-callable wrapper for menai_vm_clear_cancel.
 *
 * clear_cancel(state_capsule) atomically clears the cancellation flag in the
 * VM state.  Called at the start of an evaluation so that a cancellation
 * requested while no evaluation was in flight does not affect the next one.
 *
 */
static PyObject *
menai_vm_c_clear_cancel(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    menai_vm_clear_cancel(vs);
    Py_RETURN_NONE;
}

/*
 * menai_vm_c_cancel — Python-callable wrapper for menai_vm_cancel.
 *
 * cancel(state_capsule) atomically sets the cancellation flag in the VM
 * state.  Thread-safe: may be called from a different thread while the
 * VM is executing.
 *
 */
static PyObject *
menai_vm_c_cancel(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    menai_vm_cancel(vs);
    Py_RETURN_NONE;
}

/*
 * Python-callable wrappers for the per-instance VM state lifecycle.
 *
 * state_alloc() returns a PyCapsule wrapping a heap-allocated MenaiVMState.
 * state_free(capsule) frees it.
 */
static PyObject *
menai_vm_c_state_alloc(PyObject *self, PyObject *args)
{
    MenaiVMState *vs = menai_vm_state_alloc();
    if (!vs) {
        PyErr_NoMemory();
        return NULL;
    }

    return PyCapsule_New(vs, "menai_vm_state", NULL);
}

static PyObject *
menai_vm_c_state_free(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    menai_vm_state_free(vs);
    Py_RETURN_NONE;
}

/*
 * menai_vm_c_enable_profiling — Python-callable wrapper.
 *
 * enable_profiling(state_capsule) resets all profiling counters and sets
 * the enabled flag so the dispatch loop starts recording per-opcode data.
 */
static PyObject *
menai_vm_c_enable_profiling(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    menai_vm_enable_profiling(vs);
    Py_RETURN_NONE;
}

/*
 * menai_vm_c_get_profile_data — Python-callable wrapper.
 *
 * get_profile_data(state_capsule) returns a dict mapping opcode integer
 * value to count for every opcode that was executed at least once.
 * Also includes "__total__" with [total_instructions].
 * Opcode integer keys are mapped to names by the Python wrapper using
 * the existing Opcode IntEnum — no duplicate name table in C.
 */
static PyObject *
menai_vm_c_get_profile_data(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    uint64_t counts[OP_MAX];
    uint64_t total_instr;
    menai_vm_get_profile_data(vs, counts, &total_instr);

    PyObject *result = PyDict_New();
    if (!result) {
        return NULL;
    }

    for (int i = 0; i < OP_MAX; i++) {
        if (counts[i] == 0) {
            continue;
        }

        PyObject *count_val = PyLong_FromUnsignedLongLong(counts[i]);
        if (!count_val) {
            Py_DECREF(result);
            return NULL;
        }

        PyObject *key = PyLong_FromLong(i);
        if (!key) {
            Py_DECREF(count_val);
            Py_DECREF(result);
            return NULL;
        }

        if (PyDict_SetItem(result, key, count_val) < 0) {
            Py_DECREF(key);
            Py_DECREF(count_val);
            Py_DECREF(result);
            return NULL;
        }

        Py_DECREF(key);
        Py_DECREF(count_val);
    }

    PyObject *total_key = PyUnicode_FromString("__total__");
    if (!total_key) {
        Py_DECREF(result);
        return NULL;
    }

    PyObject *total_val = PyLong_FromUnsignedLongLong(total_instr);
    if (!total_val) {
        Py_DECREF(total_key);
        Py_DECREF(result);
        return NULL;
    }

    if (PyDict_SetItem(result, total_key, total_val) < 0) {
        Py_DECREF(total_key);
        Py_DECREF(total_val);
        Py_DECREF(result);
        return NULL;
    }

    Py_DECREF(total_key);
    Py_DECREF(total_val);

    return result;
}

/*
 * menai_vm_c_get_trace_data — Python-callable wrapper.
 *
 * get_trace_data(state_capsule) returns a tuple of two lists:
 *   (instr_counts, call_counts)
 * where instr_counts[i] is the number of times the instruction with global
 * ordinal i executed, and call_counts[c] is the number of times the code
 * object with code ordinal c was called.  Both lists are in the canonical
 * walk order and are empty when tracing was never enabled.
 */
static PyObject *
menai_vm_c_get_trace_data(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    uint64_t *instr_counts;
    uint64_t *call_counts;
    size_t n_instr;
    size_t n_code;
    menai_vm_get_trace_data(vs, &instr_counts, &n_instr, &call_counts, &n_code);

    PyObject *instr_list = PyList_New((Py_ssize_t)n_instr);
    if (!instr_list) {
        return NULL;
    }

    for (size_t i = 0; i < n_instr; i++) {
        PyObject *count = PyLong_FromUnsignedLongLong(instr_counts[i]);
        if (!count) {
            Py_DECREF(instr_list);
            return NULL;
        }

        PyList_SET_ITEM(instr_list, (Py_ssize_t)i, count);
    }

    PyObject *call_list = PyList_New((Py_ssize_t)n_code);
    if (!call_list) {
        Py_DECREF(instr_list);
        return NULL;
    }

    for (size_t i = 0; i < n_code; i++) {
        PyObject *count = PyLong_FromUnsignedLongLong(call_counts[i]);
        if (!count) {
            Py_DECREF(instr_list);
            Py_DECREF(call_list);
            return NULL;
        }

        PyList_SET_ITEM(call_list, (Py_ssize_t)i, count);
    }

    PyObject *result = PyTuple_Pack(2, instr_list, call_list);
    Py_DECREF(instr_list);
    Py_DECREF(call_list);
    return result;
}

/*
 * menai_vm_c_get_timing_data — Python-callable wrapper.
 *
 * get_timing_data(state_capsule) returns a dict with:
 *   "convert_ns" — nanoseconds spent converting the Python CodeObject to native.
 *   "execute_ns" — nanoseconds spent in VM execution.
 *   "result_ns" — nanoseconds spent converting the result to a Python value
 *                 (menai_value_to_slow_value, which boxes every element of a
 *                 structured result).
 * Times are from the most recent execute() call.
 */
static PyObject *
menai_vm_c_get_timing_data(PyObject *self, PyObject *capsule)
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    PyObject *result = PyDict_New();
    if (!result) {
        return NULL;
    }

    PyObject *convert_key = PyUnicode_FromString("convert_ns");
    PyObject *convert_val = PyLong_FromUnsignedLongLong(vs->_convert_time_ns);
    PyObject *execute_key = PyUnicode_FromString("execute_ns");
    PyObject *execute_val = PyLong_FromUnsignedLongLong(vs->_execute_time_ns);
    PyObject *result_key = PyUnicode_FromString("result_ns");
    PyObject *result_val = PyLong_FromUnsignedLongLong(vs->_result_time_ns);

    if (!convert_key || !convert_val || !execute_key || !execute_val ||
            !result_key || !result_val) {
        Py_XDECREF(convert_key);
        Py_XDECREF(convert_val);
        Py_XDECREF(execute_key);
        Py_XDECREF(execute_val);
        Py_XDECREF(result_key);
        Py_XDECREF(result_val);
        Py_DECREF(result);
        return NULL;
    }

    PyDict_SetItem(result, convert_key, convert_val);
    PyDict_SetItem(result, execute_key, execute_val);
    PyDict_SetItem(result, result_key, result_val);

    Py_DECREF(convert_key);
    Py_DECREF(convert_val);
    Py_DECREF(execute_key);
    Py_DECREF(execute_val);
    Py_DECREF(result_key);
    Py_DECREF(result_val);

    return result;
}

/*
 * Compile-time constant folding helpers.
 *
 * Each function wraps a single C VM string operation so the AST constant
 * folder can evaluate it at compile time with identical Unicode semantics.
 * All take (state_capsule, py_string) and return a Python str, or NULL on
 * error.
 */
static PyObject *
_fold_string_1arg(PyObject *capsule, PyObject *py_str,
                   MenaiString *(*fn)(MenaiVMState *, MenaiString *))
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyUnicode_Check(py_str)) {
        Py_RETURN_NONE;
    }

    MenaiString *input = alloc_menai_string_from_pyunicode(vs, py_str);
    if (!input) {
        return NULL;
    }

    MenaiString *result = fn(vs, input);
    menai_value_release(vs, (MenaiValue *)input);

    if (!result) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_result = alloc_pyunicode_from_menai_string(vs, result);
    menai_value_release(vs, (MenaiValue *)result);

    return py_result;
}

static PyObject *
menai_vm_c_fold_upcase(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyUnicode_Check(py_str)) {
        Py_RETURN_NONE;
    }

    MenaiString *input = alloc_menai_string_from_pyunicode(vs, py_str);
    if (!input) {
        return NULL;
    }

    ssize_t upcase_len = menai_string_upcase_length(input);
    MenaiString *result = alloc_menai_string(vs, upcase_len);
    if (result) {
        menai_string_upcase(input, result);
    }

    menai_value_release(vs, (MenaiValue *)input);
    if (!result) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_result = alloc_pyunicode_from_menai_string(vs, result);
    menai_value_release(vs, (MenaiValue *)result);
    return py_result;
}

static PyObject *
menai_vm_c_fold_downcase(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyUnicode_Check(py_str)) {
        Py_RETURN_NONE;
    }

    MenaiString *input = alloc_menai_string_from_pyunicode(vs, py_str);
    if (!input) {
        return NULL;
    }

    MenaiString *result = alloc_menai_string(vs, input->length);
    if (result) {
        menai_string_downcase(input, result);
    }

    menai_value_release(vs, (MenaiValue *)input);
    if (!result) {
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *py_result = alloc_pyunicode_from_menai_string(vs, result);
    menai_value_release(vs, (MenaiValue *)result);
    return py_result;
}

static PyObject *
menai_vm_c_fold_trim(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    return _fold_string_1arg(capsule, py_str, alloc_menai_string_from_trim);
}

/*
 * menai_vm_c_fold_string_to_float — compile-time fold of (string->float s).
 *
 * The fold runs the VM's own parser rather than Python's float(), so a folded
 * constant and the same expression evaluated at run time cannot disagree about
 * the grammar or the rounding (ADR-0082 D2).  Returns a Python float, or None
 * when the string is not a number.
 */
static PyObject *
menai_vm_c_fold_string_to_float(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyUnicode_Check(py_str)) {
        Py_RETURN_NONE;
    }

    MenaiString *input = alloc_menai_string_from_pyunicode(vs, py_str);
    if (!input) {
        return NULL;
    }

    double value;
    int ok = menai_string_to_double(vs, input, &value);
    menai_value_release(vs, (MenaiValue *)input);

    if (ok < 0) {
        PyErr_NoMemory();
        return NULL;
    }

    if (!ok) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(value);
}

/*
 * fold_float_1 — the shared body of the one-argument float folds: the VM's own
 * implementation is what folds the constant, so a folded constant and the same
 * expression evaluated at run time are the same double (ADR-0082 D2, ADR-0093).
 */
static PyObject *
fold_float_1(PyObject *capsule, PyObject *py_float, double (*operation)(double))
{
    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyFloat_Check(py_float)) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(operation(PyFloat_AS_DOUBLE(py_float)));
}

static PyObject *
menai_vm_c_fold_exp(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_exp);
}

static PyObject *
menai_vm_c_fold_log(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_log);
}

static PyObject *
menai_vm_c_fold_log2(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_log2);
}

static PyObject *
menai_vm_c_fold_log10(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_log10);
}

static PyObject *
menai_vm_c_fold_log1p(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_log1p);
}

/*
 * menai_vm_c_fold_logn — compile-time fold of (float-logn a b).
 */
static PyObject *
menai_vm_c_fold_logn(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_a;
    PyObject *py_b;
    if (!PyArg_ParseTuple(args, "OOO", &capsule, &py_a, &py_b)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyFloat_Check(py_a) || !PyFloat_Check(py_b)) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(menai_logn(PyFloat_AS_DOUBLE(py_a), PyFloat_AS_DOUBLE(py_b)));
}

static PyObject *
menai_vm_c_fold_exp2(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_exp2);
}

static PyObject *
menai_vm_c_fold_expm1(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_expm1);
}

/*
 * menai_vm_c_fold_expn — compile-time fold of (float-expn a b).
 */
static PyObject *
menai_vm_c_fold_expn(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_a;
    PyObject *py_b;
    if (!PyArg_ParseTuple(args, "OOO", &capsule, &py_a, &py_b)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyFloat_Check(py_a) || !PyFloat_Check(py_b)) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(menai_pow(PyFloat_AS_DOUBLE(py_a), PyFloat_AS_DOUBLE(py_b)));
}

static PyObject *
menai_vm_c_fold_sinh(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_sinh);
}

static PyObject *
menai_vm_c_fold_cosh(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_cosh);
}

static PyObject *
menai_vm_c_fold_tanh(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_tanh);
}

static PyObject *
menai_vm_c_fold_cbrt(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_cbrt);
}

/*
 * menai_vm_c_fold_hypot — compile-time fold of (float-hypot a b).
 */
static PyObject *
menai_vm_c_fold_hypot(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_a;
    PyObject *py_b;
    if (!PyArg_ParseTuple(args, "OOO", &capsule, &py_a, &py_b)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyFloat_Check(py_a) || !PyFloat_Check(py_b)) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(menai_hypot(PyFloat_AS_DOUBLE(py_a), PyFloat_AS_DOUBLE(py_b)));
}

static PyObject *
menai_vm_c_fold_sin(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_sin);
}

static PyObject *
menai_vm_c_fold_cos(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_cos);
}

static PyObject *
menai_vm_c_fold_tan(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_tan);
}

static PyObject *
menai_vm_c_fold_asin(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_asin);
}

static PyObject *
menai_vm_c_fold_acos(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_acos);
}

static PyObject *
menai_vm_c_fold_atan(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_float;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_float)) {
        return NULL;
    }

    return fold_float_1(capsule, py_float, menai_atan);
}

/*
 * menai_vm_c_fold_atan2 — compile-time fold of (float-atan2 y x).
 */
static PyObject *
menai_vm_c_fold_atan2(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_a;
    PyObject *py_b;
    if (!PyArg_ParseTuple(args, "OOO", &capsule, &py_a, &py_b)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (!PyFloat_Check(py_a) || !PyFloat_Check(py_b)) {
        Py_RETURN_NONE;
    }

    return PyFloat_FromDouble(menai_atan2(PyFloat_AS_DOUBLE(py_a), PyFloat_AS_DOUBLE(py_b)));
}

static PyObject *
menai_vm_c_fold_trim_left(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    return _fold_string_1arg(capsule, py_str, alloc_menai_string_from_trim_left);
}

static PyObject *
menai_vm_c_fold_trim_right(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    PyObject *py_str;
    if (!PyArg_ParseTuple(args, "OO", &capsule, &py_str)) {
        return NULL;
    }

    return _fold_string_1arg(capsule, py_str, alloc_menai_string_from_trim_right);
}

/*
 * menai_vm_c_validate — Python-callable bytecode validator.
 *
 * validate(state_capsule, code) validates a CodeObject without executing it.
 * Returns None on success, raises ValidationError on failure.
 */
static PyObject *
menai_vm_c_validate(PyObject *self, PyObject *args)
{
    PyObject *state_capsule;
    PyObject *code;

    if (!PyArg_ParseTuple(args, "OO", &state_capsule, &code)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(state_capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    if (bridge_validate(vs, code) < 0) {
        return NULL;
    }

    Py_RETURN_NONE;
}

/*
 * bridge_value_to_python_value — convert one native value to its Python
 * equivalent, resolving a function constant's code object through the memo so
 * that a code object reachable both as a child and as a constant is the same
 * Python object.
 */
static PyObject *
bridge_value_to_python_value(MenaiVMState *vs, MenaiValue *val, PyObject *memo);

static PyObject *
bridge_code_object_to_python(MenaiVMState *vs, MenaiCodeObject *co, PyObject *memo)
{
    PyObject *key = PyLong_FromVoidPtr((void *)co);
    if (!key) {
        return NULL;
    }

    PyObject *existing = PyDict_GetItemWithError(memo, key);
    if (existing) {
        Py_INCREF(existing);
        Py_DECREF(key);
        return existing;
    }

    if (PyErr_Occurred()) {
        Py_DECREF(key);
        return NULL;
    }

    PyObject *words = PyList_New(co->code_len);
    if (!words) {
        Py_DECREF(key);
        return NULL;
    }

    for (int i = 0; i < co->code_len; i++) {
        PyObject *word = PyLong_FromUnsignedLongLong(co->instrs[i]);
        if (!word) {
            Py_DECREF(words);
            Py_DECREF(key);
            return NULL;
        }

        PyList_SET_ITEM(words, i, word);
    }

    PyObject *typecode = PyUnicode_FromString("Q");
    PyObject *instructions = typecode
        ? PyObject_CallFunctionObjArgs(Slow_ArrayType, typecode, words, NULL)
        : NULL;
    Py_XDECREF(typecode);
    Py_DECREF(words);

    if (!instructions) {
        Py_DECREF(key);
        return NULL;
    }

    PyObject *jump_tables = PyTuple_New(co->njt);
    if (!jump_tables) {
        Py_DECREF(instructions);
        Py_DECREF(key);
        return NULL;
    }

    for (int i = 0; i < co->njt; i++) {
        MenaiJumpTable *table = &co->jump_tables[i];
        PyObject *targets = PyList_New(table->count);
        if (!targets) {
            Py_DECREF(jump_tables);
            Py_DECREF(instructions);
            Py_DECREF(key);
            return NULL;
        }

        for (int j = 0; j < table->count; j++) {
            PyObject *target = PyLong_FromLong(table->targets[j]);
            if (!target) {
                Py_DECREF(targets);
                Py_DECREF(jump_tables);
                Py_DECREF(instructions);
                Py_DECREF(key);
                return NULL;
            }

            PyList_SET_ITEM(targets, j, target);
        }

        PyObject *entry = Py_BuildValue("(LLN)", (long long)table->min,
                                        (long long)table->default_target, targets);
        if (!entry) {
            Py_DECREF(jump_tables);
            Py_DECREF(instructions);
            Py_DECREF(key);
            return NULL;
        }

        PyTuple_SET_ITEM(jump_tables, i, entry);
    }

    ssize_t nfv = co->ncapture_names > 0 ? co->ncapture_names : co->ncap;
    PyObject *free_vars = PyTuple_New(nfv);
    PyObject *param_names = PyTuple_New(co->nparam_names);
    if (!free_vars || !param_names) {
        Py_XDECREF(free_vars);
        Py_XDECREF(param_names);
        Py_DECREF(jump_tables);
        Py_DECREF(instructions);
        Py_DECREF(key);
        return NULL;
    }

    for (ssize_t i = 0; i < nfv; i++) {
        const char *name = i < co->ncapture_names ? co->capture_names[i] : "";
        PyObject *item = PyUnicode_FromString(name);
        if (!item) {
            Py_DECREF(free_vars);
            Py_DECREF(param_names);
            Py_DECREF(jump_tables);
            Py_DECREF(instructions);
            Py_DECREF(key);
            return NULL;
        }

        PyTuple_SET_ITEM(free_vars, i, item);
    }

    for (ssize_t i = 0; i < co->nparam_names; i++) {
        PyObject *item = PyUnicode_FromString(co->param_names[i]);
        if (!item) {
            Py_DECREF(free_vars);
            Py_DECREF(param_names);
            Py_DECREF(jump_tables);
            Py_DECREF(instructions);
            Py_DECREF(key);
            return NULL;
        }

        PyTuple_SET_ITEM(param_names, i, item);
    }

    PyObject *empty = PyTuple_New(0);
    PyObject *param_count = PyLong_FromLong(co->param_count);
    PyObject *local_count = PyLong_FromLong(co->local_count);
    PyObject *outgoing = PyLong_FromLong(co->outgoing_arg_slots);
    PyObject *variadic = co->is_variadic ? Py_True : Py_False;
    PyObject *name = PyUnicode_FromString(co->name ? co->name : "<module>");
    PyObject *source_line = PyLong_FromLong(co->source_line);
    PyObject *source_file = PyUnicode_FromString(co->source_file ? co->source_file : "");
    if (!empty || !param_count || !local_count || !outgoing || !name || !source_line || !source_file) {
        Py_XDECREF(empty);
        Py_XDECREF(param_count);
        Py_XDECREF(local_count);
        Py_XDECREF(outgoing);
        Py_XDECREF(name);
        Py_XDECREF(source_line);
        Py_XDECREF(source_file);
        Py_DECREF(free_vars);
        Py_DECREF(param_names);
        Py_DECREF(jump_tables);
        Py_DECREF(instructions);
        Py_DECREF(key);
        return NULL;
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        (PyObject *)Slow_CodeObjectType,
        instructions, empty, empty, jump_tables, free_vars, param_names,
        param_count, local_count, outgoing, variadic,
        name, source_line, source_file, NULL);

    Py_DECREF(empty);
    Py_DECREF(param_count);
    Py_DECREF(local_count);
    Py_DECREF(outgoing);
    Py_DECREF(name);
    Py_DECREF(source_line);
    Py_DECREF(source_file);
    Py_DECREF(free_vars);
    Py_DECREF(param_names);
    Py_DECREF(jump_tables);
    Py_DECREF(instructions);

    if (!result) {
        Py_DECREF(key);
        return NULL;
    }

    if (PyDict_SetItem(memo, key, result) < 0) {
        Py_DECREF(result);
        Py_DECREF(key);
        return NULL;
    }

    Py_DECREF(key);

    if (co->nchildren > 0) {
        PyObject *children = PyTuple_New(co->nchildren);
        if (!children) {
            Py_DECREF(result);
            return NULL;
        }

        for (ssize_t i = 0; i < co->nchildren; i++) {
            PyObject *child = bridge_code_object_to_python(vs, co->children[i], memo);
            if (!child) {
                Py_DECREF(children);
                Py_DECREF(result);
                return NULL;
            }

            PyTuple_SET_ITEM(children, i, child);
        }

        if (PyObject_SetAttrString(result, "code_objects", children) < 0) {
            Py_DECREF(children);
            Py_DECREF(result);
            return NULL;
        }

        Py_DECREF(children);
    }

    if (co->nconst > 0) {
        PyObject *constants = PyTuple_New(co->nconst);
        if (!constants) {
            Py_DECREF(result);
            return NULL;
        }

        for (ssize_t i = 0; i < co->nconst; i++) {
            PyObject *value = bridge_value_to_python_value(vs, co->constants[i], memo);
            if (!value) {
                Py_DECREF(constants);
                Py_DECREF(result);
                return NULL;
            }

            PyTuple_SET_ITEM(constants, i, value);
        }

        if (PyObject_SetAttrString(result, "constants", constants) < 0) {
            Py_DECREF(constants);
            Py_DECREF(result);
            return NULL;
        }

        Py_DECREF(constants);
    }

    return result;
}

static PyObject *
bridge_value_to_python_value(MenaiVMState *vs, MenaiValue *val, PyObject *memo)
{
    if (IS_MENAI_FUNCTION(val)) {
        MenaiFunction *fn = (MenaiFunction *)val;
        MenaiCodeObject *co = fn->bytecode;

        PyObject *py_code = bridge_code_object_to_python(vs, co, memo);
        if (!py_code) {
            return NULL;
        }

        PyObject *params = PyTuple_New(co->nparam_names);
        if (!params) {
            Py_DECREF(py_code);
            return NULL;
        }

        for (ssize_t i = 0; i < co->nparam_names; i++) {
            PyObject *p = PyUnicode_FromString(co->param_names[i]);
            if (!p) {
                Py_DECREF(params);
                Py_DECREF(py_code);
                return NULL;
            }

            PyTuple_SET_ITEM(params, i, p);
        }

        PyObject *py_name = co->name ? PyUnicode_FromString(co->name)
                                     : (Py_INCREF(Py_None), Py_None);
        PyObject *caps = PyList_New(0);
        if (!py_name || !caps) {
            Py_XDECREF(py_name);
            Py_XDECREF(caps);
            Py_DECREF(params);
            Py_DECREF(py_code);
            return NULL;
        }

        PyObject *result = PyObject_CallFunctionObjArgs(
            (PyObject *)Slow_FunctionType, params, py_name, py_code, caps,
            co->is_variadic ? Py_True : Py_False, NULL);

        Py_DECREF(params);
        Py_DECREF(py_name);
        Py_DECREF(caps);
        Py_DECREF(py_code);
        return result;
    }

    return menai_value_to_slow_value(vs, val);
}

/*
 * menai_vm_c_decode_artifact — decode artefact bytes into a Python CodeObject.
 */
static PyObject *
menai_vm_c_decode_artifact(PyObject *self, PyObject *args)
{
    Py_buffer view;
    PyObject *state_capsule;

    if (!PyArg_ParseTuple(args, "y*O", &view, &state_capsule)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(state_capsule, "menai_vm_state");
    if (!vs) {
        PyBuffer_Release(&view);
        return NULL;
    }

    MenaiArtifactError error;
    error.message[0] = '\0';
    MenaiCodeObject *code = NULL;
    int status = menai_artifact_decode(vs, (const uint8_t *)view.buf, (size_t)view.len,
                                       &code, &error);
    PyBuffer_Release(&view);

    if (status < 0) {
        PyErr_Format(PyExc_ValueError, "artefact decode failed: %s", error.message);
        return NULL;
    }

    PyObject *memo = PyDict_New();
    if (!memo) {
        menai_code_object_release(vs, code);
        return NULL;
    }

    PyObject *result = bridge_code_object_to_python(vs, code, memo);
    Py_DECREF(memo);
    menai_code_object_release(vs, code);
    return result;
}

/*
 * menai_vm_c_encode_artifact — encode a Python CodeObject to artefact bytes.
 */
static PyObject *
menai_vm_c_encode_artifact(PyObject *self, PyObject *args)
{
    PyObject *py_code;
    PyObject *state_capsule;
    int diagnostics = 1;

    if (!PyArg_ParseTuple(args, "OO|p", &py_code, &state_capsule, &diagnostics)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(state_capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    MenaiCodeObject *native = menai_code_object_from_python(vs, py_code);
    if (!native) {
        return NULL;
    }

    MenaiArtifactError error;
    error.message[0] = '\0';
    uint8_t *data = NULL;
    size_t length = 0;
    int status = menai_artifact_encode(vs, native, &data, &length, diagnostics, &error);
    menai_code_object_release(vs, native);

    if (status < 0) {
        PyErr_Format(PyExc_ValueError, "artefact encode failed: %s", error.message);
        return NULL;
    }

    PyObject *result = PyBytes_FromStringAndSize((const char *)data, (Py_ssize_t)length);
    free(data);
    return result;
}

/*
 * menai_vm_c_set_budget — set the state's allocation budget in bytes.
 *
 * The ceiling the allocator refuses past, matching menai_vm_state_set_budget in
 * the C API.  A host sets it to bound the memory one state may use; a test sets
 * it small so that a refusal can be provoked without allocating gigabytes.
 */
static PyObject *
menai_vm_c_set_budget(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    unsigned long long bytes = 0;

    if (!PyArg_ParseTuple(args, "OK", &capsule, &bytes)) {
        return NULL;
    }

    MenaiVMState *vs = (MenaiVMState *)PyCapsule_GetPointer(capsule, "menai_vm_state");
    if (!vs) {
        return NULL;
    }

    vs->_byte_budget = (size_t)bytes;
    Py_RETURN_NONE;
}

/*
 * Module definition
 */
static PyMethodDef menai_vm_c_methods[] = {
    {
        "execute",
        menai_vm_c_execute,
        METH_VARARGS,
        "Execute a Menai CodeObject and return the result."
    },
    {
        "validate",
        menai_vm_c_validate,
        METH_VARARGS,
        "Validate a Menai CodeObject without executing it."
    },
    {
        "clear_cancel",
        menai_vm_c_clear_cancel,
        METH_O,
        "Clear the cancellation flag in the VM state."
    },
    {
        "cancel",
        menai_vm_c_cancel,
        METH_O,
        "Set the cancellation flag in the VM state to request cancellation."
    },
    {
        "set_budget",
        menai_vm_c_set_budget,
        METH_VARARGS,
        "Set the state's allocation budget in bytes."
    },
    {
        "state_alloc",
        menai_vm_c_state_alloc,
        METH_NOARGS,
        "Allocate a per-instance VM state and return it as a PyCapsule."
    },
    {
        "state_free",
        menai_vm_c_state_free,
        METH_O,
        "Free a VM state allocated by state_alloc."
    },
    {
        "enable_profiling",
        menai_vm_c_enable_profiling,
        METH_O,
        "Enable opcode profiling and reset counters."
    },
    {
        "get_profile_data",
        menai_vm_c_get_profile_data,
        METH_O,
        "Return profiling data as a dict mapping opcode name to [count, cycles]."
    },
    {
        "get_trace_data",
        menai_vm_c_get_trace_data,
        METH_O,
        "Return (instr_counts, call_counts) lists in canonical walk order."
    },
    {
        "get_timing_data",
        menai_vm_c_get_timing_data,
        METH_O,
        "Return timing data (convert_ns, execute_ns, result_ns) from the last execute call."
    },
    {
        "fold_upcase",
        menai_vm_c_fold_upcase,
        METH_VARARGS,
        "Compile-time fold: string-upcase using C VM Unicode tables."
    },
    {
        "fold_downcase",
        menai_vm_c_fold_downcase,
        METH_VARARGS,
        "Compile-time fold: string-downcase using C VM Unicode tables."
    },
    {
        "fold_trim",
        menai_vm_c_fold_trim,
        METH_VARARGS,
        "Compile-time fold: string-trim using C VM whitespace tables."
    },
    {
        "fold_trim_left",
        menai_vm_c_fold_trim_left,
        METH_VARARGS,
        "Compile-time fold: string-trim-left using C VM whitespace tables."
    },
    {
        "fold_trim_right",
        menai_vm_c_fold_trim_right,
        METH_VARARGS,
        "Compile-time fold: string-trim-right using C VM whitespace tables."
    },
    {
        "fold_string_to_float",
        menai_vm_c_fold_string_to_float,
        METH_VARARGS,
        "Compile-time fold: string->float using the C VM's own parser."
    },
    {
        "fold_exp",
        menai_vm_c_fold_exp,
        METH_VARARGS,
        "Compile-time fold: float-exp using the C VM's own implementation."
    },
    {
        "fold_log",
        menai_vm_c_fold_log,
        METH_VARARGS,
        "Compile-time fold: float-log using the C VM's own implementation."
    },
    {
        "fold_log2",
        menai_vm_c_fold_log2,
        METH_VARARGS,
        "Compile-time fold: float-log2 using the C VM's own implementation."
    },
    {
        "fold_log10",
        menai_vm_c_fold_log10,
        METH_VARARGS,
        "Compile-time fold: float-log10 using the C VM's own implementation."
    },
    {
        "fold_log1p",
        menai_vm_c_fold_log1p,
        METH_VARARGS,
        "Compile-time fold: float-log1p using the C VM's own implementation."
    },
    {
        "fold_logn",
        menai_vm_c_fold_logn,
        METH_VARARGS,
        "Compile-time fold: float-logn using the C VM's own implementation."
    },
    {
        "fold_exp2",
        menai_vm_c_fold_exp2,
        METH_VARARGS,
        "Compile-time fold: float-exp2 using the C VM's own implementation."
    },
    {
        "fold_expm1",
        menai_vm_c_fold_expm1,
        METH_VARARGS,
        "Compile-time fold: float-expm1 using the C VM's own implementation."
    },
    {
        "fold_expn",
        menai_vm_c_fold_expn,
        METH_VARARGS,
        "Compile-time fold: float-expn using the C VM's own implementation."
    },
    {
        "fold_sinh",
        menai_vm_c_fold_sinh,
        METH_VARARGS,
        "Compile-time fold: float-sinh using the C VM's own implementation."
    },
    {
        "fold_cosh",
        menai_vm_c_fold_cosh,
        METH_VARARGS,
        "Compile-time fold: float-cosh using the C VM's own implementation."
    },
    {
        "fold_tanh",
        menai_vm_c_fold_tanh,
        METH_VARARGS,
        "Compile-time fold: float-tanh using the C VM's own implementation."
    },
    {
        "fold_hypot",
        menai_vm_c_fold_hypot,
        METH_VARARGS,
        "Compile-time fold: float-hypot using the C VM's own implementation."
    },
    {
        "fold_cbrt",
        menai_vm_c_fold_cbrt,
        METH_VARARGS,
        "Compile-time fold: float-cbrt using the C VM's own implementation."
    },
    {
        "fold_sin",
        menai_vm_c_fold_sin,
        METH_VARARGS,
        "Compile-time fold: float-sin using the C VM's own implementation."
    },
    {
        "fold_cos",
        menai_vm_c_fold_cos,
        METH_VARARGS,
        "Compile-time fold: float-cos using the C VM's own implementation."
    },
    {
        "fold_tan",
        menai_vm_c_fold_tan,
        METH_VARARGS,
        "Compile-time fold: float-tan using the C VM's own implementation."
    },
    {
        "fold_asin",
        menai_vm_c_fold_asin,
        METH_VARARGS,
        "Compile-time fold: float-asin using the C VM's own implementation."
    },
    {
        "fold_acos",
        menai_vm_c_fold_acos,
        METH_VARARGS,
        "Compile-time fold: float-acos using the C VM's own implementation."
    },
    {
        "fold_atan",
        menai_vm_c_fold_atan,
        METH_VARARGS,
        "Compile-time fold: float-atan using the C VM's own implementation."
    },
    {
        "fold_atan2",
        menai_vm_c_fold_atan2,
        METH_VARARGS,
        "Compile-time fold: float-atan2 using the C VM's own implementation."
    },
    {
        "decode_artifact",
        menai_vm_c_decode_artifact,
        METH_VARARGS,
        "Decode Menai artefact bytes into a CodeObject."
    },
    {
        "encode_artifact",
        menai_vm_c_encode_artifact,
        METH_VARARGS,
        "Encode a CodeObject into its canonical artefact bytes."
    },
    { NULL, NULL, 0, NULL }
};

static struct PyModuleDef menai_vm_c_module = {
    PyModuleDef_HEAD_INIT,
    "menai.menai_vm_c",
    NULL,
    -1,
    menai_vm_c_methods
};

static int
menai_vm_shim_init(void)
{
    if (!menai_vm_bridge_init()) {
        return -1;
    }

    PyObject *err_mod = PyImport_ImportModule("menai.vm.menai_vm_errors");
    if (err_mod == NULL) {
        return -1;
    }

    _VMRuntimeError_type = PyObject_GetAttrString(err_mod, "_MenaiVMRuntimeError");
    Py_DECREF(err_mod);
    if (_VMRuntimeError_type == NULL) {
        Py_XDECREF(_VMRuntimeError_type);
        return -1;
    }

    PyObject *val_mod = PyImport_ImportModule("menai.vm.menai_vm_errors");
    if (val_mod == NULL) {
        return -1;
    }

    _ValidationError_type = PyObject_GetAttrString(val_mod, "ValidationError");
    _ValidationErrorType_enum = PyObject_GetAttrString(val_mod, "ValidationErrorType");
    Py_DECREF(val_mod);
    if (!_ValidationError_type || !_ValidationErrorType_enum) {
        Py_XDECREF(_ValidationError_type);
        Py_XDECREF(_ValidationErrorType_enum);
        return -1;
    }

    return 0;
}

PyMODINIT_FUNC
PyInit_menai_vm_c(void)
{
    PyObject *module = PyModule_Create(&menai_vm_c_module);
    if (module == NULL) {
        return NULL;
    }

    if (menai_vm_shim_init() < 0) {
        Py_DECREF(module);
        return NULL;
    }

    return module;
}
