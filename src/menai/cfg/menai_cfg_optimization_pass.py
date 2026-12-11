"""
Menai CFG optimization pass base classes.

Passes operate at module scope: a pass is handed the root MenaiCFGFunction
and a MenaiCFGContext, and returns a (possibly new) root together with a flag
indicating whether any changes were made.  The pass manager uses that flag to
drive fixed-point iteration.

The CFG is an immutable value (ADR-0033): a pass must not mutate the function
it is handed.  It returns a new function when it changes anything.

The context carries state that is not part of the program: the type facts
produced by the interprocedural analysis and consumed by the passes that
depend on it.  It is threaded through the pipeline alongside the CFG.

There is no separate module object.  The module is the root function plus
every function reachable from it through MenaiCFGMakeClosureInstr
instructions; collect_functions enumerates that tree.

Two pass contracts are provided:

- MenaiCFGPerFunctionPass — the transformation is defined per function.
  Subclasses implement _optimize_function and the base class handles the
  traversal of the function tree and the write-back of any replaced nested
  functions.

- MenaiCFGWholeProgramPass — the transformation needs a whole-program view
  (e.g. an interprocedural analysis over the call graph).  Subclasses
  implement _optimize_module and own their own traversal and write-back.
"""

from dataclasses import dataclass, field, replace

from menai.cfg.menai_cfg import (
    MenaiCFGApplyInstr,
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGConstInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGFunction,
    MenaiCFGGuardInstr,
    MenaiCFGInstr,
    MenaiCFGJumpTerm,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGParamInstr,
    MenaiCFGPatchClosureInstr,
    MenaiCFGPhiInstr,
    MenaiCFGRaiseTerm,
    MenaiCFGReturnTerm,
    MenaiCFGSelfLoopTerm,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGSwitchEnumTerm,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGTailApplyTerm,
    MenaiCFGTailCallTerm,
    MenaiCFGTerminator,
    MenaiCFGValue,
    blocks_by_id,
    predecessors_by_block,
    remap_term,
    result_id_in_instr,
    successor_ids,
    value_ids_in_instr,
    value_ids_in_term,
)
from menai.cfg.menai_cfg_type_fact import TypeFact
from menai.menai_value import MenaiEnumType, MenaiStructType


# Instruction types that produce a result and are pure, so their result may be
# computed at a different point in the program.
# MenaiCFGPhiInstr is excluded — a phi is a join point tied to its block.
# MenaiCFGPatchClosureInstr is excluded — it has no result and is a
# side-effecting mutation (closure initialisation), stored in patch_instrs
# rather than instrs.
#
# The indexed struct instructions and the enum constructor are emitted by the
# interprocedural type analysis, not by the CFG builder, so a function compiled
# with the analysis enabled contains instruction types that never appear in a
# function compiled without it.  Every pure instruction that defines a result
# must be listed here, or an analysis that propagates a property through pure
# instructions stops at it and treats every value downstream as varying.
PURE_VALUE_INSTR_TYPES = (
    MenaiCFGConstInstr,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGApplyInstr,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGGuardInstr,
)


