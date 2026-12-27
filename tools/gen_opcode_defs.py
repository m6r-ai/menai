"""
Generate C opcode #define header from the Python Opcode enum.

Reads src/menai/bytecode/menai_bytecode.py, extracts every Opcode member, and
writes the corresponding C definitions to src/menai/vm/menai_vm_opcodes.h:
the opcode values, the per-opcode constant-foldability masks, the per-opcode
operand-type contracts, and the per-opcode operand checks.

The operand-type contract is what the interpreter checks each operand read
against, so the emitted table is the whole specification of those checks: one
table drives every position, and a position the table does not declare has no
check.  An opcode that takes operands but declares no contract therefore fails
the build outright rather than being silently unchecked.  The per-opcode check
macros are that same table, reshaped into one expansion per opcode so the
interpreter's case bodies test a known position against a known type rather
than looping over the instruction's positions.

The result type of an opcode-backed builtin is read from the type-signature
table, which is its authority, rather than declared a second time beside the
opcode.  The internal opcodes — the ones no builtin is backed by — are declared
here, because nothing else states what they produce.

Nothing under `menai` is imported: this runs from setup.py before the C
extension is compiled, so every input is parsed from source.

Usage:
    python -m tools.gen_opcode_defs
"""

import ast
import re
import sys
from pathlib import Path


# Source-position foldability masks, mirroring the named constants in
# menai_bytecode.py.  The generator resolves these names to their integer
# values so the emitted header carries plain numbers.
_MASK_NAMES = {
    "_FOLD_SRC0": 0b001,
    "_FOLD_SRC1": 0b010,
    "_FOLD_SRC2": 0b100,
    "_FOLD_SRC01": 0b011,
    "_FOLD_SRC012": 0b111,
}

_NONE_TYPE_NAMES = {"", "any", "None"}

# A types token of exactly this string declares that the opcode imposes no
# requirement on any position.  It is distinct from declaring no types at all,
# which means the contract has never been audited and no operand read of the
# opcode is justified by it.
_NO_REQUIREMENT = "-"

