"""
Report what the compiled artefacts of the repository's Menai programs contain.

Answers the measurements ADR-0092 leaves open: which value kinds a constant pool holds,
whether a constant ever refers to a code object, how large each field gets, whether the
parameter names are redundant with the count, and what shape the jump tables take. With
`--round-trip` it also checks that every program survives being encoded, decoded and encoded
again to the same bytes. Run as `python -m tools.corpus_walk [path ...]`; paths default to the
whole repository.
"""

import argparse
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from menai import Menai, MenaiError
from menai.bytecode.menai_artifact import decode, encode
from menai.bytecode.menai_bytecode import CodeObject, Opcode, unpack_instruction
from menai.testing import support_module_dir

_SKIP_DIRECTORIES = frozenset({".git", "venv", "build", "__pycache__", "htmlcov", ".mypy_cache", ".pytest_cache"})

# Mirrors MAX_FRAME_DEPTH in menai_vm_c.c, the depth the VM will run to.
_MAX_FRAME_DEPTH = 1024

# The register file is an array of MenaiValue pointers.
_BYTES_PER_SLOT = 8


def find_programs(roots: list[Path]) -> list[Path]:
    """
    Return every Menai source file under the given roots, sorted.

    Test suites end in `.test.menai` and are included: they are ordinary programs that
    happen to call an assertion module.
    """
    found: list[Path] = []
    for root in roots:
        if root.is_file():
            found.append(root)
            continue

        for path in root.rglob("*.menai"):
            if not any(part in _SKIP_DIRECTORIES for part in path.parts):
                found.append(path)

    return sorted(set(found))


def walk(code: CodeObject, depth: int = 0) -> Iterator[tuple[CodeObject, int]]:
    """Yield every code object reachable from `code`, with its depth below the root."""
    yield code, depth
    for child in code.code_objects:
        yield from walk(child, depth + 1)


