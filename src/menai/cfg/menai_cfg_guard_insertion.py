"""
CFG pass: guard insertion.

Inserts MenaiCFGGuardInstr instructions where a type-specific operation
receives an operand whose type is not statically known.  The operational
opcodes in the C VM rely on guards having already verified types and omit
their own runtime type checks for performance.

This pass consumes the per-value type facts computed by the interprocedural
type analysis pass (stored on MenaiCFGFunction.type_facts).  It does not
compute facts itself.

Algorithm
---------
Guards are scoped by dominance: a guard inserted in a block suppresses
redundant guards in blocks it dominates (those with a single chain of
single-predecessor blocks from it), but not in sibling blocks reached via
alternative branches.

The incoming type knowledge of every block is computed to a fixed point
before any guard is inserted.  A single forward pass over the block list is
not sufficient: a loop header's back-edge predecessor depends on the header
itself, so its outgoing types are not yet known when the header is processed.
A single pass would then treat the back-edge as carrying no type and fall
back to the analysis facts, re-inserting a guard for a value that is in fact
typed on every path into the header.  The transfer is monotone (a guard
establishes its expected type regardless of the incoming type), so iterating
converges.

For each block, the incoming type knowledge is determined by its predecessors:

  - A block with exactly one predecessor inherits that predecessor's outgoing
    types (which include guards inserted there).  This is sound because the
    single predecessor is the only way to reach the block, so any guard in it
    must have executed.
  - A block with zero predecessors starts from the analysis facts.
  - A block with multiple predecessors starts from the intersection of all
    predecessors' outgoing types: a value is known to have type T at the join
    point only if every predecessor's outgoing types agree on T.  This is sound
    because regardless of which predecessor delivered control, the type was
    established.  Values not present in any predecessor's outgoing types fall
    back to the analysis facts.

Within a single block, guards still suppress redundant guards for later
instructions in that block.

Guards for a value used in several blocks are placed once, in the block that
dominates every use, whenever that block is itself one of the uses.  A value
read in a loop header and again in the loop's rotated test would otherwise
carry a guard in each, and the copy in the loop-continue block executes once
per iteration.  Placing the guard in the header covers the whole loop: the
header's guard is what the dominated blocks inherit.

The anchor must be a use block itself.  A guard raises when the value's type is
wrong, so moving it to a block that no use reaches would make a program raise
on a path that previously completed (ADR-0083).  Requiring the anchor to hold
one of the uses guarantees every path through it executes a guard that was
already there.

This placement covers guards an *instruction* demands.  A guard that a terminator
demands — a branch condition, an integer switch or an enum switch — is a use of
the value too, but it is not a `MenaiCFGBuiltinInstr`, so it is neither
considered when choosing an anchor nor counted when deciding whether a value is
used in more than one block.  Such a guard is still emitted where it is needed;
it is never shared or hoisted.

Extending placement to terminator uses is the obvious improvement here, and it
is worth nothing.  Outside a loop it changes no guard, since a second use would
already share one.  Inside one, the duplicated guard is not redundant: loop
rotation copies the header's test into a continue block that the back edge jumps
to directly, so that copy — not the header's guard — is what runs on every
iteration after the first.  If the guarded value is loop-carried the copy must
re-check it, because the back edge redefines the value; if the guard is genuinely
invariant, this pass has already hoisted it into the preamble, which the back
edge also skips.  The copy is made four passes after this one and is not in the
CFG yet, so there are never two use blocks for the anchor rule to find.  Measured
over the benchmark corpus, the extension changed no instruction in any case.

Type refinement through branch conditions: when a branch tests the result of a
type predicate (e.g. `integer?`), the true-edge successor inherits the refined
type of the predicate's argument.  This allows guards to be skipped when a
prior type predicate has already established the type at runtime.

The pass mutates the CFG in place — it inserts MenaiCFGGuardInstr instructions
into block.instrs lists and returns the same MenaiCFGFunction.
"""

