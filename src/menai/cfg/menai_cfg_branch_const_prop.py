"""
CFG pass: branch and return constant propagation.

When a phi node feeds directly into a MenaiCFGBranchTerm or
only as the value of a MenaiCFGReturnTerm, and some of its incoming values
are statically-known boolean constants, those arms do not need to flow
through the phi join at all.

For each such constant-valued incoming arm, this pass re-wires the *defining
block* of the constant (the block containing the MenaiCFGConstInstr) to jump
directly to the appropriate target, bypassing the phi join block entirely.
Using the defining block rather than the phi's recorded predecessor block
handles the case where empty intermediate blocks (left behind by
MenaiCFGCollapsePhiChains) sit between the defining block and the join.

Branch case (phi → BranchTerm):
  (phi result is the branch condition directly)
  An incoming True value means that predecessor always takes the true branch;
  an incoming False value means it always takes the false branch.  The
  defining block is rewired to jump directly to true_block or false_block.

Return case (phi → ReturnTerm):

  An incoming constant value means that predecessor always returns that
  constant.  The defining block is rewired to return the constant's own SSA
  value directly instead of jumping to the join.

Predicate-branch case (phi → type-predicate builtin → BranchTerm):

  The phi result feeds a single type-predicate builtin (e.g. none?, string?)
  whose result is the branch condition.  For each incoming value that is a
  statically-known constant, the predicate can be evaluated at compile time:
  e.g. (none? #none) is always True, (none? "t") is always False.  The
  defining block is rewired to jump directly to true_block or false_block,
  bypassing both the phi join and the predicate evaluation.

  This catches the common pattern where a match expression with a #none
  wildcard fallback is immediately tested with none?:

    (let ((unescaped (match esc ("\"" "\"") ... (_ #none))))
      (if (none? unescaped) ...))

  The matched arms produce known string constants; (none? <string>) is
  statically False, so they jump directly to the false branch.  The wildcard
  and type-guard-failure arms produce #none; (none? #none) is statically
  True, so they jump directly to the true branch.  The none? check and the
  entire join block become dead and are eliminated.

After all constant arms have been re-wired:

  - If the phi has no remaining incoming entries it is dead and the join
    block becomes unreachable.
  - If exactly one non-constant arm remains, the phi is trivial.  For a
    direct branch the phi is removed and the branch condition becomes the
    sole value.  For a predicate branch whose sole value is a known constant
    and whose selected target does not use the phi, the sole arm's edge is
    redirected and the join becomes unreachable.  Otherwise the phi is kept
    with its single incoming entry.
  - If multiple non-constant arms remain the phi is retained with only
    those entries.

The phi result may also be used outside the join block (downstream code, or a
nested join's phi).  When it is, the phi must stay defined on every path that
reaches such a use, so the pass keeps the phi and re-wires a constant arm only
to a branch target that does not use the phi result.  A phi whose result is
used only within its own join block carries no such constraint.

The pass runs to a fixed point within each function; a single round may
expose new candidates (e.g. after a join block is reduced to a single
incoming entry and then itself becomes a candidate).

This pass is designed to run after MenaiCFGCollapsePhiChains (which flattens
nested phi chains, producing the wide flat phis that are most amenable to
this optimisation) and before MenaiCFGSimplifyBlocks.  The pass removes the
blocks its rewrites make unreachable, and prunes the definitions they leave
unread, before returning; the empty predecessor blocks its rewiring leaves
are SimplifyBlocks' input.

Example — branch case, the (or p1 (or p2 (or p3 p4))) pattern:

  Before (after CollapsePhiChains, with empty intermediate blocks still
  present):
    block3 (then for p1): const True  →  jump block9  (empty)
    block5 (then for p2): const True  →  jump block10 (empty)
    block7 (then for p3): const True  →  jump block11
    block8 (else for p3): %r = p4     →  jump block11
    block9:  jump block10  (empty)
    block10: jump block11  (empty)
    block11: %v = phi [True←3, True←5, True←7, %r←8]
             branch %v → loop_body / exit

  After (defining blocks re-wired to loop_body directly):
    block3: (empty) jump → loop_body
    block5: (empty) jump → loop_body
    block7: (empty) jump → loop_body
    block8: jump → block11   (non-constant, untouched)
    block9:  jump block10    (now unreachable — removed by this pass)
    block10: jump block11    (now unreachable — removed by this pass)
    block11: %v = phi [%r←8]
             branch %v → loop_body / exit

Example — return case, the (and A B) pattern:

  Before:
    then_block: %r = B  →  jump join
    else_block: %f = #f →  jump join
    join: %v = phi [%r←then, %f←else]
          return %v

  After (else_block rewired to return #f directly):
    then_block: %r = B  →  jump join
    else_block: return %f          (using %f, the SSA value defined in else_block)
    join: %v = phi [%r←then]   (trivial — this pass removes the phi, join returns %r)
          return %v
"""


