"""
Tests for the per-opcode operand-type contracts.

`Opcode.operand_types()` is the projection of `BUILTIN_TYPE_SIGNATURES` into the VM:
it states what each opcode assumes about each of its operands, and
`tools/gen_opcode_defs.py` emits it into the C tables that a debug build's checks
are generated from.  The signature table remains the authority, so a contract that
disagrees with it is a bug in the projection rather than in the contract.

An undeclared contract is not a safe default.  The generated "declared" flag exists
so that a position nothing describes is a build failure, and the assertion below is
what keeps that true as opcodes are added.
"""

from menai.bytecode.menai_bytecode import Opcode
from menai.bytecode.menai_type_signatures import BUILTIN_TYPE_SIGNATURES
from menai.menai_builtin_registry import BUILTINS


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
