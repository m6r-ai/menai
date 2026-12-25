"""
Produce the first-pass opcode-assumption inventory for ADR-0091 D5.

Every memory-safety assumption an opcode makes must be discharged by one of
three means: declared in the operand-contract table (and therefore checked by a
MENAI_DEBUG_TYPES build), proven structurally by menai_validate, or checked and
raised at run time.  This tool reports, per opcode, what the table declares and
what the case arm in menai_vm_c.c does, so that a reviewer can find the rows
where nothing does.

It is an inventory, not a verdict: a row with no declaration, no runtime check
and an operand read is a candidate hole, and only reading the arm can confirm
whether the read is safe by construction.

Usage:
    python -m tools.opcode_audit            # summary and the first candidates
    python -m tools.opcode_audit --write    # also write docs/opcode_assumptions.md
"""

import re
import sys
from pathlib import Path

from menai.bytecode.menai_bytecode import Opcode

_ROOT = Path(__file__).resolve().parent.parent
_VM_SOURCE = _ROOT / "src" / "menai" / "vm" / "menai_vm_c.c"
_OUTPUT = _ROOT / "docs" / "opcode_assumptions.md"

_REVIEW = """
## Review — the 46 shape-review rows

Read every one of the 46 arms in `menai_vm_c.c`. All are safe by construction: they read only
fields whose validity follows from the declared operand type, and where a length takes part
in an access it is checked against the container's own length first. Grouped by what the arm
does:

* **Compare and equality** (`STRING_EQ_P`/`NEQ_P`/`LT_P`/`GT_P`/`LTE_P`/`GTE_P`,
  `DICT_EQ_P`/`NEQ_P`, `LIST_EQ_P`/`NEQ_P`, `SET_EQ_P`/`NEQ_P`, `STRUCT_EQ_P`/`NEQ_P`,
  `BYTES_EQ_P`/`NEQ_P`/`LT_P`/`GT_P`/`LTE_P`/`GTE_P`, `VECTOR_EQ_P`/`NEQ_P`,
  `ENUM_EQ_P`/`NEQ_P`) dispatch to the type's own equality or comparison helper, which
  reads only the object's own fields.

* **Length and emptiness** (`STRING_LENGTH`, `DICT_LENGTH`, `LIST_LENGTH`, `LIST_NULL_P`,
  `SET_LENGTH`, `BYTES_LENGTH`, `VECTOR_LENGTH`, `VECTOR_EMPTY_P`) read `->length` and
  nothing else.

* **Type accessors** (`STRUCT_TYPE`, `ENUM_TYPE`, `STRUCT_IS_INSTANCE_P`,
  `ENUM_IS_INSTANCE_P`) read the object's own type pointer or tag, which is non-NULL for
  any value the declaration admits.

* **Membership and search** (`LIST_MEMBER_P`, `LIST_INDEX`, `VECTOR_MEMBER_P`,
  `VECTOR_INDEX`, `STRING_INDEX`, `BYTES_INDEX`) walk the container's own length or its
  chain to the empty sentinel, and return `#none` when there is no match. `BYTES_INDEX`
  compares only while `nlen <= hlen`, and returns 0 for an empty needle.

* **Length-bounded comparison** (`STRING_PREFIX_P`, `STRING_SUFFIX_P`) compare the prefix
  or suffix length against the string's length before the `memcmp`, and the `memcmp` count
  is `length * sizeof(uint32_t)`, within the array either way.

* **Set containment** (`SET_SUBSET_P`) length-guards the subset walk and looks the member
  up in the superset's hash table, which was built with the set.

* **`BYTES_CRC32`** hashes `->data` for `->length` bytes.

No row needs a runtime check it does not have, and none is a hole.

The 12 candidate holes are all `*_P` predicates. Each applies only an `IS_MENAI_*` tag
test, which is tag-aware and cannot dereference an immediate, so declaring no requirement
is correct: a predicate must accept a value of any type.

## Review — the macro-expanded arms

The bytes multi-byte access family (`BYTES_NTH_*`, `BYTES_APPEND_*`, `BYTES_WITH_*`) and
the `ASSERT_*` guards have no `case OP_...:` line of their own: their arms are expanded
inside the switch from a macro — `BYTES_NTH_MULTI`, `BYTES_NTH_FLOAT`, `BYTES_APPEND_MULTI`,
`BYTES_APPEND_FLOAT`, `BYTES_WITH_MULTI`, `BYTES_WITH_FLOAT`, `DEFINE_ASSERT_OP`. The
inventory expands each invocation's macro body so the arm is read like any other, and no
opcode is left without one.

The bytes arms read every operand through `operand()`, check the offset against the
buffer's length and raise `MENAI_ERR_OFFSET_OUT_OF_BOUNDS`; the append and write families
also raise `MENAI_ERR_VALUE_OUT_OF_RANGE` for a value that does not fit the width, and all
of them raise `MENAI_ERR_NOMEM` where they allocate. The assert arms test the operand's
tag and raise `MENAI_ERR_TYPE_MISMATCH`. Both families discharge their assumptions at run
time.
"""


