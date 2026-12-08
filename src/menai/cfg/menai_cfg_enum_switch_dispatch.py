"""
CFG pass: enum switch dispatch.

Detects chains of branches that all test the same value against enum variants
with `enum=?` and replaces them with a single dense MenaiCFGSwitchEnumTerm,
lowered to the SWITCH_ENUM opcode (a jump table) by the VM backend.

Detection pattern (per test block):

    [const scrutinee]?  const <variant symbol>
    builtin enum=? [scrutinee, variant]
    branch %eq → then_block / next_test_block

The scrutinee must be the same SSA value in every test, or an equal enum
constant re-materialised per block.  Each variant must be distinct.  The chain
is followed along the false edges; the first block that does not match the
pattern terminates the chain and its block becomes the switch default.

Safety: every test block after the first must have exactly one predecessor
(the preceding test block), no other block may reference the SSA values the
transformation deletes (the eq results and variant consts), and no arm target
may itself be a test block.  The enum guard for the scrutinee is inserted by
MenaiCFGGuardInsertion (which runs after this pass), preserving the type error
behaviour of the original `enum=?` chain.

A block the rewrite keeps must not hold a phi entry naming an interior test
block.  The fused entry keeps the chain entry's block id, so an entry naming the
chain entry remains a valid edge to the arm; an entry naming an interior block
records the value that arrived from that block, and the arm is reached from the
switch entry instead once the chain is gone.  There is no single value to put in
its place, because the two blocks contributed different values, so a chain in
that shape is left as branches.

Density: unlike the integer switch there is no density check.  Enum variant
indices are dense (0..nvariants-1) by construction, so the table always covers
the whole range and every arm is a real entry.

Exhaustive groups: when the arms name every variant of their enum type, the
switch is built with no default block, which makes the group's fall-through
unreachable.  That is sound only because the value dispatched on is an instance
of the arms' enum type on every path that reaches the switch, so its variant
index cannot leave the table.  Two shapes establish it, and both are checked:

  - The scrutinee is an enum constant re-materialised per test block, and every
    copy is the same variant of the same enum type.  The value is then literally
    of the arms' type.

  - The chain entry is reached on the true edge of an `enum-is-instance?` test on
    the same SSA value, from its only predecessor.  That is the shape a match
    group desugars to.  The test names the group's own type — the desugarer emits
    it from the group's pattern head — which is the property MenaiCFGEnumSwitchFold
    also relies on, and which is why a switch may read the variant index and
    never the enum type.

Anything else keeps its default.  In particular a chain entry with more than one
predecessor keeps it: a second edge is a path the identity test does not
dominate, and the terminator cannot express "these edges only".

This pass runs after MenaiCFGSimplifyBlocks (so empty indirection blocks are
already gone and the chain is in its canonical shape) and before
MenaiCFGGuardInsertion (so the enum=? builtins it removes have not yet had
guards inserted for them).  The enum guard for the switch scrutinee is also
handled by guard insertion.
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
    MenaiCFGSwitchEnumTerm,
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
from menai.menai_value import MenaiEnum, MenaiEnumType


_MIN_ARMS = 2

_ChainMatch = tuple[  # pylint: disable=invalid-name
    MenaiCFGValue,
    'MenaiCFGConstInstr | None',
    MenaiEnumType,
    list[tuple[int, int]],
    int,
    list[MenaiCFGBlock],
]


class MenaiCFGEnumSwitchDispatch(MenaiCFGPerFunctionPass):
    """
    Rewrite enum-equality branch chains into dense switch terminators.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        changed = False

        by_id = blocks_by_id(func)
        preds_by_block = predecessors_by_block(func)
        current_ids = set(by_id)

        for entry in list(func.blocks):
            if entry.id not in current_ids:
                continue

            chain = _match_chain(entry, by_id, preds_by_block)
            if chain is None:
                continue

            scrutinee, scrut_const_instr, enum_type, arms, default_block_id, test_blocks = chain

            if len(arms) < _MIN_ARMS:
                continue

            if not _values_unreferenced_elsewhere(func, test_blocks):
                continue

            if not _no_phi_names_an_interior_test_block(func, entry, test_blocks):
                continue

            exhaustive = _arms_cover_every_variant(arms, enum_type) and (
                scrut_const_instr is not None
                or _reached_through_enum_identity_test(entry, scrutinee, preds_by_block)
            )

            new_entry = _rewrite(
                entry, scrut_const_instr, scrutinee, arms, default_block_id, exhaustive,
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
    Follow the false edges from `entry`, collecting (variant index, then_block)
    arms while each block matches the enum-equality test pattern.

    Returns (scrutinee, scrut_const_instr, enum_type, arms, default_block_id,
    test_blocks) or None.  `scrut_const_instr` is the entry block's const
    instruction defining the scrutinee when the scrutinee is a per-block
    constant (None when it is a value defined elsewhere).  `enum_type` is the
    type every arm names: a chain whose arms name two types cannot index one
    table, so it is left as branches.
    """
    term = entry.terminator
    if not isinstance(term, MenaiCFGBranchTerm):
        return None

    scrutinee: MenaiCFGValue | None = None
    enum_type: MenaiEnumType | None = None
    scrut_const_value: MenaiEnum | None = None
    scrut_const_instr: MenaiCFGConstInstr | None = None
    arms: list[tuple[int, int]] = []
    seen_variants: set[int] = set()
    test_blocks: list[MenaiCFGBlock] = []
    visited: set[int] = set()

    block = entry
    while True:
        if block.id in visited:
            break

        visited.add(block.id)
        arm = _match_test_block(block, scrutinee, scrut_const_value)
        if arm is None:
            break

        variant, then_block_id, scrut, const_value, const_instr = arm

        if block is not entry:
            preds = preds_by_block[block.id]
            if len(preds) != 1 or preds[0] is not test_blocks[-1]:
                break

        if any(then_block_id == t.id for t in test_blocks) or then_block_id == block.id:
            break

        if variant.variant_index in seen_variants:
            break

        if enum_type is None:
            enum_type = variant.enum_type
            scrutinee = scrut
            scrut_const_value = const_value
            scrut_const_instr = const_instr

        elif variant.enum_type != enum_type:
            break

        arms.append((variant.variant_index, then_block_id))
        test_blocks.append(block)
        seen_variants.add(variant.variant_index)

        nxt = block.terminator
        assert isinstance(nxt, MenaiCFGBranchTerm)
        block = by_id[nxt.false_block]

    if scrutinee is None or enum_type is None or not test_blocks:
        return None

    last_term = test_blocks[-1].terminator
    assert isinstance(last_term, MenaiCFGBranchTerm)
    default_block_id = last_term.false_block
    if any(default_block_id == t.id for t in test_blocks):
        return None

    return scrutinee, scrut_const_instr, enum_type, arms, default_block_id, test_blocks


def _match_test_block(
    block: MenaiCFGBlock,
    expected_scrutinee: MenaiCFGValue | None,
    expected_const_value: MenaiEnum | None,
) -> tuple[MenaiEnum, int, MenaiCFGValue, 'MenaiEnum | None', 'MenaiCFGConstInstr | None'] | None:
    """
    Match a single block against the test pattern:

        [const scrutinee]? const <variant>
        builtin enum=? [scrutinee, variant]
        branch %eq → then / next

    Returns (variant, then_block_id, scrutinee, scrut_const_value,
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
    if not isinstance(eq, MenaiCFGBuiltinInstr) or eq.op != 'enum=?' or len(eq.args) != 2:
        return None

    if term.cond.id != eq.result.id:
        return None

    if len(instrs) < 2:
        return None

    lit_instr = instrs[-2]
    if not isinstance(lit_instr, MenaiCFGConstInstr) or not isinstance(lit_instr.value, MenaiEnum):
        return None

    variant = lit_instr.value

    a0, a1 = eq.args
    if a0.id == lit_instr.result.id:
        scrut = a1

    elif a1.id == lit_instr.result.id:
        scrut = a0

    else:
        return None

    scrut_const_instr: MenaiCFGConstInstr | None = None
    scrut_const_value: MenaiEnum | None = None
    if len(instrs) >= 3:
        sc = instrs[-3]
        if isinstance(sc, MenaiCFGConstInstr) and sc.result.id == scrut.id:
            if not isinstance(sc.value, MenaiEnum):
                return None

            scrut_const_instr = sc
            scrut_const_value = sc.value
            prefix = instrs[:-3]

        else:
            prefix = instrs[:-2]

    else:
        prefix = instrs[:-2]

    if prefix:
        return None

    if expected_scrutinee is not None:
        if scrut_const_value is not None:
            # Compare the whole value, not just the index: a re-materialised
            # scrutinee must be the same variant of the same enum type, or the
            # blocks are not testing one value.
            if expected_const_value is None or scrut_const_value != expected_const_value:
                return None

        elif scrut.id != expected_scrutinee.id:
            return None

    return variant, term.true_block, scrut, scrut_const_value, scrut_const_instr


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


def _arms_cover_every_variant(
    arms: list[tuple[int, int]],
    enum_type: MenaiEnumType,
) -> bool:
    """
    Return True if the arms name every variant of `enum_type`.

    `_match_chain` has already established that the variant indices are
    distinct, so full coverage is a comparison of the covered set against the
    declared variant set.  It is written as a set comparison rather than a count
    because that is the formulation that extends to nested patterns: the question
    is which variants the arms select, not how many arms there are.
    """
    return {k for k, _ in arms} == set(range(len(enum_type.variant_names)))


def _reached_through_enum_identity_test(
    entry: MenaiCFGBlock,
    scrutinee: MenaiCFGValue,
    preds_by_block: dict[int, list[MenaiCFGBlock]],
) -> bool:
    """
    Return True if `entry` is reached on the true edge of an `enum-is-instance?`
    test on `scrutinee`, and on no other edge.

    This is the premise a dropped default rests on: every path into the switch
    proves the scrutinee is an instance of the guarded enum type, so its variant
    index is inside that type's dense variant range and cannot leave the table.
    A match group desugars to exactly this shape — the group's identity test
    branches to the arm chain on its true edge and to the group's fall-through on
    its false edge — and the desugarer emits the test with the group's own type
    name.

    Only a single predecessor is accepted.  A second edge into the chain entry is
    a path the identity test does not dominate, and the switch terminator has no
    way to say "these edges only", so the default is kept.
    """
    preds = preds_by_block[entry.id]
    if len(preds) != 1:
        return False

    pred = preds[0]
    term = pred.terminator
    if not isinstance(term, MenaiCFGBranchTerm) or term.true_block != entry.id:
        return False

    return any(
        isinstance(instr, MenaiCFGBuiltinInstr)
        and instr.op == 'enum-is-instance?'
        and len(instr.args) == 2
        and instr.result.id == term.cond.id
        and instr.args[0].id == scrutinee.id
        for instr in pred.instrs
    )


def _rewrite(
    entry: MenaiCFGBlock,
    scrut_const_instr: MenaiCFGConstInstr | None,
    scrutinee: MenaiCFGValue,
    arms: list[tuple[int, int]],
    default_block_id: int,
    exhaustive: bool,
) -> MenaiCFGBlock:
    """
    Return a copy of `entry` keeping the scrutinee const (when the scrutinee is
    defined here) and with the terminator replaced by the switch.

    When `exhaustive`, the arms fill every slot of the table and the switch is
    built with no default block.
    """
    n_variants = max(k for k, _ in arms) + 1

    targets: list[int] = [default_block_id] * n_variants
    for k, then_block_id in arms:
        targets[k] = then_block_id

    new_instrs: list[MenaiCFGInstr] = []
    if scrut_const_instr is not None:
        new_instrs.append(scrut_const_instr)

    return replace(
        entry,
        instrs=tuple(new_instrs),
        terminator=MenaiCFGSwitchEnumTerm(
            value=scrutinee,
            targets=tuple(targets),
            default_block=None if exhaustive else default_block_id,
        ),
    )
