"""
Tests for unreachable-instruction removal in the VCode peephole pass.

A fold that makes a branch unconditional disconnects the arm it no longer takes,
and that arm stays in the instruction list: VCode has no blocks to remove, so the
instructions are emitted in layout order and nothing after the fold deletes them.
They never execute, but they are counted against the instruction budget and a
reader of the disassembly has to work out which instructions can run.

Reachability follows the labels.  A conditional jump has two successors — its
target and the instruction after it — and modelling it as a terminator deletes
the arm that is reached only by falling through.
"""

from menai import Menai
from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler


def _unreachable_indices(code) -> list[int]:
    """
    Return the indices of instructions no path from the entry reaches.

    A conditional jump falls through as well as jumping, so its successor is both
    its target and the next instruction.
    """
    ops = [unpack_instruction(instr) for instr in code.instructions]
    ends = {
        int(Opcode.RETURN),
        int(Opcode.RAISE_ERROR),
        int(Opcode.TAIL_CALL),
        int(Opcode.TAIL_APPLY),
    }
    conditional = {int(Opcode.JUMP_IF_TRUE), int(Opcode.JUMP_IF_FALSE)}

    seen: set[int] = set()
    pending = [0]
    while pending:
        index = pending.pop()
        if index in seen or index < 0 or index >= len(ops):
            continue

        seen.add(index)
        op = ops[index]
        if op.opcode in ends:
            continue

        if op.opcode == int(Opcode.JUMP):
            pending.append(op.src0)
            continue

        if op.opcode in conditional:
            pending.append(op.src1)

        pending.append(index + 1)

    return [index for index in range(len(ops)) if index not in seen]


def _compile(src: str):
    """Compile Menai source and return the top-level CodeObject."""
    return MenaiCompiler().compile(src)


class TestUnreachableInstructionRemoval:
    """Instructions no path can reach are not emitted."""

    def test_loop_body_of_a_constant_exit_test_is_not_emitted(self):
        """
        A loop whose exit test compares two constants runs no iteration, so none
        of its body is emitted.

        The test folds, the branch becomes unconditional, and every instruction
        that followed it in layout order is unreachable.  Emitting it would leave
        a read — and the check guarding that read — in code that cannot run.
        """
        src = """
        (let ((f (lambda (n s)
                   (let ((loop (lambda (pos acc)
                                 (if (integer>=? pos n)
                                     acc
                                     (loop (integer+ pos 1)
                                           (integer+ acc (string-length s)))))))
                     (loop 10 0)))))
          (f 0 42))
        """
        code = _compile(src)
        assert _unreachable_indices(code) == []
        opcodes = [unpack_instruction(instr).opcode for instr in code.instructions]
        assert int(Opcode.STRING_LENGTH) not in opcodes, (
            "a read no path reaches must not be emitted"
        )
        assert int(Opcode.ASSERT_STRING) not in opcodes, (
            "a check whose read is not emitted must not be emitted either"
        )

    def test_conditional_arm_reached_by_falling_through_is_kept(self):
        """
        A conditional jump has two successors, and the arm it reaches by falling
        through is live.

        The arm that prepends a non-zero element is entered only by falling
        through the conditional, so a sweep that treats the conditional as a
        terminator deletes it and the loop stops collecting anything.
        """
        src = """
        (let ((collect (lambda (lst acc)
                         (if (list-null? lst)
                             acc
                             (let ((h (list-first lst)))
                               (collect (list-rest lst)
                                        (if (integer=? h 0)
                                            acc
                                            (list-prepend acc h))))))))
          (collect (list 0 3 0 7 0) (list)))
        """
        assert Menai().evaluate(src) == [7, 3]
        assert _unreachable_indices(_compile(src)) == []
