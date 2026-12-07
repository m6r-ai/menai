"""
CFG pass: integer switch dispatch.

Detects chains of branches that all test the same value against integer
literals with `integer=?` and replaces them with a single dense
MenaiCFGSwitchIntegerTerm, lowered to the SWITCH_INTEGER opcode (a jump table) by the
VM backend.

Detection pattern (per test block):

    [const scrutinee]?  const <integer literal>
    builtin integer=? [scrutinee, literal]
    branch %eq → then_block / next_test_block

The scrutinee must be the same SSA value in every test, or an equal integer
constant re-materialised per block (the common shape after inlining a call
with a constant argument).  Each literal must be a distinct compile-time
integer.  The chain is followed along the false edges; the first block that
does not match the pattern terminates the chain and its block becomes the
switch default.

Safety: every test block after the first must have exactly one predecessor
(the preceding test block), no other block may reference the SSA values the
transformation deletes (the eq results and literal consts), and no arm target
may itself be a test block.  The integer guard for the scrutinee is inserted
by MenaiCFGGuardInsertion (which runs after this pass), preserving the type
error behaviour of the original `integer=?` chain — `integer=?` raises on
non-integer operands, and the guard raises before any arm is tested.

A block the rewrite keeps must not hold a phi entry naming an interior test
block.  The fused entry keeps the chain entry's block id, so an entry naming the
chain entry remains a valid edge to the arm; an entry naming an interior block
records the value that arrived from that block, and the arm is reached from the
switch entry instead once the chain is gone.  There is no single value to put in
its place, because the two blocks contributed different values, so a chain in that
shape is left as branches.

Density: a table is only built when the literals span a dense range:
span <= max(8, 4 * arm_count) and span <= 4095.  Sparse chains are left as
branches.

This pass runs after MenaiCFGSimplifyBlocks (so empty indirection blocks are
already gone and the chain is in its canonical shape) and before
MenaiCFGGuardInsertion (so the eq builtins it removes have not yet had
guards inserted for them).  The integer guard for the switch scrutinee is
also handled by guard insertion.
"""

from dataclasses import replace

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGInstr,
    MenaiCFGPhiInstr,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGValue,
    blocks_by_id,
    predecessors_by_block,
    value_ids_in_instr,
    value_ids_in_term,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    replace_blocks,
)
from menai.menai_value import MenaiInteger


_MIN_ARMS = 2

_ChainMatch = tuple[  # pylint: disable=invalid-name
    MenaiCFGValue,
    'MenaiCFGConstInstr | None',
    list[tuple[int, int]],
    int,
    list[MenaiCFGBlock],
]


