"""
CFG pass: loop-invariant code motion (LICM).

When a function contains a SelfLoopTerm (a tail-recursive loop), instructions
whose operands are all loop-invariant are hoisted into a preamble block that
executes once on function entry.  Every SelfLoopTerm's target is set to the
loop-entry block (the original entry minus the hoisted instructions), so the
self-loop skips the preamble on every iteration after the first.  A loop may
have more than one back-edge (both arms of a branch tail-calling the enclosing
function); all of them are retargeted.

Multiple loops per function
---------------------------
A function may contain more than one loop.  This happens when the IR inliner
splices a letrec-to-loop body (an inner loop) into a function that is itself
a loop, producing a loop nested inside another loop; it also happens for
sequential loops.  Self-loops are grouped by the header they target, and each
group is a distinct loop.  Every loop is optimised independently, innermost
first: hoisting out of an inner loop only moves instructions into its own
pre-header, which lies inside the enclosing loop, so it cannot invalidate the
region an enclosing loop's analysis was derived from.  Processing the
innermost loop first means a value that is invariant for both an inner and an
enclosing loop is first hoisted to the inner pre-header and then, on a later
fixed-point iteration, hoisted further out to the enclosing pre-header.

Loop region
-----------
The blocks that make up a loop are the header plus every block that can reach
one of the loop's back-edge blocks without passing through the header, walking
predecessors.  The back-edge blocks are exactly the blocks terminated by the
loop's SelfLoopTerms, so no dominator computation is needed.

This is deliberately not a forward reachability walk from the header, and not
a "blocks dominated by the header" set.  Both over-include.  For a loop
nested inside another, the inner header is reachable from the outer loop's
later blocks (via the outer back-edge and the next outer iteration), so a
forward walk would pull the whole enclosing loop into the inner region.  And a
loop that sits at the top of a function (e.g. an inlined `skip-ws` loop) has
its header on the path from the entry to everything after it, so the header
dominates the rest of the function even though that code is not in the loop.
The back-edge walk stops at the header, so it reaches neither an enclosing
loop nor the code that follows the loop.

Menai is pure (no side effects, no mutation), so hoisting cannot change the
*result* an instruction computes: there are no side effects, memory aliasing,
or ordering hazards to check.  Purity does not, however, make hoisting safe in
general, because an instruction can also *raise*.

A raise is observable — the language has no handlers, so a raise terminates
the program — and hoisting moves an instruction to the preamble, which runs
once before the first iteration.  Hoisting a raising instruction out of a
block that does not execute on every path reaching the preamble would make it
execute on a path that previously skipped it, which can make a program raise
where it previously completed.

A raising instruction is therefore hoisted only out of a block that dominates
the hoist target (ADR-0083), and the reason is stronger than the raise itself.
Two facts follow from that one condition.  The instruction already executes on
every path that executes the preamble, so hoisting cannot introduce a raise.
And the block it came from still executes on every path that executes the
preamble, so the instruction's result is read wherever its reader runs.

The second fact is what makes a hoisted *value* safe, and it is why dominance of
the back edges is not the condition.  Back-edge dominance says every iteration
reaches the block, which leaves the zero-trip path uncovered: the preamble runs,
the loop body never does, and a value hoisted out of the body is computed on a
path whose reader never runs — or, with the reader's guard left behind, read
without its check.  An instruction that cannot raise is hoisted whenever it is
loop-invariant and its block dominates the hoist target.

Loop-invariant values
---------------------
An SSA value is loop-invariant if it is defined by an instruction whose
operands are all loop-invariant.  The base cases are:

  - Constants (MenaiCFGConstInstr) — always invariant.
  - Free vars (MenaiCFGFreeVarInstr) — always invariant (captures don't change).
  - Params (MenaiCFGParamInstr) — invariant when the param is not reassigned
    by the self-loop: either its index is beyond the length of
    SelfLoopTerm.args, or every back-edge passes the param itself.

Block splitting
---------------
When at least one instruction is hoisted, the hoisting target depends on
whether the loop header is the entry block:

  - Function-level loop (header is the entry block): the entry block is split
    into a preamble and a new loop-entry block.
      - Preamble: ParamInstr/FreeVarInstr definitions, then hoisted
        instructions in dependency order, terminated by a JumpTerm to the
        loop-entry block.
      - Loop-entry: remaining instructions (non-hoisted), with the original
        terminator.
    Each SelfLoopTerm's target is set to the loop-entry block.  The VCode
    builder emits the self-loop jump targeting that block's own label, so the
    back-edge resolves to the loop-entry rather than the preamble.

  - MenaiIRLoop (header is a distinct loop-entry block): the header already
    has a pre-header that dominates it and the back-edge already skips it, so
    the hoisted instructions are appended to that pre-header and the
    SelfLoopTerms' targets are left unchanged.  Splitting the entry block in
    this case would orphan the header's phi nodes.

Hoisting from non-entry blocks
------------------------------
Loop-invariant instructions in non-entry blocks (e.g. inside a conditional
branch within the loop body) are also hoisted into the preamble.  They are
removed from their original block and appended to the preamble in the order
they are discovered.

Dependency ordering
-------------------
Hoisted instructions are appended to the preamble in the order they are
encountered during a forward walk of all blocks.  Because SSA values are
single-assignment and an instruction's operands must be defined before it,
a forward walk naturally places producers before consumers.  When an
instruction in block B depends on a value defined in block A (where A
precedes B in the block list), the producer is hoisted first.

The pass returns a new MenaiCFGFunction; it does not mutate its input.  It
moves instructions between block.instrs lists and may create a new block.
"""