def split_arguments(text: str) -> list[str]:
    """Split a macro argument list on the commas that are not inside parentheses."""
    arguments: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1

        elif char == ")":
            depth -= 1

        if char == "," and depth == 0:
            arguments.append("".join(current).strip())
            current = []

        else:
            current.append(char)

    tail = "".join(current).strip()
    if tail:
        arguments.append(tail)

    return arguments


def matching_paren(source: str, open_index: int) -> int:
    """Return the index just past the ')' matching the '(' at open_index, or -1."""
    depth = 0
    for index in range(open_index, len(source)):
        if source[index] == "(":
            depth += 1

        elif source[index] == ")":
            depth -= 1
            if depth == 0:
                return index + 1

    return -1


def macro_definitions(source: str) -> list[tuple[str, list[str], str, int, int]]:
    """Return (name, parameters, body, start, end) for each defined macro."""
    definitions: list[tuple[str, list[str], str, int, int]] = []
    pattern = re.compile(r"^[ \t]*#define[ \t]+([A-Za-z_][A-Za-z0-9_]*)\(([^()]*)\)[ \t]*\\\n", re.MULTILINE)
    for match in pattern.finditer(source):
        end = match.end()
        while end < len(source):
            newline = source.find("\n", end)
            line = source[end:] if newline < 0 else source[end:newline]
            end = len(source) if newline < 0 else newline + 1
            if not line.rstrip().endswith("\\"):
                break

        parameters = [parameter.strip() for parameter in match.group(2).split(",") if parameter.strip()]
        body = source[match.end():end].replace("\\\n", "\n")
        definitions.append((match.group(1), parameters, body, match.start(), end))

    return definitions


def expand_macro(body: str, parameters: list[str], arguments: list[str]) -> str:
    """Substitute a macro's arguments into its body, resolving token pasting."""
    expanded = body
    for parameter, argument in zip(parameters, arguments):
        expanded = re.sub(rf"\b{re.escape(parameter)}\b", argument.replace("\\", "\\\\"), expanded)

    return expanded.replace("##", "")


def macro_arms(
    source: str, definitions: list[tuple[str, list[str], str, int, int]]
) -> list[tuple[str, int, str]]:
    """Return (opcode name, position, arm text) for each arm an invocation generates."""
    arms: list[tuple[str, int, str]] = []
    for name, parameters, body, start, end in definitions:
        pattern = re.compile(rf"\b{re.escape(name)}\s*\(")
        for match in pattern.finditer(source):
            if start <= match.start() < end:
                continue

            closing = matching_paren(source, match.end() - 1)
            if closing < 0:
                continue

            arguments = split_arguments(source[match.end():closing - 1])
            if len(arguments) != len(parameters):
                continue

            expanded = expand_macro(body, parameters, arguments)
            case = re.search(r"case\s+OP_([A-Z0-9_]+)\s*:", expanded)
            if case is not None:
                arms.append((case.group(1), match.start(), expanded[case.start():]))

    return arms


def case_arms(source: str) -> dict[str, str]:
    """Return the text of each `case OP_NAME:` arm, the longest when a name repeats."""
    positions = [(match.group(1), match.start()) for match in re.finditer(r"case OP_([A-Z0-9_]+)\s*:", source)]
    definitions = macro_definitions(source)
    generated = macro_arms(source, definitions)
    starts = sorted(
        [position for _, position in positions]
        + [position for _, position, _ in generated]
        + [start for _, _, _, start, _ in definitions]
    )

    arms: dict[str, str] = {}
    for name, start in positions:
        following = [position for position in starts if position > start]
        end = following[0] if following else len(source)
        arm = source[start:end]
        if name not in arms or len(arm) > len(arms[name]):
            arms[name] = arm

    for name, _, arm in generated:
        if name not in arms or len(arm) > len(arms[name]):
            arms[name] = arm

    return arms


