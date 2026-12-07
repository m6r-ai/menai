"""
Tests for MenaiCFGBranchConstProp.

Covers:
  1. Single True arm is re-wired directly to true_block
  2. Single False arm is re-wired directly to false_block
  3. Mixed True/False/non-constant arms — only constants are re-wired
  4. All arms constant — phi and branch removed, join block becomes empty
  5. Non-constant phi is left untouched
  6. Phi used outside a branch condition is left untouched
  7. Block with patch_instrs is left untouched
  8. Multiple instructions in join block (phi not the only instr) — untouched
  9. Fixed-point: re-wired predecessor exposes a new candidate
 10. Nested lambda is optimized recursively
 11. End-to-end: (or p1 (or p2 p3)) whitespace-scanner pattern produces
     correct results and fewer blocks than without the pass
 12. A constant re-wired out of a phi but read by another reachable
     instruction is retained
 13. A sole arm reached through a non-jump predecessor keeps its phi and
     predicate, leaving a valid branch
"""

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGMakeClosureInstr,
    MenaiCFGPatchClosureInstr,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGValue,
)
from menai.cfg.menai_cfg_branch_const_prop import MenaiCFGBranchConstProp
from menai.cfg.menai_cfg_collapse_phi_chains import MenaiCFGCollapsePhiChains
from menai.cfg.menai_cfg_optimization_pass import MenaiCFGContext
from menai.cfg.menai_cfg_simplify_blocks import MenaiCFGSimplifyBlocks
from menai.menai_value import MenaiBoolean, MenaiInteger


_vid = 2000


def v(hint: str = "") -> MenaiCFGValue:
    global _vid
    _vid += 1
    return MenaiCFGValue(id=_vid, hint=hint)


def block(bid: int, *instrs, patch_instrs=None, terminator=None, label: str = "block") -> MenaiCFGBlock:
    return MenaiCFGBlock(
        id=bid,
        label=label,
        instrs=tuple(instrs),
        patch_instrs=tuple(patch_instrs or ()),
        terminator=terminator,
    )


def func(*blocks, params=None, free_vars=None) -> MenaiCFGFunction:
    return MenaiCFGFunction(
        blocks=tuple(blocks),
        params=tuple(params or ()),
        free_vars=tuple(free_vars or ()),
    )


def block_by_id(f: MenaiCFGFunction, block_id: int) -> MenaiCFGBlock:
    """Return the block with `block_id`, asserting that `f` contains it."""
    found = next((b for b in f.blocks if b.id == block_id), None)
    assert found is not None, f"no block {block_id} in the function"
    return found


TRUE  = MenaiBoolean(True)
FALSE = MenaiBoolean(False)


# ---------------------------------------------------------------------------
# 1. Single True arm re-wired to true_block
# ---------------------------------------------------------------------------

class TestSingleTrueArm:

    def test_true_arm_rewired(self):
        """
        entry: branch cond → then_block / else_block
        then_block: const True → jump join
        else_block: %r = pred  → jump join
        join: %v = phi [True←then, %r←else]
              branch %v → body / exit

        After: then_block is gone and its predecessor branches straight to
        body; join phi has only [%r←else].
        """
        vcond = v("cond")
        vtrue = v("true")
        vr    = v("r")
        vphi  = v("phi")

        body = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        then_block = block(
            2, MenaiCFGConstInstr(result=vtrue, value=TRUE),
            terminator=MenaiCFGJumpTerm(target=4), label="then",
        )
        else_block = block(
            3, MenaiCFGBuiltinInstr(result=vr, op="pred", args=[]),
            terminator=MenaiCFGJumpTerm(target=4), label="else",
        )

        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 2), (vr, 3)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=2, false_block=3),
            label="entry",
        )
        f = func(entry, then_block, else_block, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # then_block held only the constant the re-wire consumed, so it is gone
        # and the entry branches straight to body.
        assert not any(b.id == 2 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 3

        # join had two arms; one was constant so the phi collapses to a single
        # entry, which the pass eliminates — branch condition becomes %r directly.
        join_new = block_by_id(new_f, 4)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGBranchTerm)
        assert join_new.terminator.cond.id == vr.id


# ---------------------------------------------------------------------------
# 2. Single False arm re-wired to false_block
# ---------------------------------------------------------------------------

class TestSingleFalseArm:

    def test_false_arm_rewired(self):
        """
        then_block: const False → jump join
        else_block: %r = pred   → jump join
        join: %v = phi [False←then, %r←else]
              branch %v → body / exit

        After: then_block is gone and its predecessor branches straight to
        exit; join phi has only [%r←else].
        """
        vfalse = v("false")
        vr     = v("r")
        vphi   = v("phi")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        then_block = block(
            2, MenaiCFGConstInstr(result=vfalse, value=FALSE),
            terminator=MenaiCFGJumpTerm(target=4), label="then",
        )
        else_block = block(
            3, MenaiCFGBuiltinInstr(result=vr, op="pred", args=[]),
            terminator=MenaiCFGJumpTerm(target=4), label="else",
        )

        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vfalse, 2), (vr, 3)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=2, false_block=3),
            label="entry",
        )
        f = func(entry, then_block, else_block, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # then_block held only the constant the re-wire consumed, so it is gone
        # and the entry branches straight to exit.
        assert not any(b.id == 2 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 11
        assert entry_new.terminator.false_block == 3

        # Single remaining arm — phi eliminated, branch condition is %r directly.
        join_new = block_by_id(new_f, 4)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGBranchTerm)
        assert join_new.terminator.cond.id == vr.id


# ---------------------------------------------------------------------------
# 3. Mixed arms — only constants re-wired
# ---------------------------------------------------------------------------

class TestMixedArms:

    def test_mixed_arms(self):
        """
        Four incoming arms: True, True, False, non-constant.
        After: two True arms → body, one False arm → exit, non-constant kept.
        """
        vt1 = v("t1"); vt2 = v("t2"); vf1 = v("f1"); vr = v("r"); vphi = v("phi")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        b_t1 = block(1, MenaiCFGConstInstr(result=vt1, value=TRUE), terminator=MenaiCFGJumpTerm(target=5), label="t1")
        b_t2 = block(2, MenaiCFGConstInstr(result=vt2, value=TRUE), terminator=MenaiCFGJumpTerm(target=5), label="t2")
        b_f1 = block(3, MenaiCFGConstInstr(result=vf1, value=FALSE), terminator=MenaiCFGJumpTerm(target=5), label="f1")
        b_r  = block(4, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=5), label="r")

        join = block(
            5,
            MenaiCFGPhiInstr(
                result=vphi,
                incoming=[(vt1, 1), (vt2, 2), (vf1, 3), (vr, 4)],
            ),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        dispatch0 = block(
            20,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=3, false_block=4),
            label="dispatch0",
        )
        dispatch1 = block(
            21,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=2, false_block=20),
            label="dispatch1",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=21),
            label="entry",
        )
        f = func(entry, b_t1, b_t2, b_f1, b_r, join, body, exit_, dispatch0, dispatch1)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # Each constant block held nothing but the constant the re-wire
        # consumed, so each is gone.  The blocks that branched to them name the
        # bypass target instead: two route to body and one to exit.
        assert not any(b.id in (1, 2, 3) for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 21
        dispatch1_new = block_by_id(new_f, 21)
        assert isinstance(dispatch1_new.terminator, MenaiCFGBranchTerm)
        assert dispatch1_new.terminator.true_block == 10
        assert dispatch1_new.terminator.false_block == 20
        dispatch0_new = block_by_id(new_f, 20)
        assert isinstance(dispatch0_new.terminator, MenaiCFGBranchTerm)
        assert dispatch0_new.terminator.true_block == 11
        assert dispatch0_new.terminator.false_block == 4

        # One non-constant arm remains — phi eliminated, branch uses %r directly.
        join_new = block_by_id(new_f, 5)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGBranchTerm)
        assert join_new.terminator.cond.id == vr.id