from dataclasses import replace

from menai.bytecode.menai_type_signatures import BUILTIN_TYPE_SIGNATURES
from menai.menai_builtin_registry import MenaiBuiltinRegistry
from menai.cfg.menai_cfg_type_fact import BOTTOM, TypeFact
from menai.cfg.menai_cfg import (
    MenaiCFGApplyInstr,
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGConstInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGFunction,
    MenaiCFGInstr,
    MenaiCFGJumpTerm,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGParamInstr,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGSelfLoopTerm,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGSwitchEnumTerm,
    MenaiCFGValue,
    blocks_by_id,
    predecessors,
    value_ids_in_instr,
)
from menai.cfg.menai_cfg_optimization_pass import (
    PURE_VALUE_INSTR_TYPES,
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    bypass_empty_blocks,
    compute_dominators,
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
    MenaiString,
    MenaiStruct,
    MenaiStructType,
    MenaiSymbol,
    MenaiVector,
)

_VALUE_TYPE_MAP = {
    MenaiNone: 'none',
    MenaiBoolean: 'boolean',
    MenaiInteger: 'integer',
    MenaiFloat: 'float',
    MenaiString: 'string',
    MenaiSymbol: 'symbol',
    MenaiList: 'list',
    MenaiDict: 'dict',
    MenaiSet: 'set',
    MenaiVector: 'vector',
    MenaiFunction: 'function',
    MenaiBytes: 'bytes',
    MenaiStruct: 'struct',
    MenaiStructType: 'structtype',
}


def _value_type(value: object) -> str | None:
    """Return the Menai type name for a MenaiValue instance, or None."""
    for cls, name in _VALUE_TYPE_MAP.items():
        if isinstance(value, cls):
            return name

    return None