from menai.bytecode.menai_type_signatures import BUILTIN_TYPE_SIGNATURES, TYPE_PREDICATES
from menai.cfg.menai_cfg_type_fact import ANY, BOTTOM, TypeFact, join
from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGInstr,
    MenaiCFGFunction,
    MenaiCFGGuardInstr,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGSwitchEnumTerm,
    MenaiCFGValue,
    predecessors_by_block,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    compute_dominators,
    replace_block_instrs,
    replace_blocks,
)

# A fixed-point safety valve.  A branch refinement can narrow a fact on one
# edge while a join widens it again, so a pathological CFG can cycle between
# two maps.  If the iteration does not settle, fall back to the analysis facts,
# which is conservative: every guard the refinement would have suppressed is
# emitted.  A hang in the compiler is never acceptable; extra guards are.
_MAX_TYPE_ITERATIONS = 100


class MenaiCFGGuardInsertion(MenaiCFGPerFunctionPass):
    """
    CFG optimization pass that inserts runtime type guards.

    See module docstring for the algorithm description.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """Insert guards where type-specific operations receive unknown-typed operands."""
        return self._insert_guards(func, context)

    def _insert_guards(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Insert guard instructions where type-specific builtins receive
        operands of unknown type.  See the module docstring for the
        dominance scoping rules.

        Returns the (possibly new) function and whether any guards were inserted.
        """
        types: dict[int, TypeFact] = dict(context.facts_for(func))

        func, delegated, hoisted = self._hoist_shared_guards(func, types)

        preds_by_block = predecessors_by_block(func)
        outgoing_types, branch_true_types, branch_false_types = self._compute_block_types(
            func, types, preds_by_block, delegated,
        )

        changed = hoisted
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            block_types = self._incoming_types(
                func, block, preds_by_block, outgoing_types, branch_true_types, branch_false_types, types,
            )
            present = self._existing_guards(block) | delegated.get(block.id, set())
            new_instrs: list[MenaiCFGInstr] = []
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGBuiltinInstr):
                    self._guard_builtin_args(instr, block_types, new_instrs, present)

                new_instrs.append(instr)

            self._guard_branch(block, block_types, new_instrs, present)
            self._guard_switch(block, block_types, new_instrs, present)
            self._guard_switch_enum(block, block_types, new_instrs, present)

            if len(new_instrs) != len(block.instrs):
                block = replace_block_instrs(block, tuple(new_instrs))
                changed = True

            new_blocks.append(block)

        if changed:
            func = replace_blocks(func, tuple(new_blocks))

        return func, changed

    def _hoist_shared_guards(
        self,
        func: MenaiCFGFunction,
        types: dict[int, TypeFact],
    ) -> tuple[MenaiCFGFunction, dict[int, set[tuple[int, str]]], bool]:
        """
        Delegate repeated guards to the block that dominates all their uses.

        A value guarded in two blocks is guarded twice, and if one of them is a
        loop's rotated test the second guard executes once per iteration.  When
        one of the using blocks dominates every other using block, a guard there
        executes on every path that reaches any use, so the others can be
        delegated to it.

        A delegation is recorded rather than emitted: the block treats the pair
        as already guarded, exactly as it would treat a guard physically present
        in it.  Any guard already emitted for the pair outside the anchor is
        removed, and the insertion pass supplies the anchor's own guard, which
        it places before the anchor's first use as it does for every other
        guard.

        Returns the (possibly new) function, the per-block delegated pairs, and
        whether any guard was removed.
        """
        uses = self._guardable_uses(func, types)
        if not uses:
            return func, {}, False

        dom = compute_dominators(func)
        delegated: dict[int, set[tuple[int, str]]] = {}
        for pair, block_ids in uses.items():
            anchor = self._guard_anchor(block_ids, dom)
            if anchor is None:
                continue

            for block_id in block_ids:
                if block_id != anchor:
                    delegated.setdefault(block_id, set()).add(pair)

        if not delegated:
            return func, {}, False

        new_blocks: list[MenaiCFGBlock] = []
        changed = False
        for block in func.blocks:
            pairs = delegated.get(block.id)
            if not pairs:
                new_blocks.append(block)
                continue

            kept = tuple(
                instr for instr in block.instrs
                if not (
                    isinstance(instr, MenaiCFGGuardInstr)
                    and (instr.value.id, instr.expected_type) in pairs
                )
            )
            if len(kept) != len(block.instrs):
                block = replace_block_instrs(block, kept)
                changed = True

            new_blocks.append(block)

        if not changed:
            return func, delegated, False

        return replace_blocks(func, tuple(new_blocks)), delegated, True

    def _guardable_uses(
        self,
        func: MenaiCFGFunction,
        types: dict[int, TypeFact],
    ) -> dict[tuple[int, str], set[int]]:
        """
        Map each guardable (value id, expected type) pair to the blocks using it.

        A pair the analysis already proves needs no guard, so it is not a use
        for placement purposes.
        """
        uses: dict[tuple[int, str], set[int]] = {}
        for block in func.blocks:
            for instr in block.instrs:
                if not isinstance(instr, MenaiCFGBuiltinInstr):
                    continue

                for arg, expected in self._required_operand_types(instr):
                    fact = types.get(arg.id, BOTTOM)
                    if fact.kind == expected:
                        continue

                    uses.setdefault((arg.id, expected), set()).add(block.id)

        return uses

    @staticmethod
    def _guard_anchor(
        block_ids: set[int],
        dom: dict[int, set[int]],
    ) -> int | None:
        """
        Return the using block that dominates every other using block, or None.

        A lone use needs no delegation.  `dom[b]` is the set of blocks that
        dominate `b`, so `candidate` dominates `other` when it is a member of
        `dom[other]`.
        """
        if len(block_ids) < 2:
            return None

        for candidate in sorted(block_ids):
            if all(candidate in dom[other] for other in block_ids if other != candidate):
                return candidate

        return None

    def _compute_block_types(
        self,
        func: MenaiCFGFunction,
        types: dict[int, TypeFact],
        preds_by_block: dict[int, list[MenaiCFGBlock]],
        delegated: dict[int, set[tuple[int, str]]],
    ) -> tuple[
        dict[int, dict[int, TypeFact]],
        dict[int, dict[int, TypeFact]],
        dict[int, dict[int, TypeFact]],
    ]:
        """
        Compute each block's outgoing known types by iterating to a fixed
        point.

        A single forward pass over the block list is not enough: a loop
        header's back-edge predecessor may appear later in the list (and in
        any case depends on the header itself), so its outgoing types are not
        yet known when the header is processed.  The header's meet would then
        treat the back-edge as carrying no type and fall back to the analysis
        facts, re-inserting a guard for a value that is in fact typed on every
        path into the header.

        Iterating to a fixed point resolves the cycle: the transfer is
        monotone (a guard establishes its expected type regardless of the
        incoming type), so the outgoing types only grow, and the loop
        terminates once no block's outgoing types change.

        Guards are not materialised here; the transfer is simulated with a
        scratch instruction list so only the resulting types are kept.  The
        final types are used by _insert_guards to insert the guards.

        Returns (outgoing_types, branch_true_types, branch_false_types).
        """
        outgoing_types: dict[int, dict[int, TypeFact]] = {
            block.id: dict(types) for block in func.blocks
        }
        branch_true_types: dict[int, dict[int, TypeFact]] = {}
        branch_false_types: dict[int, dict[int, TypeFact]] = {}

        for _ in range(_MAX_TYPE_ITERATIONS):
            new_outgoing: dict[int, dict[int, TypeFact]] = {}
            new_branch_true: dict[int, dict[int, TypeFact]] = {}
            new_branch_false: dict[int, dict[int, TypeFact]] = {}

            for block in func.blocks:
                block_types = self._incoming_types(
                    func, block, preds_by_block, outgoing_types, branch_true_types,
                    branch_false_types, types,
                )
                self._apply_transfer(block, block_types, delegated)
                new_outgoing[block.id] = block_types
                self._refine_branch_types(
                    block, block_types, new_branch_true, new_branch_false,
                )

            if (
                new_outgoing == outgoing_types
                and new_branch_true == branch_true_types
                and new_branch_false == branch_false_types
            ):
                return outgoing_types, branch_true_types, branch_false_types

            outgoing_types = new_outgoing
            branch_true_types = new_branch_true
            branch_false_types = new_branch_false

        # The refinement did not settle.  Fall back to the analysis facts and
        # no branch refinements: every guard is emitted, which is conservative
        # and keeps compilation terminating.
        baseline = {block.id: dict(types) for block in func.blocks}
        return baseline, {}, {}

    def _incoming_types(
        self,
        func: MenaiCFGFunction,
        block: MenaiCFGBlock,
        preds_by_block: dict[int, list[MenaiCFGBlock]],
        outgoing_types: dict[int, dict[int, TypeFact]],
        branch_true_types: dict[int, dict[int, TypeFact]],
        branch_false_types: dict[int, dict[int, TypeFact]],
        types: dict[int, TypeFact],
    ) -> dict[int, TypeFact]:
        """
        Compute the known types at the entry of a block from its
        predecessors' outgoing types.  See the module docstring for the
        dominance scoping rules.

        The entry block is special: its parameters' types are whatever the
        analysis proved, never something inferred from a back-edge.  A
        self-recursive function's entry block has the loop back-edge as a
        predecessor, but the first invocation arrives from outside with an
        unconstrained argument, so the back-edge's outgoing types must not be
        propagated back to the entry.
        """
        if block.id == func.entry().id:
            return dict(types)

        preds = preds_by_block[block.id]
        if len(preds) == 1:
            pred = preds[0]
            term = pred.terminator
            if (
                pred.id in branch_true_types
                and isinstance(term, MenaiCFGBranchTerm)
                and block.id == term.true_block
            ):
                return dict(branch_true_types[pred.id])

            if (
                pred.id in branch_false_types
                and isinstance(term, MenaiCFGBranchTerm)
                and block.id == term.false_block
            ):
                return dict(branch_false_types[pred.id])

            return dict(outgoing_types.get(pred.id, types))

        if len(preds) > 1:
            return self._meet_outgoing_types(preds, outgoing_types, types)

        return dict(types)

    def _apply_transfer(
        self,
        block: MenaiCFGBlock,
        block_types: dict[int, TypeFact],
        delegated: dict[int, set[tuple[int, str]]],
    ) -> None:
        """
        Simulate the guards a block would receive, updating `block_types` in
        place to the block's outgoing types.

        The guard helpers append to a scratch instruction list that is
        discarded: only their effect on `block_types` is wanted here.  A
        delegated pair counts as guarded, so the simulation matches what
        insertion will emit.
        """
        present = self._existing_guards(block) | delegated.get(block.id, set())
        scratch: list[MenaiCFGInstr] = []
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGBuiltinInstr):
                self._guard_builtin_args(instr, block_types, scratch, present)

        self._guard_branch(block, block_types, scratch, present)
        self._guard_switch(block, block_types, scratch, present)
        self._guard_switch_enum(block, block_types, scratch, present)

    @staticmethod
    def _existing_guards(
        block: MenaiCFGBlock,
    ) -> set[tuple[int, str]]:
        """
        Return the (value id, expected type) pairs of guards already in a block.

        A guard asserts its operand has the guard's expected type.  Keying by
        the pair, rather than by value id alone, is what makes the pass
        idempotent: a value that flows into builtins with different expected
        types legitimately carries one guard per type, and each is suppressed
        independently on a re-run.
        """
        present: set[tuple[int, str]] = set()
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGGuardInstr):
                present.add((instr.value.id, instr.expected_type))

        return present

    @staticmethod
    def _meet_outgoing_types(
        preds: list[MenaiCFGBlock],
        outgoing_types: dict[int, dict[int, TypeFact]],
        types: dict[int, TypeFact],
    ) -> dict[int, TypeFact]:
        """
        Compute the incoming type knowledge at a join point (block with
        multiple predecessors) by joining all predecessors' outgoing facts.

        A value is known to have type T at the join point only if the joined
        fact is exactly T.  A union, ANY, or a missing predecessor fact means
        the value is not proven to have a single type there, so a guard is
        inserted.  A value absent from a predecessor's outgoing map is read
        from the analysis facts, which is the pass's baseline knowledge.
        """
        result: dict[int, TypeFact] = {}

        all_ids: set[int] = set()
        for pred in preds:
            all_ids.update(outgoing_types.get(pred.id, {}).keys())

        for val_id in all_ids:
            fact: TypeFact | None = None
            for pred in preds:
                pred_fact = outgoing_types.get(pred.id, {}).get(val_id)
                if pred_fact is None:
                    pred_fact = types.get(val_id, BOTTOM)

                if pred_fact.is_bottom():
                    pred_fact = ANY

                fact = pred_fact if fact is None else join(fact, pred_fact)

            result[val_id] = fact if fact is not None else types.get(val_id, BOTTOM)

        for val_id, fact_type in types.items():
            if val_id not in result:
                result[val_id] = fact_type

        return result

    @staticmethod
    def _required_operand_types(
        instr: MenaiCFGBuiltinInstr,
    ) -> list[tuple[MenaiCFGValue, str]]:
        """
        Return the (operand, expected type) pairs a builtin's signature checks.

        Only positions whose declared type is specific are returned: `any` and
        an undeclared position demand nothing of the operand.  This is the one
        place that decides which operand positions are guardable, so guard
        placement and guard insertion cannot disagree about them.
        """
        sig = BUILTIN_TYPE_SIGNATURES.get(instr.op)
        if sig is None:
            return []

        arg_types, _ = sig
        result: list[tuple[MenaiCFGValue, str]] = []
        for i, arg in enumerate(instr.args):
            if i >= len(arg_types):
                break

            expected = arg_types[i]
            if expected is None or expected == 'any':
                continue

            result.append((arg, expected))

        return result

    def _guard_builtin_args(
        self,
        instr: MenaiCFGBuiltinInstr,
        types: dict[int, TypeFact],
        new_instrs: list[MenaiCFGInstr],
        present: set[tuple[int, str]],
    ) -> None:
        """
        Check the arguments of a builtin call and insert guards for any
        argument whose type is unknown but whose expected type is specific.

        Appends guard instructions to new_instrs as needed and updates the
        types dict so that later uses see the guarded type.  A guard whose
        (value id, expected type) pair is already present in the block is not
        inserted again, which is what makes the pass idempotent.
        """
        for arg, expected in self._required_operand_types(instr):
            known = types.get(arg.id, BOTTOM)
            if known.kind == expected:
                continue

            if (arg.id, expected) in present:
                types[arg.id] = TypeFact(kind=expected)
                continue

            new_instrs.append(MenaiCFGGuardInstr(
                value=arg,
                expected_type=expected,
            ))
            types[arg.id] = TypeFact(kind=expected)
            present.add((arg.id, expected))

    @staticmethod
    def _guard_branch(
        block: MenaiCFGBlock,
        types: dict[int, TypeFact],
        new_instrs: list[MenaiCFGInstr],
        present: set[tuple[int, str]],
    ) -> None:
        """
        Insert a boolean guard on a branch terminator's condition if its
        type is not statically known to be boolean.

        Appends a guard to new_instrs if needed and updates the types dict.
        """
        term = block.terminator
        if not isinstance(term, MenaiCFGBranchTerm):
            return

        cond_fact = types.get(term.cond.id, BOTTOM)
        if cond_fact.kind == 'boolean':
            return

        if (term.cond.id, 'boolean') in present:
            types[term.cond.id] = TypeFact(kind='boolean')
            return

        new_instrs.append(MenaiCFGGuardInstr(
            value=term.cond,
            expected_type='boolean',
        ))
        types[term.cond.id] = TypeFact(kind='boolean')
        present.add((term.cond.id, 'boolean'))

    @staticmethod
    def _guard_switch(
        block: MenaiCFGBlock,
        types: dict[int, TypeFact],
        new_instrs: list[MenaiCFGInstr],
        present: set[tuple[int, str]],
    ) -> None:
        """
        Insert an integer guard on a switch terminator's scrutinee if its
        type is not statically known to be integer.

        Appends a guard to new_instrs if needed and updates the types dict.
        """
        term = block.terminator
        if not isinstance(term, MenaiCFGSwitchIntegerTerm):
            return

        val_fact = types.get(term.value.id, BOTTOM)
        if val_fact.kind == 'integer':
            return

        if (term.value.id, 'integer') in present:
            types[term.value.id] = TypeFact(kind='integer')
            return

        new_instrs.append(MenaiCFGGuardInstr(
            value=term.value,
            expected_type='integer',
        ))
        types[term.value.id] = TypeFact(kind='integer')
        present.add((term.value.id, 'integer'))

    @staticmethod
    def _guard_switch_enum(
        block: MenaiCFGBlock,
        types: dict[int, TypeFact],
        new_instrs: list[MenaiCFGInstr],
        present: set[tuple[int, str]],
    ) -> None:
        """
        Insert an enum guard on an enum switch terminator's scrutinee if its
        type is not statically known to be enum.

        Appends a guard to new_instrs if needed and updates the types dict.
        """
        term = block.terminator
        if not isinstance(term, MenaiCFGSwitchEnumTerm):
            return

        val_fact = types.get(term.value.id, BOTTOM)
        if val_fact.kind == 'enum':
            return

        if (term.value.id, 'enum') in present:
            types[term.value.id] = TypeFact(kind='enum')
            return

        new_instrs.append(MenaiCFGGuardInstr(
            value=term.value,
            expected_type='enum',
        ))
        types[term.value.id] = TypeFact(kind='enum')
        present.add((term.value.id, 'enum'))

    def _refine_branch_types(
        self,
        block: MenaiCFGBlock,
        types: dict[int, TypeFact],
        branch_true_types: dict[int, dict[int, TypeFact]],
        branch_false_types: dict[int, dict[int, TypeFact]],
    ) -> None:
        """
        If the block's terminator is a branch whose condition is the result
        of a type-predicate builtin, record the refined fact for both edges.

        The true-edge successor inherits the predicate's argument type.  The
        false edge removes it.  Both are sound because the branch condition
        executes: on the true path the test proved the type, and on the false
        path it disproved it, which narrows a union such as `none | integer`.
        """
        term = block.terminator
        if not isinstance(term, MenaiCFGBranchTerm):
            return

        refinement = self._branch_type_refinement(block, term)
        if refinement is None:
            return

        val_id, refined_type = refinement
        fact = types.get(val_id, BOTTOM)
        true_types = dict(types)
        true_types[val_id] = fact.with_kind(refined_type)
        branch_true_types[block.id] = true_types
        false_types = dict(types)
        false_types[val_id] = fact.without_kind(refined_type)
        branch_false_types[block.id] = false_types

    @staticmethod
    def _branch_type_refinement(
        block: MenaiCFGBlock,
        term: MenaiCFGBranchTerm,
    ) -> tuple[int, str] | None:
        """
        Check whether a branch condition is the result of a type-predicate
        builtin call in the same block.  If so, return (arg_value_id, type_name)
        for the predicate's argument.  Otherwise return None.
        """
        for instr in block.instrs:
            if (
                isinstance(instr, MenaiCFGBuiltinInstr)
                and instr.result.id == term.cond.id
                and instr.op in TYPE_PREDICATES
                and len(instr.args) == 1
            ):
                return instr.args[0].id, TYPE_PREDICATES[instr.op]

        return None