class TestConstantWithOtherUse:
    """A constant with a reachable use outside the phi is not removed."""

    def test_constant_kept_when_another_instruction_reads_it(self):
        """
        The re-wired constant also feeds a reachable instruction, so only the
        phi entry is removed; the constant and its reader stay.
        """
        vcond = v("cond")
        vtrue = v("true")
        vr = v("r")
        vphi = v("phi")
        vuse = v("use")
        vbody = v("body")

        body = block(
            10,
            MenaiCFGBuiltinInstr(result=vbody, op="list-prepend", args=[vuse, v("lst")]),
            terminator=MenaiCFGReturnTerm(value=vbody),
            label="body",
        )
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(
            1,
            MenaiCFGConstInstr(result=vtrue, value=TRUE),
            MenaiCFGBuiltinInstr(result=vuse, op="boolean-not", args=[vtrue]),
            terminator=MenaiCFGJumpTerm(target=4),
            label="A",
        )
        block_b = block(
            2,
            MenaiCFGBuiltinInstr(result=vr, op="p", args=[]),
            terminator=MenaiCFGJumpTerm(target=4),
            label="B",
        )
        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vr, 2)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        a_new = next(b for b in new_f.blocks if b.id == 1)
        assert any(
            isinstance(i, MenaiCFGConstInstr) and i.result.id == vtrue.id
            for i in a_new.instrs
        )
        assert any(
            isinstance(i, MenaiCFGBuiltinInstr) and i.result.id == vuse.id
            for i in a_new.instrs
        )
        assert isinstance(a_new.terminator, MenaiCFGJumpTerm)
        assert a_new.terminator.target == 10


# ---------------------------------------------------------------------------
# 4. All arms constant — phi and branch removed
# ---------------------------------------------------------------------------

class TestAllArmsConstant:

    def test_all_true_phi_and_branch_removed(self):
        """
        All four incoming values are True.
        After: every path reaches body directly; phi and branch are removed
        from join, and neither join nor the four constant blocks remain.
        """
        vt = [v(f"t{i}") for i in range(4)]
        vphi = v("phi")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        preds = [
            block(
                i + 1, MenaiCFGConstInstr(result=vt[i], value=TRUE),
                terminator=MenaiCFGJumpTerm(target=5), label=f"p{i}",
            )
            for i in range(4)
        ]

        join = block(
            5,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vt[i], i + 1) for i in range(4)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        dispatch0 = block(
            20,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=3, false_block=4),
            label="dispatch0",
        )
        dispatch1 = block(
            21,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=2, false_block=20),
            label="dispatch1",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=21),
            label="entry",
        )
        f = func(entry, *preds, join, body, exit_, dispatch0, dispatch1)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # Every block that reached a constant predecessor now names body: the
        # entry through p0, dispatch1 through p1, and dispatch0 through both p2
        # and p3.
        assert not any(b.id in (1, 2, 3, 4) for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 21
        dispatch1_new = block_by_id(new_f, 21)
        assert isinstance(dispatch1_new.terminator, MenaiCFGBranchTerm)
        assert dispatch1_new.terminator.true_block == 10
        assert dispatch1_new.terminator.false_block == 20
        dispatch0_new = block_by_id(new_f, 20)
        assert isinstance(dispatch0_new.terminator, MenaiCFGBranchTerm)
        assert dispatch0_new.terminator.true_block == 10
        assert dispatch0_new.terminator.false_block == 10

        # Every predecessor bypasses the join, so the pass removes it.
        assert not any(b.id == 5 for b in new_f.blocks)


# ---------------------------------------------------------------------------
# 5. Non-constant phi left untouched
# ---------------------------------------------------------------------------

class TestNonConstantPhi:

    def test_all_non_constant_unchanged(self):
        """
        phi [%a←A, %b←B] used as branch condition: no constant arms,
        so nothing is re-wired.
        """
        va = v("a"); vb = v("b"); vphi = v("phi")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGBuiltinInstr(result=va, op="p1", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vb, op="p2", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f


# ---------------------------------------------------------------------------
# 6. Phi feeding a ReturnTerm — constant arms rewired to return directly
# ---------------------------------------------------------------------------

class TestPhiIntoReturn:

    def test_single_const_arm_rewired_to_return(self):
        """
        join: %v = phi [True←A, %r←B]
              return %v

        After: block_a returns True directly; join phi has only [%r←B],
        which is trivial so the phi is eliminated and the join returns %r.
        """
        vtrue = v("true"); vr = v("r"); vphi = v("phi")

        block_a = block(1, MenaiCFGConstInstr(result=vtrue, value=TRUE), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vr, 2)]),
            terminator=MenaiCFGReturnTerm(value=vphi),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # block_a must now return True directly, not jump to join.
        a_new = next(b for b in new_f.blocks if b.id == 1)
        assert isinstance(a_new.terminator, MenaiCFGReturnTerm)
        assert a_new.terminator.value.id == vtrue.id

        # join had two arms; one was constant so the phi collapses to a single
        # entry, which the pass eliminates — return value becomes %r directly.
        join_new = next(b for b in new_f.blocks if b.id == 3)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGReturnTerm)
        assert join_new.terminator.value.id == vr.id

    def test_all_const_arms_return_directly(self):
        """
        join: %v = phi [True←A, False←B]
              return %v

        After: both blocks return their constant directly; join has no phi
        and is unreachable.
        """
        vtrue = v("true"); vfalse = v("false"); vphi = v("phi")

        block_a = block(1, MenaiCFGConstInstr(result=vtrue,  value=TRUE), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vfalse, value=FALSE), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vfalse, 2)]),
            terminator=MenaiCFGReturnTerm(value=vphi),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        a_new = next(b for b in new_f.blocks if b.id == 1)
        assert isinstance(a_new.terminator, MenaiCFGReturnTerm)
        assert a_new.terminator.value.id == vtrue.id

        b_new = next(b for b in new_f.blocks if b.id == 2)
        assert isinstance(b_new.terminator, MenaiCFGReturnTerm)
        assert b_new.terminator.value.id == vfalse.id

        # Both predecessors return directly, so the join is unreachable and
        # the pass removes it.
        assert not any(b.id == 3 for b in new_f.blocks)