@dataclass
class MenaiCFGContext:
    """
    Cross-pass state threaded through the CFG pipeline.

    The context is not part of the program value; it carries analysis output
    that passes produce and consume.  It is keyed by function identity so that
    a fact set computed for one function is not confused with another's.

    `type_facts` maps a function's `fact_key` to that function's per-value type
    facts.  It is written by the interprocedural type analysis and read by
    guard insertion and predicate folding.  The key is the function's stable
    identity, not `id()`: a pass rebuilds a function it changes, and `id()` is
    only valid while the original object is alive, so a rebuilt function would
    otherwise look up the wrong entry (or none).  `fact_key` is preserved by
    `dataclasses.replace`, so a rebuilt function keeps its facts.

    `struct_type_of_test` maps a function's `fact_key` to a map from the SSA
    value id of a struct-is-instance? test's structtype argument to the
    MenaiStructType that argument names.  It is written by the interprocedural
    type analysis, which resolves the argument through the enclosing lexical
    scope (a constant in the same function, or a free variable whose capture
    chain bottoms out in an ancestor's constant).  It is read by struct
    instance folding, which needs the resolved type to decide whether a test
    is statically true.  Recording it here keeps the resolution in one place:
    the analysis already performs it to refine the receiver's type on the true
    edge, and a consumer must not re-derive it and drift.

    `enum_type_of_test` is the enum counterpart: it maps a function's `fact_key`
    to a map from the SSA value id of an enum-is-instance? test's enumtype
    argument to the MenaiEnumType that argument names.  It is written by the
    same analysis, by the same resolution, and read by enum instance folding.
    The two are kept separate rather than merged into one map keyed by type
    kind so that a consumer cannot confuse a struct type with an enum type.
    """
    type_facts: dict[int, dict[int, TypeFact]] = field(default_factory=dict)
    struct_type_of_test: dict[int, dict[int, MenaiStructType]] = field(default_factory=dict)
    enum_type_of_test: dict[int, dict[int, MenaiEnumType]] = field(default_factory=dict)

    def facts_for(self, func: MenaiCFGFunction) -> dict[int, TypeFact]:
        """Return the type facts recorded for `func`, or an empty map."""
        if func.fact_key is None:
            return {}

        return self.type_facts.get(func.fact_key, {})

    def set_facts(self, func: MenaiCFGFunction, facts: dict[int, TypeFact]) -> None:
        """Record the type facts for `func`."""
        if func.fact_key is None:
            return

        self.type_facts[func.fact_key] = facts

    def record_struct_type_of_test(
        self,
        func: MenaiCFGFunction,
        value_id: int,
        struct_type: MenaiStructType,
    ) -> None:
        """Record the struct type named by a struct-is-instance? test's argument."""
        if func.fact_key is None:
            return

        self.struct_type_of_test.setdefault(func.fact_key, {})[value_id] = struct_type

    def struct_type_for_test(
        self,
        func: MenaiCFGFunction,
        value_id: int,
    ) -> MenaiStructType | None:
        """Return the struct type named by a test's structtype argument, or None."""
        if func.fact_key is None:
            return None

        return self.struct_type_of_test.get(func.fact_key, {}).get(value_id)

    def record_enum_type_of_test(
        self,
        func: MenaiCFGFunction,
        value_id: int,
        enum_type: MenaiEnumType,
    ) -> None:
        """Record the enum type named by an enum-is-instance? test's argument."""
        if func.fact_key is None:
            return

        self.enum_type_of_test.setdefault(func.fact_key, {})[value_id] = enum_type

    def enum_type_for_test(
        self,
        func: MenaiCFGFunction,
        value_id: int,
    ) -> MenaiEnumType | None:
        """Return the enum type named by a test's enumtype argument, or None."""
        if func.fact_key is None:
            return None

        return self.enum_type_of_test.get(func.fact_key, {}).get(value_id)


def replace_block_instrs(
    block: MenaiCFGBlock,
    instrs: tuple[MenaiCFGInstr, ...],
) -> MenaiCFGBlock:
    """Return a copy of `block` with a new instruction list."""
    return replace(block, instrs=instrs)


def replace_block_terminator(
    block: MenaiCFGBlock,
    terminator: MenaiCFGTerminator | None,
) -> MenaiCFGBlock:
    """Return a copy of `block` with a new terminator."""
    return replace(block, terminator=terminator)


def replace_blocks(
    func: MenaiCFGFunction,
    blocks: tuple[MenaiCFGBlock, ...],
) -> MenaiCFGFunction:
    """Return a copy of `func` with a new block list."""
    return replace(func, blocks=blocks)


def replace_block(
    func: MenaiCFGFunction,
    block: MenaiCFGBlock,
) -> MenaiCFGFunction:
    """Return a copy of `func` with `block` replacing the block of the same id."""
    return replace(
        func,
        blocks=tuple(block if b.id == block.id else b for b in func.blocks),
    )


def collect_functions(root: MenaiCFGFunction) -> list[MenaiCFGFunction]:
    """
    Enumerate every function reachable from `root`, root first.

    Nested lambdas are reached through the MenaiCFGMakeClosureInstr
    instructions embedded in each function's blocks.  The order is a
    depth-first pre-order walk of the function tree.
    """
    result: list[MenaiCFGFunction] = []
    _collect(root, result)
    return result


def _collect(func: MenaiCFGFunction, result: list[MenaiCFGFunction]) -> None:
    """Recursively collect `func` and all functions nested within it."""
    result.append(func)
    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGMakeClosureInstr):
                _collect(instr.function, result)


def assert_cfg_invariants(root: MenaiCFGFunction, origin: str) -> None:
    """
    Assert that every phi entry in the function tree names a block that exists.

    A phi entry records the predecessor its incoming value arrives from, and the
    VCode builder matches on that block id when it emits the phi-elimination
    copy.  An entry naming a block that is not in the function therefore
    describes a path that cannot be taken, and no copy is emitted for it.

    Nothing else fails when one is left behind: the emitted program is normally
    still correct, because the copy is simply absent.  That is what makes the
    mistake worth an assertion rather than a comment — it is invisible at
    runtime, so a pass that disconnects blocks must be held to the invariant
    where it is made, not trusted to have kept it.  `origin` names the pass so a
    failure points at the rewrite that produced the shape.

    Args:
        root: The module's root function.  Nested lambdas are checked too.
        origin: Name of the pass that produced `root`, for the failure report.

    Raises:
        AssertionError: If a phi entry names a block that is not in its
            function.
    """
    for func in collect_functions(root):
        block_ids = {block.id for block in func.blocks}
        for block in func.blocks:
            for instr in block.instrs:
                if not isinstance(instr, MenaiCFGPhiInstr):
                    continue

                for value, pred in instr.incoming:
                    assert pred in block_ids, (
                        f"{origin} left a phi entry in block {block.id} naming "
                        f"block {pred}, which is not in the function "
                        f"(incoming value {value.id})"
                    )


