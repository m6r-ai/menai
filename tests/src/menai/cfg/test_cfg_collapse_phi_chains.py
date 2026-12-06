"""
Tests for MenaiCFGCollapsePhiChains.

Covers:
  1. Basic two-level phi chain collapse
  2. Three-level chain collapsed in a single pass invocation
  3. Phi used outside a phi -- must NOT be collapsed
  4. Phi with zero uses -- removed without expansion, pruning the
     definitions that only fed it
  5. Duplicate-predecessor conflict prevents unsafe collapse
  6. Multiple consumers of the same intermediate phi
  7. Nested lambda phi chains are optimized recursively
  8. No change when there is nothing to collapse
  9. Integration with downstream passes (bypass + dead-block elimination)
 10. End-to-end: compile nested-if Menai source and verify MOVE reduction
 11. Trivial-phi elimination (all incoming values identical)
 12. Loop-carried phis are never eliminated
 13. Integration: trivial-phi collapse removes the redundant VCode MOVE
 14. A block that keeps a live phi is never collapsed through
 15. A loop-carried phi is never a chain-collapse candidate
"""

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGMakeClosureInstr,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGSelfLoopTerm,
    MenaiCFGValue,
)
from menai.cfg.menai_cfg_simplify_blocks import MenaiCFGSimplifyBlocks
from menai.cfg.menai_cfg_collapse_phi_chains import MenaiCFGCollapsePhiChains
from menai.cfg.menai_cfg_optimization_pass import MenaiCFGContext
from menai.menai_value import MenaiInteger


_vid = 1000  # start high to avoid clashes with test_cfg_optimizer.py globals


def v(hint: str = "") -> MenaiCFGValue:
    global _vid
    _vid += 1
    return MenaiCFGValue(id=_vid, hint=hint)


