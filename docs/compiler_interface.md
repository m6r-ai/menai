# The compiler's entry point

This document specifies how a host invokes the Menai compiler. It is the contract
between a host and a compiler, and it is normative: a binding that compiles Menai
source is correct only if it agrees with what is written here.

The compiler is a Menai program (ADR-0091): it is compiled to an artefact, the host
runs it on the VM, and the host reads its result. Nothing about it is privileged, so
a C host, a Python host and a future binding compile in exactly the same way — and
no binding needs a private interface to the compiler's internals.

Two things this contract deliberately leaves out:

- **The format of the result.** `compile-source` returns an artefact, and what an
  artefact is is [the artefact format](artefact_format.md).
- **Where the compiler comes from.** A host ships the compiler's own artefact as a
  fixed image (see [Bootstrapping](#bootstrapping-and-trust)) and pins its modules.

## Call

```text
compile-source : dict -> bytes
```

The host obtains the function by executing the compiler artefact, which evaluates to
a dict of its exports, and taking `compile-source` out of it. On success the call
returns a canonical artefact of the source and the module set it was given; on
failure it **raises** a diagnostics value, which a host reads with whatever its
boundary offers for a raised value (`menai_vm_error_value` on the C interface).

A host that gets a value rather than an exception has a program; whether that
program is sound for the host to run is the separate question the artefact format's
own trust section answers.

## The inputs dict

| Key | Type | Required | Meaning |
|-----|------|----------|---------|
| `"source"` | string | yes | the program text to compile |
| `"modules"` | dict | yes | module name → source text: the whole set the compiler may resolve |
| `"language-version"` | integer | yes | the language version the artefact must declare |
| `"diagnostics"` | boolean | no, default `#t` | keep names and source positions in the artefact |

- **The module set is the host's, not the compiler's.** Menai has no I/O, so the
  compiler cannot read a module from anywhere: `"modules"` is the complete set it may
  resolve against, and a name that is not in it is a compile error rather than a
  lookup. This is the rule that the prelude, the standard library and the module set
  are trust inputs rather than configuration, expressed as a function argument. A
  host that pins a program pins its modules.
- **`"language-version"` is a demand, not a hint.** The compiler refuses to produce
  an artefact for a language version it does not implement, rather than producing one
  that a later reader will reject.
- **A malformed inputs dict is reported, not guessed at.** A missing key, a key of
  the wrong type, or a key the compiler does not know raises a diagnostic with the
  phase `"interface"`: a host with a typo in a key name learns of it at the call
  rather than from a default it did not want.

## Diagnostics

A compile failure raises a dict:

```menai
(dict "kind" "compile-error"
      "diagnostics" (list of diagnostic records))
```

`"kind"` lets a host tell a compiler report from any other value a compiler might
raise by mistake: a compiler defect that raises a string is a different failure from
a program that does not compile, and the host should not have to guess which it has.

Each diagnostic record is a dict:

| Key | Type | Meaning |
|-----|------|---------|
| `"phase"` | string | one of the phases below |
| `"message"` | string | the sentence, with no location baked into it |
| `"file"` | string | the module name, or `""` for the source itself |
| `"line"`, `"column"` | integer | 1-based; 0 when the compiler cannot tell |
| `"expected"`, `"received"`, `"suggestion"` | string, optional | present when the compiler has something more precise to say than the message |

The phases are `"interface"` (a malformed inputs dict), `"module"` (a module that is
not in the set, or an import cycle), `"lex"`, `"parse"`, `"semantic"` and `"codegen"`.

- **The location is the place to change, not the place the symptom appears.** A
  missing and an extra `)` need different evidence and different repairs, and the
  compiler is what knows which it has (ADR-0053). A host renders the line the
  diagnostic names; it does not second-guess it with a cursor position.
- **`"line"` and `"column"` are 0 when unknown, never absent.** A record is then
  total for a host that just prints it, and a host that sorts or filters on position
  never has to test for the key.
- **The source line text is not carried.** The caller passed the source in, so it can
  slice the line itself; a copy in the record would be a second rendering of something
  the host already owns, and it would be stale if the host reported the diagnostic
  after the buffer changed.
- **The list may hold more than one record, and is rendered in the order given.** A
  host must not assume it holds exactly one.

## Bootstrapping and trust

- The compiler's own artefact is a fixed image that a host ships, so a host pins its
  bytes and its module set rather than resolving them at run time.
- A host shipping that image runs the operand oracle over the exact artefact it ships,
  in the build that produced it, so that the claim is about those bytes rather than
  about a corpus (ADR-0091).
- The compiler is trusted for the meaning of the program it compiles, and an artefact
  that arrived from elsewhere is loaded through the checked configuration — the same
  boundary every other artefact crosses.