def value_reference_counts(func: MenaiCFGFunction) -> dict[int, int]:
    """
    Return a count of how many times each SSA value is referenced in `func`.

    Covers instruction operands, patch_closure operands, and terminator
    operands.  A value's defining instruction is not itself a reference.

    Counts are per function, not per block: a value defined in one block may be
    referenced by a phi or a terminator in another, and a removal decision must
    see every such reference.
    """
    counts: dict[int, int] = {}

    def add(val_id: int) -> None:
        counts[val_id] = counts.get(val_id, 0) + 1

    for block in func.blocks:
        for instr in block.instrs:
            for val_id in value_ids_in_instr(instr):
                add(val_id)

        for patch in block.patch_instrs:
            add(patch.closure.id)
            add(patch.value.id)

        if block.terminator is not None:
            for val_id in value_ids_in_term(block.terminator):
                add(val_id)

    return counts


def remove_unreachable_blocks(
    func: MenaiCFGFunction,
) -> tuple[MenaiCFGFunction, bool]:
    """
    Remove the blocks no path from the entry block can reach.

    A pass that makes a branch unconditional leaves the untaken arm's blocks with
    no predecessor.  They are semantically inert, and the VCode builder emits
    only reachable blocks, but every later CFG pass still walks them and the
    reference-counting helpers count their uses: a value or capture read only by
    such a block stays live.  Removing them here keeps the pass's own output
    canonical instead of leaving the cleanup to a pass that may never run.

    A surviving join keeps neither the blocks nor the uses of the arm that was
    disconnected.  Its phi records which predecessor each incoming value arrives
    from, so an entry naming a removed block describes a path that can no longer
    be taken and is dropped with the block: an entry whose value is defined in a
    surviving block holds that definition's reference count above zero, and the
    sweep that follows would then keep the definition in reachable code, where it
    is emitted and executed for nothing.

    Reachability is derived from the terminators.  The entry block is always
    kept, and the order of the surviving blocks is preserved.

    Args:
        func: The function whose unreachable blocks should be removed.

    Returns:
        The (possibly new) function and whether any block was removed.
    """
    by_id = blocks_by_id(func)
    reachable: set[int] = set()
    worklist = [func.entry().id]

    while worklist:
        block_id = worklist.pop()
        if block_id in reachable or block_id not in by_id:
            continue

        reachable.add(block_id)
        for successor_id in successor_ids(by_id[block_id].terminator):
            if successor_id in by_id and successor_id not in reachable:
                worklist.append(successor_id)

    if len(reachable) == len(func.blocks):
        return func, False

    surviving = tuple(
        _drop_removed_predecessors(block, reachable)
        for block in func.blocks
        if block.id in reachable
    )
    return replace_blocks(func, surviving), True


def _drop_removed_predecessors(
    block: MenaiCFGBlock,
    surviving_ids: set[int],
) -> MenaiCFGBlock:
    """
    Return `block` without the phi entries that name a removed predecessor.

    A join is reachable in its own right, so it outlives a predecessor that the
    rewrite disconnected: the entry that predecessor contributed can never be
    taken, and the value it names must stop counting as a use.
    """
    changed = False
    kept: list[MenaiCFGInstr] = []
    for instr in block.instrs:
        if isinstance(instr, MenaiCFGPhiInstr) and any(
            pred not in surviving_ids for _value, pred in instr.incoming
        ):
            instr = MenaiCFGPhiInstr(
                result=instr.result,
                incoming=tuple(
                    (value, pred)
                    for value, pred in instr.incoming
                    if pred in surviving_ids
                ),
            )
            changed = True

        kept.append(instr)

    if not changed:
        return block

    return replace_block_instrs(block, tuple(kept))


def _back_edge_destination_ids(func: MenaiCFGFunction) -> set[int]:
    """Return the value ids a back edge writes through its param_vals list."""
    result: set[int] = set()
    for block in func.blocks:
        term = block.terminator
        if isinstance(term, MenaiCFGSelfLoopTerm) and term.param_vals is not None:
            result.update(param_val.id for param_val in term.param_vals)

    return result


