"""
Tests for the VCode slot allocator.

The allocator assigns a concrete slot to every virtual register.  Most of its
work is coalescing: writing a value directly into the slot of the value it is
copied into, so the copy becomes a same-slot no-op.  These tests pin down the
safety conditions of that coalescing, which are what keep a coalesced write from
clobbering a value that is still live.

The subtle case is a MenaiVCodeMakeClosure whose result is coalesced into a slot
that one of its own captures occupies.  The bytecode emitter writes the closure
slot first and then patches each capture by reading its slot, so a capture read
happens *after* the result write.  Coalescing the result into a capture's slot
therefore overwrites the captured value before it is patched, and the closure
captures itself.
"""

from menai.vcode.menai_vcode import (
    MenaiVCodeBuiltin,
    MenaiVCodeFunction,
    MenaiVCodeJump,
    MenaiVCodeLoadConst,
    MenaiVCodeMakeClosure,
    MenaiVCodeCopy,
    MenaiVCodeOperand,
    MenaiVCodeReg,
    MenaiVCodeReturn,
)
from menai.menai_value import MenaiInteger
from menai.vcode.menai_vcode_allocator import allocate_slots


def _reg(reg_id: int, hint: str = "") -> MenaiVCodeReg:
    """Return a virtual register with the given id."""
    return MenaiVCodeReg(id=reg_id, hint=hint)


def _make_closure_result_not_coalesced_into_capture():
    """
    Build a VCode function whose self-loop back-edge copies a MAKE_CLOSURE
    result into a parameter slot that the closure captures:

      entry:  r0 = param 0 ('k')
              r1 = make_closure <child> [r0]   ; captures the param
              r0 = r1                          ; self-loop back-edge copy
              self-loop -> entry
              return r0

    The MAKE_CLOSURE result (r1) is the sole use of its definition and is copied
    into r0's slot by the back-edge, so it is a coalescing candidate.  But the
    closure captures r0, and the emitter reads that capture after writing the
    closure slot, so r1 must not be assigned r0's slot.
    """
    child = MenaiVCodeFunction(
        params=("v",),
        param_reg_ids=(0,),
        instrs=(MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_reg(0, "v"))),),
    )
    k = _reg(0, "k")
    closure = _reg(1, "closure")
    instrs = (
        MenaiVCodeMakeClosure(
            dst=closure,
            function=child,
            captures=(MenaiVCodeOperand.of_reg(k),),
        ),
        MenaiVCodeCopy(dst=k, src=closure),
        MenaiVCodeJump(label="entry", is_self_loop=True),
        MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(k)),
    )
    return MenaiVCodeFunction(
        instrs=instrs,
        params=("k",),
        param_reg_ids=(0,),
    )


class TestMakeClosureResultNotCoalescedIntoCapture:
    """A closure result must not share a slot with any of its captures."""

    def test_result_slot_differs_from_capture_slot(self):
        func = _make_closure_result_not_coalesced_into_capture()
        slot_map = allocate_slots(func)

        capture_slot = slot_map.slot_of(_reg(0, "k"))
        result_slot = slot_map.slot_of(_reg(1, "closure"))

        assert result_slot != capture_slot


def _self_loop_with_folded_constant_copy(constant_first: bool):
    """
    Build a VCode function whose self-loop back edge resets one parameter to a
    constant while updating another from a computation:

      entry:  r0 = param 0 ('index')
              r1 = param 1 ('i')
              r2 = integer+ [r0, 1]
              r0 = r2                          ; computation copy
              r1 = LOAD_CONST 0                ; folded constant copy
              self-loop -> entry
              return r0

    fold_constants rewrites a copy of a constant into a LOAD_CONST before slot
    allocation.  The LOAD_CONST still belongs to the copy group, so it must not
    stop the allocator from coalescing the computation copy into r0's slot.
    `constant_first` puts the folded copy before the computation copy, covering
    both orders the back edge can produce.
    """
    index = _reg(0, "index")
    i = _reg(1, "i")
    updated = _reg(2, "updated")
    computation = MenaiVCodeBuiltin(
        dst=updated,
        op="integer+",
        args=(
            MenaiVCodeOperand.of_reg(index),
            MenaiVCodeOperand.of_const(MenaiInteger(value=1)),
        ),
    )
    computation_copy = MenaiVCodeCopy(dst=index, src=updated)
    constant_copy = MenaiVCodeLoadConst(dst=i, value=MenaiInteger(value=0))

    if constant_first:
        body = (computation, constant_copy, computation_copy)

    else:
        body = (computation, computation_copy, constant_copy)

    instrs = body + (
        MenaiVCodeJump(label="entry", is_self_loop=True),
        MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(index)),
    )
    return MenaiVCodeFunction(
        instrs=instrs,
        params=("index", "i"),
        param_reg_ids=(0, 1),
    )


class TestFoldedConstantCopyKeepsSelfLoopGroup:
    """A folded constant copy must not hide the rest of the self-loop group."""

    def test_computation_copy_is_coalesced_after_const(self):
        func = _self_loop_with_folded_constant_copy(constant_first=False)
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(2, "updated")) == slot_map.slot_of(_reg(0, "index"))

    def test_computation_copy_is_coalesced_before_const(self):
        func = _self_loop_with_folded_constant_copy(constant_first=True)
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(2, "updated")) == slot_map.slot_of(_reg(0, "index"))
