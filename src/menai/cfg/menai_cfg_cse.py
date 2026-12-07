"""
CFG pass: common subexpression elimination.

Two instructions compute the same value when they are the same operation
applied to the same operands, and the operation is a pure function of its
operands.  Within a function, the later of two such instructions can be
replaced by the earlier one wherever the earlier one's result is already
available.

Availability is dominance.  The pass walks the dominator tree from the entry
block, maintaining a map from an expression's value-numbering key to the SSA
value that holds it.  A block's map is the map of its dominator, extended by
the expressions the block itself defines.  Because a block is visited only
after the block that dominates it, an entry in the map at the point a block is
visited is a value that is available on every path to that block: the
definition dominates the use.

When an instruction's key is already in the map, its result is redundant.  The
result is recorded as a substitution to the available value, and the
instruction is dropped.  After the walk, every reference to a substituted value
is rewritten to the available value, and prune_dead_definitions sweeps any
instruction left with no uses.

This is a merge, not a hoist: the redundant instruction is removed, but no
instruction is moved to a point where it did not execute before.  The
dominator condition is what makes the merge sound, including for an expression
that can raise: a raising expression is merged only where it already executed
on every path to the merge point, so merging cannot introduce a raise on a path
that did not have one (ADR-0049).

Mergeable instructions
----------------------
An instruction is mergeable when its result is a pure function of its operand
values:

  - builtins (MenaiCFGBuiltinInstr)
  - the container constructors (make_list, make_vector, make_set, make_dict,
    make_struct)
  - struct_get_indexed

Calls, applies, and make_closure are not mergeable: two calls of the same
function are not the same value, and a call is not value-numbered here.  Guards
are not mergeable: a guard is a check, not a computation, and merging two
guards would not remove work.  Phis, params, free vars, and constants define
values that are not expressions over other values.

Menai is pure, so no instruction has a side effect that merging could duplicate
or reorder; the only observable effect an instruction can have beyond its
result is raising, which the dominance condition covers.
"""

import struct

from menai.cfg.menai_cfg import (
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGValue,
    blocks_by_id,
    result_id_in_instr,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    bypass_empty_blocks,
    compute_dominators,
    prune_dead_definitions,
    substitute_value_in_function,
)
from menai.menai_builtin_registry import BUILTINS
from menai.menai_value import MenaiFloat


def _same_constant(a: object, b: object) -> bool:
    """
    Return whether two constant values are interchangeable.

    Floats are compared by bit pattern, not by value: 0.0 and -0.0 are equal,
    but they denote different values, and treating them as one would give one
    occurrence the other's sign.
    """
    if isinstance(a, MenaiFloat) and isinstance(b, MenaiFloat):
        return struct.pack("<d", a.value) == struct.pack("<d", b.value)

    return a == b


def _canonical_const_ids(func: MenaiCFGFunction) -> dict[int, int]:
    """
    Map each constant value id to a canonical id shared by equal constants.

    The CFG builder emits a fresh constant instruction for each literal
    occurrence, so two occurrences of the same literal have different SSA ids
    even though they denote the same value.  A constant is immutable and pure,
    so equal constants are interchangeable, and an expression that uses one is
    the same expression as one that uses the other.  Keying operands by
    canonical id lets CSE recognise them as the same expression.

    Constants are compared by value, except floats, which are compared by bit
    pattern so that a signed zero is not merged with a plain zero.  The
    canonical id for a group is the id of its first-seen member.  A constant
    value that is not hashable (a list or a dict) is compared with `==` against
    the representatives seen so far, which is a value comparison for those
    types.
    """
    canonical: dict[int, int] = {}
    representatives: list[tuple[object, int]] = []

    for block in func.blocks:
        for instr in block.instrs:
            if not isinstance(instr, MenaiCFGConstInstr):
                continue

            value = instr.value
            for seen_value, seen_id in representatives:
                if _same_constant(seen_value, value):
                    canonical[instr.result.id] = seen_id
                    break

            else:
                representatives.append((value, instr.result.id))
                canonical[instr.result.id] = instr.result.id

    return canonical


def _is_mergeable_across_blocks(instr: MenaiCFGInstr) -> bool:
    """
    Return True if this instruction should be merged into an earlier block's
    copy of the same expression.

    Merging is sound whatever the instruction: it stays where it is, and its
    block dominates the duplicate, so no path gains an execution it did not
    already have.  This is a *quality* rule, and it is measured rather than
    derived.

    A computation that cannot raise is hoisted out of any loop it sits in by
    MenaiCFGLICM, which leaves one copy in the preheader — so an earlier merge
    merely reaches the same code one pass sooner, and costs nothing.  A
    computation that *can* raise is the one LICM leaves alone: the duplicate
    stays in the loop, cheap and local to its block.  Merging that duplicate
    into a dominating block instead forces its value to stay live from the
    earlier block to the later one, which is a longer live range, more register
    pressure, and work LICM could not hoist anyway.

    So: same-block duplicates always merge (the value cannot outlive the
    block), and a cross-block duplicate merges only when the computation cannot
    raise.  Anything without a raising classification is treated as raising, so
    the pass keeps the duplicate rather than merging it.

    This set must be kept in step with the mergeable types in `_expression_key`:
    an instruction that is mergeable there and cannot raise belongs here too.
    Leaving one out is not a soundness problem — the duplicate is simply kept —
    but it silently removes the sharing for that instruction, and the two
    definitions of "mergeable" then disagree.
    """
    if isinstance(instr, MenaiCFGBuiltinInstr):
        info = BUILTINS.get(instr.op)
        return info is not None and not info.may_raise

    # A struct field read cannot raise: the type analysis emits it only for a
    # known struct type with an in-range index, so it is an array load rather
    # than a checked operation.
    return isinstance(
        instr,
        (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr, MenaiCFGMakeSetInstr,
         MenaiCFGMakeDictInstr, MenaiCFGMakeStructInstr,
         MenaiCFGStructGetIndexedInstr),
    )