def _module_assignments(path: Path) -> dict[str, ast.expr]:
    """
    Return the module-level assignment for each name in a Python source file.

    Only simple `NAME = <expr>` and `NAME: <type> = <expr>` assignments are
    collected.  This is how the
    generator reads the compiler's tables without importing them.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    result: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                result[node.target.id] = node.value

            continue

        if not isinstance(node, ast.Assign):
            continue

        for target in node.targets:
            if isinstance(target, ast.Name):
                result[target.id] = node.value

    return result


def _type_names(base: Path) -> list[str]:
    """
    Return the ordered type names that the C MENAI_OPT_* identifiers number.

    The order is the numbering, so it is read from the one module that states
    it rather than restated here: a second copy would drift silently, and a
    drifted numbering misreads every declared type state.
    """
    path = base / "src" / "menai" / "bytecode" / "menai_type_codes.py"
    assignments = _module_assignments(path)
    names = assignments.get("TYPE_NAMES")
    if names is None:
        print(f"ERROR: TYPE_NAMES not found in {path}", file=sys.stderr)
        sys.exit(1)

    return [str(name) for name in ast.literal_eval(names)]


def _internal_result_types(base: Path) -> dict[str, str | None]:
    """
    Return the result type each internal opcode establishes, by member name.

    This table lives beside the type numbering rather than here so that the
    facts about a type are stated in one module.  A second copy of "what does
    this opcode establish" would let the two disagree, and the disagreement
    would surface only as a wrong entry in the generated header.
    """
    path = base / "src" / "menai" / "bytecode" / "menai_type_codes.py"
    table = _module_assignments(path).get("INTERNAL_RESULT_TYPES")
    if table is None:
        print(f"ERROR: INTERNAL_RESULT_TYPES not found in {path}", file=sys.stderr)
        sys.exit(1)

    return {
        str(name): None if kind is None else str(kind)
        for name, kind in ast.literal_eval(table).items()
    }


def _builtin_signatures(base: Path) -> dict[str, tuple[tuple[object, ...], object]]:
    """Return the builtin name to (argument types, result type) table."""
    path = base / "src" / "menai" / "bytecode" / "menai_type_signatures.py"
    signatures = _module_assignments(path).get("BUILTIN_TYPE_SIGNATURES")
    if signatures is None:
        print(f"ERROR: BUILTIN_TYPE_SIGNATURES not found in {path}", file=sys.stderr)
        sys.exit(1)

    return ast.literal_eval(signatures)


def _builtin_opcodes(base: Path) -> dict[str, str]:
    """
    Return the builtin name to Opcode member name table.

    Each registry entry is constructed as MenaiBuiltinInfo(Opcode.NAME, ...),
    so the opcode is the first argument of the constructor call.
    """
    path = base / "src" / "menai" / "menai_builtin_registry.py"
    builtins = _module_assignments(path).get("BUILTINS")
    if builtins is None:
        print(f"ERROR: BUILTINS not found in {path}", file=sys.stderr)
        sys.exit(1)

    result: dict[str, str] = {}
    if not isinstance(builtins, ast.Dict):
        print(f"ERROR: BUILTINS in {path} is not a dict literal", file=sys.stderr)
        sys.exit(1)

    for key, value in zip(builtins.keys, builtins.values):
        if key is None:
            continue

        if not isinstance(value, ast.Call) or not value.args:
            continue

        opcode = value.args[0]
        if not isinstance(opcode, ast.Attribute):
            continue

        result[str(ast.literal_eval(key))] = opcode.attr

    return result


def _check_result_types(
    opcode_names: list[str],
    signatures: dict[str, tuple[tuple[object, ...], object]],
    builtin_opcodes: dict[str, str],
    internal: dict[str, str | None],
) -> None:
    """
    Fail the generator unless every opcode's result type is accounted for.

    Either a builtin is backed by the opcode, in which case the signature table
    says what it produces, or it is an internal opcode declared in
    `INTERNAL_RESULT_TYPES`.  An opcode in neither table would silently
    establish nothing for its destination, so that is a build failure rather
    than a default.

    The facts are not emitted: nothing reads a result type at run time, so the
    table this used to produce had no consumer.  What is retained is the
    agreement it enforced, which is what catches an opcode added without
    deciding what it produces.
    """
    result: dict[str, str | None] = {}
    conflicts: list[str] = []
    for builtin_name, member in builtin_opcodes.items():
        if builtin_name not in signatures:
            print(f"ERROR: builtin {builtin_name!r} has no type signature",
                  file=sys.stderr)
            sys.exit(1)

        raw = signatures[builtin_name][1]
        kind = None if raw is None else str(raw)
        if member in result and result[member] != kind:
            conflicts.append(member)

        result[member] = kind

    if conflicts:
        print("ERROR: opcodes backed by builtins with differing result types: "
              + ", ".join(sorted(set(conflicts))), file=sys.stderr)
        sys.exit(1)

    for member, kind in internal.items():
        if member in result:
            print(f"ERROR: opcode {member} is both builtin-backed and declared "
                  f"internal", file=sys.stderr)
            sys.exit(1)

        result[member] = kind

    missing = sorted(set(opcode_names) - set(result))
    if missing:
        print("ERROR: no result type declared for opcode(s): "
              + ", ".join(missing)
              + " (add them to _INTERNAL_RESULT_TYPES or back them with a builtin)",
              file=sys.stderr)
        sys.exit(1)


def _parse_types(token: str) -> tuple[str, ...]:
    """
    Parse the inner text of an operand-type tuple into type names.

    Returns a tuple parallel to the opcode's operands, where an empty string
    stands for "this position imposes no requirement".
    """
    if not token.strip():
        return ()

    if token.strip().strip("'\"") == _NO_REQUIREMENT:
        return (_NO_REQUIREMENT,)

    names = []
    for element in token.split(","):
        name = element.strip().strip("'\"")
        names.append("" if name in _NONE_TYPE_NAMES else name)

    return tuple(names)


def main() -> None:
    """
    Read the Opcode enum from menai_bytecode.py and write C definitions to
    menai_vm_opcodes.h.
    """

    base = Path(__file__).resolve().parent.parent
    bytecode_path = base / "src" / "menai" / "bytecode" / "menai_bytecode.py"
    output_path = base / "src" / "menai" / "vm" / "menai_vm_opcodes.h"

    source = bytecode_path.read_text(encoding="utf-8")

    # Match: NAME = _op(<int>[, <arg_count>[, <const_mask>[, (<types>)]])
    # The later groups are optional.  const_mask may be a literal integer or a
    # named constant resolved via _MASK_NAMES; types is a tuple of type-name
    # literals or None.
    pattern = re.compile(
        r"^\s+([A-Z][A-Z0-9_]*)\s*=\s*_op\(\s*(\d+)"
        r"\s*(?:,\s*(\d+)"
        r"\s*(?:,\s*([A-Za-z0-9_]+)"
        r"\s*(?:,\s*\(([^)]*)\)\s*)?)?)?\)",
        re.MULTILINE,
    )
    matches = pattern.findall(source)

    if not matches:
        print("ERROR: No opcode definitions found", file=sys.stderr)
        sys.exit(1)

    # A parse regression that stops matching an entry would silently drop it
    # from a consensus-critical table, so the strict match set is checked
    # against a loose one that only requires the assignment.
    loose = re.findall(r"^\s+([A-Z][A-Z0-9_]*)\s*=\s*_op\(", source, re.MULTILINE)
    if len(loose) != len(matches):
        missing = sorted(set(loose) - {m[0] for m in matches})
        print(f"ERROR: parsed {len(matches)} of {len(loose)} opcode definitions; "
              f"unparsed: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    def resolve_mask(token: str) -> int:
        """Resolve a const_mask token — a named constant or a literal — to an int."""
        if token == "":
            return 0

        if token in _MASK_NAMES:
            return _MASK_NAMES[token]

        return int(token, 0)

    type_names = _type_names(base)
    type_numbers = {name: index + 1 for index, name in enumerate(type_names)}
    _check_result_types(
        loose,
        _builtin_signatures(base),
        _builtin_opcodes(base),
        _internal_result_types(base),
    )

    lines = [
        "/*",
        " * Opcode values — generated from menai_bytecode.py Opcode enum.",
        " * Do not edit this file by hand; regenerate with:",
        " *   python -m tools.gen_opcode_defs",
        " */",
        "#ifndef MENAI_VM_OPCODES_H",
        "#define MENAI_VM_OPCODES_H",
        "",
    ]

    for name, value, _arg_count, _const_mask, _types in matches:
        c_name = f"OP_{name}"
        lines.append(f"#define {c_name} {value}")

    max_val = int(matches[-1][1])
    lines.append("")
    lines.append(f"#define MENAI_HIGHEST_OPCODE {max_val}")
    lines.append("")

    # Foldability table: for each opcode, a 3-bit mask of which source positions
    # may hold a constant-pool index instead of a register.  Indexed by opcode
    # value; MENAI_OPCODE_COUNT bounds the table.
    lines.append("/*")
    lines.append(" * Per-opcode source-position foldability mask.  Bit i set means source")
    lines.append(" * position i may hold a constant-pool index instead of a register.")
    lines.append(" */")
    lines.append(f"#define MENAI_OPCODE_COUNT {max_val + 1}")
    lines.append("static const unsigned char MENAI_OPCODE_CONST_MASK[MENAI_OPCODE_COUNT] = {")
    for name, value, _arg_count, const_mask, _types in matches:
        mask = resolve_mask(const_mask)
        lines.append(f"    [{value}] = {mask},  /* {name} */")

    lines.append("};")
    lines.append("")

    # Opcode names in numeric order.  The artefact opcode-ABI digest is the
    # CRC-32 over these names, each followed by a NUL byte, so a reader
    # computes it from this table rather than keeping a second copy of the
    # names somewhere else.
    lines.append("/*")
    lines.append(" * Per-opcode name in numeric order.  The artefact opcode digest is the")
    lines.append(" * CRC-32 over these names, each followed by a single NUL byte.")
    lines.append(" */")
    lines.append("static const char *const MENAI_OPCODE_NAMES[MENAI_OPCODE_COUNT] = {")
    for name, value, _arg_count, _const_mask, _types in matches:
        lines.append(f'    [{value}] = "{name}",')

    lines.append("};")
    lines.append("")

    # Operand type constants.  MENAI_OPT_UNRESTRICTED means the opcode imposes
    # no requirement on that position, so a position left at zero is unchecked.
    lines.append("/*")
    lines.append(" * Operand type identifiers for the per-opcode operand-type contract.")
    lines.append(" * MENAI_OPT_UNRESTRICTED means the opcode imposes no requirement on the position.")
    lines.append(" */")
    lines.append("#define MENAI_OPT_UNRESTRICTED 0")
    for name in type_names:
        lines.append(f"#define MENAI_OPT_{name.upper()} {type_numbers[name]}")

    lines.append("")

    # Per-opcode operand checks.  Each macro expands to one inline tag test per
    # source position the opcode's contract declares, so an opcode's case body
    # runs the checks for its own positions only.  MENAI_CHECK_OPERAND is
    # defined by the interpreter, which owns the operand resolution and the
    # error a mismatch raises; a position the contract leaves unrestricted
    # expands to nothing.
    #
    # The foldability mask says which positions may hold a constant-pool index.
    # A position outside it never does, so its operand is resolved as a register
    # with no test of the tag bit: the validator rejects a tag bit the mask does
    # not permit, so the bit is zero in every instruction that can execute.
    # Passing the literal 0 rather than the bit lets the interpreter fold the
    # choice away.
    lines.append("/*")
    lines.append(" * Per-opcode operand checks: one inline tag test per declared source position.")
    lines.append(" * MENAI_CHECK_OPERAND is defined by the interpreter, and a position the contract")
    lines.append(" * leaves unrestricted expands to nothing.")
    lines.append(" */")
    for name, _value, _arg_count, const_mask, types_token in matches:
        declared = _parse_types(types_token)
        foldable = resolve_mask(const_mask)
        checks = [
            f"MENAI_CHECK_OPERAND(ci, regs, s{pos}, "
            f"{f'(tag) & {1 << pos}' if foldable & (1 << pos) else '0'}, "
            f"IS_MENAI_{type_name.upper()}, MENAI_OPT_{type_name.upper()})"
            for pos, type_name in enumerate(declared)
            if type_name not in ("", _NO_REQUIREMENT)
        ]
        params = "(ci, regs, s0, s1, s2, tag)"
        if not checks:
            lines.append(f"#define MENAI_CHECK_OP_{name}{params} do {{ }} while (0)")
            continue

        lines.append(f"#define MENAI_CHECK_OP_{name}{params} \\")
        for index, check in enumerate(checks):
            separator = ";" if index + 1 < len(checks) else ""
            lines.append(f"    {check}{separator}" + (" \\" if index + 1 < len(checks) else ""))

    lines.append("")

    # Totality of the contract is a property of the build rather than of a run.
    # An opcode with operands and no declaration has nothing a check can be
    # generated from, and every configuration reads the same table, so the build
    # that generates it refuses to compile rather than emitting an instruction
    # no check covers.  The set is known here, at generation time, which is why
    # the failure is a build failure and why it can name the opcodes.
    undeclared = [
        name for name, _value, arg_count, _const_mask, types_token in matches
        if int(arg_count or 0) > 0 and not _parse_types(types_token)
    ]
    if undeclared:
        lines.append(
            "#error \"opcode takes operands but declares no contract, so no check "
            "can be generated for it: " + ", ".join(undeclared) + "\""
        )
    else:
        lines.append("/* Every opcode with operands declares its contract. */")
    lines.append("")

    lines.append("#endif /* MENAI_VM_OPCODES_H */")
    lines.append("")

    output_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Generated {len(matches)} opcode defines in {output_path}")


if __name__ == "__main__":
    main()
