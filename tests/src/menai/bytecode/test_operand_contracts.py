"""
Tests for the per-opcode operand-type contracts.

`Opcode.operand_types()` is the projection of `BUILTIN_TYPE_SIGNATURES` into the VM:
it states what each opcode assumes about each of its operands, and
`tools/gen_opcode_defs.py` emits it into the C tables that a debug build's checks
are generated from.  The signature table remains the authority, so a contract that
disagrees with it is a bug in the projection rather than in the contract.

An undeclared contract is not a safe default: a position nothing describes has no
check, so the build that emits the tables refuses to compile while one exists.  The
assertion below is what keeps that true as opcodes are added.

A MENAI_DEBUG_TYPES build checks every position a contract declares against the
value the opcode receives, so a type in the numbering with no check in the VM, or a
declaration on a position the opcode cannot encode, would leave part of the
contract unenforced.  Both are asserted here.
"""

import re
from pathlib import Path

from menai.bytecode.menai_bytecode import Opcode
from menai.bytecode.menai_type_codes import TYPE_NAMES
from menai.bytecode.menai_type_signatures import BUILTIN_TYPE_SIGNATURES
from menai.menai_builtin_registry import BUILTINS


#
# The number of source operands a packed instruction can carry: `pack_instruction`
# encodes src0, src1 and src2, and the debug build's check iterates the same three
# positions.  A contract may not declare a position beyond this, because no check
# would run for it.
#
ENCODED_OPERAND_COUNT = 3


def _vm_source() -> str:
    """
    Return the source of the VM file that holds the debug operand checks.

    The path is derived from this file rather than from the working directory, so
    the test reads the tree it belongs to however pytest was invoked.
    """
    base = Path(__file__).resolve().parents[4]

    return (base / "src" / "menai" / "vm" / "menai_vm_c.c").read_text(encoding="utf-8")


class TestOperandContracts:
    """The declared operand contracts, and their agreement with the signature table."""

    def test_builtin_contracts_agree_with_the_signature_table(self):
        """Every projectable opcode-backed builtin declares its signature's operand types."""
        checked = 0

        for name, info in BUILTINS.items():
            arg_types, _result_type = BUILTIN_TYPE_SIGNATURES[name]
            if len(arg_types) != info.opcode.arg_count():
                continue

            expected = tuple(None if t in ('any', None) else t for t in arg_types)
            assert info.opcode.operand_types() == expected, name
            checked += 1

        assert checked > 200

    def test_every_opcode_with_operands_declares_a_contract(self):
        """No opcode that takes an operand is left without a declared contract.

        An undeclared opcode is not a safe default: nothing describes what its
        operands must be, so no check can be generated for them and no guard can
        be justified.  This asserts the property that makes the contract total.
        """
        undeclared = [
            opcode.name for opcode in Opcode
            if opcode.arg_count() > 0 and not opcode.operand_types()
        ]

        assert undeclared == []

    def test_string_operands_are_declared_string(self):
        """The string accessors that reinterpret their operand declare it, for example."""
        assert Opcode.STRING_LENGTH.operand_types() == ('string',)
        assert Opcode.STRING_NTH.operand_types() == ('string', 'integer')
        assert Opcode.BYTES_NTH.operand_types() == ('bytes', 'integer')

    def test_every_numbered_type_has_a_debug_check(self):
        """Each type the tables number has a case in the VM's debug checker.

        This reads the checker's source rather than exercising it, so it proves that
        a case is written, not that it is reachable: a case that is commented out or
        behind a condition still matches.  It is a guard against adding a type to the
        numbering and forgetting the check, and the debug build is what proves the
        rest.
        """
        source = _vm_source()
        unchecked = [
            name for name in TYPE_NAMES
            if not re.search(rf"\bcase MENAI_OPT_{name.upper()}\s*:", source)
        ]

        assert unchecked == []

    def test_declarations_fit_the_operands_they_describe(self):
        """No contract declares a type for a position the opcode does not encode.

        A declaration on a position beyond the opcode's operand count is neither a
        source operand nor an immediate the instruction encodes, so it describes
        nothing the debug build can check: it is a typo rather than a contract.

        Whether a declared position holds a value rather than an immediate is not
        stated anywhere in Python, so it cannot be checked here; it is an authoring
        rule, stated on `_op`.
        """
        overlong = [
            (opcode.name, opcode.arg_count(), opcode.operand_types())
            for opcode in Opcode
            if len(opcode.operand_types()) > opcode.arg_count()
        ]

        assert overlong == []

    def test_every_declared_position_is_within_the_encoded_fields(self):
        """No opcode declares more operands than an instruction can encode.

        The debug build checks positions 0 to 2, because that is all an
        instruction word carries: `pack_instruction` has src0, src1 and src2
        and nothing beyond them.  A contract declaring a fourth operand would
        be silently unchecked there, so the limit is asserted rather than
        assumed.
        """
        overlong = [
            (opcode.name, opcode.arg_count())
            for opcode in Opcode
            if opcode.arg_count() > ENCODED_OPERAND_COUNT
        ]

        assert overlong == []