from dataclasses import replace

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGApplyInstr,
    MenaiCFGCallInstr,
    MenaiCFGBuiltinInstr,
    MenaiCFGBranchTerm,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGPhiInstr,
    MenaiCFGRaiseTerm,
    MenaiCFGReturnTerm,
    MenaiCFGSelfLoopTerm,
    MenaiCFGTailApplyTerm,
    MenaiCFGTailCallTerm,
    MenaiCFGValue,
    MenaiCFGInstr,
    MenaiCFGTerminator,
    blocks_by_id,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    bypass_empty_blocks,
    prune_dead_definitions,
    remove_unreachable_blocks,
)
from menai.menai_value import (
    MenaiBoolean,
    MenaiBytes,
    MenaiDict,
    MenaiFloat,
    MenaiFunction,
    MenaiInteger,
    MenaiList,
    MenaiNone,
    MenaiSet,
    MenaiVector,
    MenaiString,
    MenaiStruct,
    MenaiStructType,
    MenaiSymbol,
    MenaiValue,
)


class MenaiCFGBranchConstProp(MenaiCFGPerFunctionPass):
    """
    Re-wire the defining blocks of phi incoming values that are
    statically-known constants, when the phi feeds a branch or return.
    or through a single type-predicate builtin into a branch.
    Branch case: for each phi P whose result is used only as the condition
    of a MenaiCFGBranchTerm in the same block, and for each incoming
    (val, pred) pair where val is a statically-known boolean constant:

      - Find the block that *defines* val (the block containing the
        MenaiCFGConstInstr for val).  This may differ from pred when empty
        intermediate blocks (left by an earlier CollapsePhiChains pass) sit
        between the defining block and the join.
      - Replace the defining block's jump-to-join with a direct jump to the
        branch's true_block (for True) or false_block (for False).
      - Remove the rewired entries from P's incoming list.

    Return case: for each phi P whose result is used only as the value of a
    MenaiCFGReturnTerm in the same block, and for each incoming (val, pred)
    pair where val is a statically-known constant (any type):

      - Find the defining block of val.
      - Replace the defining block's jump-to-join with a direct
        MenaiCFGReturnTerm returning val (the SSA value already defined in
        that block).
      - Remove the rewired entries from P's incoming list.

    In both cases, if P's incoming list becomes empty the phi and terminal
    are removed and the join block becomes dead (no predecessors will jump
    to it).
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        changed_overall = False

        while True:
            def_block_map = _build_def_block_map(func)
            by_id = blocks_by_id(func)
            func, round_changed = self._run_one_round(func, def_block_map, by_id)
            if not round_changed:
                break

            # Rewiring an arm can leave the join block and the arm's old
            # predecessors unreachable, and the constants the arm consumed
            # unused.  Clean both up before the next round so later passes do
            # not walk dead blocks or count their references.
            func, _ = remove_unreachable_blocks(func)
            func, _ = prune_dead_definitions(func)

            # The sweep can also strand a block that held nothing but the test
            # and its branch, which is this pass's own rewrite emptying it.
            # Bypass it now rather than leave it to MenaiCFGSimplifyBlocks, which
            # runs next only by the order of the pass list.
            func, _ = bypass_empty_blocks(func)
            changed_overall = True

        return func, changed_overall

    def _run_one_round(
        self,
        func: MenaiCFGFunction,
        def_block_map: dict[int, 'MenaiCFGBlock'],
        by_id: dict[int, MenaiCFGBlock],
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Execute one round of constant propagation.

        Scans every block for a qualifying phi+terminal pair and re-wires all
        constant-valued defining blocks that can safely bypass the join.

        Handles three qualification patterns (detected by
        _qualifying_phi_terminal):

        1. phi → BranchTerm:            constant arms must be booleans.
        2. phi → ReturnTerm:             constant arms can be any type.
        3. phi → predicate → BranchTerm: constant arms can be any type;
           the predicate is statically evaluated to determine the branch
           direction.

        For all three patterns, when the phi result is used outside this block
        (by downstream code or by a nested join's phi), it must stay defined on
        every path that reaches such a use.  The phi is therefore retained, and
        a constant arm is re-wired only to a branch target that does not use the
        phi result; the rest stay in the phi so the value remains available.

        Returns the (possibly new) function and whether any change was made.
        """
        const_values: dict[int, MenaiValue] = _collect_const_values(func)
        changed = False

        # Accumulated block rewrites, keyed by block id.  A block may be
        # rewritten more than once in a round (e.g. as a join block and as a
        # defining block), so all rewrites are applied to this map and the
        # function is rebuilt once at the end.
        rewrites: dict[int, MenaiCFGBlock] = {}

        for block in func.blocks:
            block = rewrites.get(block.id, block)
            result = _qualifying_phi_terminal(block)
            if result is None:
                continue

            phi, terminal, pred_instr = result

            # Determine whether the phi result is used outside this block.
            # If it is, we cannot fully eliminate the phi — downstream code
            # needs the value.  In that case we only re-wire arms to the
            # branch target that does NOT use the phi result, and keep the
            # remaining arms in the phi.
            predicate_name = pred_instr.op if pred_instr is not None else None
            phi_used_outside = _is_value_used_outside(func, block, phi.result)

            # Determine which branch targets are safe to re-wire to.
            # A target is safe if the phi result is NOT used by any block
            # reachable from it.  When phi_used_outside is False, both
            # targets are safe (the phi result is only used in this block).
            # When phi_used_outside is True, we need to check each target
            # individually.
            if isinstance(terminal, MenaiCFGBranchTerm) and phi_used_outside:
                true_safe = not _is_value_used_in_subtree(
                    func, terminal.true_block, phi.result, block.id
                )
                false_safe = not _is_value_used_in_subtree(
                    func, terminal.false_block, phi.result, block.id
                )

            else:
                true_safe = True
                false_safe = True

            # Partition incoming entries into re-wirable and keep.
            # For constants, track both the defining block and the SSA value
            # itself (needed to construct the return terminator).  The defining
            # block may differ from the phi's recorded predecessor when empty
            # intermediate blocks sit between the definer and the join.
            #
            # For the direct branch case (no predicate), only boolean constants
            # are re-wirable — the branch condition must be True or False.
            # For the predicate-branch case, any known constant is re-wirable
            # because the predicate can be statically evaluated on it, BUT only
            # if the target branch doesn't use the phi result.
            # For the return case, any known constant is re-wirable.
            const_arms: list[tuple[MenaiCFGBlock, MenaiCFGValue]] = []
            keep: list[tuple[MenaiCFGValue, int]] = []

            for val, pred in phi.incoming:
                if val.id in const_values and _is_rewirable(
                    const_values[val.id], terminal, predicate_name
                ) and _target_is_safe(
                    const_values[val.id], terminal, predicate_name,
                    true_safe, false_safe,
                ):
                    def_block = def_block_map.get(val.id)
                    if def_block is None:
                        def_block = by_id[pred]

                    if isinstance(def_block.terminator, MenaiCFGJumpTerm):
                        const_arms.append((def_block, val))

                    else:
                        keep.append((val, pred))

                else:
                    keep.append((val, pred))

            if not const_arms:
                continue

            # Re-wire each constant defining block to bypass this join block.
            for def_block, const_ssa_val in const_arms:
                def_block = rewrites.get(def_block.id, def_block)
                new_def_block = _rewire_predecessor(
                    def_block, terminal, const_ssa_val, const_values, predicate_name
                )
                if new_def_block is not None:
                    rewrites[new_def_block.id] = new_def_block

            # Update the phi's incoming list to only the non-constant arms.
            if keep:
                if len(keep) == 1:
                    # Single remaining entry — the phi is now trivial.  Replace
                    # the terminal's value/condition with the sole incoming value
                    # directly and remove the phi instruction entirely.
                    # For the predicate case, update the predicate's argument
                    # to the sole remaining value (the phi is gone but the
                    # predicate must still run at runtime on the non-constant
                    # value).
                    #
                    # However, when the sole remaining value is a known constant
                    # and there's a predicate, the predicate can be statically
                    # evaluated.  If the branch target uses the phi result, we
                    # must keep the phi (it provides the value) and replace the
                    # predicate + branch with a direct jump.  If the target does
                    # NOT use the phi result, we can remove the phi and re-wire
                    # the defining block directly.
                    sole_val, sole_pred = keep[0]
                    if (
                        pred_instr is not None
                        and sole_val.id in const_values
                        and isinstance(terminal, MenaiCFGBranchTerm)
                    ):
                        assert predicate_name is not None
                        pred_result = _eval_predicate(
                            predicate_name, const_values[sole_val.id]
                        )
                        target = (
                            terminal.true_block if pred_result
                            else terminal.false_block
                        )
                        target_uses_phi = _is_value_used_in_subtree(
                            func, target, phi.result, block.id
                        )
                        if target_uses_phi:
                            # Keep the phi (needed for the value), but update
                            # its incoming list to only the remaining arms.
                            new_instrs = list(block.instrs)
                            new_instrs[new_instrs.index(phi)] = MenaiCFGPhiInstr(
                                result=phi.result,
                                incoming=tuple(keep),
                            )
                            # Replace predicate + branch with a direct jump.
                            new_instrs.remove(pred_instr)
                            block = replace(
                                block,
                                instrs=tuple(new_instrs),
                                terminator=MenaiCFGJumpTerm(target=target),
                            )

                        else:
                            # Target doesn't need the phi.  Redirect the sole
                            # arm's recorded predecessor so nothing reaches the
                            # join; the join is then removed by the pass's
                            # unreachable-block cleanup.
                            pred_block = rewrites.get(sole_pred, by_id[sole_pred])
                            if (
                                isinstance(pred_block.terminator, MenaiCFGJumpTerm)
                                and pred_block.terminator.target == block.id
                            ):
                                new_instrs = list(block.instrs)
                                new_instrs.remove(phi)
                                new_instrs.remove(pred_instr)
                                block = replace(
                                    block,
                                    instrs=tuple(new_instrs),
                                    terminator=MenaiCFGJumpTerm(target=target),
                                )
                                pred_block = replace(
                                    pred_block,
                                    terminator=MenaiCFGJumpTerm(target=target),
                                )
                                rewrites[pred_block.id] = pred_block

                            else:
                                # The edge cannot be redirected because the
                                # predecessor does not end in a plain jump.
                                # Keep the phi (with its reduced incoming list)
                                # and the predicate/branch.
                                new_instrs = list(block.instrs)
                                new_instrs[new_instrs.index(phi)] = MenaiCFGPhiInstr(
                                    result=phi.result,
                                    incoming=tuple(keep),
                                )
                                block = replace(block, instrs=tuple(new_instrs))

                    else:
                        # Either the terminal is not a predicate branch, or the
                        # sole remaining value is not a statically-known
                        # constant, so the branch cannot be resolved at compile
                        # time and must stay.  The phi can only be removed if
                        # its result is not used outside this block; otherwise
                        # downstream code still needs the merged value and the
                        # phi must be retained with its reduced incoming list.
                        if phi_used_outside:
                            new_instrs = list(block.instrs)
                            new_instrs[new_instrs.index(phi)] = MenaiCFGPhiInstr(
                                result=phi.result,
                                incoming=tuple(keep),
                            )
                            block = replace(block, instrs=tuple(new_instrs))
                            rewrites[block.id] = block
                            changed = True
                            continue

                        new_instrs = list(block.instrs)
                        new_instrs.remove(phi)
                        if pred_instr is not None:
                            new_instrs[new_instrs.index(pred_instr)] = (
                                MenaiCFGBuiltinInstr(
                                    result=pred_instr.result,
                                    op=pred_instr.op,
                                    args=(sole_val,),
                                )
                            )
                            block = replace(block, instrs=tuple(new_instrs))

                        elif isinstance(terminal, MenaiCFGBranchTerm):
                            block = replace(
                                block,
                                instrs=tuple(new_instrs),
                                terminator=MenaiCFGBranchTerm(
                                    cond=sole_val,
                                    true_block=terminal.true_block,
                                    false_block=terminal.false_block,
                                ),
                            )

                        else:
                            assert isinstance(terminal, MenaiCFGReturnTerm)
                            block = replace(
                                block,
                                instrs=tuple(new_instrs),
                                terminator=MenaiCFGReturnTerm(value=sole_val),
                            )

                else:
                    new_instrs = list(block.instrs)
                    new_instrs[new_instrs.index(phi)] = MenaiCFGPhiInstr(
                        result=phi.result,
                        incoming=tuple(keep),
                    )
                    block = replace(block, instrs=tuple(new_instrs))

                    # When the phi feeds a predicate and all remaining arms
                    # are known constants that evaluate to the same predicate
                    # result, the predicate + branch is redundant — it always
                    # goes the same direction.  Replace the predicate and
                    # branch with a direct jump to that target.  The phi stays
                    # because downstream code may need its result.
                    if (
                        pred_instr is not None
                        and isinstance(terminal, MenaiCFGBranchTerm)
                        and all(v.id in const_values for v, _ in keep)
                    ):
                        assert predicate_name is not None
                        results = {
                            _eval_predicate(predicate_name, const_values[v.id])
                            for v, _ in keep
                        }
                        if len(results) == 1:
                            target = (
                                terminal.true_block if results.pop()
                                else terminal.false_block
                            )
                            new_instrs = list(block.instrs)
                            new_instrs.remove(pred_instr)
                            block = replace(
                                block,
                                instrs=tuple(new_instrs),
                                terminator=MenaiCFGJumpTerm(target=target),
                            )

            else:
                # All arms were constant — all predecessors have been re-wired
                # away from this block.  Remove the phi so the block is
                # instruction-free (also remove the predicate instruction if
                # present).  The block is now unreachable and the pass removes
                # it before returning.
                #
                # This cannot happen when phi_used_outside is True: a constant
                # arm is re-wired only to a target that does not use the phi
                # result (condition 3), so if every arm is re-wired the phi
                # result is unused on every path, contradicting the fact that
                # it is used outside this block.
                new_instrs = list(block.instrs)
                new_instrs.remove(phi)
                if pred_instr is not None:
                    new_instrs.remove(pred_instr)

                if isinstance(terminal, MenaiCFGBranchTerm):
                    block = replace(
                        block,
                        instrs=tuple(new_instrs),
                        terminator=MenaiCFGJumpTerm(target=terminal.true_block),
                    )

                else:
                    block = replace(block, instrs=tuple(new_instrs))

                # A ReturnTerm still names the removed phi, but the block is
                # unreachable and is removed by the pass's cleanup, so the
                # reference never reaches another pass.

            rewrites[block.id] = block
            changed = True

        if not changed:
            return func, False

        new_blocks = tuple(rewrites.get(b.id, b) for b in func.blocks)
        return replace(func, blocks=new_blocks), True