# ---------------------------------------------------------------------------
# 7. Block with patch_instrs — untouched
# ---------------------------------------------------------------------------

class TestPatchInstrs:

    def test_patch_instrs_block_skipped(self):
        """
        A join block that has patch_instrs must not be modified even if its
        phi+branch would otherwise qualify.
        """
        vtrue = v("true"); vr = v("r"); vphi = v("phi")
        vclosure = v("closure"); vpatch_val = v("pv")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vtrue, value=TRUE), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vr, 2)]),
            patch_instrs=[MenaiCFGPatchClosureInstr(closure=vclosure, capture_index=0, value=vpatch_val)],
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f


# ---------------------------------------------------------------------------
# 8. Multiple instructions in join block — untouched
# ---------------------------------------------------------------------------

class TestMultipleInstrsInJoin:

    def test_extra_instr_prevents_rewire(self):
        """
        join: %v = phi [True←A, %r←B]
              %x = some_builtin %v    ← extra instruction
              branch %v → body / exit

        The phi is not the only instruction, so the block does not qualify.
        """
        vtrue = v("true"); vr = v("r"); vphi = v("phi"); vx = v("x")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("p")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("q")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vtrue, value=TRUE), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vr, 2)]),
            MenaiCFGBuiltinInstr(result=vx, op="some_builtin", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f


# ---------------------------------------------------------------------------
# 9. Fixed point: a phi result used by a nested join is retained
# ---------------------------------------------------------------------------

class TestFixedPoint:

    def test_phi_used_by_nested_join_is_retained(self):
        """
        A phi result that feeds a nested join's phi is live on every path
        that reaches that join, so it must not be bypassed.

        join1: %v1 = phi [True←A, %r←B]  branch %v1 → join2 / exit1
        join2: %v2 = phi [%v1←join1, True←C]  branch %v2 → body / exit2

        join2's phi reads %v1, so %v1 is used outside join1.  Rewiring A
        directly to join2 would leave %v1 undefined on A's path, so A must
        keep jumping to join1.  C's constant arm feeds only join2, so C's path
        reaches body directly — C itself is gone — and join2's phi collapses to
        the %v1 arm.
        """
        vtrue_a = v("ta"); vtrue_c = v("tc"); vr = v("r"); v1 = v("v1"); v2 = v("v2")

        body  = block(20, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit1 = block(21, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit1")
        exit2 = block(22, terminator=MenaiCFGReturnTerm(value=v("z")), label="exit2")

        block_a = block(1, MenaiCFGConstInstr(result=vtrue_a, value=TRUE), terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, MenaiCFGConstInstr(result=vtrue_c, value=TRUE), terminator=MenaiCFGJumpTerm(target=5), label="C")

        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(vtrue_c, 3), (v1, 4)]),
            terminator=MenaiCFGBranchTerm(cond=v2, true_block=20, false_block=22),
            label="join2",
        )

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(vtrue_a, 1), (vr, 2)]),
            terminator=MenaiCFGBranchTerm(cond=v1, true_block=5, false_block=30),
            label="join1",
        )

        vcond = v("cond")
        dispatch = block(
            30,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=3, false_block=21),
            label="dispatch",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(
            entry, block_a, block_b, block_c, join1, join2, body, exit1, exit2, dispatch
        )

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # A must keep jumping to join1: %v1 is used by join2's phi, so
        # bypassing join1 would leave %v1 undefined on A's path.
        a_new = block_by_id(new_f, 1)
        assert isinstance(a_new.terminator, MenaiCFGJumpTerm)
        assert a_new.terminator.target == 4

        # join1's phi is unchanged — its result is still needed by join2.
        join1_new = block_by_id(new_f, 4)
        phi1_new = next(i for i in join1_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi1_new.incoming) == 2

        # C held only the constant its own re-wire consumed, so it is gone and
        # the block that branched to it names body instead.
        assert not any(b.id == 3 for b in new_f.blocks)
        dispatch_new = block_by_id(new_f, 30)
        assert isinstance(dispatch_new.terminator, MenaiCFGBranchTerm)
        assert dispatch_new.terminator.true_block == 20
        assert dispatch_new.terminator.false_block == 21

        # join2's phi collapses to the single %v1 arm, which becomes the
        # branch condition directly.
        join2_new = block_by_id(new_f, 5)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in join2_new.instrs)
        assert isinstance(join2_new.terminator, MenaiCFGBranchTerm)
        assert join2_new.terminator.cond.id == v1.id


# ---------------------------------------------------------------------------
# 10. Nested lambda optimized recursively
# ---------------------------------------------------------------------------

