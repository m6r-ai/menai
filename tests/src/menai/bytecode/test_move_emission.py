"""
The emitter chooses MOVE where a staged copy consumes its source.

A staged copy is the copy the emitter inserts to put an operand into the
outgoing argument zone.  It may be a transfer exactly when nothing can read the
operand's slot once the instruction has read it, so these tests pin the cases
where something can: a register read twice by the same instruction, a register
the instruction reads itself, and a value that is live across a loop's back
edge or still needed after the call.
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
        # Both staged operands are transferred: the closure, and the param lst,
        # which the first call consumes.
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 2

    def test_dead_parameter_is_transferred(self):
        """
        A parameter has no definition instruction, but its slot is still dead
        after the call that reads it, so staging it is a transfer.
        """
        code = _compile("(lambda (apply-f v) (apply-f v))")
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 1

    def test_dead_parameter_at_a_tail_call_is_transferred(self):
        """
        The frame a tail call replaces cannot read the parameter again, so the
        argument handed to it is transferred rather than copied.
        """
        src = """
        (let ((g (lambda (n a) (if (integer=? n 0) a (g (integer- n 1) a)))))
          (lambda (apply-f v) (g 1 v)))
        """
        code = _compile(src)
        assert _count_op(code, Opcode.TAIL_CALL) == 1
        assert _count_op(code, Opcode.COPY) == 0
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

    def test_parameter_read_after_the_call_is_copied(self):
        """
        A parameter the call does not consume must survive it, so staging it
        for that call is a copy.  The same parameter's last read, staging the
        list that follows, is a transfer.
        """
        code = _compile("(lambda (apply-f v) (list (apply-f v) v))")
        assert _count_op(code, Opcode.COPY) == 1
        assert _count_op(code, Opcode.MOVE) == 1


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