def _build_def_block_map(func: MenaiCFGFunction) -> dict[int, 'MenaiCFGBlock']:
    """
    Return a map from SSA value id to the block that defines it, for every
    instruction in func that produces a result.
    """
    result: dict[int, MenaiCFGBlock] = {}
    for block in func.blocks:
        for instr in block.instrs:
            r = getattr(instr, 'result', None)
            if r is not None:
                result[r.id] = block

    return result


def _collect_const_values(func: MenaiCFGFunction) -> dict[int, MenaiValue]:
    """
    Return a map from SSA value id to MenaiValue for every
    MenaiCFGConstInstr anywhere in func.
    """
    result: dict[int, MenaiValue] = {}
    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGConstInstr):
                result[instr.result.id] = instr.value

    return result


def _qualifying_phi_terminal(
    block: MenaiCFGBlock,
) -> 'tuple[MenaiCFGPhiInstr, MenaiCFGBranchTerm | MenaiCFGReturnTerm, MenaiCFGBuiltinInstr | None] | None':
    """
    Return (phi, terminal, pred_instr) if block qualifies for constant
    propagation, where pred_instr is None for the direct cases and a
    MenaiCFGBuiltinInstr for the predicate-branch case.

    Three qualification patterns:

      1. Direct branch: no patch_instrs, exactly one instruction (phi),
         terminator is BranchTerm whose cond is the phi result.
      2. Direct return: no patch_instrs, exactly one instruction (phi),
         terminator is ReturnTerm whose value is the phi result.
      3. Predicate branch: no patch_instrs, exactly two instructions (phi
         then a type-predicate builtin whose sole arg is the phi result),
         terminator is BranchTerm whose cond is the builtin result.

    Returns None if the block does not qualify.
    """
    if block.patch_instrs:
        return None

    if len(block.instrs) == 1:
        instr = block.instrs[0]
        if not isinstance(instr, MenaiCFGPhiInstr):
            return None

        term = block.terminator
        if isinstance(term, MenaiCFGBranchTerm) and term.cond.id == instr.result.id:
            return instr, term, None

        if isinstance(term, MenaiCFGReturnTerm) and term.value.id == instr.result.id:
            return instr, term, None

        return None

    if len(block.instrs) != 2:
        return None

    phi, builtin = block.instrs
    if not isinstance(phi, MenaiCFGPhiInstr):
        return None

    if not isinstance(builtin, MenaiCFGBuiltinInstr):
        return None

    if builtin.op not in _TYPE_PREDICATES:
        return None

    if len(builtin.args) != 1 or builtin.args[0].id != phi.result.id:
        return None

    term = block.terminator
    if isinstance(term, MenaiCFGBranchTerm) and term.cond.id == builtin.result.id:
        return phi, term, builtin

    return None