def bypass_empty_blocks(
    func: MenaiCFGFunction,
) -> tuple[MenaiCFGFunction, bool]:
    """
    Re-point the predecessors of every pure-indirection block at its target.

    A block is a pure indirection when it holds no instructions, no
    patch_instrs, and an unconditional jump.  Such a block only costs a jump,
    and a pass that empties a block (by hoisting or folding what it held) has
    created one, so it should call this rather than leave the block to be
    bypassed by a later pass: the pass that owns block bypassing runs early,
    and a block emptied after it has run is never revisited.

    This is safe for a pass to call wherever it runs, including after loops
    have been rotated, because it changes no block a terminator names as a loop
    entry: a block that a `MenaiCFGSelfLoopTerm` targets is left in place even
    when it is empty.  `MenaiCFGLICM` and `MenaiCFGLoopRotation` rely on that,
    and so does rotation's own recognition of an already-rotated back edge.

    Edge-copy ordering
    ------------------
    A phi is eliminated by writing its result in every predecessor of the
    phi's block, immediately before that predecessor's terminator.  The copies
    therefore execute at the end of the predecessor block, which is textually
    *before* the terminator instruction itself.  A jump terminator reads no
    operand, so nothing observes them there, but a branch reads its condition
    and a switch reads its scrutinee at that point: a copy that writes the
    storage the terminator is about to read changes what the terminator decides.

    Bypassing an empty block moves an edge, and with it those copies.  The
    empty block E sits between its predecessors and the phi-bearing target, so
    the copies for T's phis run after a branch predecessor has already chosen
    its arm.  Re-pointing that predecessor at T instead forces the copies into
    the branch's own block, ahead of the branch's operand read.  Whether the
    copy's destination collides with that operand is decided after this pass:
    slot assignment cannot see a move that has not happened yet, and it
    assigned the copy's destination when the copy lived in a different block.

    A bypass chain E1 -> E2 -> ... -> T is therefore safe when T holds no phi,
    or when no block in the chain has a branch or switch predecessor.  A switch
    edge carries a value to a phi as any other edge does, so it is declined for
    the same reason.  A bypass is also withdrawn when the phi entries it would
    expand would give one predecessor two entries, which leaves the value that
    predecessor supplies ambiguous.

    Args:
        func: The function to simplify.

    Returns:
        The (possibly new) function and whether any block was bypassed.
    """
    entry_id = func.blocks[0].id
    block_map = blocks_by_id(func)
    pred_map = predecessors_by_block(func)

    def is_empty(block: MenaiCFGBlock) -> bool:
        return (
            block.id != entry_id
            and not block.instrs
            and not block.patch_instrs
            and isinstance(block.terminator, MenaiCFGJumpTerm)
        )

    def is_loop_entry(block_id: int) -> bool:
        return any(
            isinstance(block.terminator, MenaiCFGSelfLoopTerm)
            and block.terminator.target == block_id
            for block in func.blocks
        )

    def has_phi(block: MenaiCFGBlock) -> bool:
        return any(isinstance(instr, MenaiCFGPhiInstr) for instr in block.instrs)

    def chain_has_branch_predecessor(start: MenaiCFGBlock) -> bool:
        seen: set[int] = set()
        block = start
        while is_empty(block) and block.id not in seen:
            if any(
                isinstance(pred.terminator, (MenaiCFGBranchTerm,
                                             MenaiCFGSwitchIntegerTerm,
                                             MenaiCFGSwitchEnumTerm))
                for pred in pred_map.get(block.id, [])
            ):
                return True

            seen.add(block.id)
            assert isinstance(block.terminator, MenaiCFGJumpTerm)
            next_block = block_map.get(block.terminator.target)
            if next_block is None:
                break

            block = next_block

        return False

    def ultimate_target(block: MenaiCFGBlock) -> MenaiCFGBlock:
        seen: set[int] = set()
        while is_empty(block) and block.id not in seen:
            seen.add(block.id)
            assert isinstance(block.terminator, MenaiCFGJumpTerm)
            next_block = block_map.get(block.terminator.target)
            if next_block is None:
                break

            block = next_block

        return block

    def expand_incoming(
        incoming: list[tuple[MenaiCFGValue, int]],
        bypass: dict[int, int],
    ) -> list[tuple[MenaiCFGValue, int]] | None:
        """
        Return `incoming` with bypassed predecessors expanded, or None when the
        expansion would give one predecessor two entries.

        An entry naming a block that is not being bypassed is kept as it is;
        one naming a bypassed block is replaced by the same value against each
        of that block's real predecessors.
        """
        expanded: list[tuple[MenaiCFGValue, int]] = []
        for value, pred in incoming:
            if pred not in bypass:
                expanded.append((value, pred))
                continue

            for actual_pred in pred_map.get(pred, []):
                for remapped in _non_empty_predecessors(actual_pred, bypass, pred_map):
                    expanded.append((value, remapped.id))

        preds_seen = [pred for _, pred in expanded]
        if len(preds_seen) != len(set(preds_seen)):
            return None

        return expanded

    bypass: dict[int, int] = {}
    for block in func.blocks:
        # A block with no predecessor has no edge to re-point, and removing it
        # would also drop the phi entries that name it, which describes a path
        # that cannot be taken rather than a jump that costs anything.  Such a
        # block is unreachable, and removing unreachable blocks is
        # `remove_unreachable_blocks`' job; bypassing it here would make this
        # helper delete blocks no caller asked it to consider.
        if not is_empty(block) or is_loop_entry(block.id) or not pred_map.get(block.id):
            continue

        target = ultimate_target(block)
        if target.id == block.id:
            continue

        # An edge copy is emitted at the end of its predecessor, ahead of the
        # terminator instruction.  Absorbing this block into a branch or switch
        # predecessor would move the target's phi copies ahead of that
        # terminator's operand read, and the copy group's destinations were
        # assigned storage before this pass ran.  A jump predecessor reads no
        # operand, so it absorbs the block safely.
        if has_phi(target) and chain_has_branch_predecessor(block):
            continue

        bypass[block.id] = target.id

    if not bypass:
        return func, False

    # Withdraw a collapse whose expansion would duplicate a phi entry, and
    # repeat: withdrawing one changes the expansions the others produce.
    while True:
        withdrawn = False
        for block_id, target_id in list(bypass.items()):
            target = block_map[target_id]
            phis = [
                instr for instr in target.instrs
                if isinstance(instr, MenaiCFGPhiInstr)
            ]
            if any(
                expand_incoming(list(phi.incoming), bypass) is None for phi in phis
            ):
                del bypass[block_id]
                withdrawn = True

        if not withdrawn:
            break

    if not bypass:
        return func, False

    def remap_block(block_id: int) -> int:
        return bypass.get(block_id, block_id)

    new_blocks: list[MenaiCFGBlock] = []
    for block in func.blocks:
        if block.id in bypass:
            continue

        new_instrs: list[MenaiCFGInstr] = []
        for instr in block.instrs:
            if not isinstance(instr, MenaiCFGPhiInstr):
                new_instrs.append(instr)
                continue

            new_incoming = expand_incoming(list(instr.incoming), bypass)
            assert new_incoming is not None
            new_instrs.append(MenaiCFGPhiInstr(
                result=instr.result,
                incoming=tuple(new_incoming),
            ))

        terminator = block.terminator
        if block.terminator is not None:
            terminator = remap_term(block.terminator, remap_block)

        new_blocks.append(replace(
            block,
            instrs=tuple(new_instrs),
            terminator=terminator,
        ))

    return replace(func, blocks=tuple(new_blocks)), True