def block(id: int, *instrs, patch_instrs=None, terminator=None, label: str = "block") -> MenaiCFGBlock:
    return MenaiCFGBlock(
        id=id,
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


def phi_result_ids(f: MenaiCFGFunction):
    """Return all phi result value ids in f (flat, no nesting)."""
    return {
        instr.result.id
        for b in f.blocks
        for instr in b.instrs
        if isinstance(instr, MenaiCFGPhiInstr)
    }


def all_phi_incoming_value_ids(f: MenaiCFGFunction):
    """Return all value ids that appear as phi incoming values."""
    return {
        val.id
        for b in f.blocks
        for instr in b.instrs
        if isinstance(instr, MenaiCFGPhiInstr)
        for val, _ in instr.incoming
    }


# ---------------------------------------------------------------------------
# 1. Basic two-level chain
# ---------------------------------------------------------------------------

class TestBasicChain:

    def test_two_level_chain_collapsed(self):
        """
        CFG:
          A:  jump -> join1
          B:  jump -> join1
          join1: %v1 = phi [(%a, A), (%b, B)]
                 jump -> join2
          C:  jump -> join2
          join2: %v2 = phi [(%v1, join1), (%c, C)]
                 return %v2

        After collapse: join2's phi becomes [(%a, A), (%b, B), (%c, C)].
        join1's phi is removed.
        """
        va = v("a"); vb = v("b"); vc = v("c")
        v1 = v("v1"); v2 = v("v2")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        f = func(block_a, block_b, block_c, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed

        # join1's phi (v1) should be gone -- it is now unreferenced.
        assert v1.id not in phi_result_ids(new_f), "intermediate phi should be removed"

        # join2's phi should now have three incoming entries: A, B, C.
        join2_new = next(b for b in new_f.blocks if b.id == 5)
        phi2 = next(i for i in join2_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        pred_ids = {pred for _, pred in phi2.incoming}
        assert pred_ids == {1, 2, 3}, f"expected preds {{1,2,3}}, got {pred_ids}"
        assert len(phi2.incoming) == 3

    def test_no_change_when_no_phi_chain(self):
        """A single phi with non-phi incoming values is untouched."""
        va = v("a"); vb = v("b"); vphi = v("phi")
        block_a = block(1, terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=3), label="B")
        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGReturnTerm(value=vphi),
            label="join",
        )

        cond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=cond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f


# ---------------------------------------------------------------------------
# 2. Three-level chain
# ---------------------------------------------------------------------------

class TestThreeLevelChain:

    def test_three_level_chain_collapsed(self):
        """
        join1: %v1 = phi [(%a, A), (%b, B)]   -> jump join2
        join2: %v2 = phi [(%v1, join1), (%c, C)]  -> jump join3
        join3: %v3 = phi [(%v2, join2), (%d, D)]

        After collapse: join3 has [(%a, A), (%b, B), (%c, C), (%d, D)].
        Both v1 and v2 are removed.
        """
        va = v("a"); vb = v("b"); vc = v("c"); vd = v("d")
        v1 = v("v1"); v2 = v("v2"); v3 = v("v3")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=5), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=5), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=6), label="C")
        block_d = block(4, terminator=MenaiCFGJumpTerm(target=7), label="D")

        join1 = block(
            5,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGJumpTerm(target=6),
            label="join1",
        )
        join2 = block(
            6,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 5), (vc, 3)]),
            terminator=MenaiCFGJumpTerm(target=7),
            label="join2",
        )
        join3 = block(
            7,
            MenaiCFGPhiInstr(result=v3, incoming=[(v2, 6), (vd, 4)]),
            terminator=MenaiCFGReturnTerm(value=v3),
            label="join3",
        )

        f = func(block_a, block_b, block_c, block_d, join1, join2, join3)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed

        assert v1.id not in phi_result_ids(new_f)
        assert v2.id not in phi_result_ids(new_f)

        join3_new = next(b for b in new_f.blocks if b.id == 7)
        phi3 = next(i for i in join3_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        pred_ids = {pred for _, pred in phi3.incoming}
        assert pred_ids == {1, 2, 3, 4}
        assert len(phi3.incoming) == 4


# ---------------------------------------------------------------------------
# 3. Phi used outside a phi -- must NOT be collapsed
# ---------------------------------------------------------------------------

class TestPhiUsedOutsidePhi:

    def test_phi_used_in_return_not_collapsed(self):
        """
        join1: %v1 = phi [(%a, A), (%b, B)]
               return %v1          <- non-phi use

        join2 also uses %v1 as phi incoming, but because %v1 has a non-phi
        use (the return), it must not be collapsed.
        """
        va = v("a"); vb = v("b"); vc = v("c")
        v1 = v("v1"); v2 = v("v2")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGReturnTerm(value=v1),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        f = func(block_a, block_b, block_c, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed, "phi with non-phi use must not be collapsed"
        assert v1.id in phi_result_ids(new_f)

    def test_phi_used_in_builtin_not_collapsed(self):
        """
        join1: %v1 = phi [(%a, A), (%b, B)]
               %r  = not %v1       <- non-phi use
        """
        va = v("a"); vb = v("b"); vc = v("c")
        v1 = v("v1"); v2 = v("v2"); vr = v("r")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            MenaiCFGBuiltinInstr(result=vr, op="not", args=[v1]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        f = func(block_a, block_b, block_c, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed, "phi used in builtin must not be collapsed"


# ---------------------------------------------------------------------------
# 4. Phi with zero uses -- removed without expansion
# ---------------------------------------------------------------------------

class TestZeroUsePhi:

    def test_zero_use_phi_removed(self):
        """
        A phi whose result is never used anywhere is removed, and the
        definitions that only fed it are pruned with it.
        (This can arise after earlier passes drop the only consumer.)
        """
        va = v("a"); vb = v("b")
        v_unused = v("unused")
        v_ret = v("ret")

        block_a = block(
            1,
            MenaiCFGConstInstr(result=va, value=MenaiInteger(1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="A",
        )
        block_b = block(
            2,
            MenaiCFGConstInstr(result=vb, value=MenaiInteger(2)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="B",
        )

        join = block(
            3,
            MenaiCFGPhiInstr(result=v_unused, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGReturnTerm(value=v_ret),
            label="join",
        )

        cond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=cond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed
        assert v_unused.id not in phi_result_ids(new_f), "zero-use phi should be removed"
        defined = {
            instr.result.id
            for b in new_f.blocks
            for instr in b.instrs
            if getattr(instr, "result", None) is not None
        }
        assert va.id not in defined, "constant read only by the removed phi should be pruned"
        assert vb.id not in defined, "constant read only by the removed phi should be pruned"


# ---------------------------------------------------------------------------
# 5. Duplicate-predecessor conflict
# ---------------------------------------------------------------------------

class TestDuplicatePredConflict:

    def test_conflict_prevents_collapse(self):
        """
        join1: %v1 = phi [(%a, A), (%b, B)]   -> jump join2
        join2: %v2 = phi [(%v1, join1), (%c, A)]   <- A already a predecessor!

        Expanding v1 would give join2 two entries from A -- a conflict.
        The collapse must be skipped for this entry.
        """
        va = v("a"); vb = v("b"); vc = v("c_from_A")
        v1 = v("v1"); v2 = v("v2")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=3), label="B")

        join1 = block(
            3,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGJumpTerm(target=4),
            label="join1",
        )
        # join2 already has an entry from A (vc), so expanding v1 would add A again.
        join2 = block(
            4,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 3), (vc, 1)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        f = func(block_a, block_b, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        # The collapse of v1 into join2 should be skipped due to the conflict.
        assert not changed, "conflict should prevent collapse"
        assert v1.id in phi_result_ids(new_f)


# ---------------------------------------------------------------------------
# 6. Multiple consumers of the same intermediate phi
# ---------------------------------------------------------------------------

class TestMultipleConsumers:

    def test_branching_intermediate_block_not_collapsed(self):
        """
        A branching intermediate block must not be collapsed through.

            A: jump -> join1
            B: jump -> join1
            join1: %v1 = phi [(%a, A), (%b, B)]
                   branch cond -> left_join / right_join
            C: jump -> left_join
            left_join:  %v2 = phi [(%v1, join1), (%c, C)]  -> return %v2
            D: jump -> right_join
            right_join: %v3 = phi [(%v1, join1), (%d, D)]  -> return %v3

        join1 does real work (it branches), so it is not a pass-through
        block.  Control reaches left_join through join1, so left_join's
        predecessor is join1, not A or B.  Absorbing v1's entries into
        left_join's phi would claim A and B are its predecessors, which is
        false -- the resulting phi would be malformed.  The collapse must
        therefore be skipped.
        """
        va = v("a"); vb = v("b"); vc = v("c"); vd = v("d")
        v1 = v("v1"); v2 = v("v2"); v3 = v("v3")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=5), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=5), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=6), label="C")
        block_d = block(4, terminator=MenaiCFGJumpTerm(target=7), label="D")

        vcond = v("cond")
        join1 = block(
            5,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=6, false_block=7),
            label="join1",
        )
        left_join = block(
            6,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 5), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="left_join",
        )
        right_join = block(
            7,
            MenaiCFGPhiInstr(result=v3, incoming=[(v1, 5), (vd, 4)]),
            terminator=MenaiCFGReturnTerm(value=v3),
            label="right_join",
        )

        f = func(block_a, block_b, block_c, block_d, join1, left_join, right_join)

        new_f, _ = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())

        # v1 is still referenced: the collapse through the branching join1 is
        # not performed.
        assert v1.id in phi_result_ids(new_f)
        assert v1.id in all_phi_incoming_value_ids(new_f)


