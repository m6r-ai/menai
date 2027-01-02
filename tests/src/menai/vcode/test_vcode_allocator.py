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
    MenaiVCodeCall,
    MenaiVCodeFunction,
    MenaiVCodeJump,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeLoadConst,
    MenaiVCodeMakeClosure,
    MenaiVCodeCopy,
    MenaiVCodeOperand,
    MenaiVCodeReg,
    MenaiVCodeReturn,
)
from menai.menai_value import MenaiBoolean, MenaiInteger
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


def _join_with_two_phi_results():
    """
    Build a VCode function whose join block holds two phi results:

      entry:  r1 = LOAD_CONST #t
              JUMP_IF_TRUE r1, else
              r2 = LOAD_CONST 1
              r3 = LOAD_CONST 2
              r6 = r2                     ; phi copy, first arm
              r7 = r3                     ; phi copy, first arm
              JUMP join
      else:   r4 = LOAD_CONST 3
              r5 = LOAD_CONST 4
              r6 = r4                     ; phi copy, second arm
              r7 = r5                     ; phi copy, second arm
      join:   r8 = integer+ [r6, r7]
              return r8

    Each phi result has one definition per arm, so both r6 and r7 are live from
    the point the second arm's copies execute until the sum, and the two ranges
    overlap.
    """
    cond = _reg(1, "cond")
    then_left, then_right = _reg(2, "then-left"), _reg(3, "then-right")
    else_left, else_right = _reg(4, "else-left"), _reg(5, "else-right")
    left_phi, right_phi = _reg(6, "left"), _reg(7, "right")
    total = _reg(8, "total")

    instrs = (
        MenaiVCodeLoadConst(dst=cond, value=MenaiBoolean(value=True)),
        MenaiVCodeJumpIfTrue(cond=cond, label="else"),
        MenaiVCodeLoadConst(dst=then_left, value=MenaiInteger(value=1)),
        MenaiVCodeLoadConst(dst=then_right, value=MenaiInteger(value=2)),
        MenaiVCodeCopy(
            dst=left_phi, src=then_left, is_phi_copy=True
        ),
        MenaiVCodeCopy(
            dst=right_phi, src=then_right, is_phi_copy=True
        ),
        MenaiVCodeJump(label="join"),
        MenaiVCodeLabel(name="else"),
        MenaiVCodeLoadConst(dst=else_left, value=MenaiInteger(value=3)),
        MenaiVCodeLoadConst(dst=else_right, value=MenaiInteger(value=4)),
        MenaiVCodeCopy(
            dst=left_phi, src=else_left, is_phi_copy=True
        ),
        MenaiVCodeCopy(
            dst=right_phi, src=else_right, is_phi_copy=True
        ),
        MenaiVCodeLabel(name="join"),
        MenaiVCodeBuiltin(
            dst=total,
            op="integer+",
            args=(
                MenaiVCodeOperand.of_reg(left_phi),
                MenaiVCodeOperand.of_reg(right_phi),
            ),
        ),
        MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(total)),
    )
    return MenaiVCodeFunction(instrs=instrs)


class TestJoinWithTwoPhiResults:
    """Two phi results live across one join must not share a slot."""

    def test_the_two_results_have_different_slots(self):
        func = _join_with_two_phi_results()
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(6, "left")) != slot_map.slot_of(_reg(7, "right"))

    def test_the_arm_temporaries_have_different_slots(self):
        """Each arm's two constants are live until their copies, so they differ too."""
        func = _join_with_two_phi_results()
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(2, "then-left")) != slot_map.slot_of(_reg(3, "then-right"))
        assert slot_map.slot_of(_reg(4, "else-left")) != slot_map.slot_of(_reg(5, "else-right"))


def _call_argument_register_reused_as_condition(reused: bool):
    """
    Build a VCode function whose call argument register is also a branch condition:

      entry:  r0 = param 0 ('n')
              r1 = LOAD_CONST 1
              r3 = LOAD_CONST <callee>
              r2 = call r3 [r1]        ; r1 is staged as the call's argument
              r1 = LOAD_CONST 2        ; a second definition of r1 (when `reused`)
              JUMP_IF_TRUE r1, done    ; r1 is read as a branch condition
              return r2
      done:   return r0

    When `reused` is true the condition register r1 has two definitions; when it
    is false the second load writes r4, so r1 has one definition and its last
    use is the call.
    """
    n = _reg(0, "n")
    argument = _reg(1, "argument")
    result = _reg(2, "result")
    callee = _reg(3, "callee")
    second = argument if reused else _reg(4, "second")
    condition = argument if reused else second

    instrs = (
        MenaiVCodeLoadConst(dst=argument, value=MenaiInteger(value=1)),
        MenaiVCodeLoadConst(dst=callee, value=MenaiInteger(value=0)),
        MenaiVCodeCall(
            dst=result,
            func=MenaiVCodeOperand.of_reg(callee),
            args=(MenaiVCodeOperand.of_reg(argument),),
        ),
        MenaiVCodeLoadConst(dst=second, value=MenaiInteger(value=2)),
        MenaiVCodeJumpIfTrue(cond=condition, label="done"),
        MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(result)),
        MenaiVCodeLabel(name="done"),
        MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(n)),
    )
    return MenaiVCodeFunction(instrs=instrs, params=("n",), param_reg_ids=(0,))


class TestCallArgumentRegisterStaging:
    """Only a single-definition register may be staged in the outgoing zone."""

    def test_a_redefined_argument_keeps_a_local_slot(self):
        """
        A register defined twice keeps one slot for both definitions.

        The slot must be in the local region, because the second definition is
        read as a branch condition and the outgoing zone is clobbered by the
        call and is outside the range a condition register may name.
        """
        func = _call_argument_register_reused_as_condition(reused=True)
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(1, "argument")) < slot_map.local_count

    def test_a_single_definition_argument_is_staged_in_the_outgoing_zone(self):
        """
        A register with one definition whose last use is the call is staged.

        This is the coalescing the guard must leave alone: the argument is
        written straight into its outgoing slot, so no COPY is emitted.
        """
        func = _call_argument_register_reused_as_condition(reused=False)
        slot_map = allocate_slots(func)

        assert slot_map.slot_of(_reg(1, "argument")) >= slot_map.local_count