class MenaiCFGSwitchDispatch(MenaiCFGPerFunctionPass):
    """
    Rewrite integer-equality branch chains into dense switch terminators.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        changed = False

        # The block map, predecessor relation, and block-id set are queried for
        # every entry block, so build them once rather than rescanning the block
        # list per entry.  A successful rewrite replaces `func`, so they are
        # rebuilt whenever that happens and never go stale.
        by_id = blocks_by_id(func)
        preds_by_block = predecessors_by_block(func)
        current_ids = set(by_id)

        for entry in list(func.blocks):
            # An earlier rewrite in this loop may have removed this entry block
            # (it can be a test block of an earlier chain), in which case it is
            # no longer part of `func` and must be skipped.
            if entry.id not in current_ids:
                continue

            chain = _match_chain(entry, by_id, preds_by_block)
            if chain is None:
                continue

            scrutinee, scrut_const_instr, arms, default_block_id, test_blocks = chain

            if len(arms) < _MIN_ARMS or not _is_dense(arms):
                continue

            if not _values_unreferenced_elsewhere(func, test_blocks):
                continue

            if not _no_phi_names_an_interior_test_block(func, entry, test_blocks):
                continue

            new_entry = _rewrite(
                entry, scrut_const_instr, scrutinee, arms, default_block_id,
            )

            test_ids = {b.id for b in test_blocks}
            entry_pos = next(i for i, b in enumerate(func.blocks) if b.id == entry.id)
            blocks = [b for b in func.blocks if b.id not in test_ids]
            entry_pos = min(entry_pos, len(blocks))
            blocks.insert(entry_pos, new_entry)
            func = replace_blocks(func, tuple(blocks))

            by_id = blocks_by_id(func)
            preds_by_block = predecessors_by_block(func)
            current_ids = set(by_id)
            changed = True

        return func, changed


def _match_chain(
    entry: MenaiCFGBlock,
    by_id: dict[int, MenaiCFGBlock],
    preds_by_block: dict[int, list[MenaiCFGBlock]],
) -> _ChainMatch | None:
    """
    Follow the false edges from `entry`, collecting (literal, then_block)
    arms while each block matches the integer-equality test pattern.

    Returns (scrutinee, scrut_const_instr, arms, default_block_id, test_blocks)
    or None.  `scrut_const_instr` is the entry block's const instruction
    defining the scrutinee when the scrutinee is a per-block constant
    (None when it is a value defined elsewhere).

    `by_id` and `preds_by_block` are the function's block map and predecessor
    relation, passed in so that a caller matching several entries does not
    rebuild them per entry.
    """
    term = entry.terminator
    if not isinstance(term, MenaiCFGBranchTerm):
        return None

    scrutinee: MenaiCFGValue | None = None
    scrut_const_val: int | None = None
    scrut_const_instr: MenaiCFGConstInstr | None = None
    arms: list[tuple[int, int]] = []
    seen_literals: set[int] = set()
    test_blocks: list[MenaiCFGBlock] = []
    visited: set[int] = set()

    block = entry
    while True:
        if block.id in visited:
            break

        visited.add(block.id)
        arm = _match_test_block(block, scrutinee, scrut_const_val)
        if arm is None:
            break

        literal, then_block_id, scrut, const_val, const_instr = arm

        # Interior test blocks must be reachable only through the chain —
        # an outside predecessor would lose its path when the block is removed.
        if block is not entry:
            preds = preds_by_block[block.id]
            if len(preds) != 1 or preds[0] is not test_blocks[-1]:
                break

        if any(then_block_id == t.id for t in test_blocks) or then_block_id == block.id:
            break

        if literal in seen_literals:
            break

        if scrutinee is None:
            scrutinee = scrut
            scrut_const_val = const_val
            scrut_const_instr = const_instr

        arms.append((literal, then_block_id))
        test_blocks.append(block)
        seen_literals.add(literal)

        nxt = block.terminator
        assert isinstance(nxt, MenaiCFGBranchTerm)
        block = by_id[nxt.false_block]

    if scrutinee is None or not test_blocks:
        return None

    # The chain must terminate somewhere that is not a removed test block.
    last_term = test_blocks[-1].terminator
    assert isinstance(last_term, MenaiCFGBranchTerm)
    default_block_id = last_term.false_block
    if any(default_block_id == t.id for t in test_blocks):
        return None

    return scrutinee, scrut_const_instr, arms, default_block_id, test_blocks


def _match_test_block(
    block: MenaiCFGBlock,
    expected_scrutinee: MenaiCFGValue | None,
    expected_const_val: int | None,
) -> tuple[int, int, MenaiCFGValue, 'int | None', 'MenaiCFGConstInstr | None'] | None:
    """
    Match a single block against the test pattern:

        [const scrutinee]? const <literal>
        builtin integer=? [scrutinee, literal]
        branch %eq → then / next

    Returns (literal, then_block_id, scrutinee, scrut_const_val,
    scrut_const_instr) or None.  The scrutinee const, when present, must head
    the block.
    """
    if block.patch_instrs:
        return None

    term = block.terminator
    if not isinstance(term, MenaiCFGBranchTerm):
        return None

    instrs = list(block.instrs)

    if not instrs:
        return None

    eq = instrs[-1]
    if not isinstance(eq, MenaiCFGBuiltinInstr) or eq.op != 'integer=?' or len(eq.args) != 2:
        return None

    if term.cond.id != eq.result.id:
        return None

    if len(instrs) < 2:
        return None

    lit_instr = instrs[-2]
    if not isinstance(lit_instr, MenaiCFGConstInstr) or not isinstance(lit_instr.value, MenaiInteger):
        return None

    literal = lit_instr.value.value

    a0, a1 = eq.args
    if a0.id == lit_instr.result.id:
        scrut = a1

    elif a1.id == lit_instr.result.id:
        scrut = a0

    else:
        return None

    scrut_const_instr: MenaiCFGConstInstr | None = None
    scrut_const_val: int | None = None
    if len(instrs) >= 3:
        sc = instrs[-3]
        if isinstance(sc, MenaiCFGConstInstr) and sc.result.id == scrut.id:
            if not isinstance(sc.value, MenaiInteger):
                return None

            scrut_const_instr = sc
            scrut_const_val = sc.value.value
            prefix = instrs[:-3]

        else:
            prefix = instrs[:-2]

    else:
        prefix = instrs[:-2]

    if prefix:
        return None

    if expected_scrutinee is not None:
        if scrut_const_val is not None:
            if expected_const_val is None or scrut_const_val != expected_const_val:
                return None

        elif scrut.id != expected_scrutinee.id:
            return None

    return literal, term.true_block, scrut, scrut_const_val, scrut_const_instr


def _is_dense(arms: list[tuple[int, int]]) -> bool:
    """Return True when the literals span a dense enough range to tabulate."""
    lo = min(k for k, _ in arms)
    hi = max(k for k, _ in arms)
    span = hi - lo + 1
    return span <= max(8, 4 * len(arms)) and span <= 0xFFF


def _values_unreferenced_elsewhere(
    func: MenaiCFGFunction,
    test_blocks: list[MenaiCFGBlock],
) -> bool:
    """
    Verify the SSA values defined by the per-block consts and eq results being
    deleted are not referenced outside their own test blocks.
    """
    deleted_ids: set[int] = set()
    for block in test_blocks:
        assert isinstance(block.instrs[-1], MenaiCFGBuiltinInstr)
        assert isinstance(block.instrs[-2], MenaiCFGConstInstr)
        deleted_ids.add(block.instrs[-1].result.id)
        deleted_ids.add(block.instrs[-2].result.id)

        if len(block.instrs) >= 3 and isinstance(block.instrs[-3], MenaiCFGConstInstr):
            deleted_ids.add(block.instrs[-3].result.id)

    test_ids = {b.id for b in test_blocks}

    for block in func.blocks:
        if block.id in test_ids:
            continue

        for instr in block.instrs:
            if any(v in deleted_ids for v in value_ids_in_instr(instr)):
                return False

        if block.terminator is not None:
            if any(v in deleted_ids for v in value_ids_in_term(block.terminator)):
                return False

    return True


def _no_phi_names_an_interior_test_block(
    func: MenaiCFGFunction,
    entry: MenaiCFGBlock,
    test_blocks: list[MenaiCFGBlock],
) -> bool:
    """
    Return True if no surviving phi names a test block the rewrite removes.

    The fused switch keeps `entry`'s block id, so a phi entry naming the chain
    entry still names a real predecessor of the arm afterwards and is left
    alone.  An entry naming an interior test block records the value that
    arrived down that block's edge, and the arm is reached from the switch entry
    instead once the chain is gone: dropping the entry would claim the surviving
    value arrives on the switch's edge, which is a different value whenever the
    two test blocks contributed different ones.  A chain in that shape is left
    as branches rather than rewritten to a form whose phi cannot be expressed.
    """
    interior_ids = {block.id for block in test_blocks if block.id != entry.id}
    if not interior_ids:
        return True

    for block in func.blocks:
        if block.id in interior_ids:
            continue

        for instr in block.instrs:
            if isinstance(instr, MenaiCFGPhiInstr) and any(
                pred in interior_ids for _value, pred in instr.incoming
            ):
                return False

    return True


def _rewrite(
    entry: MenaiCFGBlock,
    scrut_const_instr: MenaiCFGConstInstr | None,
    scrutinee: MenaiCFGValue,
    arms: list[tuple[int, int]],
    default_block_id: int,
) -> MenaiCFGBlock:
    """
    Return a copy of `entry` keeping the scrutinee const (when the scrutinee is
    defined here) and with the terminator replaced by the switch.
    """
    lo = min(k for k, _ in arms)
    hi = max(k for k, _ in arms)

    targets: list[int | None] = [None] * (hi - lo + 1)
    for k, then_block_id in arms:
        targets[k - lo] = then_block_id

    new_instrs: list[MenaiCFGInstr] = []
    if scrut_const_instr is not None:
        new_instrs.append(scrut_const_instr)

    return replace(
        entry,
        instrs=tuple(new_instrs),
        terminator=MenaiCFGSwitchIntegerTerm(
            value=scrutinee,
            min=lo,
            targets=tuple(targets),
            default_block=default_block_id,
        ),
    )