def _rewire_predecessor(
    def_block: MenaiCFGBlock,
    terminal: MenaiCFGBranchTerm | MenaiCFGReturnTerm,
    const_ssa_val: MenaiCFGValue,
    const_values: dict[int, MenaiValue],
    predicate_name: str | None,
) -> MenaiCFGBlock | None:
    """
    Replace def_block's unconditional jump terminator with the appropriate
    bypass terminator, determined by the join block's terminal type:

    - BranchTerm: jump directly to true_block or false_block, bypassing the
      join.  When predicate_name is None the constant itself is the boolean
      condition; when it is set, the predicate is statically evaluated on
      the constant to determine the direction.
    - ReturnTerm: return const_ssa_val directly (the SSA value is already
      defined in def_block, so the register allocator can resolve it).

    Only MenaiCFGJumpTerm terminators are rewired; a block that ends in a
    branch or switch cannot have one edge redirected this way, so None is
    returned and the arm stays in the phi.  The constant instruction is not
    removed here: an SSA value may have uses other than the phi, so
    prune_dead_definitions removes it after the round only when nothing else
    reads it.
    """
    if not isinstance(def_block.terminator, MenaiCFGJumpTerm):
        return None

    if isinstance(terminal, MenaiCFGBranchTerm):
        menai_val = const_values[const_ssa_val.id]
        if predicate_name is not None:
            result = _eval_predicate(predicate_name, menai_val)

        else:
            result = isinstance(menai_val, MenaiBoolean) and menai_val.value

        target = terminal.true_block if result else terminal.false_block
        return replace(
            def_block,
            terminator=MenaiCFGJumpTerm(target=target),
        )

    assert isinstance(terminal, MenaiCFGReturnTerm)
    return replace(
        def_block,
        terminator=MenaiCFGReturnTerm(value=const_ssa_val),
    )