def _non_empty_predecessors(
    block: MenaiCFGBlock,
    bypass: dict[int, int],
    pred_map: dict[int, list[MenaiCFGBlock]],
) -> list[MenaiCFGBlock]:
    """
    Walk up the predecessor chain until non-bypassed blocks are found.

    Returns every non-bypassed predecessor reachable by threading through
    bypassed blocks.  A bypassed block with more than one predecessor
    contributes all of them: dropping any would leave a phi missing an
    incoming entry for a real predecessor.
    """
    result: list[MenaiCFGBlock] = []
    seen: set[int] = set()
    stack = [block]
    while stack:
        current = stack.pop()
        if current.id not in bypass:
            result.append(current)
            continue

        if current.id in seen:
            continue

        seen.add(current.id)
        stack.extend(pred_map.get(current.id, []))

    return result


def prune_dead_definitions(
    func: MenaiCFGFunction,
) -> tuple[MenaiCFGFunction, bool]:
    """
    Remove instructions whose defined value is never referenced, transitively.

    A pass that deletes an instruction (e.g. a folded type test) leaves the
    instructions that only fed it with one fewer use, and they may now be dead.
    This removes those, and then any instructions that only fed them, to a
    fixed point, so a fold does not leave an orphaned operand chain behind for
    the bytecode to carry.

    Removal is safe unconditionally because Menai is pure (ADR-0007): an
    instruction whose result is never read has no observable effect.

    A value named by a back edge's MenaiCFGSelfLoopTerm.param_vals is never
    removed.  The terminator writes it and the VCode builder and slot allocator
    name it by identity, so it is a destination even when the loop body does
    not read it.

    MenaiCFGParamInstr and MenaiCFGFreeVarInstr are never removed even when
    their result is unreferenced: they establish a parameter slot or a capture
    load in the entry block, and the VM codegen depends on them even when the
    value is unused (an unused parameter, or a capture the body never reads).
    MenaiCFGGuardInstr and MenaiCFGPatchClosureInstr define no result, so they
    are not candidates: a guard raises at runtime and a patch mutates a closure
    during $letrec fixup, and neither is dead code.

    The counts are recomputed each round so that the decrements from one
    removal are seen by the next; the loop terminates because each round either
    removes at least one instruction or stops.

    The counts cover every block, including one no path reaches, so a block the
    caller has just disconnected still keeps the values it reads alive.
    """
    changed_overall = False
    back_edge_destinations = _back_edge_destination_ids(func)

    while True:
        counts = value_reference_counts(func)
        removed_any = False
        new_blocks: list[MenaiCFGBlock] = []

        for block in func.blocks:
            kept: list[MenaiCFGInstr] = []
            for instr in block.instrs:
                result_id = result_id_in_instr(instr)
                if (
                    result_id is not None
                    and counts.get(result_id, 0) == 0
                    and result_id not in back_edge_destinations
                    and not isinstance(instr, (MenaiCFGParamInstr, MenaiCFGFreeVarInstr))
                ):
                    removed_any = True
                    continue

                kept.append(instr)

            if len(kept) != len(block.instrs):
                block = replace(block, instrs=tuple(kept))

            new_blocks.append(block)

        if not removed_any:
            break

        func = replace(func, blocks=tuple(new_blocks))
        changed_overall = True

    return func, changed_overall


