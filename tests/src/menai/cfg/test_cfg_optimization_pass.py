"""
Tests for the shared CFG pass helpers in menai_cfg_optimization_pass.

Covers:
  1. remove_unreachable_blocks drops the phi entries that name the blocks it
     removes, so a join never names a predecessor that is no longer there.
  2. The value such an entry held stops counting as a use, so the sweep that
     follows removes the definition nothing else reads.
  3. A function with no unreachable blocks is returned unchanged.
  4. assert_cfg_invariants accepts a well-formed function and rejects a phi
     entry naming a block the function does not contain.
  5. End-to-end: a folded predicate leaves no phi entry naming a removed block,
     and the operand chain the fold orphaned is swept.
"""

import pytest

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGValue,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    assert_cfg_invariants,
    prune_dead_definitions,
    remove_unreachable_blocks,
    value_reference_counts,
)
from menai.cfg.menai_cfg_predicate_fold import MenaiCFGPredicateFold
from menai.cfg.menai_cfg_type_fact import TypeFact
from menai.menai_value import MenaiInteger, MenaiString


_vid = 4000


def v(hint: str = "") -> MenaiCFGValue:
    """Return a fresh SSA value for a hand-built CFG."""
    global _vid
    _vid += 1
    return MenaiCFGValue(id=_vid, hint=hint)


def block(bid: int, *instrs, terminator=None, label: str = "block") -> MenaiCFGBlock:
    """Return a CFG block with the given id, instructions and terminator."""
    return MenaiCFGBlock(
        id=bid,
        label=label,
        instrs=tuple(instrs),
        terminator=terminator,
    )


def phi_entries(func_: MenaiCFGFunction, block_id: int) -> list[tuple[int, int]]:
    """Return the (value id, predecessor id) entries of the phis in `block_id`."""
    found: list[tuple[int, int]] = []
    for cfg_block in func_.blocks:
        if cfg_block.id != block_id:
            continue

        for instr in cfg_block.instrs:
            if isinstance(instr, MenaiCFGPhiInstr):
                found.extend((value.id, pred) for value, pred in instr.incoming)

    return found


def _branched_function() -> tuple[MenaiCFGFunction, MenaiCFGValue, MenaiCFGValue]:
    """
    Return a CFG whose join block is reached by a disconnected arm.

    Block 0 defines %x and jumps to block 1.  Block 1 defines %y and jumps to
    the join.  Block 2 is the arm a fold has disconnected: it has no predecessor
    and jumps to the join, contributing %x.  Block 3 is the join, whose phi
    pairs %y from block 1 and %x from block 2.
    """
    vx = v("x")
    vy = v("y")
    vr = v("r")

    entry = block(
        0,
        MenaiCFGConstInstr(result=vx, value=MenaiInteger(7)),
        terminator=MenaiCFGJumpTerm(target=1),
        label="entry",
    )
    taken = block(
        1,
        MenaiCFGConstInstr(result=vy, value=MenaiInteger(9)),
        terminator=MenaiCFGJumpTerm(target=3),
        label="taken",
    )
    disconnected = block(2, terminator=MenaiCFGJumpTerm(target=3), label="disconnected")
    join = block(
        3,
        MenaiCFGPhiInstr(result=vr, incoming=((vy, 1), (vx, 2))),
        terminator=MenaiCFGReturnTerm(value=vr),
        label="join",
    )
    return MenaiCFGFunction(blocks=(entry, taken, disconnected, join)), vx, vy