_TYPE_PREDICATES: dict[str, tuple[type[MenaiValue], ...]] = {
    'none?': (MenaiNone,),
    'boolean?': (MenaiBoolean,),
    'integer?': (MenaiInteger,),
    'float?': (MenaiFloat,),
    'string?': (MenaiString,),
    'bytes?': (MenaiBytes,),
    'list?': (MenaiList,),
    'dict?': (MenaiDict,),
    'set?': (MenaiSet,),
    'vector?': (MenaiVector,),
    'symbol?': (MenaiSymbol,),
    'function?': (MenaiFunction,),
    'struct?': (MenaiStruct,),
    'structtype?': (MenaiStructType,),
}


def _eval_predicate(name: str, val: MenaiValue) -> bool:
    """Statically evaluate a type predicate on a known constant value."""
    expected_types = _TYPE_PREDICATES[name]
    return isinstance(val, expected_types)


def _is_rewirable(
    val: MenaiValue,
    terminal: MenaiCFGBranchTerm | MenaiCFGReturnTerm,
    predicate_name: str | None,
) -> bool:
    """
    Return True if a known constant value can be re-wired for the given
    terminal pattern.

    - Direct branch (predicate_name is None, BranchTerm): only boolean
      constants are re-wirable — the value IS the branch condition.
    - Predicate branch (predicate_name set, BranchTerm): any constant is
      re-wirable — the predicate can be statically evaluated on it.
    - Return (ReturnTerm): any constant is re-wirable.
    """
    if isinstance(terminal, MenaiCFGReturnTerm):
        return True

    if predicate_name is not None:
        return True

    return isinstance(val, MenaiBoolean)