def clean_up_after_branch_rewrite(func: MenaiCFGFunction) -> MenaiCFGFunction:
    """
    Remove the blocks a branch rewrite disconnected, then sweep what it orphaned.

    A pass that makes a branch unconditional leaves the arm it did not take with
    no predecessor, and the definitions only that arm read unreferenced.  This
    performs the cleanups such a pass owes, in the order they are required, and
    the block bypass the sweep then makes possible.

    The order is load-bearing.  `remove_unreachable_blocks` runs first because
    `prune_dead_definitions` counts references in every block of the function: a
    value read only by a disconnected block looks live while that block is still
    in the list, so the sweep keeps the chain in a reachable block, where the
    bytecode emits and executes it for nothing.  Removing a block also drops the
    phi entries that name it, so the references such an entry held stop counting
    before the sweep reads them.

    `bypass_empty_blocks` runs last because the sweep is what empties the block
    that held the folded test.  The pass that owns block bypassing runs early in
    the list, so no later pass is guaranteed to bypass a block emptied here: it
    would reach the VCode builder as a jump that costs an instruction.

    Do not leave any of the three to a later pass.  The passes that own these
    transformations run early, so "a later pass will clean it up" means "it will
    not be cleaned up".

    Args:
        func: The function whose branch rewrite has just disconnected an edge.

    Returns:
        The cleaned-up function.  A caller reports the change its own rewrite
        made; this performs no rewrite of its own and is not a way to detect one.
    """
    func, _ = remove_unreachable_blocks(func)
    func, _ = prune_dead_definitions(func)
    func, _ = bypass_empty_blocks(func)

    return func


def compute_dominators_in_subgraph(
    block_ids: set[int],
    root_id: int,
    preds: dict[int, list[int]],
) -> dict[int, set[int]]:
    """
    Return the dominator set of every block in a subgraph, keyed by block id.

    A block D dominates a block B when every path from `root_id` to B within
    the subgraph passes through D.  Every block dominates itself, and the root
    is dominated only by itself.

    `preds` maps each block id in `block_ids` to its predecessors, already
    restricted to the subgraph.  Restricting the predecessors is what makes
    the result relative to the subgraph: an edge entering from outside the
    subgraph is not a path into the block for this computation.

    The computation is the standard iterative fixed point: the root's
    dominator set is itself, and every other block's set starts as all blocks
    and shrinks to {B} union the intersection of its predecessors' sets.  A
    block with no predecessor within the subgraph is dominated only by itself.
    """
    dom: dict[int, set[int]] = {
        block_id: ({block_id} if block_id == root_id else set(block_ids))
        for block_id in block_ids
    }

    changed = True
    while changed:
        changed = False
        for block_id in block_ids:
            if block_id == root_id:
                continue

            block_preds = preds[block_id]
            if not block_preds:
                new_dom = {block_id}

            else:
                common = set(dom[block_preds[0]])
                for pred in block_preds[1:]:
                    common &= dom[pred]

                new_dom = common | {block_id}

            if new_dom != dom[block_id]:
                dom[block_id] = new_dom
                changed = True

    return dom


def compute_dominators(func: MenaiCFGFunction) -> dict[int, set[int]]:
    """
    Return the dominator set of every block in `func`, keyed by block id.

    A block D dominates a block B when every path from the entry block to B
    passes through D.  Every block dominates itself, and the entry block is
    dominated only by itself.

    Dominators are a pure function of the block list and the terminators, so
    the result cannot go stale while the function is unchanged.
    """
    by_id = blocks_by_id(func)
    all_ids = set(by_id)

    preds: dict[int, list[int]] = {block_id: [] for block_id in all_ids}
    for block in func.blocks:
        for succ in successor_ids(block.terminator):
            if succ in preds:
                preds[succ].append(block.id)

    return compute_dominators_in_subgraph(all_ids, func.entry().id, preds)