class TestNestedLambda:

    def test_nested_lambda_rewired(self):
        """
        A MenaiCFGMakeClosureInstr whose child function contains a qualifying
        phi+branch should be optimized by the recursive optimize() call.
        """
        vtrue = v("true"); vr = v("r"); vphi = v("phi")

        body  = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        child_a = block(1, MenaiCFGConstInstr(result=vtrue, value=TRUE), terminator=MenaiCFGJumpTerm(target=3), label="A")
        child_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")
        child_join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vtrue, 1), (vr, 2)]),
            terminator=MenaiCFGBranchTerm(cond=vphi, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        child_entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        child_func = func(child_entry, child_a, child_b, child_join, body, exit_)

        v_closure = v("closure")
        mk = MenaiCFGMakeClosureInstr(result=v_closure, function=child_func, captures=[], needs_patching=False)
        parent_entry = block(0, mk, terminator=MenaiCFGReturnTerm(value=v_closure), label="entry")
        parent_f = func(parent_entry)

        new_parent, changed = MenaiCFGBranchConstProp().optimize(parent_f, MenaiCFGContext())
        assert changed

        mk_new = next(
            i for i in new_parent.blocks[0].instrs
            if isinstance(i, MenaiCFGMakeClosureInstr)
        )
        child_new = mk_new.function

        # The child's constant block held nothing but the constant its re-wire
        # consumed, so it is gone and the child's entry branches to body.
        assert not any(b.id == 1 for b in child_new.blocks)
        child_entry_new = block_by_id(child_new, 0)
        assert isinstance(child_entry_new.terminator, MenaiCFGBranchTerm)
        assert child_entry_new.terminator.true_block == 10
        assert child_entry_new.terminator.false_block == 2

        child_join_new = block_by_id(child_new, 3)
        assert not any(isinstance(i, MenaiCFGPhiInstr) for i in child_join_new.instrs)
        assert isinstance(child_join_new.terminator, MenaiCFGBranchTerm)
        assert child_join_new.terminator.cond.id == vr.id


# ---------------------------------------------------------------------------
# 11. End-to-end: skip-ws pattern
# ---------------------------------------------------------------------------

class TestEndToEnd:

    def _compile_cfg(self, source: str, passes):
        from menai.ast.menai_lexer import MenaiLexer
        from menai.ast.menai_ast_builder import MenaiASTBuilder
        from menai.ast.menai_ast_semantic_analyzer import MenaiASTSemanticAnalyzer
        from menai.ast.menai_ast_module_resolver import MenaiASTModuleResolver
        from menai.ast.menai_ast_desugarer import MenaiASTDesugarer
        from menai.ast.menai_ast_constant_folder import MenaiASTConstantFolder
        from menai.ir.menai_ir_builder import MenaiIRBuilder
        from menai.ir.menai_ir_optimizer import MenaiIROptimizer
        from menai.cfg.menai_cfg_builder import MenaiCFGBuilder

        tokens = MenaiLexer().lex(source)
        ast = MenaiASTBuilder().build(tokens, source, "")
        ast = MenaiASTSemanticAnalyzer().analyze(ast, source)
        ast = MenaiASTModuleResolver(None).resolve(ast)
        ast = MenaiASTDesugarer().desugar(ast)
        ast = MenaiASTConstantFolder().optimize(ast)
        ir = MenaiIRBuilder().build(ast)
        ir, _ = MenaiIROptimizer().optimize(ir)
        cfg = MenaiCFGBuilder().build(ir)

        context = MenaiCFGContext()
        changed = True
        while changed:
            changed = False
            for p in passes:
                cfg, c = p.optimize(cfg, context)
                changed = changed or c
        return cfg

    def _find_loop_func(self, cfg):
        """Recursively find the 'loop' MenaiCFGFunction in the closure tree."""
        for b in cfg.blocks:
            for instr in b.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    if instr.function.binding_name == 'loop':
                        return instr.function
                    found = self._find_loop_func(instr.function)
                    if found:
                        return found
        return None

    SKIP_WS = r"""
    (let ((skip-ws
           (lambda (s pos)
             (let ((loop (lambda (i)
                              (if (integer>=? i (string-length s))
                                  i
                                  (let ((ch (string-nth s i)))
                                    (if (or (string=? ch " ")
                                        (or (string=? ch "\t")
                                        (or (string=? ch "\n")
                                            (string=? ch "\r"))))
                                        (loop (integer+ i 1))
                                        i))))))
               (loop pos)))))
      skip-ws)
    """

    def test_skip_ws_const_true_blocks_bypass_join(self):
        """
        After BranchConstProp, the three const-True blocks (for ' ', '\\t', '\\n')
        should jump directly to the self-loop block, bypassing the phi join.
        The phi join block should have no phi instruction — the sole remaining
        arm (the '\\r' comparison result) becomes the branch condition directly.
        """
        passes_without = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGSimplifyBlocks(),
        ]
        passes_with = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGBranchConstProp(),
            MenaiCFGSimplifyBlocks(),
        ]

        cfg_without = self._compile_cfg(self.SKIP_WS, passes_without)
        cfg_with    = self._compile_cfg(self.SKIP_WS, passes_with)

        loop_without = self._find_loop_func(cfg_without)
        loop_with    = self._find_loop_func(cfg_with)

        assert loop_without is not None
        assert loop_with    is not None

        # Without the pass: the join block has a 4-entry phi.
        loop_without_join = next(
            (b for b in loop_without.blocks
             if any(isinstance(i, MenaiCFGPhiInstr) for i in b.instrs)),
            None,
        )
        assert loop_without_join is not None
        phi_without = next(i for i in loop_without_join.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_without.incoming) == 4

        # With the pass: no block in the loop has a phi instruction at all.
        assert not any(
            isinstance(i, MenaiCFGPhiInstr)
            for b in loop_with.blocks
            for i in b.instrs
        ), "BranchConstProp should eliminate all phi nodes in the loop"

        # The pass removes the dead True constant instructions and rewires
        # the defining blocks to jump directly to the self-loop block.
        # SimplifyBlocks then eliminates those now-empty blocks entirely.
        # Net result: the optimised loop has fewer blocks.
        assert len(loop_with.blocks) < len(loop_without.blocks), (
            f"expected fewer blocks with pass ({len(loop_with.blocks)}) "
            f"than without ({len(loop_without.blocks)})"
        )
        # No spurious boolean constant instructions remain anywhere in the loop.
        assert not any(
            isinstance(i, MenaiCFGConstInstr) and isinstance(i.value, MenaiBoolean)
            for b in loop_with.blocks
            for i in b.instrs
        ), "no dead boolean constants should remain after BranchConstProp"

    def test_skip_ws_correct_results(self):
        """
        skip-ws compiled with all three passes must still produce correct
        results.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate(r"""
        (let ((skip-ws
                  (lambda (s pos)
                    (let ((loop (lambda (i)
                                     (if (integer>=? i (string-length s))
                                         i
                                         (let ((ch (string-nth s i)))
                                           (if (or (string=? ch " ")
                                               (or (string=? ch "\t")
                                               (or (string=? ch "\n")
                                                   (string=? ch "\r"))))
                                               (loop (integer+ i 1))
                                               i))))))
                      (loop pos)))))
          (list
            (skip-ws "   hello" 0)
            (skip-ws "\t\nworld" 0)
            (skip-ws "no-space" 0)
            (skip-ws "   " 0)))
        """)
        assert result == [3, 2, 0, 3]

    def test_and_chain_const_false_blocks_bypass_join(self):
        """
        The dual of test_skip_ws_const_true_blocks_bypass_join for `and`.

        (and p1 (and p2 (and p3 p4))) desugars to a right-nested chain of
        (if pred #f rest) — wait, actually (if pred rest #f).  After
        CollapsePhiChains the join phi has three const-False arms (one for
        each pred that was false) and one non-constant arm (p4's result).

        BranchConstProp should re-wire the three const-False defining blocks
        to jump directly to the branch false-target, and the single remaining
        non-constant arm should replace the phi as the branch condition directly.
        """
        passes_without = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGSimplifyBlocks(),
        ]
        passes_with = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGBranchConstProp(),
            MenaiCFGSimplifyBlocks(),
        ]

        # A loop that advances while all four predicates hold — uses `and`.
        source = r"""
        (let ((scan
               (lambda (s pos)
                 (let ((loop (lambda (i)
                                  (if (integer>=? i (string-length s))
                                      i
                                      (let ((ch (string-nth s i)))
                                        (if (and (string!=? ch " ")
                                            (and (string!=? ch "\t")
                                            (and (string!=? ch "\n")
                                                 (string!=? ch "\r"))))
                                            (loop (integer+ i 1))
                                            i))))))
                   (loop pos)))))
          scan)
        """

        cfg_without = self._compile_cfg(source, passes_without)
        cfg_with    = self._compile_cfg(source, passes_with)

        loop_without = self._find_loop_func(cfg_without)
        loop_with    = self._find_loop_func(cfg_with)

        assert loop_without is not None
        assert loop_with    is not None

        # Without the pass: the join block has a 4-entry phi.
        loop_without_join = next(
            (b for b in loop_without.blocks
             if any(isinstance(i, MenaiCFGPhiInstr) for i in b.instrs)),
            None,
        )
        assert loop_without_join is not None
        phi_without = next(i for i in loop_without_join.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_without.incoming) == 4

        # With the pass: no block in the loop has a phi instruction at all.
        assert not any(
            isinstance(i, MenaiCFGPhiInstr)
            for b in loop_with.blocks
            for i in b.instrs
        ), "BranchConstProp should eliminate all phi nodes in the loop"

        # The pass removes the dead False constant instructions and rewires
        # the defining blocks to jump directly to the false-target.
        # SimplifyBlocks then eliminates those now-empty blocks entirely.
        assert len(loop_with.blocks) < len(loop_without.blocks), (
            f"expected fewer blocks with pass ({len(loop_with.blocks)}) "
            f"than without ({len(loop_without.blocks)})"
        )
        # No spurious boolean constant instructions remain anywhere in the loop.
        assert not any(
            isinstance(i, MenaiCFGConstInstr) and isinstance(i.value, MenaiBoolean)
            for b in loop_with.blocks
            for i in b.instrs
        ), "no dead boolean constants should remain after BranchConstProp"

    def test_and_chain_correct_results(self):
        """
        A function using a nested `and` chain compiled with all three passes
        must produce correct results.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate(r"""
        (let ((scan
                  (lambda (s pos)
                    (let ((loop (lambda (i)
                                     (if (integer>=? i (string-length s))
                                         i
                                         (let ((ch (string-nth s i)))
                                           (if (and (string!=? ch " ")
                                               (and (string!=? ch "\t")
                                               (and (string!=? ch "\n")
                                                    (string!=? ch "\r"))))
                                               (loop (integer+ i 1))
                                               i))))))
                      (loop pos)))))
          (list
            (scan "hello   " 0)
            (scan "\t\nworld" 0)
            (scan "no-space" 0)
            (scan "   " 0)))
        """)
        assert result == [5, 0, 8, 0]

    def test_and_return_const_false_arms_bypass_join(self):
        """
        (and A B) as a return value — the phi-into-ReturnTerm case.

        (and (string>=? ch "0") (string<=? ch "9")) desugars to
        (if (string>=? ch "0") (string<=? ch "9") #f).

        The CFG join has:
          phi [string_lte_result ← then_exit, #f_const ← else_exit]
          return phi

        After BranchConstProp the else block should return #f directly,
        and the join should have no phi (sole remaining arm becomes the
        return value directly).
        """
        passes_with = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGBranchConstProp(),
            MenaiCFGSimplifyBlocks(),
        ]

        source = r"""
        (let ((is-digit?
               (lambda (ch)
                 (and (string>=? ch "0") (string<=? ch "9")))))
          is-digit?)
        """
        cfg = self._compile_cfg(source, passes_with)

        # The top-level module body contains exactly one MakeClosure for the lambda.
        is_digit_func = next(
            (instr.function
             for b in cfg.blocks
             for instr in b.instrs
             if isinstance(instr, MenaiCFGMakeClosureInstr)),
            None,
        )
        assert is_digit_func is not None, "could not find is-digit? function"

        # No phi nodes should survive.
        assert not any(
            isinstance(i, MenaiCFGPhiInstr)
            for b in is_digit_func.blocks
            for i in b.instrs
        ), "BranchConstProp should eliminate the phi in is-digit?"

        # The const-False block must return directly (not jump to a join).
        const_false_blocks = [
            b for b in is_digit_func.blocks
            if any(
                isinstance(i, MenaiCFGConstInstr)
                and isinstance(i.value, MenaiBoolean)
                and not i.value.value
                for i in b.instrs
            )
        ]
        assert len(const_false_blocks) == 1
        assert isinstance(const_false_blocks[0].terminator, MenaiCFGReturnTerm)

    def test_is_digit_correct_results(self):
        """is-digit? compiled with all three passes must produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate(r"""
        (let ((is-digit? (lambda (ch)
                              (and (string>=? ch "0") (string<=? ch "9")))))
          (list (is-digit? "0") (is-digit? "5") (is-digit? "9")
                (is-digit? "/") (is-digit? ":")))
        """)
        assert result == [True, True, True, False, False]


# ---------------------------------------------------------------------------
# 12. Predicate-branch: phi → type-predicate → BranchTerm
# ---------------------------------------------------------------------------

from menai.menai_value import MenaiNone, MenaiString


class TestPredicateBranchFullElimination:
    """When the phi result is used ONLY by the predicate, both the phi and
    the predicate can be eliminated entirely."""

    def test_none_predicate_all_arms_constant(self):
        """
        phi [#none←A, #none←B] → none? → branch true/false

        Both arms are #none, so none? is always True.  Every path reaches
        true_block directly, and the phi, none?, branch and both defining
        blocks are all eliminated.
        """
        vnone1 = v("none1"); vnone2 = v("none2"); vphi = v("phi"); vpred = v("pred")

        body = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vnone1, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vnone2, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone1, 1), (vnone2, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # Each defining block held only the constant its re-wire consumed, so
        # both are gone and the entry names body (true_block) on both edges.
        assert not any(b.id in (1, 2) for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 10

        # Every arm bypasses the join, so the pass removes it.
        assert not any(b.id == 3 for b in new_f.blocks)

    def test_none_predicate_mixed_arms_full(self):
        """
        phi [#none←A, "str"←B] → none? → branch true/false
        Phi result is used ONLY by none? (not by downstream code).

        #none → none? is True → re-wire to true_block.
        "str" → none? is False → re-wire to false_block.
        Both arms re-wired, phi and predicate eliminated.
        """
        vnone = v("none"); vstr = v("str"); vphi = v("phi"); vpred = v("pred")

        body = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vstr, value=MenaiString("str")), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vstr, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # Both defining blocks held only the constant their re-wire consumed,
        # so both are gone and the entry names both branch targets directly:
        # the #none arm reached true_block, the "str" arm false_block.
        assert not any(b.id in (1, 2) for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 11

        # Every arm bypasses the join, so the pass removes it.
        assert not any(b.id == 3 for b in new_f.blocks)


class TestPredicateBranchPartialElimination:
    """When the phi result is used by downstream code (outside the join block),
    only arms whose branch target does NOT use the phi result can be re-wired.
    The remaining arms stay in the phi."""

    def test_none_predicate_phi_used_in_false_branch(self):
        """
        phi [#none←A, "str"←B, "str2"←C] → none? → branch true/false
        false_block uses the phi result.

        #none → none? True → true_block (safe, true_block doesn't use phi).
        "str" → none? False → false_block (NOT safe, false_block uses phi).
        "str2" → none? False → false_block (NOT safe).

        Result: A re-wired to true_block.  B and C stay in phi.
        The none? and branch are replaced with a direct jump to false_block
        (all remaining arms evaluate to False).
        """
        vnone = v("none"); vs1 = v("s1"); vs2 = v("s2")
        vphi = v("phi"); vpred = v("pred")
        vuse = v("use")

        # false_block uses the phi result — makes it unsafe.
        false_block = block(
            11,
            MenaiCFGBuiltinInstr(result=vuse, op="list-prepend", args=[v("other"), vphi]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="false",
        )
        true_block = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="true")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vs1, value=MenaiString("s1")), terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, MenaiCFGConstInstr(result=vs2, value=MenaiString("s2")), terminator=MenaiCFGJumpTerm(target=4), label="C")

        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vs1, 2), (vs2, 3)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        dispatch = block(
            20,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=3, false_block=2),
            label="dispatch",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=20),
            label="entry",
        )
        f = func(entry, block_a, block_b, block_c, join, true_block, false_block, dispatch)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # The #none block held only the constant its own re-wire consumed, so it
        # is gone and the entry reaches true_block directly.
        assert not any(b.id == 1 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 20

        # String arms stay in phi (not re-wired).
        b_new = block_by_id(new_f, 2)
        assert isinstance(b_new.terminator, MenaiCFGJumpTerm)
        assert b_new.terminator.target == 4

        c_new = block_by_id(new_f, 3)
        assert isinstance(c_new.terminator, MenaiCFGJumpTerm)
        assert c_new.terminator.target == 4

        # Join block: phi has only the two string arms, predicate and branch
        # replaced with a direct jump to false_block (all remaining arms
        # evaluate to False).
        join_new = block_by_id(new_f, 4)
        phi_new = next(i for i in join_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_new.incoming) == 2
        assert not any(isinstance(i, MenaiCFGBuiltinInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGJumpTerm)
        assert join_new.terminator.target == 11

    def test_none_predicate_phi_used_in_false_branch_single_remaining(self):
        """
        phi [#none←A, "str"←B] → none? → branch true/false
        false_block uses the phi result.

        #none → True → true_block (safe).
        "str" → False → false_block (NOT safe).

        Result: A re-wired to true_block.  B is the sole remaining arm.
        The phi becomes trivial (removed), the predicate's arg is updated
        to the sole remaining value, and the branch condition becomes the
        predicate result directly.
        """
        vnone = v("none"); vstr = v("str")
        vphi = v("phi"); vpred = v("pred"); vuse = v("use")

        false_block = block(
            11,
            MenaiCFGBuiltinInstr(result=vuse, op="list-prepend", args=[v("other"), vphi]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="false",
        )
        true_block = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="true")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vstr, value=MenaiString("str")), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vstr, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, true_block, false_block)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # The #none block held only the constant its own re-wire consumed, so it
        # is gone and the entry reaches true_block directly.
        assert not any(b.id == 1 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 2

        # B still jumps to join.
        b_new = block_by_id(new_f, 2)
        assert isinstance(b_new.terminator, MenaiCFGJumpTerm)
        assert b_new.terminator.target == 3

        # Join block: phi stays (trivial but needed — false_block uses its
        # result).  Predicate and branch replaced with a direct jump to
        # false_block (the sole remaining arm evaluates to False).
        join_new = block_by_id(new_f, 3)
        phi_new = next(i for i in join_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_new.incoming) == 1
        assert phi_new.incoming[0][0].id == vstr.id
        assert not any(isinstance(i, MenaiCFGBuiltinInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGJumpTerm)
        assert join_new.terminator.target == 11

    def test_none_predicate_phi_used_in_true_branch(self):
        """
        phi [#none←A, "str"←B, "str2"←C] → none? → branch true/false
        true_block uses the phi result.

        #none → True → true_block (NOT safe, true_block uses phi).
        "str" → False → false_block (safe, false_block doesn't use phi).
        "str2" → False → false_block (safe).

        Result: B and C re-wired to false_block.  A stays in phi.
        The predicate and branch are replaced with a direct jump to
        true_block (the sole remaining arm evaluates to True).
        """
        vnone = v("none"); vs1 = v("s1"); vs2 = v("s2")
        vphi = v("phi"); vpred = v("pred"); vuse = v("use")

        # true_block uses the phi result — makes it unsafe.
        true_block = block(
            10,
            MenaiCFGBuiltinInstr(result=vuse, op="list-prepend", args=[v("other"), vphi]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="true",
        )
        false_block = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="false")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vs1, value=MenaiString("s1")), terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, MenaiCFGConstInstr(result=vs2, value=MenaiString("s2")), terminator=MenaiCFGJumpTerm(target=4), label="C")

        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vs1, 2), (vs2, 3)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        dispatch = block(
            20,
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=3, false_block=2),
            label="dispatch",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=20),
            label="entry",
        )
        f = func(entry, block_a, block_b, block_c, join, true_block, false_block, dispatch)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # Each string block held only the constant its own re-wire consumed, so
        # both are gone and the blocks that branched to them name false_block
        # directly: dispatch reached both, and so names false_block twice.
        assert not any(b.id in (2, 3) for b in new_f.blocks)
        dispatch_new = block_by_id(new_f, 20)
        assert isinstance(dispatch_new.terminator, MenaiCFGBranchTerm)
        assert dispatch_new.terminator.true_block == 11
        assert dispatch_new.terminator.false_block == 11

        # #none arm stays in phi.
        a_new = block_by_id(new_f, 1)
        assert isinstance(a_new.terminator, MenaiCFGJumpTerm)
        assert a_new.terminator.target == 4

        # Join block: phi has only the #none arm, predicate and branch
        # replaced with a direct jump to true_block.
        join_new = block_by_id(new_f, 4)
        phi_new = next(i for i in join_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_new.incoming) == 1
        assert not any(isinstance(i, MenaiCFGBuiltinInstr) for i in join_new.instrs)
        assert isinstance(join_new.terminator, MenaiCFGJumpTerm)
        assert join_new.terminator.target == 10


class TestSoleArmWithNonJumpPredecessor:
    """A sole arm whose predecessor does not end in a plain jump stays folded."""

    def test_non_jump_predecessor_keeps_phi_and_predicate(self):
        """
        The sole constant arm is reached through a branch block, so its edge
        cannot be redirected.  The phi and predicate must stay, leaving a valid
        branch rather than a use of the removed predicate.  The re-wired arm's
        block held only the constant the re-wire consumed, so it is gone and the
        entry reaches true_block directly.
        """
        vcond = v("cond")
        vnone = v("none")
        vstr = v("str")
        vphi = v("phi")
        vpred = v("pred")

        true_block = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="true")
        false_block = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="false")
        other_block = block(12, terminator=MenaiCFGReturnTerm(value=v("z")), label="other")

        block_a = block(
            1,
            MenaiCFGConstInstr(result=vnone, value=MenaiNone()),
            terminator=MenaiCFGJumpTerm(target=4),
            label="A",
        )
        block_c = block(
            3,
            MenaiCFGConstInstr(result=vstr, value=MenaiString("str")),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=4, false_block=12),
            label="C",
        )

        join = block(
            4,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vstr, 3)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=3),
            label="entry",
        )
        f = func(entry, block_a, block_c, join, true_block, false_block, other_block)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        assert not any(b.id == 1 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 3

        c_new = block_by_id(new_f, 3)
        assert isinstance(c_new.terminator, MenaiCFGBranchTerm)
        assert c_new.terminator.true_block == 4

        join_new = block_by_id(new_f, 4)
        phi_new = next(i for i in join_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_new.incoming) == 1
        assert phi_new.incoming[0][0].id == vstr.id
        assert any(
            isinstance(i, MenaiCFGBuiltinInstr) and i.op == "none?"
            for i in join_new.instrs
        )
        assert isinstance(join_new.terminator, MenaiCFGBranchTerm)
        assert join_new.terminator.cond.id == vpred.id


class TestPredicateBranchNonQualifying:
    """Blocks that do not qualify for the predicate-branch optimization."""

    def test_non_predicate_builtin_not_optimized(self):
        """
        A phi feeding a non-type-predicate builtin (e.g. string-length)
        should not be optimized by the predicate-branch path.
        """
        vstr = v("str"); vphi = v("phi"); vpred = v("pred")

        body = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vstr, value=MenaiString("a")), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=v("b"), value=MenaiString("b")), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vstr, 1), (v("b"), 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="string-length", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f

    def test_phi_not_first_instruction_not_optimized(self):
        """
        A block where the phi is not the first instruction (e.g. a guard
        before the phi) should not qualify.
        """
        vnone = v("none"); vstr = v("str"); vphi = v("phi"); vpred = v("pred")

        body = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="body")
        exit_ = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="exit")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGConstInstr(result=vstr, value=MenaiString("str")), terminator=MenaiCFGJumpTerm(target=3), label="B")

        from menai.cfg.menai_cfg import MenaiCFGGuardInstr
        join = block(
            3,
            MenaiCFGGuardInstr(value=vphi, expected_type="string"),
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vstr, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, body, exit_)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f


class TestPredicateBranchEndToEnd:
    """End-to-end tests compiling real Menai source through the full pipeline."""

    def _compile_cfg(self, source: str, passes):
        from menai.ast.menai_lexer import MenaiLexer
        from menai.ast.menai_ast_builder import MenaiASTBuilder
        from menai.ast.menai_ast_semantic_analyzer import MenaiASTSemanticAnalyzer
        from menai.ast.menai_ast_module_resolver import MenaiASTModuleResolver
        from menai.ast.menai_ast_desugarer import MenaiASTDesugarer
        from menai.ast.menai_ast_constant_folder import MenaiASTConstantFolder
        from menai.ir.menai_ir_builder import MenaiIRBuilder
        from menai.ir.menai_ir_optimizer import MenaiIROptimizer
        from menai.cfg.menai_cfg_builder import MenaiCFGBuilder

        tokens = MenaiLexer().lex(source)
        ast = MenaiASTBuilder().build(tokens, source, "")
        ast = MenaiASTSemanticAnalyzer().analyze(ast, source)
        ast = MenaiASTModuleResolver(None).resolve(ast)
        ast = MenaiASTDesugarer().desugar(ast)
        ast = MenaiASTConstantFolder().optimize(ast)
        ir = MenaiIRBuilder().build(ast)
        ir, _ = MenaiIROptimizer().optimize(ir)
        cfg = MenaiCFGBuilder().build(ir)

        context = MenaiCFGContext()
        changed = True
        while changed:
            changed = False
            for p in passes:
                cfg, c = p.optimize(cfg, context)
                changed = changed or c
        return cfg

    def _find_func(self, cfg, name):
        for b in cfg.blocks:
            for instr in b.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    if instr.function.binding_name == name:
                        return instr.function
                    found = self._find_func(instr.function, name)
                    if found:
                        return found
        return None

    def _all_funcs(self, cfg):
        """Return all MenaiCFGFunctions in the closure tree."""
        result = []
        for b in cfg.blocks:
            for instr in b.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    result.append(instr.function)
                    result.extend(self._all_funcs(instr.function))
        return result

    MATCH_NONE = r"""
    (let ((parse-esc
              (lambda (s)
                (let ((unescaped
                       (match s
                         ("\"" "\"") ("\\" "\\") ("/" "/")
                         ("n" "\n") ("r" "\r") ("t" "\t")
                         (_ #none))))
                  (if (none? unescaped)
                      "none"
                      unescaped)))))
      parse-esc)
    """

    def test_match_none_predicate_eliminated(self):
        """
        (match s (... (_ #none))) followed by (if (none? unescaped) ...)
        should eliminate the none? runtime check.

        The matched string arms produce known strings; none? on them is
        statically False, so they jump directly to the false branch.
        The #none wildcard arm produces #none; none? on that is statically
        True, so it jumps directly to the true branch.
        The none? builtin should be eliminated entirely.
        """
        passes = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGBranchConstProp(),
            MenaiCFGSimplifyBlocks(),
        ]

        cfg = self._compile_cfg(self.MATCH_NONE, passes)
        all_funcs = self._all_funcs(cfg)
        assert len(all_funcs) > 0, "should have at least one function"

        # No none? builtins should remain in the function.
        # The match+none? pattern should be optimized in all functions.
        assert not any(
            isinstance(i, MenaiCFGBuiltinInstr) and i.op == 'none?'
            for f in all_funcs
            for b in f.blocks
            for i in b.instrs
        ), "none? should be eliminated by predicate-branch optimization"

    def test_match_none_correct_results(self):
        """The match+none? pattern must produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate(r"""
        (let ((parse-esc
                  (lambda (s)
                    (let ((unescaped
                           (match s
                             ("\"" "\"") ("\\" "\\") ("/" "/")
                             ("n" "\n") ("r" "\r") ("t" "\t")
                             (_ #none))))
                      (if (none? unescaped)
                          "none"
                          unescaped)))))
          (list
            (parse-esc "\\")
            (parse-esc "n")
            (parse-esc "t")
            (parse-esc "x")))
        """)
        assert result == ["\\", "\n", "\t", "none"]


# ---------------------------------------------------------------------------
# 13. Predicate-branch, sole remaining arm non-constant, phi used downstream
# ---------------------------------------------------------------------------

class TestPredicateBranchSoleNonConstantArm:
    """When a predicate-branch phi has one constant arm re-wired away and the
    sole remaining arm is non-constant, the phi must be retained if any branch
    target still uses its result.

    The predicate cannot be statically evaluated (the remaining value is not
    a known constant), so the branch stays and both targets remain reachable.
    Removing the phi in that situation leaves the downstream use undefined.
    """

    def test_phi_retained_when_target_uses_it(self):
        """
        phi [#none←A, %r←B] → none? → branch true/false
        false_block uses the phi result; %r is non-constant.

        #none → none? True → true_block (safe).
        %r → not a constant, so the predicate cannot be evaluated at compile
        time and the branch must stay.  false_block uses the phi result, so
        the phi must be retained with its reduced incoming list.
        """
        vnone = v("none"); vr = v("r"); vphi = v("phi"); vpred = v("pred")
        vuse = v("use")

        false_block = block(
            11,
            MenaiCFGBuiltinInstr(result=vuse, op="list-prepend", args=[v("other"), vphi]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="false",
        )
        true_block = block(10, terminator=MenaiCFGReturnTerm(value=v("x")), label="true")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vr, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, true_block, false_block)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert changed

        # The #none block held only the constant its own re-wire consumed, so it
        # is gone and the entry reaches true_block directly.
        assert not any(b.id == 1 for b in new_f.blocks)
        entry_new = block_by_id(new_f, 0)
        assert isinstance(entry_new.terminator, MenaiCFGBranchTerm)
        assert entry_new.terminator.true_block == 10
        assert entry_new.terminator.false_block == 2

        # Join block must retain the phi (false_block still uses its result),
        # with only the non-constant arm remaining.  The predicate and branch
        # must also be retained — the predicate cannot be evaluated at compile
        # time, so the branch direction is not statically known.
        join_new = block_by_id(new_f, 3)
        phi_new = next(i for i in join_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert len(phi_new.incoming) == 1
        assert phi_new.incoming[0][0].id == vr.id
        assert isinstance(join_new.terminator, MenaiCFGBranchTerm)

    def test_phi_retained_when_true_target_uses_it(self):
        """
        phi [#none←A, %r←B] → none? → branch true/false
        true_block uses the phi result; %r is non-constant.

        #none → none? True → true_block (NOT safe, true_block uses phi).
        %r → non-constant, so the branch must stay.  Because true_block uses
        the phi result, that arm cannot be re-wired.  Nothing can be
        re-wired, so the pass makes no change and the phi is retained intact.
        """
        vnone = v("none"); vr = v("r"); vphi = v("phi"); vpred = v("pred")
        vuse = v("use")

        true_block = block(
            10,
            MenaiCFGBuiltinInstr(result=vuse, op="list-prepend", args=[v("other"), vphi]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="true",
        )
        false_block = block(11, terminator=MenaiCFGReturnTerm(value=v("y")), label="false")

        block_a = block(1, MenaiCFGConstInstr(result=vnone, value=MenaiNone()), terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, MenaiCFGBuiltinInstr(result=vr, op="p", args=[]), terminator=MenaiCFGJumpTerm(target=3), label="B")

        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(vnone, 1), (vr, 2)]),
            MenaiCFGBuiltinInstr(result=vpred, op="none?", args=[vphi]),
            terminator=MenaiCFGBranchTerm(cond=vpred, true_block=10, false_block=11),
            label="join",
        )

        vcond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, true_block, false_block)

        new_f, changed = MenaiCFGBranchConstProp()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f