class MenaiCFGLICM(MenaiCFGPerFunctionPass):
    """
    CFG optimization pass that hoists loop-invariant instructions out of
    self-loops into a preamble block.

    See module docstring for the algorithm description.
    """

    def _optimize_function(
        self, func: MenaiCFGFunction, context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Hoist loop-invariant instructions from every loop in the function.

        A function may contain more than one loop (nested or sequential), so
        each loop is optimised independently.  Loops are processed innermost
        first so that hoisting out of an inner loop (which only moves
        instructions into its own pre-header, inside the enclosing loop)
        cannot invalidate the region an enclosing loop's analysis was derived
        from.
        """
        changed = False
        types = context.facts_for(func)
        for loop in self._find_loops(func):
            func, loop_changed = self._optimize_loop(func, loop, types)
            if loop_changed:
                changed = True

        if not changed:
            return func, False

        # Hoisting empties the block it took an instruction from, and a loop body
        # block whose only content was invariant is left a pure indirection.
        # `bypass_empty_blocks` declines a block a back edge names, which is what
        # makes it safe to call after the split.
        func, _ = bypass_empty_blocks(func)

        return func, changed

    def _optimize_loop(
        self,
        func: MenaiCFGFunction,
        self_loops: list[MenaiCFGSelfLoopTerm],
        types: dict[int, TypeFact],
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Hoist loop-invariant instructions from a single loop into a preamble.

        `self_loops` are the loop's back-edges: all the SelfLoopTerms that
        share one header.  The header, region, and pre-header are re-derived
        from the current CFG, so this is safe to call after other loops in the
        same function have been optimised.
        """
        entry = func.entry()
        header = self._self_loop_header(func, self_loops[0])

        # When the loop header is not the entry block (a MenaiIRLoop lowered to
        # a distinct loop-entry block), the header already has a pre-header that
        # dominates it and the back-edge already skips it.  Hoisting goes into
        # that pre-header and the self-loop target is left unchanged.  Splitting
        # the entry block in this case would orphan the header's phi nodes.
        #
        # When no such block exists, the loop cannot be hoisted out of: the
        # preamble is the only place an invariant instruction may go, and there
        # is no block that dominates the header to put it in.
        pre_header: MenaiCFGBlock | None = None
        if header is not entry:
            pre_header = self._pre_header(func, header, self_loops)
            if pre_header is None:
                return func, False

        param_ids = self._param_ids_by_index(entry)
        unchanged_param_ids = self._unchanged_param_ids(self_loops, param_ids)

        # Build a map from SSA value id to defining instruction for type lookup.
        def_map = self._build_def_map(func)

        # Compute the set of loop-invariant SSA value ids.
        invariant_ids = self._compute_invariant_values(
            func, unchanged_param_ids,
        )

        # Only instructions inside the loop may be hoisted.  The region is the
        # header plus the blocks that reach a back-edge without passing through
        # the header; a pre-header, an enclosing-loop block, or code after the
        # loop is excluded, so an instruction is never moved across a use or
        # out of a loop it is not invariant for.
        loop_block_ids = self._loop_region(func, header, self_loops)

        # The block each hoisted instruction will be moved into.  For a
        # MenaiIRLoop that is the pre-header; for a function-level loop the
        # entry block is split, so the target is the entry block itself (the
        # hoisted instructions go into the new preamble, which is that block).
        hoist_target_id = pre_header.id if pre_header is not None else entry.id

        # Dominators of the whole function, and the block that defines each SSA
        # value.  An instruction may be hoisted only to a point its operand's
        # defining block dominates.
        dom = compute_dominators(func)
        def_block_ids = self._defining_block_ids(func)

        # The reads that may enter the preamble because the exit test reads
        # their result.
        admitted_reads = self._admitted_by_the_exit_test(
            func, header, invariant_ids, dom, def_block_ids,
            hoist_target_id, def_map,
        )

        # Collect hoistable instructions from blocks inside the loop.
        preamble_instrs: list[MenaiCFGInstr] = []

        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            if block.id not in loop_block_ids:
                new_blocks.append(block)
                continue

            remaining: list[MenaiCFGInstr] = []
            for instr in block.instrs:
                if self._is_hoistable(
                    instr, invariant_ids, block.id, hoist_target_id, dom,
                    def_block_ids, admitted_reads, types,
                ):
                    preamble_instrs.append(instr)

                else:
                    remaining.append(instr)

            new_blocks.append(replace(block, instrs=tuple(remaining)))

        if not preamble_instrs:
            return func, False

        if pre_header is not None:
            # MenaiIRLoop case: append the hoisted instructions to the
            # pre-header, before its terminator.  The self-loop already targets
            # the header, which the pre-header dominates, so the hoisted
            # instructions run once and the back-edge skips them.
            new_blocks = [
                replace(b, instrs=b.instrs + tuple(preamble_instrs))
                if b.id == pre_header.id
                else b
                for b in new_blocks
            ]

            # A back edge names the header, so the header must not be left with
            # nothing but its terminator.  Empty-block bypass declines any block
            # a back edge names — `bypass_empty_blocks` guards this at every
            # pipeline position, not only before rotation — so the block would
            # survive and the loop would be entered through a block that exists
            # only to jump (ADR-0071).  Nothing may be left behind to fill it
            # either: an instruction kept there would read a value the hoist has
            # moved into the pre-header, and an instruction kept there would follow a
            # reader that now precedes it.  So the hoist is declined instead,
            # which forgoes an optimisation in this one shape and changes no
            # result.
            header_after = next(b for b in new_blocks if b.id == header.id)
            if header.instrs and not header_after.instrs:
                return func, False

            return replace(func, blocks=tuple(new_blocks)), True

        # Function-level self-loop: the header is the entry block, so split it
        # into a preamble (param/free-var definitions plus hoisted instructions)
        # and a new loop-entry block that the self-loop targets.
        # The entry block in `new_blocks` already has the hoisted instructions
        # removed; use it as the source for the split.
        entry = next(b for b in new_blocks if b.id == entry.id)
        def_instrs: list[MenaiCFGInstr] = [
            instr for instr in entry.instrs
            if isinstance(instr, (MenaiCFGParamInstr, MenaiCFGFreeVarInstr))
        ]

        loop_instrs: list[MenaiCFGInstr] = [
            instr for instr in entry.instrs
            if not isinstance(instr, (MenaiCFGParamInstr, MenaiCFGFreeVarInstr))
        ]

        # The split is declined when hoisting has left the entry block with
        # nothing but its terminator, for the reason given in the pre-header
        # case above: the loop entry is named by a back edge, so it may not be
        # empty, and an instruction cannot be left behind to fill it.  Keeping
        # one would put an instruction after a reader hoisted into the preamble,
        # where that reader no longer has it.
        if not loop_instrs:
            return func, False

        # Preamble: param/free-var definitions, then hoisted instructions.
        loop_entry_id = self._next_block_id(func)
        new_entry = replace(
            entry,
            instrs=tuple(def_instrs + preamble_instrs),
            terminator=MenaiCFGJumpTerm(target=loop_entry_id),
        )
        loop_entry = MenaiCFGBlock(
            id=loop_entry_id,
            label="loop_entry",
            instrs=tuple(loop_instrs),
            terminator=entry.terminator,
        )

        # Retarget this loop's self-loops to the new loop-entry block.  Other
        # loops' self-loops are left alone: a function may contain more than
        # one loop, and only this loop's back-edges should skip this preamble.
        self_loop_block_ids = self._self_loop_block_ids(func, self_loops)

        def _retarget(b: MenaiCFGBlock) -> MenaiCFGBlock:
            if b.id not in self_loop_block_ids:
                return b

            term = b.terminator
            assert isinstance(term, MenaiCFGSelfLoopTerm)
            return replace(
                b,
                terminator=MenaiCFGSelfLoopTerm(
                    args=term.args,
                    param_vals=term.param_vals,
                    target=loop_entry.id,
                    rotated=term.rotated,
                ),
            )

        rebuilt = [_retarget(b) for b in new_blocks]
        rebuilt = [
            new_entry if b.id == entry.id else b for b in rebuilt
        ]

        # The entry block's outgoing edges moved to loop_entry (it inherited
        # the original terminator), so a successor block's phi that named the
        # entry block as an incoming predecessor must now name loop_entry.
        # The VCode builder emits a phi-elimination move in a predecessor block
        # only when the phi's incoming predecessor is that block; a stale
        # reference would drop the move and leave the phi's register
        # uninitialised.
        successor_ids = set(self._successor_ids(loop_entry))
        rebuilt = [
            self._retarget_phi_incoming(b, entry.id, loop_entry.id)
            if b.id in successor_ids
            else b
            for b in rebuilt
        ]

        rebuilt.append(loop_entry)

        return replace(func, blocks=tuple(rebuilt)), True

    def _compute_invariant_values(
        self,
        func: MenaiCFGFunction,
        unchanged_param_ids: set[int],
    ) -> set[int]:
        """
        Compute the set of SSA value ids that are loop-invariant.

        An SSA value is loop-invariant if its defining instruction's operands
        are all loop-invariant.  Base cases:
          - Constants, globals, free vars — always invariant.
          - Params not reassigned by the self-loop — invariant.

        Iterates to a fixed point: a value produced by a hoistable
        instruction becomes invariant once all its operands are invariant,
        which may in turn make downstream instructions invariant.
        """
        invariant: set[int] = set()

        # Seed: base-case invariant values.
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGConstInstr):
                    invariant.add(instr.result.id)

                elif isinstance(instr, MenaiCFGFreeVarInstr):
                    invariant.add(instr.result.id)

                elif isinstance(instr, MenaiCFGParamInstr):
                    if instr.result.id in unchanged_param_ids:
                        invariant.add(instr.result.id)

        # Iterate to fixed point: propagate invariance through hoistable
        # instructions.  A hoistable instruction is invariant when all its
        # input value ids are in the invariant set.
        while True:
            changed = False
            for block in func.blocks:
                for instr in block.instrs:
                    if not isinstance(instr, PURE_VALUE_INSTR_TYPES):
                        continue

                    result = getattr(instr, 'result', None)
                    if result is None or result.id in invariant:
                        continue

                    operand_ids = value_ids_in_instr(instr)
                    if all(oid in invariant for oid in operand_ids):
                        invariant.add(result.id)
                        changed = True

            if not changed:
                break

        return invariant

    def _is_hoistable(
        self,
        instr: MenaiCFGInstr,
        invariant_ids: set[int],
        block_id: int,
        hoist_target_id: int,
        dom: dict[int, set[int]],
        def_block_ids: dict[int, int],
        admitted_reads: set[int],
        types: dict[int, TypeFact],
    ) -> bool:
        """
        Return True if an instruction should be hoisted into the preamble.

        A hoistable instruction type whose result is loop-invariant is
        hoisted.

        An instruction that can raise is hoisted only out of a block that
        dominates the hoist target, so that it executes on every path that
        reaches the preamble and on no path that does not.  Two things are then
        true and neither is a coincidence: the instruction already runs whenever
        the preamble runs, so hoisting cannot make it fire where it did not; and
        the block it came from still executes whenever the preamble does, so the
        instruction's result is read where it is now computed.  A typed operand
        whose type is not established at the target is the case that matters: the
        opcode checks it, so hoisting the read raises where the other path
        previously completed.

        Dominance of the *back edges* is not the condition.  It says every
        iteration reaches the block, which leaves the zero-trip path — the one
        that executes the preamble and no iteration at all — uncovered
        (ADR-0083).
        """
        if not isinstance(instr, PURE_VALUE_INSTR_TYPES):
            return False

        if (
            self._instruction_may_raise(instr, types)
            and not self._executes_where_read(
                instr, block_id, hoist_target_id, dom, admitted_reads,
            )
        ):
            return False

        result = getattr(instr, 'result', None)
        if result is None:
            return False

        if result.id not in invariant_ids:
            return False

        # Every operand must already be available where the instruction would
        # run, which is the hoist target.  Invariance says the value does not
        # change across iterations; it does not say the value exists yet at the
        # top of the loop.  An operand defined inside the loop — even by
        # another hoisted instruction — is not in a block that dominates the
        # target, so the instruction stays where it is rather than reading a
        # register nothing has written.
        for operand_id in value_ids_in_instr(instr):
            def_block_id = def_block_ids.get(operand_id)
            if def_block_id is None or def_block_id not in dom[hoist_target_id]:
                return False

        return True

    def _executes_where_read(
        self,
        instr: MenaiCFGInstr,
        block_id: int,
        hoist_target_id: int,
        dom: dict[int, set[int]],
        admitted_reads: set[int],
    ) -> bool:
        """
        Return True if hoisting `instr` cannot make it run on a path that does
        not read it.

        Dominating the hoist target is the general case: every path that runs the
        preamble already runs the block, so the instruction already executed
        wherever it will now execute and its result is read on that same path.

        The second case is a read whose result feeds the loop header's exit test.
        That test runs on the zero-trip path as well as on every iteration, so the
        result is read wherever the preamble runs.  The read may only go if the
        operand on which it depends is admitted too, which `admitted_reads`
        has already settled.
        """
        if block_id in dom[hoist_target_id]:
            return True

        result = getattr(instr, 'result', None)
        return result is not None and result.id in admitted_reads

    def _admitted_by_the_exit_test(
        self,
        func: MenaiCFGFunction,
        header: MenaiCFGBlock,
        invariant_ids: set[int],
        dom: dict[int, set[int]],
        def_block_ids: dict[int, int],
        hoist_target_id: int,
        def_map: dict[int, MenaiCFGInstr],
    ) -> set[int]:
        """
        Return the reads the exit test admits into the preamble.

        A value is read on every path through the preamble when the loop header's
        exit test reads it: the test runs before the first iteration and after
        every one, so it covers the zero-trip path too.  A read of such a value
        may therefore be hoisted.

        A read is admitted only when every operand it uses is loop-invariant and
        already exists at the hoist target: the operand's defining block must
        dominate the target, so the read runs only where its operands exist.  That
        is what stops a read whose operand is defined inside the loop from being
        admitted.
        """
        reads = self._values_read_by_the_exit_test(func, header)
        admitted_reads: set[int] = set()

        while True:
            added = False
            for value_id, instr in def_map.items():
                if value_id not in reads or value_id in admitted_reads:
                    continue

                if not isinstance(instr, PURE_VALUE_INSTR_TYPES):
                    continue

                if value_id not in invariant_ids:
                    continue

                if not all(
                    operand_id in admitted_reads
                    or (
                        operand_id in invariant_ids
                        and self._defined_before_target(
                            operand_id, hoist_target_id, dom, def_block_ids,
                        )
                    )
                    for operand_id in value_ids_in_instr(instr)
                ):
                    continue

                admitted_reads.add(value_id)
                added = True

            if not added:
                return admitted_reads

    def _defined_before_target(
        self,
        value_id: int,
        hoist_target_id: int,
        dom: dict[int, set[int]],
        def_block_ids: dict[int, int],
    ) -> bool:
        """
        Return True if `value_id`'s definition dominates the hoist target.

        An instruction that uses it may be hoisted only to a point where the
        value exists, which is what its defining block dominating the target
        states.
        """
        def_block_id = def_block_ids.get(value_id)
        return def_block_id is not None and def_block_id in dom[hoist_target_id]

    def _values_read_by_the_exit_test(
        self,
        func: MenaiCFGFunction,
        header: MenaiCFGBlock,
    ) -> set[int]:
        """
        Return the ids of the values the loop header's exit test reads.

        The base set is what the header's terminator names.

        A value defined by a hoistable instruction contributes its own operands,
        because the preamble recomputes it from them: if the exit test reads
        `(bytes-length b)`, the preamble also reads `b`.  The closure stops at any
        instruction the preamble cannot compute, whose operands therefore cannot
        be consumed by a hoisted read.
        """
        def_map = self._build_def_map(func)
        result: set[int] = set()
        pending = list(self._terminator_value_ids(header.terminator))

        while pending:
            value_id = pending.pop()
            if value_id in result:
                continue

            result.add(value_id)
            instr = def_map.get(value_id)
            if isinstance(instr, PURE_VALUE_INSTR_TYPES):
                pending.extend(value_ids_in_instr(instr))

        return result

    def _terminator_value_ids(self, term: object) -> list[int]:
        """
        Return the ids of the values a terminator reads.

        Only the terminators a loop header can end in are covered.  A switch reads
        its operand and is left out, which keeps a computation feeding it in the
        loop body rather than hoisting it on a shape this pass does not analyse.
        """
        if isinstance(term, MenaiCFGBranchTerm):
            return [term.cond.id]

        if isinstance(term, MenaiCFGSelfLoopTerm):
            return [value.id for value in term.args]

        if isinstance(term, MenaiCFGReturnTerm):
            return [term.value.id]

        return []

    def _instruction_may_raise(
        self,
        instr: MenaiCFGInstr,
        types: dict[int, TypeFact],
    ) -> bool:
        """
        Return True if an instruction can raise a runtime error.

        A call or apply can raise unconditionally: it can reach `error`, or
        recurse into a function that raises.  A builtin raises when the registry
        classifies it as raising, and when it reads an operand of a specific
        type that is not established at the hoist target: the opcode checks that
        type and raises on a mismatch, so a read hoisted to a point where the
        type is no longer proved raises on a path that previously completed.

        The type is established at the target when the operand's analysis fact
        is already that type.  The analysis fact, not the fact at the read,
        decides it, because a refinement a branch proves at the read does not
        hold at a hoist target outside the branch.

        A branch refinement can prove an operand's type where the read sits —
        `none?` on a `none | bytes` value proves bytes on its false edge — but
        that refinement does not hold at a hoist target outside the branch.
        This is why the analysis fact, not the fact at the read, decides the
        typed-operand case: the read may move only if the type is established
        where it is going.  Without this, a `bytes-length` proven bytes by a
        branch test is hoisted out of the branch and raises on the `#none` the
        other path carries.

        The remaining hoistable instructions (constants, and the container and
        closure constructors) are total.  The indexed struct instructions are
        not: the opcode checks that its receiver is a struct and that the index
        names one of its fields, so one is total only where the analysis fact
        proves the receiver is a struct of a type that has the field.  That fact
        is the analysis's, not the branch refinement at the read: the index is
        resolved where a test may have proved the receiver's type, and that
        proof does not hold at a hoist target outside the branch.
        """
        if isinstance(instr, (MenaiCFGCallInstr, MenaiCFGApplyInstr)):
            return True

        if isinstance(instr, (MenaiCFGStructGetIndexedInstr, MenaiCFGStructWithIndexedInstr)):
            fact = types.get(instr.struct.id, BOTTOM)
            if fact.kind != 'struct' or fact.struct_type is None:
                return True

            return not 0 <= instr.index < len(fact.struct_type.field_names)

        if isinstance(instr, MenaiCFGBuiltinInstr):
            sig = BUILTIN_TYPE_SIGNATURES.get(instr.op)
            if sig is not None:
                for position, expected in enumerate(sig[0]):
                    if expected in (None, 'any') or position >= len(instr.args):
                        continue

                    operand_id = instr.args[position].id
                    if types.get(operand_id, BOTTOM).kind == expected:
                        continue

                    return True

            if MenaiBuiltinRegistry.builtin_may_raise(instr.op):
                return True

        return False

    def _build_def_map(
        self, func: MenaiCFGFunction,
    ) -> dict[int, MenaiCFGInstr]:
        """Map SSA value id -> defining instruction for all instructions in func."""
        result: dict[int, MenaiCFGInstr] = {}
        for block in func.blocks:
            for instr in block.instrs:
                r = getattr(instr, 'result', None)
                if r is not None:
                    result[r.id] = instr

        return result

    def _defining_block_ids(
        self, func: MenaiCFGFunction,
    ) -> dict[int, int]:
        """
        Map SSA value id -> the id of the block that defines it.

        Used to check that a value is available at a hoist point: an instruction
        may be hoisted only to a block dominated by its operand's defining block.
        """
        result: dict[int, int] = {}
        for block in func.blocks:
            for instr in block.instrs:
                r = getattr(instr, 'result', None)
                if r is not None:
                    result[r.id] = block.id

        return result

    def _carried_values(
        self,
        self_loops: list[MenaiCFGSelfLoopTerm],
        param_ids: dict[int, int],
    ) -> dict[int, int]:
        """
        Map back-edge arg index -> the SSA value id that index updates.

        A function-level self-loop updates the function's params, so the
        carried values are the params.  A MenaiIRLoop back-edge carries
        `param_vals` instead: `args[i]` is the new value of `param_vals[i]`,
        and the function's params are not reassigned by it.

        All self-loops of one loop pass the same number of args, so the first
        self-loop's shape is representative.
        """
        if self_loops[0].param_vals is not None:
            return {
                index: value.id
                for index, value in enumerate(self_loops[0].param_vals)
            }

        return dict(param_ids)

    def _type_of_value(
        self, value: MenaiCFGValue, def_map: dict[int, MenaiCFGInstr],
    ) -> str | None:
        """
        Determine the Menai type name of an SSA value by examining its
        defining instruction.  Returns None if the type is not statically known.
        """
        instr = def_map.get(value.id)
        if instr is None:
            return None

        if isinstance(instr, MenaiCFGConstInstr):
            return _value_type(instr.value)

        if isinstance(instr, MenaiCFGBuiltinInstr):
            sig = BUILTIN_TYPE_SIGNATURES.get(instr.op)
            if sig is not None:
                return sig[1]

            return None

        if isinstance(instr, MenaiCFGMakeListInstr):
            return 'list'

        if isinstance(instr, MenaiCFGMakeVectorInstr):
            return 'vector'

        if isinstance(instr, MenaiCFGMakeSetInstr):
            return 'set'

        if isinstance(instr, MenaiCFGMakeDictInstr):
            return 'dict'

        if isinstance(instr, MenaiCFGMakeStructInstr):
            return 'struct'

        if isinstance(instr, MenaiCFGStructWithIndexedInstr):
            return 'struct'

        if isinstance(instr, MenaiCFGMakeEnumInstr):
            return 'enum'

        # Parameters, free vars, globals, calls, apply, closures: unknown.
        return None

    def _next_block_id(self, func: MenaiCFGFunction) -> int:
        """Return the next available block id in func."""
        return max(b.id for b in func.blocks) + 1

    def _find_loops(
        self, func: MenaiCFGFunction,
    ) -> list[list[MenaiCFGSelfLoopTerm]]:
        """
        Return the function's loops, each as the list of its back-edges.

        A tail-recursive loop can have more than one back-edge: when both
        arms of a branch in the body tail-call the enclosing function, each
        arm gets its own SelfLoopTerm, and all of them share the loop's
        header.  Self-loops are therefore grouped by the header they target.

        A function may contain several loops (nested, sequential, or both),
        so each group is a distinct loop rather than evidence of an
        unhoistable shape.  Groups are returned innermost first so that a
        nested loop is optimised before the loop that encloses it.
        """
        groups: dict[int, list[MenaiCFGSelfLoopTerm]] = {}
        headers: dict[int, MenaiCFGBlock] = {}
        by_id = blocks_by_id(func)
        for block in func.blocks:
            if isinstance(block.terminator, MenaiCFGSelfLoopTerm):
                header = self._self_loop_header(func, block.terminator, by_id)
                groups.setdefault(header.id, []).append(block.terminator)
                headers[header.id] = header

        # Order innermost first: a loop's nesting depth is the number of other
        # loop regions that contain its header.  Optimising a nested loop only
        # moves instructions into its own pre-header, which lies inside the
        # enclosing loop, so it cannot invalidate an enclosing loop's region.
        #
        # Each header's region is computed once here, not once per
        # (header, other_header) pair inside `depth`: the region depends only
        # on the loop, so recomputing it in the inner loop would make the
        # depth computation quadratic in the number of loops.
        regions: dict[int, set[int]] = {
            header_id: self._loop_region(func, header, groups[header_id])
            for header_id, header in headers.items()
        }

        def depth(header_id: int) -> int:
            """Count how many other loops enclose the loop with this header."""
            count = 0
            for other_id, region in regions.items():
                if other_id == header_id:
                    continue

                if header_id in region:
                    count += 1

            return count

        return [groups[h] for h in sorted(groups, key=depth, reverse=True)]

    def _self_loop_header(
        self,
        func: MenaiCFGFunction,
        self_loop: MenaiCFGSelfLoopTerm,
        by_id: dict[int, MenaiCFGBlock] | None = None,
    ) -> MenaiCFGBlock:
        """
        Return the header a self-loop targets (the entry block when unset).

        `by_id` is the function's block map, passed in so that a caller that
        resolves several self-loops does not rebuild it per call.
        """
        if self_loop.target is None:
            return func.entry()

        if by_id is None:
            by_id = blocks_by_id(func)

        return by_id[self_loop.target]

    def _loop_region(
        self,
        func: MenaiCFGFunction,
        header: MenaiCFGBlock,
        self_loops: list[MenaiCFGSelfLoopTerm],
    ) -> set[int]:
        """
        Return the ids of the blocks that make up the loop.

        The region is the header plus every block that can reach a back-edge
        block without passing through the header, walking predecessors.  The
        back-edge blocks are the blocks terminated by the loop's SelfLoopTerms.

        This is deliberately not a forward reachability walk from the header,
        and not a "blocks dominated by the header" set: both over-include.  A
        loop nested inside another has its header reachable from the outer
        loop's later blocks (via the outer back-edge and the next outer
        iteration), so a forward walk pulls the whole enclosing loop in.  A
        loop at the top of a function (e.g. an inlined `skip-ws` loop) has its
        header on the path from the entry to everything after it, so the
        header dominates the rest of the function even though that code is not
        in the loop.  The back-edge walk stops at the header, so it reaches
        neither an enclosing loop nor the code that follows the loop.
        """
        by_id = blocks_by_id(func)
        region: set[int] = {header.id}
        stack = list(self._self_loop_block_ids(func, self_loops))
        while stack:
            block_id = stack.pop()
            if block_id in region:
                continue

            region.add(block_id)
            for pred in self._predecessor_ids(by_id, block_id):
                if pred not in region:
                    stack.append(pred)

        return region

    def _predecessor_ids(
        self,
        by_id: dict[int, MenaiCFGBlock],
        block_id: int,
    ) -> list[int]:
        """
        Return the ids of the blocks that can transfer control to `block_id`.

        The reverse of `_successor_ids`: a block is a predecessor when one of
        its successors is `block_id`.  A SelfLoopTerm with a target contributes
        that target as a successor (the back-edge), so the loop header is seen
        as a predecessor of its own back-edge block.
        """
        return [
            other.id for other in by_id.values()
            if block_id in self._successor_ids(other)
        ]

    def _self_loop_block_ids(
        self,
        func: MenaiCFGFunction,
        self_loops: list[MenaiCFGSelfLoopTerm],
    ) -> set[int]:
        """Return the ids of the blocks whose terminator is one of `self_loops`."""
        wanted = {id(self_loop) for self_loop in self_loops}
        return {
            block.id for block in func.blocks
            if id(block.terminator) in wanted
        }

    def _retarget_phi_incoming(
        self,
        block: MenaiCFGBlock,
        old_pred_id: int,
        new_pred_id: int,
    ) -> MenaiCFGBlock:
        """
        Rewrite phi incoming edges that name `old_pred_id` to `new_pred_id`.

        Used when a block is split: the split block's outgoing edges move to
        the new block, so a successor's phi must name the new block as the
        incoming predecessor.
        """
        changed = False
        new_instrs: list[MenaiCFGInstr] = []
        for instr in block.instrs:
            if not isinstance(instr, MenaiCFGPhiInstr):
                new_instrs.append(instr)
                continue

            if not any(pred == old_pred_id for _, pred in instr.incoming):
                new_instrs.append(instr)
                continue

            new_incoming = tuple(
                (value, new_pred_id if pred == old_pred_id else pred)
                for value, pred in instr.incoming
            )
            new_instrs.append(
                MenaiCFGPhiInstr(result=instr.result, incoming=new_incoming)
            )
            changed = True

        if not changed:
            return block

        return replace(block, instrs=tuple(new_instrs))

    def _successor_ids(self, block: MenaiCFGBlock) -> list[int]:
        """Return the ids of the blocks a block's terminator can transfer to."""
        term = block.terminator
        if term is None:
            return []

        if isinstance(term, MenaiCFGJumpTerm):
            return [term.target]

        if isinstance(term, MenaiCFGBranchTerm):
            return [term.true_block, term.false_block]

        if isinstance(term, MenaiCFGSwitchIntegerTerm):
            targets = [t for t in term.targets if t is not None]
            targets.append(term.default_block)
            return targets

        if isinstance(term, MenaiCFGSwitchEnumTerm):
            targets = list(term.targets)
            if term.default_block is not None:
                targets.append(term.default_block)

            return targets

        if isinstance(term, MenaiCFGSelfLoopTerm) and term.target is not None:
            return [term.target]

        return []

    def _pre_header(
        self,
        func: MenaiCFGFunction,
        header: MenaiCFGBlock,
        self_loops: list[MenaiCFGSelfLoopTerm],
    ) -> MenaiCFGBlock | None:
        """
        Return the loop header's pre-header block, or None if there is not
        exactly one that dominates the header.

        The pre-header is the unique predecessor of the header that is not a
        back-edge block (a block whose terminator is one of the loop's
        self-loops).  For a MenaiIRLoop the header has exactly one such
        predecessor: the block that computes the loop's initial values.

        Being the only non-back-edge predecessor is not on its own enough to
        make a block a valid hoisting target.  Hoisting an instruction into a
        block moves it to a point where it executes on every path through that
        block, so the block must dominate the header: otherwise the hoisted
        instruction executes on paths that never reached the loop, and a guard
        hoisted there can read a value the loop header defines (its phis) on a
        path where that value has not been assigned yet.  A header reached from
        only one non-back-edge predecessor can still fail this: when the
        predecessor is one arm of a branch whose other arm raises or returns,
        it does not dominate the header, and hoisting into it would run the
        instruction on a path that never entered the loop.

        A block with several successors also cannot host a hoisted instruction:
        the instruction would execute on every path leaving that block,
        including paths that branch away from the loop.
        """
        back_edge_ids = {
            block.id for block in func.blocks
            if any(block.terminator is self_loop for self_loop in self_loops)
        }

        candidates = [
            pred for pred in predecessors(func, header)
            if pred.id not in back_edge_ids
        ]

        if len(candidates) != 1:
            return None

        candidate = candidates[0]
        if len(self._successor_ids(candidate)) != 1:
            return None

        # The candidate must dominate the header: every path from the function
        # entry to the header must pass through it.
        dom = compute_dominators(func)
        if candidate.id not in dom[header.id]:
            return None

        return candidate

    def _param_ids_by_index(
        self, entry: MenaiCFGBlock,
    ) -> dict[int, int]:
        """Map param index -> SSA value id, from ParamInstr in the entry block."""
        result: dict[int, int] = {}
        for instr in entry.instrs:
            if isinstance(instr, MenaiCFGParamInstr):
                result[instr.index] = instr.result.id

        return result

    def _unchanged_param_ids(
        self,
        self_loops: list[MenaiCFGSelfLoopTerm],
        param_ids: dict[int, int],
    ) -> set[int]:
        """
        Return the set of SSA value ids for params that are not reassigned
        by any self-loop.  These params are loop-invariant, just like free
        vars.  A param is unchanged in either of two ways:

          - Its index is beyond the length of the self-loop's args, so the
            back-edge does not mention it.
          - Every back-edge passes the param itself as that arg, so the
            back-edge assigns it its own value.

        All self-loops of one loop pass the same number of args, so the first
        self-loop's arity is representative.

        A MenaiIRLoop back-edge (`param_vals` is not None) updates the
        loop-carried phi values rather than the function's params, so none of
        the function's params are reassigned by it and all of them are
        unchanged.
        """
        if self_loops[0].param_vals is not None:
            return set(param_ids.values())

        n_args = len(self_loops[0].args)
        result: set[int] = set()
        for index, param_id in param_ids.items():
            if index >= n_args:
                result.add(param_id)
                continue

            # The param is unchanged when every back-edge hands it back to
            # itself, which leaves its value the same on every iteration.
            if all(
                self_loop.args[index].id == param_id
                for self_loop in self_loops
            ):
                result.add(param_id)

        return result