def substitute_value_in_instr(
    instr: MenaiCFGInstr,
    replacements: dict[int, MenaiCFGValue],
) -> MenaiCFGInstr:
    """
    Return a copy of `instr` with every referenced value id replaced.

    A value id present in `replacements` is replaced by the mapped value; ids
    not present are left alone.  The instruction's own result is never a
    substitution target.
    """
    def sub(value: MenaiCFGValue) -> MenaiCFGValue:
        return replacements.get(value.id, value)

    if isinstance(instr, MenaiCFGBuiltinInstr):
        return replace(instr, args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGCallInstr):
        return replace(instr, func=sub(instr.func), args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGApplyInstr):
        return replace(instr, func=sub(instr.func), arg_list=sub(instr.arg_list))

    if isinstance(instr, MenaiCFGMakeClosureInstr):
        return replace(instr, captures=tuple(sub(c) for c in instr.captures))

    if isinstance(instr, MenaiCFGMakeStructInstr):
        return replace(instr, args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGMakeListInstr):
        return replace(instr, args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGMakeVectorInstr):
        return replace(instr, args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGMakeSetInstr):
        return replace(instr, args=tuple(sub(a) for a in instr.args))

    if isinstance(instr, MenaiCFGMakeDictInstr):
        return replace(instr, pairs=tuple((sub(k), sub(v)) for k, v in instr.pairs))

    if isinstance(instr, MenaiCFGStructGetIndexedInstr):
        return replace(instr, struct=sub(instr.struct))

    if isinstance(instr, MenaiCFGStructWithIndexedInstr):
        return replace(instr, struct=sub(instr.struct), value=sub(instr.value))

    if isinstance(instr, MenaiCFGGuardInstr):
        return replace(instr, value=sub(instr.value))

    if isinstance(instr, MenaiCFGPhiInstr):
        return MenaiCFGPhiInstr(
            result=instr.result,
            incoming=tuple((sub(val), pred) for val, pred in instr.incoming),
        )

    # MenaiCFGConstInstr, MenaiCFGParamInstr, MenaiCFGFreeVarInstr: no input
    # value references.
    return instr


def substitute_value_in_term(
    term: MenaiCFGTerminator,
    replacements: dict[int, MenaiCFGValue],
) -> MenaiCFGTerminator:
    """Return a copy of `term` with every referenced value id replaced."""
    def sub(value: MenaiCFGValue) -> MenaiCFGValue:
        return replacements.get(value.id, value)

    if isinstance(term, MenaiCFGBranchTerm):
        return replace(term, cond=sub(term.cond))

    if isinstance(term, MenaiCFGSwitchIntegerTerm):
        return replace(term, value=sub(term.value))

    if isinstance(term, MenaiCFGSwitchEnumTerm):
        return replace(term, value=sub(term.value))

    if isinstance(term, MenaiCFGReturnTerm):
        return replace(term, value=sub(term.value))

    if isinstance(term, MenaiCFGTailCallTerm):
        return replace(term, func=sub(term.func), args=tuple(sub(a) for a in term.args))

    if isinstance(term, MenaiCFGTailApplyTerm):
        return replace(term, func=sub(term.func), arg_list=sub(term.arg_list))

    if isinstance(term, MenaiCFGSelfLoopTerm):
        return replace(term, args=tuple(sub(a) for a in term.args))

    if isinstance(term, MenaiCFGRaiseTerm):
        return replace(term, message=sub(term.message))

    # MenaiCFGJumpTerm: no value references.
    return term


def substitute_value_in_patch(
    patch: MenaiCFGPatchClosureInstr,
    replacements: dict[int, MenaiCFGValue],
) -> MenaiCFGPatchClosureInstr:
    """Return a copy of `patch` with every referenced value id replaced."""
    return replace(
        patch,
        closure=replacements.get(patch.closure.id, patch.closure),
        value=replacements.get(patch.value.id, patch.value),
    )


def substitute_value_in_block(
    block: MenaiCFGBlock,
    replacements: dict[int, MenaiCFGValue],
) -> MenaiCFGBlock:
    """
    Return a copy of `block` with every referenced value id replaced.

    Covers instruction operands, patch-closure operands, and the terminator,
    so a caller cannot substitute in one place and miss a reference in another.

    A guard whose value is substituted can become identical to a guard earlier in
    the same block.  Two distinct values guarded separately in two blocks are each
    correct where they are emitted, because neither block dominates the other; when
    substitution merges one value into the other, the later block's guard is left
    checking a value it already checked.  The block is therefore returned with at
    most one guard per (value, expected type).
    """
    return replace(
        block,
        instrs=_drop_shadowed_guards(
            tuple(
                substitute_value_in_instr(instr, replacements) for instr in block.instrs
            )
        ),
        patch_instrs=tuple(
            substitute_value_in_patch(patch, replacements)
            for patch in block.patch_instrs
        ),
        terminator=(
            substitute_value_in_term(block.terminator, replacements)
            if block.terminator is not None
            else None
        ),
    )