def code_only(text: str) -> str:
    """Return the text with C comments removed, so that prose is not read as code."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", text)


def classify(member: Opcode, arm: str) -> dict[str, object]:
    """Return the inventory row for one opcode."""
    arm = code_only(arm)
    declared = tuple(member.operand_types())
    has_declaration = any(kind not in (None, "any") for kind in declared)
    errors = sorted(set(re.findall(r"MENAI_ERR_[A-Z0-9_]+", arm)))
    reads_operand = "operand(" in arm
    reads_value_operand = reads_operand and has_declaration

    candidate_hole = reads_operand and not has_declaration and not errors
    containers = {"string", "bytes", "vector", "list", "dict", "set", "struct", "enum"}
    declared_kinds = {kind for kind in declared if kind}
    shape_review = (
        reads_operand and has_declaration and bool(declared_kinds & containers) and not errors
    )

    return {
        "name": member.name,
        "value": int(member),
        "arg_count": member.arg_count(),
        "declared": ", ".join(kind if kind else "-" for kind in declared) or "-",
        "has_declaration": has_declaration,
        "errors": ", ".join(code.removeprefix("MENAI_ERR_") for code in errors) or "-",
        "reads_operand": reads_operand,
        "reads_value_operand": reads_value_operand,
        "candidate_hole": candidate_hole,
        "shape_review": shape_review,
        "has_arm": bool(arm),
    }


def main(argv: list[str]) -> int:
    """Report the inventory and optionally write the markdown table."""
    source = _VM_SOURCE.read_text(encoding="utf-8")
    arms = case_arms(source)

    rows = [classify(member, arms.get(member.name, "")) for member in sorted(Opcode, key=int)]

    declared = sum(1 for row in rows if row["has_declaration"])
    undeclared = len(rows) - declared
    no_arm = sum(1 for row in rows if not row["has_arm"])
    holes = [row for row in rows if row["candidate_hole"]]
    shape = [row for row in rows if row["shape_review"]]

    print(f"opcodes                              {len(rows)}")
    print(f"  with a declared operand contract   {declared}")
    print(f"  with no declaration in the table    {undeclared}")
    print(f"  with no case arm in menai_vm_c.c    {no_arm}")
    print(f"  undeclared, reads an operand, raises nothing   {len(holes)}")
    for row in holes:
        print(f"    {row['value']:>3} {row['name']}")

    print(f"  container-typed operand, no runtime check      {len(shape)}")
    for row in shape:
        print(f"    {row['value']:>3} {row['name']}  [{row['declared']}]")


    if "--write" in argv:
        lines = [
            "# Opcode assumptions — first-pass inventory",
            "",
            "Generated by `python -m tools.opcode_audit` for ADR-0091 D5.",
            "",
            "Each opcode of the operand-contract table (`MENAI_OPCODE_OPERAND_TYPES`) is listed with",
            "what the table declares, and what its case arm in `menai_vm_c.c` does: whether it reads",
            "an operand through `operand()`, and which `MENAI_ERR_*` codes it raises. A row that",
            "reads an operand, declares nothing and raises nothing is a **candidate hole** — it must",
            "be confirmed by reading the arm, because a read can still be safe by construction.",
            "",
            f"- opcodes: {len(rows)}",
            f"- with a declared operand contract: {declared}",
            f"- with no declaration in the table: {undeclared}",
            f"- with no case arm in menai_vm_c.c: {no_arm}",
            f"- candidate holes: {len(holes)}",
            f"- container-typed operands with no runtime check: {len(shape)}",
            "",
            "| # | opcode | args | declared contract | raises | reads operand | candidate hole | shape review |",
            "|---|--------|------|-------------------|--------|---------------|----------------|--------------|",
        ]
        for row in rows:
            lines.append(
                f"| {row['value']} | `{row['name']}` | {row['arg_count']} | {row['declared']} | "
                f"{row['errors']} | {'yes' if row['reads_operand'] else 'no'} | "
                f"{'**yes**' if row['candidate_hole'] else ''} | "
                f"{'**yes**' if row['shape_review'] else ''} |"
            )

        _OUTPUT.write_text("\n".join(lines) + "\n" + _REVIEW.lstrip("\n"), encoding="utf-8")
        print(f"wrote {_OUTPUT.relative_to(_ROOT)}")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
