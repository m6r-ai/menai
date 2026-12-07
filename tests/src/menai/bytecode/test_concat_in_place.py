"""
An n-ary concat appends to its accumulator in place.

OP_STRING_CONCAT, OP_BYTES_CONCAT and OP_VECTOR_CONCAT each copy both operands
unless the result is written back into the receiver's own slot (dest == src0)
and the receiver is uniquely owned.  A loop that appends several pieces per
iteration therefore has to keep the accumulator as the receiver of a concat
whose result returns to the accumulator's slot, or every iteration copies the
whole accumulator and the loop is quadratic in its output length.

The desugarer folds (concat a b c) right-associated for exactly this reason, so
the accumulator — the value the loop already carries — is the receiver of the
outermost link.  These tests pin that shape.  The accumulator is a parameter,
so its slot is fixed before allocation and no later pass can repair a
left-associated fold.
"""

import pytest

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler
from menai_render.menai_render_walk import walk_code_objects

# Parameter slots are fixed: the first parameter takes slot 0, so the second
# one — the accumulator in each of these loops — takes slot 1.
_ACCUMULATOR_SLOT = 1

# opcode -> (call appending the arguments to `acc`, empty accumulator of that type)
_CASES = {
    Opcode.BYTES_CONCAT: (
        '(bytes-concat acc (string->bytes "ab") (string->bytes "cd"))',
        '(string->bytes "")',
    ),
    Opcode.STRING_CONCAT: (
        '(string-concat acc "ab" "cd")',
        '""',
    ),
    Opcode.VECTOR_CONCAT: (
        '(vector-concat acc (vector 1) (vector 2))',
        '(vector)',
    ),
}


def _compile(src: str):
    """Compile an expression to a code object."""
    return MenaiCompiler().compile(src)


def _concat_slots(code, opcode):
    """Return the (dest, src0) slot pairs of `opcode` anywhere in code."""
    found = []
    for visit in walk_code_objects(code):
        for word in visit.code.instructions:
            ins = unpack_instruction(word)
            if ins.opcode == opcode:
                found.append((ins.dest, ins.src0))

    return found


def _accumulator_loop(concat_call: str, empty: str) -> str:
    """Return a loop that applies `concat_call` to `acc` once per iteration."""
    return (
        "(let ((loop (lambda (n acc) (if (integer=? n 0) acc"
        f" (loop (integer- n 1) {concat_call})))))"
        f" (loop 1 {empty}))"
    )


class TestNAryConcatAppendsInPlace:
    """The outermost link of a folded n-ary concat writes into the accumulator."""

    @pytest.mark.parametrize("opcode", sorted(_CASES))
    def test_accumulator_is_the_receiver_of_the_outermost_link(self, opcode):
        """
        One link of the folded chain writes back into the accumulator's slot.

        The accumulator is the loop's parameter.  A left-associated fold gives
        every link a fresh destination, so no link can append in place and each
        one copies the whole accumulator; right-associated, the outermost link's
        destination is the accumulator's own slot.
        """
        concat_call, empty = _CASES[opcode]
        code = _compile(_accumulator_loop(concat_call, empty))
        pairs = _concat_slots(code, opcode)
        assert (_ACCUMULATOR_SLOT, _ACCUMULATOR_SLOT) in pairs, (
            f"no {opcode.name} writes back into the accumulator's slot: {pairs}"
        )

    def test_two_argument_concat_still_appends_in_place(self):
        """A plain two-argument concat appends in place, as it always has."""
        src = _accumulator_loop(
            '(bytes-concat acc (string->bytes "ab"))', '(string->bytes "")'
        )
        code = _compile(src)
        assert _concat_slots(code, Opcode.BYTES_CONCAT) == [
            (_ACCUMULATOR_SLOT, _ACCUMULATOR_SLOT)
        ]