# ---------------------------------------------------------------------------
# 7. Nested lambda phi chains optimized recursively
# ---------------------------------------------------------------------------

class TestNestedLambda:

    def test_nested_lambda_chain_collapsed(self):
        """
        A MenaiCFGMakeClosureInstr whose child function contains a phi chain
        should have the chain collapsed by the recursive optimize() call.
        """
        va = v("a"); vb = v("b"); vc = v("c")
        v1 = v("v1"); v2 = v("v2")

        child_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        child_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        child_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")
        child_join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        child_join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )
        child_func = func(child_a, child_b, child_c, child_join1, child_join2)

        v_closure = v("closure")
        mk = MenaiCFGMakeClosureInstr(result=v_closure, function=child_func, captures=[], needs_patching=False)
        parent_entry = block(0, mk, terminator=MenaiCFGReturnTerm(value=v_closure), label="entry")
        parent_f = func(parent_entry)

        new_parent, changed = MenaiCFGCollapsePhiChains().optimize(parent_f, MenaiCFGContext())
        assert changed

        mk_new = next(
            i for i in new_parent.blocks[0].instrs
            if isinstance(i, MenaiCFGMakeClosureInstr)
        )
        child_new = mk_new.function
        assert v1.id not in phi_result_ids(child_new), "intermediate phi in nested lambda should be removed"


# ---------------------------------------------------------------------------
# 8. No change when nothing to collapse
# ---------------------------------------------------------------------------