@dataclass
class Corpus:
    """Accumulated measurements over every compiled program."""

    programs: int = 0
    failures: list[str] = field(default_factory=list)
    code_objects: int = 0
    instructions: int = 0
    constants: int = 0
    constant_kinds: Counter[str] = field(default_factory=Counter)
    code_object_constants: int = 0
    variadic_functions: int = 0
    capturing_functions: int = 0
    max_captures: int = 0
    max_depth: int = 0
    jump_tables: int = 0
    jump_table_entries: int = 0
    max_jump_table_entries: int = 0
    max_code_len: int = 0
    max_constants: int = 0
    max_children: int = 0
    max_locals: int = 0
    max_total_slots: int = 0
    max_pool_index_used: int = 0
    metadata_mismatches: list[str] = field(default_factory=list)
    bad_pool_references: int = 0
    words_per_program: list[int] = field(default_factory=list)
    artefacts: int = 0
    artefact_bytes: int = 0
    largest_artefact: int = 0
    round_trip_failures: list[str] = field(default_factory=list)
    sections: Counter[str] = field(default_factory=Counter)

    def add_program(self, source: Path, code: CodeObject) -> None:
        """Record one compiled program."""
        self.programs += 1
        words = 0
        for code_object, depth in walk(code):
            words += len(code_object.instructions)
            self._add_code_object(source, code_object, depth)

        self.words_per_program.append(words)

    def add_round_trip(self, source: Path, code: CodeObject) -> None:
        """
        Encode a program, decode it, and check the result re-encodes to the same bytes.

        Byte equality is the property the format needs: it proves the decode preserved every
        field the encoder writes, and that encoding is canonical. A structural comparison on
        top would only add a diagnosis, and a CodeObject comparison is recursive, so the
        mismatch is reported by size instead.
        """
        encoded = encode(code)
        self.artefacts += 1
        self.artefact_bytes += len(encoded)
        self.largest_artefact = max(self.largest_artefact, len(encoded))
        try:
            again = encode(decode(encoded))

        except MenaiError as exc:
            self.round_trip_failures.append(f"{source}: {type(exc).__name__}: {exc}")
            return

        if again != encoded:
            self.round_trip_failures.append(f"{source}: re-encoding differs ({len(encoded)} then {len(again)} bytes)")

    def add_sizes(self, code: CodeObject) -> None:
        """
        Accumulate where an artefact's bytes go, by section.

        Everything with a fixed size is counted from the structures; the constant pool is the
        remainder, so nothing here re-derives how a value is encoded and there is no second
        source of truth for value sizes. The diagnostics table is measured by encoding without
        it. This is what answers whether a variable-length encoding could save anything.
        """
        encoded = encode(code)
        units = [unit for unit, _depth in walk(code)]
        fixed = {
            "header": 40,
            "instruction words": 8 * sum(len(unit.instructions) for unit in units),
            "unit records": 57 * len(units),
            "child indices": 8 * sum(len(unit.code_objects) for unit in units),
            "jump tables": sum(
                24 + 8 * len(targets)
                for unit in units
                for _minimum, _default, targets in unit.jump_tables
            ),
            "pool counts": 8 * len(units),
            "diagnostics": len(encoded) - len(encode(code, diagnostics=False)),
        }
        fixed["constants"] = len(encoded) - sum(fixed.values())
        for name, size in fixed.items():
            self.sections[name] += size

    def _add_code_object(self, source: Path, code: CodeObject, depth: int) -> None:
        """Record one code object of a program."""
        self.code_objects += 1
        self.instructions += len(code.instructions)
        self.constants += len(code.constants)
        self.max_depth = max(self.max_depth, depth)
        self.max_code_len = max(self.max_code_len, len(code.instructions))
        self.max_constants = max(self.max_constants, len(code.constants))
        self.max_children = max(self.max_children, len(code.code_objects))
        self.max_locals = max(self.max_locals, code.local_count)
        self.max_captures = max(self.max_captures, len(code.free_vars))
        self.max_total_slots = max(self.max_total_slots, code.local_count + code.outgoing_arg_slots)

        for constant in code.constants:
            self.constant_kinds[constant.type_name()] += 1
            if isinstance(getattr(constant, "bytecode", None), CodeObject):
                self.code_object_constants += 1

        if code.is_variadic:
            self.variadic_functions += 1

        if code.free_vars:
            self.capturing_functions += 1

        for _minimum, _default, targets in code.jump_tables:
            self.jump_tables += 1
            self.jump_table_entries += len(targets)
            self.max_jump_table_entries = max(self.max_jump_table_entries, len(targets))

        if len(code.param_names) != code.param_count:
            self.metadata_mismatches.append(
                f"{source}: {code.name} has {code.param_count} parameters and {len(code.param_names)} names"
            )

        for word in code.instructions:
            instr = unpack_instruction(word)
            for position in range(Opcode(instr.opcode).arg_count()):
                if not (instr.tag >> position) & 1:
                    continue

                index = (instr.src0, instr.src1, instr.src2)[position]
                self.max_pool_index_used = max(self.max_pool_index_used, index)
                if index >= len(code.constants):
                    self.bad_pool_references += 1


