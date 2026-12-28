"""
Report what each opcode's case arm does about the operands it reads.

Every memory-safety assumption an opcode makes must be discharged by one of
three means (ADR-0094): checked and raised in the arm itself, proven
structurally by menai_validate, or safe by construction.  The check is written
in the arm, so this tool reads the arm: whether it reads an operand, and which
MENAI_ERR_* codes it raises.

It is an inventory, not a verdict: a row that reads an operand and raises
nothing is a candidate hole, and only reading the arm can confirm whether the
read is safe by construction — a predicate, for instance, must accept a value
of any type.

Usage:
    python -m tools.opcode_audit            # summary and the candidates
    python -m tools.opcode_audit --write    # also write docs/opcode_assumptions.md
"""

import re
import sys
from pathlib import Path

from menai.bytecode.menai_bytecode import Opcode

_ROOT = Path(__file__).resolve().parent.parent
_VM_SOURCE = _ROOT / "src" / "menai" / "vm" / "menai_vm_c.c"
_OUTPUT = _ROOT / "docs" / "opcode_assumptions.md"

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
    errors = sorted(set(re.findall(r"MENAI_ERR_[A-Z0-9_]+", arm)))
    reads_operand = "operand(" in arm

    candidate_hole = reads_operand and not errors

    return {
        "name": member.name,
        "value": int(member),
        "arg_count": member.arg_count(),
        "errors": ", ".join(code.removeprefix("MENAI_ERR_") for code in errors) or "-",
        "reads_operand": reads_operand,
        "candidate_hole": candidate_hole,
        "has_arm": bool(arm),
    }


def main(argv: list[str]) -> int:
    """Report the inventory and optionally write the markdown table."""
    source = _VM_SOURCE.read_text(encoding="utf-8")
    arms = case_arms(source)

    rows = [classify(member, arms.get(member.name, "")) for member in sorted(Opcode, key=int)]

    no_arm = sum(1 for row in rows if not row["has_arm"])
    holes = [row for row in rows if row["candidate_hole"]]

    print(f"opcodes                                    {len(rows)}")
    print(f"  with no case arm in menai_vm_c.c          {no_arm}")
    print(f"  reads an operand, raises nothing          {len(holes)}")
    for row in holes:
        print(f"    {row['value']:>3} {row['name']}")

    if "--write" in argv:
        lines = [
            "# Opcode assumptions",
            "",
            "Generated by `python -m tools.opcode_audit`.",
            "",
            "Each opcode is listed with what its case arm in `menai_vm_c.c` does: whether",
            "it reads an operand through `operand()`, and which `MENAI_ERR_*` codes it",
            "raises. A row that reads an operand and raises nothing is a **candidate",
            "hole** — it must be confirmed by reading the arm, because a read can still",
            "be safe by construction.",
            "",
            f"- opcodes: {len(rows)}",
            f"- with no case arm in menai_vm_c.c: {no_arm}",
            f"- candidate holes: {len(holes)}",
            "",
            "| # | opcode | args | raises | reads operand | candidate hole |",
            "|---|--------|------|--------|---------------|----------------|",
        ]
        for row in rows:
            lines.append(
                f"| {row['value']} | `{row['name']}` | {row['arg_count']} | "
                f"{row['errors']} | {'yes' if row['reads_operand'] else 'no'} | "
                f"{'**yes**' if row['candidate_hole'] else ''} |"
            )

        _OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {_OUTPUT.relative_to(_ROOT)}")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