def _drop_shadowed_guards(
    instrs: tuple[MenaiCFGInstr, ...],
) -> tuple[MenaiCFGInstr, ...]:
    """
    Drop a guard already established earlier in the same block.

    A guard only raises, and a block is a straight line, so a guard preceded by an
    identical guard has nothing left to check.  Values are SSA ids, which are
    unique per definition, so a repeat of (value, expected type) inside one block is
    always the same check and never a re-definition.
    """
    kept: list[MenaiCFGInstr] = []
    seen: set[tuple[int, str]] = set()
    for instr in instrs:
        if isinstance(instr, MenaiCFGGuardInstr):
            key = (instr.value.id, instr.expected_type)
            if key in seen:
                continue

            seen.add(key)

        kept.append(instr)

    return tuple(kept)


def substitute_value_in_function(
    func: MenaiCFGFunction,
    replacements: dict[int, MenaiCFGValue],
) -> MenaiCFGFunction:
    """Return a copy of `func` with every referenced value id replaced."""
    return replace(
        func,
        blocks=tuple(
            substitute_value_in_block(block, replacements) for block in func.blocks
        ),
    )


class MenaiCFGOptimizationPass:
    """
    Common base for CFG optimization passes.

    Defines the module-level contract: optimize is handed the root function
    and returns the (possibly new) root function plus a changed flag.  The
    two concrete contracts (per-function and whole-program) are provided by
    MenaiCFGPerFunctionPass and MenaiCFGWholeProgramPass.
    """

    def optimize(
        self,
        root: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Transform the module rooted at `root`, returning the new root and a
        flag indicating whether any changes were made.
        """
        raise NotImplementedError


class MenaiCFGPerFunctionPass(MenaiCFGOptimizationPass):
    """
    Base class for CFG optimization passes whose transformation is defined
    per function.

    Subclasses implement _optimize_function to transform a single flat
    function.  This class handles the traversal of the function tree and the
    write-back of any nested function that a pass replaces.
    """

    def optimize(
        self,
        root: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Transform `root` and all nested lambda functions it contains.

        Subclasses implement `_optimize_function` to apply their transformation
        to a single flat function.  This method handles recursion into nested
        lambdas embedded in MenaiCFGMakeClosureInstr instructions automatically.

        Args:
            root: The root function to optimize.
            context: Cross-pass state.

        Returns:
            A tuple of (new_root, changed) where changed is True if the pass
            made at least one transformation anywhere in the function tree.
        """
        root, changed = self._optimize_function(root, context)
        root, nested_changed = self._optimize_nested(root, context)
        return root, changed or nested_changed

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Transform a single flat CFG function, returning an optimized version.

        The pass must not assume it is the only pass being run; the pass
        manager may run multiple passes to a fixed point.

        Args:
            func: The CFG function to optimize.
            context: Cross-pass state.

        Returns:
            A tuple of (new_func, changed) where changed is True if the pass
            made at least one transformation.  Returning the original function
            unchanged with changed=False signals the pass manager that this
            pass has reached a fixed point and need not be re-run.
        """
        raise NotImplementedError

    def _optimize_nested(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Recursively optimize all MenaiCFGFunction objects embedded in
        MenaiCFGMakeClosureInstr instructions anywhere in `func`.

        When a nested lambda is optimized and returns a new function object,
        the containing block is rebuilt with a new MakeClosure instruction.

        Returns `func` (possibly with rebuilt blocks) and a flag indicating
        whether any nested function was changed.
        """
        changed = False
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            new_instrs: list[MenaiCFGInstr] = []
            block_changed = False
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    new_child, child_changed = self.optimize(instr.function, context)
                    if child_changed:
                        instr = MenaiCFGMakeClosureInstr(
                            result=instr.result,
                            function=new_child,
                            captures=instr.captures,
                            needs_patching=instr.needs_patching,
                        )
                        changed = True
                        block_changed = True

                new_instrs.append(instr)

            if block_changed:
                block = replace_block_instrs(block, tuple(new_instrs))

            new_blocks.append(block)

        if changed:
            func = replace_blocks(func, tuple(new_blocks))

        return func, changed


class MenaiCFGWholeProgramPass(MenaiCFGOptimizationPass):
    """
    Base class for CFG optimization passes that need a whole-program view.

    Subclasses implement _optimize_module, which is handed the root function
    and may traverse the entire function tree (see collect_functions) and
    rewrite nested functions through their MenaiCFGMakeClosureInstr
    instructions.
    """

    def optimize(
        self,
        root: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Transform the module rooted at `root`, delegating to _optimize_module.
        """
        return self._optimize_module(root, context)

    def _optimize_module(
        self,
        root: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Transform the module rooted at `root`, returning the new root and a
        flag indicating whether any changes were made.
        """
        raise NotImplementedError
