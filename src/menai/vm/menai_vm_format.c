/*
 * menai_vm_format.c — the VM's own bounded, locale-free formatter.
 *
 * The diagnostics composed by the validator, the artefact codec and the public
 * facade are written with this rather than with the C library's printf, so the
 * core depends on no libc formatting and produces the same text on every host
 * (ADR-0082 D2, ADR-0091 D6).
 *
 * The conversion set is the closed set the call sites use: %d, %u, %x, %lld,
 * %llu, %zu, %zd, %s and %%.  There is no width, precision, flag or floating
 * conversion.  Output is truncated rather than overflowing the caller's
 * buffer, and the return value is the length the untruncated output would have
 * had, as snprintf's is.
 */
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>

#include "menai_vm_c.h"

typedef struct {
    char *buf;
    size_t size;
    size_t length;
} FmtOut;

static void
fmt_putc(FmtOut *out, char c)
{
    if (out->length + 1 < out->size) {
        out->buf[out->length] = c;
    }

    out->length++;
}

static void
fmt_puts(FmtOut *out, const char *s)
{
    if (s == NULL) {
        s = "(null)";
    }

    while (*s != '\0') {
        fmt_putc(out, *s++);
    }
}

static void
fmt_uint(FmtOut *out, uint64_t value, unsigned base)
{
    char digits[24];
    int n = 0;
    do {
        unsigned d = (unsigned)(value % base);
        digits[n++] = (char)(d < 10 ? '0' + d : 'a' + (d - 10));
        value /= base;
    } while (value != 0);

    while (n > 0) {
        fmt_putc(out, digits[--n]);
    }
}

static void
fmt_int(FmtOut *out, int64_t value, unsigned base)
{
    uint64_t magnitude;
    if (value < 0) {
        fmt_putc(out, '-');
        magnitude = (uint64_t)0 - (uint64_t)value;
    } else {
        magnitude = (uint64_t)value;
    }

    fmt_uint(out, magnitude, base);
}

/*
 * menai_vm_vfmt — the va_list entry point; see menai_vm_fmt.
 */
size_t
menai_vm_vfmt(char *buf, size_t size, const char *fmt, va_list args)
{
    FmtOut out = { buf, size, 0 };

    const char *p = fmt;
    while (*p != '\0') {
        if (*p != '%') {
            fmt_putc(&out, *p);
            p++;
            continue;
        }

        p++;
        if (*p == '%') {
            fmt_putc(&out, '%');
            p++;
            continue;
        }

        if (*p == 'z' && (p[1] == 'u' || p[1] == 'd')) {
            if (p[1] == 'u') {
                fmt_uint(&out, (uint64_t)va_arg(args, size_t), 10);
            } else {
                fmt_int(&out, (int64_t)va_arg(args, ptrdiff_t), 10);
            }

            p += 2;
            continue;
        }

        if (p[0] == 'l' && p[1] == 'l' && (p[2] == 'd' || p[2] == 'u')) {
            if (p[2] == 'd') {
                fmt_int(&out, (int64_t)va_arg(args, long long), 10);
            } else {
                fmt_uint(&out, (uint64_t)va_arg(args, unsigned long long), 10);
            }

            p += 3;
            continue;
        }

        switch (*p) {
        case 'd':
            fmt_int(&out, (int64_t)va_arg(args, int), 10);
            break;

        case 'u':
            fmt_uint(&out, (uint64_t)va_arg(args, unsigned int), 10);
            break;

        case 'x':
            fmt_uint(&out, (uint64_t)va_arg(args, unsigned int), 16);
            break;

        case 's':
            fmt_puts(&out, va_arg(args, const char *));
            break;

        default:
            fmt_putc(&out, *p);
            break;
        }

        p++;
    }

    if (size > 0) {
        buf[out.length < size ? out.length : size - 1] = '\0';
    }

    return out.length;
}

/*
 * menai_vm_fmt — format into a bounded buffer.
 *
 * Truncates to size - 1 characters and NUL-terminates whenever size is
 * nonzero.  The return value is the length the full output would have had, so
 * a caller can detect truncation without a second call.
 */
size_t
menai_vm_fmt(char *buf, size_t size, const char *fmt, ...)
{
    va_list args;
    va_start(args, fmt);
    size_t length = menai_vm_vfmt(buf, size, fmt, args);
    va_end(args);

    return length;
}