def _target_is_safe(
    val: MenaiValue,
    terminal: MenaiCFGBranchTerm | MenaiCFGReturnTerm,
    predicate_name: str | None,
    true_safe: bool,
    false_safe: bool,
) -> bool:
    """
    Return True if a known constant value can be safely re-wired to its
    branch target, given the safety flags for each target.

    For the direct branch and return cases, safety flags are always True
    (the phi result is not used outside the block).  For the predicate case,
    a target is safe only if the phi result is not used by any code reachable
    from that target.
    """
    if isinstance(terminal, MenaiCFGReturnTerm):
        return True

    if predicate_name is not None:
        result = _eval_predicate(predicate_name, val)
        return true_safe if result else false_safe

    return true_safe if (isinstance(val, MenaiBoolean) and val.value) else false_safe


def _is_value_used_outside(
    func: MenaiCFGFunction,
    exclude_block: MenaiCFGBlock,
    value: MenaiCFGValue,
) -> bool:
    """
    Return True if the given SSA value is used by any instruction or
    terminator in any block other than exclude_block.
    """
    for block in func.blocks:
        if block is exclude_block:
            continue

        for instr in block.instrs:
            for arg in _instr_args(instr):
                if arg.id == value.id:
                    return True

        term = block.terminator
        if term is not None:
            for arg in _term_args(term):
                if arg.id == value.id:
                    return True

    return False