def _expression_key(
    instr: MenaiCFGInstr,
    canonical: dict[int, int],
) -> tuple[tuple, MenaiCFGValue] | None:
    """
    Return a (key, result) pair for a mergeable instruction, or None.

    Two instructions with equal keys compute the same value.  The key includes
    the operation and the identity of every operand value, so it is only equal
    for the same operation on the same operands.

    Operand ids are mapped through `canonical`, so two operands that are equal
    constants are treated as the same operand even though they are distinct
    constant instructions.

    A non-mergeable instruction returns None and is left alone.
    """
    def cid(value: MenaiCFGValue) -> int:
        return canonical.get(value.id, value.id)

    if isinstance(instr, MenaiCFGBuiltinInstr):
        return ("builtin", instr.op, tuple(cid(a) for a in instr.args)), instr.result

    if isinstance(instr, MenaiCFGMakeListInstr):
        return ("make_list", tuple(cid(a) for a in instr.args)), instr.result

    if isinstance(instr, MenaiCFGMakeVectorInstr):
        return ("make_vector", tuple(cid(a) for a in instr.args)), instr.result

    if isinstance(instr, MenaiCFGMakeSetInstr):
        return ("make_set", tuple(cid(a) for a in instr.args)), instr.result

    if isinstance(instr, MenaiCFGMakeDictInstr):
        return (
            "make_dict",
            tuple((cid(k), cid(v)) for k, v in instr.pairs),
        ), instr.result

    if isinstance(instr, MenaiCFGMakeStructInstr):
        return (
            "make_struct",
            instr.struct_type.name,
            tuple(cid(a) for a in instr.args),
        ), instr.result

    if isinstance(instr, MenaiCFGStructGetIndexedInstr):
        return ("struct_get_indexed", cid(instr.struct), instr.index), instr.result

    return None


class MenaiCFGCSE(MenaiCFGPerFunctionPass):
    """
    CFG optimization pass that eliminates redundant computations.

    See the module docstring for the algorithm and its soundness argument.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Eliminate redundant computations in a single function.

        Walks the dominator tree, recording a substitution for each redundant
        instruction, then rewrites the function and prunes the instructions the
        substitutions made dead.
        """
        replacements = self._find_replacements(func)
        if not replacements:
            return func, False

        func = substitute_value_in_function(func, replacements)
        func, _ = prune_dead_definitions(func)

        # Sweeping the substituted instructions away can empty the block that
        # held them.  Bypass it here: the pass that owns block bypassing runs
        # earlier in the list, so a block emptied now would reach the VCode
        # builder.
        func, _ = bypass_empty_blocks(func)
        return func, True

    def _find_replacements(
        self,
        func: MenaiCFGFunction,
    ) -> dict[int, MenaiCFGValue]:
        """
        Return a map from a redundant value id to the value that replaces it.

        The map is built by a dominator-tree walk.  Each block is visited once,
        after the block that dominates it, so an expression already in the map
        at that point is available on every path to the block.
        """
        by_id = blocks_by_id(func)
        dom = compute_dominators(func)
        canonical = _canonical_const_ids(func)

        # The immediate dominator of a block is its dominator (other than
        # itself) with the largest dominator set: every other dominator of the
        # block dominates it, so it is the deepest one.  The entry block has no
        # immediate dominator.
        idom: dict[int, int] = {}
        for block_id in by_id:
            dominators = [d for d in dom[block_id] if d != block_id]
            if not dominators:
                continue

            idom[block_id] = max(dominators, key=lambda d: len(dom[d]))

        children: dict[int, list[int]] = {block_id: [] for block_id in by_id}
        for block_id, parent_id in idom.items():
            children[parent_id].append(block_id)

        replacements: dict[int, MenaiCFGValue] = {}

        # Iterative dominator-tree walk.  Each stack entry carries the block and
        # the available-expression map in scope on entry to it.  A child's map
        # is the parent's map extended by the parent's own definitions, so the
        # map is never mutated in place across siblings.

        # Where each expression is computed, so a merge that reaches across
        # blocks can be recognised and judged (see _is_mergeable_across_blocks).
        block_of: dict[int, int] = {}
        for block in func.blocks:
            for instr in block.instrs:
                result_id = result_id_in_instr(instr)
                if result_id is not None:
                    block_of[result_id] = block.id

        stack: list[tuple[int, dict[tuple, MenaiCFGValue]]] = [
            (func.entry().id, {})
        ]
        while stack:
            block_id, available = stack.pop()
            block = by_id[block_id]

            for instr in block.instrs:
                entry = _expression_key(instr, canonical)
                if entry is None:
                    continue

                key, result = entry
                existing = available.get(key)
                if existing is not None and (
                    block_of.get(existing.id) == block_id
                    or _is_mergeable_across_blocks(instr)
                ):
                    replacements[result.id] = existing

                elif existing is None:
                    # The first definition stays the anchor even when a later
                    # duplicate is not merged into it: it is the one that
                    # dominates the most, so it is the best target for any
                    # further duplicate the walk has not reached yet.
                    available[key] = result

            for child_id in children[block_id]:
                stack.append((child_id, dict(available)))

        return replacements
