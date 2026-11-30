"""
The emitter chooses MOVE where a staged copy consumes its source.

A staged copy is the copy the emitter inserts to put an operand into the
outgoing argument zone.  It may be a transfer only when the instruction is the
last use of the operand's definition, so these tests pin the cases where it is
not: a register read twice by the same instruction, a register the instruction
reads itself, and a value that is live across a loop's back edge.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


def _count_op_direct(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` alone, ignoring nested objects."""
    return sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)


def _compile(src: str):
    return MenaiCompiler().compile(src)


class TestStagedCopyIsATransfer:
    """A staged copy that is the last use becomes a MOVE."""

    def test_dead_argument_is_transferred(self):
        """
        A call between a closure's definition and the call that consumes it is
        a barrier, so the closure register stays in a local slot and has to be
        staged.  The second call is its last use, so that staging is a transfer.
        """
        src = """
        (let ((offset 0))
          (lambda (apply-f lst)
            (let ((threshold (list-nth lst offset)))
              (let ((pred (lambda (x) (integer<? x threshold))))
                (let ((mapped (apply-f (lambda (x) (integer+ x 1)) lst)))
                  (list-length (apply-f pred mapped)))))))
        """
        code = _compile(src)
        # The param lst is staged by a copy (a parameter has no definition to be
        # last used); the closure is staged by a transfer.
        assert _count_op(code, Opcode.COPY) == 1
        assert _count_op(code, Opcode.MOVE) == 1


class TestStagedCopyStaysACopy:
    """A staged copy stays a copy wherever the value is still needed."""

    def test_repeated_argument_is_copied(self):
        """
        (list v v) stages v twice at one instruction, so only the second staging
        could consume it.  The first must copy: a transfer would clear the slot
        the second reads.
        """
        src = """
        (lambda (lst)
          (let ((v (list-nth lst 0)))
            (let ((f (lambda (n l) (if (integer=? n 0) l (f (integer- n 1) l)))))
              (list v v (f 3 v)))))
        """
        code = _compile(src)
        # v is read three times: two stagings for MAKE_LIST and one for the
        # call.  The first two must copy; the last may transfer.
        assert _count_op(code, Opcode.COPY) == 2
        assert _count_op(code, Opcode.MOVE) == 1

    def test_hoisted_value_is_copied(self):
        """
        A value defined before a loop and read inside it must survive the back
        edge, so its staging copy cannot be a transfer even though it is the
        last use in the instruction list.
        """
        src = """
        (let ((outer
                  (lambda (n acc)
                    (if (integer<=? n 0)
                        acc
                        (outer (integer- n 1)
                               (list-prepend acc (inner n 0))))))
                 (inner
                  (lambda (n acc)
                    (if (integer<=? n 0)
                        acc
                        (inner (integer- n 1) (integer+ acc n))))))
          (outer 3 (list)))
        """
        code = _compile(src)
        # The counter is hoisted out of the loop and re-read on every
        # iteration, so its staging copy cannot be a transfer.  The zero the
        # second argument is staged from is a constant, so it is written
        # straight into the outgoing slot by a LOAD_CONST instead.
        assert _count_op_direct(code, Opcode.MOVE) == 0
        assert _count_op_direct(code, Opcode.COPY) == 1

    def test_parameter_is_copied(self):
        """
        A parameter has no definition instruction, so its last use cannot be
        established and its staging copy is always a copy.
        """
        src = """
        (let ((f (lambda (n lst) (if (integer=? n 0) lst (f (integer- n 1) lst)))))
          (lambda (v) (f 3 v)))
        """
        code = _compile(src)
        assert _count_op(code, Opcode.COPY) == 1
        assert _count_op(code, Opcode.MOVE) == 0


class TestTransferResultIsCorrect:
    """A transfer must not change the value a program computes."""

    def test_repeated_element_keeps_both_copies(self):
        """(list v v) with v dead afterwards produces two equal elements."""
        from menai import Menai
        menai = Menai()
        result = menai.evaluate("""
        (let ((v (list 1 2)))
          (list v v))
        """)
        assert str(result) == "[[1, 2], [1, 2]]"

    def test_repeated_call_argument(self):
        """A value passed twice to one call arrives intact both times."""
        from menai import Menai
        menai = Menai()
        result = menai.evaluate("""
        (let ((f (lambda (n a b) (if (integer=? n 0) (list a b) (f (integer- n 1) a b)))))
          (let ((v (list 7 8)))
            (f 2 v v)))
        """)
        assert str(result) == "[[7, 8], [7, 8]]"