def median(values: list[int]) -> int:
    """Return the median of a non-empty list."""
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def report(corpus: Corpus) -> None:
    """Print the measurements."""
    def line(label: str, value: object) -> None:
        """Print one right-aligned measurement."""
        print(f"  {label:<44}{str(value):>10}")

    print("Scale")
    line("programs compiled", corpus.programs)
    line("programs that failed to compile", len(corpus.failures))
    line("code objects", corpus.code_objects)
    line("instructions", corpus.instructions)
    line("constant pool entries", corpus.constants)
    line("instruction words, median program", median(corpus.words_per_program) if corpus.words_per_program else 0)
    line("instruction words, largest program", max(corpus.words_per_program, default=0))

    print()
    print("Constant pool kinds")
    for kind, count in corpus.constant_kinds.most_common():
        line(kind, count)

    print()
    print("References")
    line("constants that are code objects", corpus.code_object_constants)
    line("functions with captures", corpus.capturing_functions)
    line("variadic functions", corpus.variadic_functions)
    line("deepest child nesting", corpus.max_depth)

    print()
    print("Field maxima")
    line("instructions in one code object", corpus.max_code_len)
    line("constants in one code object", corpus.max_constants)
    line("largest constant-pool index used", corpus.max_pool_index_used)
    line("child code objects in one code object", corpus.max_children)
    line("local_count", corpus.max_locals)
    line("captures", corpus.max_captures)
    line("local_count + outgoing_arg_slots", corpus.max_total_slots)
    line("jump tables", corpus.jump_tables)
    line("jump table entries", corpus.jump_table_entries)
    line("entries in one jump table", corpus.max_jump_table_entries)

    print()
    print("Frame register file")
    line("frame depth the VM will run to", _MAX_FRAME_DEPTH)
    line("worst-case slots", _MAX_FRAME_DEPTH * corpus.max_total_slots)
    worst_bytes = _MAX_FRAME_DEPTH * corpus.max_total_slots * _BYTES_PER_SLOT / (1024 * 1024)
    line("worst-case size at 8 bytes per slot", f"{worst_bytes:.1f} MiB")

    print()
    print("Metadata")
    line("parameter name/count disagreements", len(corpus.metadata_mismatches))
    for note in corpus.metadata_mismatches[:10]:
        print(f"    {note}")

    line("constant indices outside the pool", corpus.bad_pool_references)

    if corpus.artefacts:
        print()
        print("Round trip")
        line("artefacts encoded, decoded and re-encoded", corpus.artefacts)
        line("round-trip failures", len(corpus.round_trip_failures))
        line("artefact bytes, total", corpus.artefact_bytes)
        line("artefact bytes, largest", corpus.largest_artefact)
        for note in corpus.round_trip_failures[:10]:
            print(f"    {note}")

    if corpus.sections:
        total = sum(corpus.sections.values())
        print()
        print("Where the bytes go")
        for name, size in corpus.sections.most_common():
            print(f"  {name:<44}{size:>10}  {100 * size / total:5.1f}%")

    if corpus.failures:
        print()
        print("Failures")
        for failure in corpus.failures:
            print(f"  {failure}")


def main(argv: list[str]) -> int:
    """Compile every program under the given roots and report the measurements."""
    parser = argparse.ArgumentParser(description="Report what the compiled Menai artefacts contain.")
    parser.add_argument("paths", nargs="*", type=Path, help="files or directories to walk (default: the repository)")
    parser.add_argument("--round-trip", action="store_true", help="check every artefact re-encodes to the same bytes")
    parser.add_argument("--sizes", action="store_true", help="report where an artefact's bytes go, by section")
    parser.add_argument("--artefacts", type=Path, help="write one artefact per program to this directory")
    arguments = parser.parse_args(argv[1:])

    roots = arguments.paths or [Path(".")]
    programs = find_programs(roots)
    if not programs:
        print("no Menai programs found", file=sys.stderr)
        return 1

    corpus = Corpus()
    for path in programs:
        module_path = Menai.build_module_path(str(path.parent))
        support = support_module_dir()
        if support is not None:
            module_path.append(str(support))

        try:
            code = Menai(module_path=module_path).compile(path.read_text(encoding="utf-8"))

        except (MenaiError, OSError) as exc:
            message = str(exc).strip().splitlines()
            corpus.failures.append(f"{path}: {message[0] if message else type(exc).__name__}")
            continue

        corpus.add_program(path, code)
        if arguments.round_trip:
            corpus.add_round_trip(path, code)

        if arguments.sizes:
            corpus.add_sizes(code)

        if arguments.artefacts:
            arguments.artefacts.mkdir(parents=True, exist_ok=True)
            (arguments.artefacts / f"{path.name}.mnar").write_bytes(encode(code))

    report(corpus)
    return 1 if corpus.failures or corpus.round_trip_failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
