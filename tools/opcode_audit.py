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

## Review — opcodes with no literal case arm

The 79 opcodes with no `case OP_...:` line are the bytes multi-byte access family
(`BYTES_NTH_*`, `BYTES_APPEND_*`, `BYTES_WITH_*`) and the `ASSERT_*` family. They are
expanded from macros inside the switch — `BYTES_NTH_MULTI`, `BYTES_WITH_MULTI`,
`DEFINE_ASSERT_OP` — so this tool's regex does not see them.

Read by hand: the bytes arms check the offset against the buffer's length and raise
`MENAI_ERR_OFFSET_OUT_OF_BOUNDS`, and the assert arms test the operand's tag and raise
`MENAI_ERR_TYPE_MISMATCH`, so both families discharge their assumptions at run time.
Teaching the tool to expand the macros is left as follow-up.
"""


def case_arms(source: str) -> dict[str, str]:
    """Return the text of each `case OP_NAME:` arm, the longest when a name repeats."""
    positions = [(match.group(1), match.start()) for match in re.finditer(r"case OP_([A-Z0-9_]+)\s*:", source)]
    arms: dict[str, str] = {}
    for index, (name, start) in enumerate(positions):
        end = positions[index + 1][1] if index + 1 < len(positions) else len(source)
        arm = source[start:end]
        if name not in arms or len(arm) > len(arms[name]):
            arms[name] = arm

    return arms


def classify(member: Opcode, arm: str) -> dict[str, object]:
    """Return the inventory row for one opcode."""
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