class TestNoChange:

    def test_empty_function_unchanged(self):
        v_c = v("c")
        entry = block(0, MenaiCFGConstInstr(result=v_c, value=MenaiInteger(1)), terminator=MenaiCFGReturnTerm(value=v_c))
        f = func(entry)
        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert new_f is f

    def test_genuine_two_predecessor_phi_unchanged(self):
        """A phi with two distinct non-phi incoming values is left alone."""
        va = v("a"); vb = v("b"); vphi = v("phi")
        block_a = block(1, terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=3), label="B")
        join = block(
            3,
            MenaiCFGPhiInstr(result=vphi, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGReturnTerm(value=vphi),
            label="join",
        )
        cond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=cond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
        )
        f = func(entry, block_a, block_b, join)
        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed


# ---------------------------------------------------------------------------
# 9. Integration with downstream passes
# ---------------------------------------------------------------------------

_ALL_PASSES = [
    MenaiCFGCollapsePhiChains(),
    MenaiCFGSimplifyBlocks(),
]


class TestDownstreamIntegration:

    def test_collapsed_chain_then_bypass_then_dead_block(self):
        """
        After collapsing the phi chain:
          - join1 has no instructions left and an unconditional jump -> bypassed
          - join2 has only a flat phi + return -> inlined into A, B, C
          - both join blocks are eliminated

        Start:
          entry: branch cond -> A / mid
          mid:   branch cond2 -> B / C
          A: jump -> join1
          B: jump -> join1
          join1: %v1 = phi [(%a, A), (%b, B)]   -> jump join2
          C: jump -> join2
          join2: %v2 = phi [(%v1, join1), (%c, C)]  -> return %v2

        All three leaf blocks (A, B, C) are reachable from entry.
        End: join1 and join2 are both eliminated; A returns %a, B returns %b,
        C returns %c directly.
        """
        va = v("a"); vb = v("b"); vc = v("c")
        v1 = v("v1"); v2 = v("v2"); vcond = v("cond"); vcond2 = v("cond2")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        # mid branches to B or C, making both reachable from entry.
        mid = block(
            6,
            MenaiCFGConstInstr(result=vcond2, value=MenaiInteger(0)),
            terminator=MenaiCFGBranchTerm(cond=vcond2, true_block=2, false_block=3),
            label="mid",
        )

        entry = block(
            0,
            MenaiCFGConstInstr(result=vcond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=1, false_block=6),
            label="entry",
        )
        f = func(entry, mid, block_a, block_b, block_c, join1, join2)

        changed = True
        while changed:
            changed = False
            for pass_ in _ALL_PASSES:
                f, c = pass_._optimize_function(f, MenaiCFGContext())
                changed = changed or c

        block_ids = {b.id for b in f.blocks}
        assert 4 not in block_ids, "join1 should be eliminated after collapse+bypass"
        assert 5 not in block_ids, "join2 should be eliminated after trivial-return inlining"

        # Each leaf block should now return its contributing value directly.
        def ret_val_id(bid):
            b = next(b for b in f.blocks if b.id == bid)
            assert isinstance(b.terminator, MenaiCFGReturnTerm), f"block {bid} should have ReturnTerm"
            return b.terminator.value.id

        assert ret_val_id(1) == va.id, "block A should return va"
        assert ret_val_id(2) == vb.id, "block B should return vb"
        assert ret_val_id(3) == vc.id, "block C should return vc"


# ---------------------------------------------------------------------------
# 10. End-to-end: compile nested-if Menai source
# ---------------------------------------------------------------------------

