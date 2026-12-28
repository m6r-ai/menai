"""
Tests for the numbered operand types a failing VM operand check reports.

The C VM checks every operand its opcode reads against the type that read
requires, and records the type it required as a MENAI_OPT_* number
(ADR-0094).  `TYPE_NAMES` is that numbering and `_TYPE_EXPECTATIONS` is what
turns a number back into words, so a type in the numbering with no phrase would
raise a type mismatch that names no type.

The packed instruction word carries three source operands and no more, so an
opcode declaring a fourth would have its last operand dropped silently.
"""

from menai.bytecode.menai_bytecode import Opcode
from menai.bytecode.menai_type_codes import TYPE_NAMES
from menai.vm.menai_vm_errors import _TYPE_EXPECTATIONS


# The number of source operands a packed instruction can carry: `pack_instruction`
# encodes src0, src1 and src2 and nothing beyond them.
#
ENCODED_OPERAND_COUNT = 3


class TestOperandTypes:
    """The numbered operand types and the fields an instruction can carry."""

    def test_every_numbered_type_has_an_expectation_phrase(self):
        """Each type the tables number has a phrase for the type-mismatch message.

        A failing operand check reports the type it required as the number the
        tables give it, and `_TYPE_EXPECTATIONS` is what turns that number back into
        words.  A type added to the numbering without a phrase would raise a type
        mismatch that names no type, so the omission is caught here.
        """
        unphrased = [name for name in TYPE_NAMES if name not in _TYPE_EXPECTATIONS]

        assert unphrased == []

    def test_every_declared_position_is_within_the_encoded_fields(self):
        """No opcode declares more operands than an instruction can encode.

        A position beyond the three the instruction word carries could not be
        packed and would be read from nowhere, so the limit is asserted rather
        than assumed.
        """
        overlong = [
            (opcode.name, opcode.arg_count())
            for opcode in Opcode
            if opcode.arg_count() > ENCODED_OPERAND_COUNT
        ]

        assert overlong == []