def _is_value_used_in_subtree(
    func: MenaiCFGFunction,
    entry_id: int,
    value: MenaiCFGValue,
    exclude_id: int,
) -> bool:
    """
    Return True if the given SSA value is used by any block reachable from
    the block with id `entry_id` (excluding `exclude_id` and blocks that jump
    back to it).

    Performs a BFS from entry, following jump and branch targets, but not
    self-loop or raise terminators.  Stops at exclude_id to avoid
    scanning the join block itself.
    """
    by_id = blocks_by_id(func)
    visited: set[int] = set()
    queue: list[int] = [entry_id]

    while queue:
        block_id = queue.pop()
        if block_id in visited or block_id == exclude_id:
            continue

        visited.add(block_id)
        block = by_id[block_id]

        for instr in block.instrs:
            for arg in _instr_args(instr):
                if arg.id == value.id:
                    return True

        term = block.terminator
        if term is not None:
            for arg in _term_args(term):
                if arg.id == value.id:
                    return True

            for target_id in _term_target_ids(term):
                if target_id not in visited and target_id != exclude_id:
                    queue.append(target_id)

    return False


def _instr_args(instr: MenaiCFGInstr) -> list[MenaiCFGValue]:
    """Return all SSA value references in an instruction's arguments."""
    if isinstance(instr, MenaiCFGPhiInstr):
        return [val for val, _ in instr.incoming]

    if isinstance(instr, MenaiCFGBuiltinInstr):
        return list(instr.args)

    if isinstance(instr, MenaiCFGCallInstr):
        return [instr.func] + list(instr.args)

    if isinstance(instr, MenaiCFGApplyInstr):
        return [instr.func, instr.arg_list]

    if isinstance(instr, MenaiCFGMakeClosureInstr):
        return list(instr.captures)

    if isinstance(instr, MenaiCFGMakeListInstr):
        return list(instr.args)

    if isinstance(instr, MenaiCFGMakeVectorInstr):
        return list(instr.args)

    if isinstance(instr, MenaiCFGMakeSetInstr):
        return list(instr.args)

    if isinstance(instr, MenaiCFGMakeDictInstr):
        result: list[MenaiCFGValue] = []
        for k, v in instr.pairs:
            result.extend([k, v])

        return result

    if isinstance(instr, MenaiCFGMakeStructInstr):
        return list(instr.args)

    return []


def _term_args(term: MenaiCFGTerminator) -> list[MenaiCFGValue]:
    """Return all SSA value references in a terminator."""
    if isinstance(term, MenaiCFGBranchTerm):
        return [term.cond]

    if isinstance(term, MenaiCFGReturnTerm):
        return [term.value]

    if isinstance(term, MenaiCFGTailCallTerm):
        return [term.func] + list(term.args)

    if isinstance(term, MenaiCFGTailApplyTerm):
        return [term.func, term.arg_list]

    if isinstance(term, MenaiCFGSelfLoopTerm):
        return list(term.args)

    if isinstance(term, MenaiCFGRaiseTerm):
        return [term.message]

    return []


def _term_target_ids(term: MenaiCFGTerminator) -> list[int]:
    """Return all target block ids from a terminator."""
    if isinstance(term, MenaiCFGJumpTerm):
        return [term.target]

    if isinstance(term, MenaiCFGBranchTerm):
        return [term.true_block, term.false_block]

    if isinstance(term, MenaiCFGSelfLoopTerm) and term.target is not None:
        return [term.target]

    return []
