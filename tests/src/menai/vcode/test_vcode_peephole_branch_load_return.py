"""
Tests for folding a conditional branch followed by a load and a return.

The fold drops a LOAD_CONST of the boolean the condition register is known to
hold, because control only reaches the load by falling through the branch.  That
premise needs the three instructions in one block: a label between them that
another jump targets begins a block control can enter without executing the
branch, and the load and the return it feeds there are not the branch's
not-taken arm.

Covers:
  1. The fold applies when no jump enters between the three instructions.
  2. A label between the branch and the load that another jump targets stops it.
  3. A label between the load and the return that another jump targets stops it.
"""

from menai.menai_value import MenaiBoolean
from menai.vcode.menai_vcode import (
    MenaiVCodeFunction,
    MenaiVCodeInstr,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeLoadConst,
    MenaiVCodeOperand,
    MenaiVCodeReg,
    MenaiVCodeReturn,
)
from menai.vcode.menai_vcode_allocator import SlotMap
from menai.vcode.menai_vcode_peephole import _fold_branch_load_return

_COND = MenaiVCodeReg(id=0)
_LOAD = MenaiVCodeReg(id=1)
_OTHER = MenaiVCodeReg(id=2)


def _slots() -> SlotMap:
    """A slot map giving each register its own slot."""
    return SlotMap(
        slots={0: 0, 1: 1, 2: 2},
        slot_count=3,
        local_count=3,
    )


def _loads(instrs: list[MenaiVCodeInstr]) -> list[MenaiVCodeLoadConst]:
    """The LOAD_CONST instructions in `instrs`, in order."""
    return [instr for instr in instrs if isinstance(instr, MenaiVCodeLoadConst)]


def _returns(instrs: list[MenaiVCodeInstr]) -> list[MenaiVCodeReturn]:
    """The RETURN instructions in `instrs`, in order."""
    return [instr for instr in instrs if isinstance(instr, MenaiVCodeReturn)]


def _fold(instrs: list[MenaiVCodeInstr]) -> tuple[list[MenaiVCodeInstr], bool]:
    return _fold_branch_load_return(instrs, _slots())


class TestFoldAppliesInsideOneBlock:
    """Three instructions with no block entry between them are one block's tail."""

    def test_fold_drops_the_load(self):
        """
        JUMP_IF_TRUE r, @else / LOAD_CONST #f / RETURN is folded to
        JUMP_IF_TRUE r, @else / RETURN, because the condition register already
        holds #f on the fall-through path.
        """
        instrs: list[MenaiVCodeInstr] = [
            MenaiVCodeJumpIfTrue(cond=_COND, label="else"),
            MenaiVCodeLabel(name="marker"),
            MenaiVCodeLoadConst(dst=_LOAD, value=MenaiBoolean(False)),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_LOAD)),
            MenaiVCodeLabel(name="else"),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_const(True)),
        ]

        result, changed = _fold(instrs)

        assert changed
        assert not _loads(result), "the load should be dropped"

        fallthrough_return = _returns(result)[0]
        assert fallthrough_return.value.reg is not None
        assert fallthrough_return.value.reg.id == _COND.id, (
            "the return should read the condition register"
        )


class TestTargetedLabelBetweenBranchAndLoad:
    """A block entered between the branch and the load stops the fold."""

    def test_fold_is_refused(self):
        """
        Another branch enters the label between the conditional and the load, so
        the load is reachable without executing the conditional.  Dropping it
        would leave that path returning the condition register's value.
        """
        instrs: list[MenaiVCodeInstr] = [
            MenaiVCodeJumpIfTrue(cond=_COND, label="else"),
            MenaiVCodeLabel(name="join"),
            MenaiVCodeLoadConst(dst=_LOAD, value=MenaiBoolean(False)),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_LOAD)),
            MenaiVCodeLabel(name="else"),
            MenaiVCodeJumpIfTrue(cond=_OTHER, label="join"),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_const(True)),
        ]

        result, changed = _fold(instrs)

        assert not changed, "the load is entered without executing the branch"
        assert _loads(result), "the load must be kept"


class TestTargetedLabelBetweenLoadAndReturn:
    """A block entered between the load and the return stops the fold."""

    def test_fold_is_refused(self):
        """
        Another branch enters the label between the load and the return, so the
        return is reachable with a value the load did not define.  Replacing its
        operand with the condition register would return the wrong value there.
        """
        instrs: list[MenaiVCodeInstr] = [
            MenaiVCodeJumpIfTrue(cond=_COND, label="else"),
            MenaiVCodeLoadConst(dst=_LOAD, value=MenaiBoolean(False)),
            MenaiVCodeLabel(name="join"),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_LOAD)),
            MenaiVCodeLabel(name="else"),
            MenaiVCodeJumpIfTrue(cond=_OTHER, label="join"),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_const(True)),
        ]

        result, changed = _fold(instrs)

        assert not changed, "the return is entered without executing the branch"
        assert _loads(result), "the load must be kept"