class TestRemoveUnreachableBlocks:
    """Removing a block also removes the phi entries that name it."""

    def test_drops_the_entry_naming_a_removed_block(self):
        """
        The join's phi keeps only the entry from the block that is still there.
        """
        func_, _vx, _vy = _branched_function()

        result, changed = remove_unreachable_blocks(func_)

        assert changed
        assert [b.id for b in result.blocks] == [0, 1, 3]
        assert phi_entries(result, 3) == [(_vy.id, 1)]

    def test_leaves_a_well_formed_function_unchanged(self):
        """
        A function every block of which is reachable is returned as it was, and
        no phi entry is rewritten.
        """
        func_, _vx, _vy = _branched_function()
        reachable_only = MenaiCFGFunction(
            blocks=tuple(b for b in func_.blocks if b.id != 2)
        )
        join = reachable_only.blocks[-1]
        repaired = MenaiCFGPhiInstr(
            result=join.instrs[0].result,
            incoming=((join.instrs[0].incoming[0][0], 1),),
        )
        well_formed = MenaiCFGFunction(
            blocks=(
                *reachable_only.blocks[:-1],
                MenaiCFGBlock(
                    id=join.id,
                    label=join.label,
                    instrs=(repaired,),
                    terminator=join.terminator,
                ),
            )
        )

        result, changed = remove_unreachable_blocks(well_formed)

        assert not changed
        assert result is well_formed

    def test_the_removed_entry_stops_keeping_its_value_alive(self):
        """
        %x is defined in the entry block and read only by the entry the removal
        dropped, so the sweep that follows removes its definition.
        """
        func_, vx, _vy = _branched_function()
        assert value_reference_counts(func_)[vx.id] == 1

        result, _changed = remove_unreachable_blocks(func_)
        assert value_reference_counts(result).get(vx.id, 0) == 0

        swept, _pruned = prune_dead_definitions(result)
        defined = {
            getattr(instr, "result", None).id
            for cfg_block in swept.blocks
            for instr in cfg_block.instrs
            if getattr(instr, "result", None) is not None
        }
        assert vx.id not in defined


class TestAssertCfgInvariants:
    """Every phi entry must name a block that is in the function."""

    def test_accepts_a_well_formed_function(self):
        """A phi whose entries name real predecessor blocks satisfies the check."""
        func_, _vx, _vy = _branched_function()

        assert_cfg_invariants(func_, "TestPass")

    def test_rejects_an_entry_naming_a_missing_block(self):
        """An entry naming a block the function does not contain is a failure."""
        func_, _vx, _vy = _branched_function()
        broken = MenaiCFGFunction(blocks=tuple(b for b in func_.blocks if b.id != 2))

        with pytest.raises(AssertionError) as raised:
            assert_cfg_invariants(broken, "TestPass")

        assert "TestPass" in str(raised.value)
        assert "block 2" in str(raised.value)


class TestFoldedPredicateLeavesNoStaleEntry:
    """A folded predicate leaves a CFG that satisfies the phi invariant."""

    def test_fold_removes_the_entry_from_the_disconnected_arm(self):
        """
        entry: %s = const "abc"; %p = integer?(%s); branch %p → then / else
        then:  jump → join
        else:  %n = const 0; jump → join
        join:  %r = phi [(%s, then), (%n, else)]; return %r

        %s is proven to be a string, so the branch always takes its false edge.
        The then block is removed with its phi entry, and %s is read by nothing,
        so its definition and the folded predicate are swept.
        """
        vs = v("s")
        vp = v("p")
        vn = v("n")
        vr = v("r")

        entry = block(
            0,
            MenaiCFGConstInstr(result=vs, value=MenaiString("abc")),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vs]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        then = block(1, terminator=MenaiCFGJumpTerm(target=3), label="then")
        els = block(
            2,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(0)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="else",
        )
        join = block(
            3,
            MenaiCFGPhiInstr(result=vr, incoming=((vs, 1), (vn, 2))),
            terminator=MenaiCFGReturnTerm(value=vr),
            label="join",
        )
        func_ = MenaiCFGFunction(blocks=(entry, then, els, join))

        context = MenaiCFGContext()
        context.set_facts(func_, {vs.id: TypeFact(kind="string")})

        result, changed = MenaiCFGPredicateFold()._optimize_function(func_, context)

        assert changed
        assert_cfg_invariants(result, "MenaiCFGPredicateFold")
        assert phi_entries(result, 3) == [(vn.id, 2)]

        defined = {
            getattr(instr, "result", None).id
            for cfg_block in result.blocks
            for instr in cfg_block.instrs
            if getattr(instr, "result", None) is not None
        }
        assert vs.id not in defined