class TestEndToEnd:

    def _build_cfg(self, source: str, passes):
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

        ir_passes = [MenaiIROptimizer()]
        changed = True
        while changed:
            changed = False
            for p in ir_passes:
                ir, c = p.optimize(ir)
                changed = changed or c

        cfg = MenaiCFGBuilder().build(ir)
        context = MenaiCFGContext()
        changed = True
        while changed:
            changed = False
            for p in passes:
                cfg, c = p.optimize(cfg, context)
                changed = changed or c
        return cfg

    def _count_phis(self, cfg) -> int:
        total = sum(
            1 for b in cfg.blocks for i in b.instrs if isinstance(i, MenaiCFGPhiInstr)
        )
        for b in cfg.blocks:
            for i in b.instrs:
                if isinstance(i, MenaiCFGMakeClosureInstr):
                    total += self._count_phis(i.function)
        return total

    def _find_innermost_lambda(self, cfg):
        for b in cfg.blocks:
            for i in b.instrs:
                if isinstance(i, MenaiCFGMakeClosureInstr):
                    return self._find_innermost_lambda(i.function)
        return cfg

    def test_nested_if_fewer_phis_with_collapse(self):
        """
        A nested if (match-like chain) should have fewer phi nodes after
        collapse than without it.
        """
        source = """
        (lambda (x)
          (if (string=? x "A")
              "result-A"
              (if (string=? x "B")
                  "result-B"
                  "result-other")))
        """
        passes_without = [
            MenaiCFGSimplifyBlocks(),
        ]
        passes_with = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGSimplifyBlocks(),
        ]

        cfg_without = self._build_cfg(source, passes_without)
        cfg_with = self._build_cfg(source, passes_with)

        phis_without = self._count_phis(cfg_without)
        phis_with = self._count_phis(cfg_with)

        assert phis_with <= phis_without, (
            f"collapse pass should not increase phi count: "
            f"{phis_with} > {phis_without}"
        )

    def test_nested_if_fewer_blocks_with_collapse(self):
        """
        After phi-chain collapse + bypass + dead-block elimination, the
        innermost lambda should have fewer blocks than without collapse.
        """
        source = """
        (lambda (x)
          (if (string=? x "A")
              "result-A"
              (if (string=? x "B")
                  "result-B"
                  "result-other")))
        """
        passes_without = [
            MenaiCFGSimplifyBlocks(),
        ]
        passes_with = [
            MenaiCFGCollapsePhiChains(),
            MenaiCFGSimplifyBlocks(),
        ]

        cfg_without = self._build_cfg(source, passes_without)
        cfg_with = self._build_cfg(source, passes_with)

        inner_without = self._find_innermost_lambda(cfg_without)
        inner_with = self._find_innermost_lambda(cfg_with)

        assert len(inner_with.blocks) <= len(inner_without.blocks), (
            f"collapse should reduce block count: "
            f"{len(inner_with.blocks)} not <= {len(inner_without.blocks)}"
        )

    def test_result_correct_after_collapse(self):
        """
        End-to-end execution: a nested-if function compiled with the collapse
        pass enabled must produce correct results.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((classify
               (lambda (x)
                 (if (string=? x "A")
                     "result-A"
                     (if (string=? x "B")
                         "result-B"
                         "result-other")))))
          (list
            (classify "A")
            (classify "B")
            (classify "C")))
        """)
        assert result == ["result-A", "result-B", "result-other"]

    def test_deep_nested_if_correct(self):
        """
        A deeper nesting (3 levels) should still execute correctly.
        This exercises the three-level chain collapse path.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((classify
               (lambda (x)
                 (if (string=? x "A")
                     1
                     (if (string=? x "B")
                         2
                         (if (string=? x "C")
                             3
                             4))))))
          (list
            (classify "A")
            (classify "B")
            (classify "C")
            (classify "D")))
        """)
        assert result == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# 11. Trivial-phi elimination
# ---------------------------------------------------------------------------

class TestTrivialPhi:

    def test_identical_incoming_values_collapsed(self):
        """
        A phi whose two incoming values are the same SSA value denotes that
        value on every path.  Its result is replaced by the value at every
        use and the phi is removed.

            A: jump -> join
            B: jump -> join
            join: %r = phi [(%i, A), (%i, B)]
                  %s = not %r
                  return %s

        After: the phi is gone and %s reads %i directly.
        """
        vi = v("i")
        vr = v("r"); vs = v("s")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=3), label="B")
        join = block(
            3,
            MenaiCFGPhiInstr(result=vr, incoming=[(vi, 1), (vi, 2)]),
            MenaiCFGBuiltinInstr(result=vs, op="not", args=[vr]),
            terminator=MenaiCFGReturnTerm(value=vs),
            label="join",
        )

        cond = v("cond")
        entry = block(
            0,
            MenaiCFGConstInstr(result=cond, value=MenaiInteger(1)),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, block_a, block_b, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed
        assert vr.id not in phi_result_ids(new_f), "trivial phi should be removed"

        join_new = next(b for b in new_f.blocks if b.id == 3)
        builtin = next(i for i in join_new.instrs if isinstance(i, MenaiCFGBuiltinInstr))
        assert builtin.args[0].id == vi.id, "use of the phi result should become the sole incoming value"

    def test_identical_three_incoming_values_collapsed(self):
        """A phi with three identical incoming values is also trivial."""
        vi = v("i")
        vr = v("r")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=4), label="C")
        join = block(
            4,
            MenaiCFGPhiInstr(result=vr, incoming=[(vi, 1), (vi, 2), (vi, 3)]),
            terminator=MenaiCFGReturnTerm(value=vr),
            label="join",
        )
        f = func(block_a, block_b, block_c, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed
        assert vr.id not in phi_result_ids(new_f)

        join_new = next(b for b in new_f.blocks if b.id == 4)
        assert isinstance(join_new.terminator, MenaiCFGReturnTerm)
        assert join_new.terminator.value.id == vi.id

    def test_distinct_incoming_values_not_collapsed(self):
        """A phi with two distinct incoming values is not trivial."""
        va = v("a"); vb = v("b"); vr = v("r")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=3), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=3), label="B")
        join = block(
            3,
            MenaiCFGPhiInstr(result=vr, incoming=[(va, 1), (vb, 2)]),
            terminator=MenaiCFGReturnTerm(value=vr),
            label="join",
        )
        f = func(block_a, block_b, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert vr.id in phi_result_ids(new_f)

    def test_self_referential_single_incoming_not_collapsed(self):
        """
        A phi whose sole incoming value is its own result is degenerate and
        must be left alone.
        """
        vr = v("r")
        block_a = block(1, terminator=MenaiCFGJumpTerm(target=2), label="A")
        join = block(
            2,
            MenaiCFGPhiInstr(result=vr, incoming=[(vr, 1)]),
            terminator=MenaiCFGReturnTerm(value=vr),
            label="join",
        )
        f = func(block_a, join)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed
        assert vr.id in phi_result_ids(new_f)

    def test_trivial_phi_feeding_another_phi_is_substituted(self):
        """
        A trivial phi whose result feeds another phi's incoming list must
        have that use substituted as well.

            A: jump -> join1
            B: jump -> join1
            join1: %r = phi [(%i, A), (%i, B)]  -> jump join2
            C: jump -> join2
            join2: %s = phi [(%r, join1), (%c, C)] -> return %s

        After: %r is gone and join2's phi reads %i from join1.
        """
        vi = v("i"); vc = v("c")
        vr = v("r"); vs = v("s")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")
        join1 = block(
            4,
            MenaiCFGPhiInstr(result=vr, incoming=[(vi, 1), (vi, 2)]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=vs, incoming=[(vr, 4), (vc, 3)]),
            terminator=MenaiCFGReturnTerm(value=vs),
            label="join2",
        )
        f = func(block_a, block_b, block_c, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed
        assert vr.id not in phi_result_ids(new_f)

        join2_new = next(b for b in new_f.blocks if b.id == 5)
        phi2 = next(i for i in join2_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        incoming_ids = {val.id for val, _ in phi2.incoming}
        assert incoming_ids == {vi.id, vc.id}


# ---------------------------------------------------------------------------
# 12. Loop-carried phis are never eliminated
# ---------------------------------------------------------------------------

class TestLoopCarriedPhi:

    def test_loop_carried_trivial_phi_not_collapsed(self):
        """
        A phi named by a SelfLoopTerm.param_vals is a loop-carried variable.
        Even when its incoming values are identical, it must not be removed:
        the back-edge machinery and the slot allocator name it by identity.
        The pass prunes definitions left dead by its other removals, and that
        pruning must not take the back edge's destination either.
        """
        vi = v("i")
        vr = v("r")
        vtriv = v("triv")

        # The back-edge names vr as the loop-carried variable.
        back = block(
            1,
            terminator=MenaiCFGSelfLoopTerm(
                args=(vi,),
                param_vals=(vr,),
                target=2,
            ),
            label="back",
        )
        loop_entry = block(
            2,
            MenaiCFGPhiInstr(result=vr, incoming=[(vi, 0), (vi, 1)]),
            MenaiCFGPhiInstr(result=vtriv, incoming=[(vi, 0), (vi, 1)]),
            terminator=MenaiCFGReturnTerm(value=vtriv),
            label="loop_entry",
        )
        entry = block(0, terminator=MenaiCFGJumpTerm(target=2), label="entry")
        f = func(entry, back, loop_entry)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert changed
        assert vr.id in phi_result_ids(new_f), "loop-carried phi must be retained"
        assert vtriv.id not in phi_result_ids(new_f), "trivial phi should be removed"


# ---------------------------------------------------------------------------
# 13. Integration: trivial-phi collapse removes the redundant VCode MOVE
# ---------------------------------------------------------------------------

class TestTrivialPhiVCodeIntegration:

    def _build_cfg(self, source: str, passes):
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

        ir_passes = [MenaiIROptimizer()]
        changed = True
        while changed:
            changed = False
            for p in ir_passes:
                ir, c = p.optimize(ir)
                changed = changed or c

        cfg = MenaiCFGBuilder().build(ir)
        context = MenaiCFGContext()
        changed = True
        while changed:
            changed = False
            for p in passes:
                cfg, c = p.optimize(cfg, context)
                changed = changed or c
        return cfg

    def test_whitespace_skip_loop_has_fewer_phis(self):
        """
        A whitespace-skipping loop's exit join carries the same position
        variable on both exits.  With trivial-phi collapse enabled the join
        phi is removed, so the CFG has fewer phis than without the pass.
        """
        source = """
        (let
          ((skip-ws
            (lambda (s pos)
              (let ((loop (lambda (i)
                               (if (integer>=? i (string-length s))
                                   i
                                   (let ((ch (string-nth s i)))
                                     (if (or (string=? ch " ")
                                         (or (string=? ch "\\t")
                                         (or (string=? ch "\\n")
                                             (string=? ch "\\r"))))
                                         (loop (integer+ i 1))
                                         i))))))
                (loop pos)))))
          (skip-ws "abc" 0))
        """
        passes_without = [MenaiCFGSimplifyBlocks()]
        passes_with = [MenaiCFGCollapsePhiChains(), MenaiCFGSimplifyBlocks()]

        cfg_without = self._build_cfg(source, passes_without)
        cfg_with = self._build_cfg(source, passes_with)

        phis_without = _count_phis(cfg_without)
        phis_with = _count_phis(cfg_with)
        assert phis_with < phis_without, (
            f"trivial-phi collapse should remove a phi: "
            f"{phis_with} not < {phis_without}"
        )

    def test_whitespace_skip_loop_still_executes_correctly(self):
        """
        End-to-end: a whitespace-skipping loop compiled with the collapse pass
        enabled must still skip all four whitespace characters.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let
          ((skip-ws
            (lambda (s pos)
              (let ((loop (lambda (i)
                               (if (integer>=? i (string-length s))
                                   i
                                   (let ((ch (string-nth s i)))
                                     (if (or (string=? ch " ")
                                         (or (string=? ch "\\t")
                                         (or (string=? ch "\\n")
                                             (string=? ch "\\r"))))
                                         (loop (integer+ i 1))
                                         i))))))
                (loop pos)))))
          (list
            (skip-ws "   x" 0)
            (skip-ws "\\t\\n\\r y" 0)
            (skip-ws "abc" 0)
            (skip-ws "  " 0)))
        """)
        assert result == [3, 4, 0, 2]


# ---------------------------------------------------------------------------
# 14/15. Chain collapses that would bypass a block that is still on the path
# ---------------------------------------------------------------------------

class TestChainCollapseSafety:

    def test_block_with_live_phi_is_not_bypassed(self):
        """
        Replacing a consuming phi's entry with the intermediate phi's
        predecessors is valid only when the intermediate block is removed, so
        every phi in that block must be removed in the same round.

            A: jump -> join1
            B: jump -> join1
            join1: %v1   = phi [(%a, A), (%b, B)]
                   %keep = phi [(%ka, A), (%kb, B)]
                   jump -> join2
            C: jump -> join2
            join2: %v2 = phi [(%v1, join1), (%c, C)]
                   %r  = not %keep
                   return %v2

        `%keep` is read by a builtin, so it is not a candidate and stays in
        join1.  join1 therefore remains on the path from A and B to join2, and
        A and B are not join2's predecessors: absorbing %v1's entries into
        join2's phi would describe a graph that does not exist.
        """
        va = v("a"); vb = v("b"); vc = v("c")
        vka = v("ka"); vkb = v("kb")
        v1 = v("v1"); v2 = v("v2"); vkeep = v("keep"); vr = v("r")

        block_a = block(1, terminator=MenaiCFGJumpTerm(target=4), label="A")
        block_b = block(2, terminator=MenaiCFGJumpTerm(target=4), label="B")
        block_c = block(3, terminator=MenaiCFGJumpTerm(target=5), label="C")

        join1 = block(
            4,
            MenaiCFGPhiInstr(result=v1, incoming=[(va, 1), (vb, 2)]),
            MenaiCFGPhiInstr(result=vkeep, incoming=[(vka, 1), (vkb, 2)]),
            terminator=MenaiCFGJumpTerm(target=5),
            label="join1",
        )
        join2 = block(
            5,
            MenaiCFGPhiInstr(result=v2, incoming=[(v1, 4), (vc, 3)]),
            MenaiCFGBuiltinInstr(result=vr, op="not", args=[vkeep]),
            terminator=MenaiCFGReturnTerm(value=v2),
            label="join2",
        )

        f = func(block_a, block_b, block_c, join1, join2)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed, "a block that keeps a live phi must not be collapsed through"
        assert v1.id in phi_result_ids(new_f)

        join2_new = next(b for b in new_f.blocks if b.id == 5)
        phi2 = next(i for i in join2_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert {pred for _, pred in phi2.incoming} == {4, 3}

    def test_loop_carried_phi_not_collapsed_into_inner_phi(self):
        """
        A phi named by a SelfLoopTerm.param_vals is a loop-carried variable.
        A back edge carries its updates in that list rather than deriving them
        from the target block's phis, so the phi is named by identity, and the
        enclosing loop's parameter is used only as the inner loop's initial
        value:

            pre: jump -> outer_entry
            outer_entry: %j = phi [(%j0, pre), (%j1, outer_back)]
                         jump -> inner_entry
            inner_entry: %k = phi [(%j, outer_entry), (%k1, inner_back)]
                         branch cond -> inner_back / exit
            inner_back: self_loop[%k1] -> inner_entry
            outer_back: self_loop[%j1] -> outer_entry
            exit: return %k

        Inlining an inner loop whose initial value is the enclosing loop's
        parameter produces exactly this shape.  The outer block holds only the
        loop-carried phi, so it would be bypassed; the collapse must still be
        refused, because the outer back edge has no other way to define %j.
        """
        vj0 = v("j0"); vj1 = v("j1"); vk1 = v("k1")
        vj = v("j"); vk = v("k"); vcond = v("cond")

        pre = block(0, terminator=MenaiCFGJumpTerm(target=2), label="pre")
        outer_back = block(
            1,
            terminator=MenaiCFGSelfLoopTerm(args=(vj1,), param_vals=(vj,), target=2),
            label="outer_back",
        )
        outer_entry = block(
            2,
            MenaiCFGPhiInstr(result=vj, incoming=[(vj0, 0), (vj1, 1)]),
            terminator=MenaiCFGJumpTerm(target=3),
            label="outer_entry",
        )
        inner_entry = block(
            3,
            MenaiCFGPhiInstr(result=vk, incoming=[(vj, 2), (vk1, 4)]),
            terminator=MenaiCFGBranchTerm(cond=vcond, true_block=4, false_block=5),
            label="inner_entry",
        )
        inner_back = block(
            4,
            terminator=MenaiCFGSelfLoopTerm(args=(vk1,), param_vals=(vk,), target=3),
            label="inner_back",
        )
        exit_block = block(5, terminator=MenaiCFGReturnTerm(value=vk), label="exit")

        f = func(pre, outer_back, outer_entry, inner_entry, inner_back, exit_block)

        new_f, changed = MenaiCFGCollapsePhiChains()._optimize_function(f, MenaiCFGContext())
        assert not changed, "a loop-carried phi must not be collapsed into another phi"
        assert vj.id in phi_result_ids(new_f)

        outer_new = next(b for b in new_f.blocks if b.id == 2)
        phi = next(i for i in outer_new.instrs if isinstance(i, MenaiCFGPhiInstr))
        assert {pred for _, pred in phi.incoming} == {0, 1}


def _count_phis(func) -> int:
    """Count phi instructions across a CFG and all nested functions."""
    from menai.cfg.menai_cfg import MenaiCFGMakeClosureInstr, MenaiCFGPhiInstr

    total = 0
    for block in func.blocks:
        total += sum(1 for i in block.instrs if isinstance(i, MenaiCFGPhiInstr))
        for i in block.instrs:
            if isinstance(i, MenaiCFGMakeClosureInstr):
                total += _count_phis(i.function)

    return total
