"""
Slot allocator for the Menai VM backend.

Takes a MenaiVCodeFunction with virtual registers (MenaiVCodeReg) and produces
a SlotMap — a mapping from register id to slot index — that the bytecode emitter
uses to assign concrete local variable slots.

Algorithm
---------
Params are pre-assigned to slots 0..P-1 and free vars to slots P..P+F-1 and
those slots are never reused — they remain live for the entire function body.
A linear scan is used for all other registers:

1. Scan the flat instruction list to compute per-definition lifetimes.  A
   register id can be defined multiple times in the VCode (e.g. a phi-elimination
   copy source that is redefined in each match arm).  Each definition has its
   own independent lifetime: from the definition index to the last use before
   the next redefinition of the same register id (or end of list).

   A register that is defined more than once cannot be allocated from those
   lifetimes alone.  A phi result is written by one copy per arm, so its slot is
   released at each copy and handed to the next value that needs one, while the
   copies in the other arms write the same slot again.  A join holding a single
   phi result gets away with it because nothing else is live across it, and one
   holding two does not: the second result is live at the first result's copies.
   Such a register is therefore assigned one slot that is reserved for the whole
   function and never reused, exactly as a param or a loop-carried variable is —
   but only where the scan actually wrote over it.  A register whose own
   definitions never have another value allocated into its slot between them is
   left exactly where the scan put it, so the common single-phi join is
   unaffected.

2. Walk the instruction list forward.  At each definition point assign the
   lowest slot not currently occupied by a live register.  When a register is
   redefined, its previous definition is killed first, freeing its slot for
   reuse.  At each use point, if this is the last use of the current
   definition, free its slot so it can be reused by a subsequent definition.

Because VCode is phi-free and already linearised in RPO order, this linear
scan produces correct results without full dataflow liveness analysis.
Registers defined before a forward jump are still live at the jump target if
they are used there, and the per-definition lifetime scan captures this
correctly by finding the actual last use index in the flat list regardless of
labels.

MenaiVCodeCopy instructions where src and dst are assigned the same slot
are no-ops and will be eliminated by the peephole pass.

Call argument registers and make-* instruction element registers (make-list,
make-set, make-struct, make-dict) whose last use is the consuming instruction
itself, and whose target outgoing slot is not written between their definition
and that instruction, are reassigned directly to the outgoing zone
(local_count + outgoing_offset) in Phase 3.

Self-loop argument registers whose last use is the self-loop copy itself,
and whose target param slot is neither written nor read between their
definition and that copy, are reassigned directly to the target param slot
(arg_index) in Phase 3b, eliminating the COPY.  The defining instruction
itself must not read that slot after writing its result there: a
MenaiVCodeMakeClosure writes the closure slot and then reads its capture
slots, so a closure result must not be coalesced into a slot it captures.

Param/free-var register ids
----------------------------
The CFG builder assigns SSA value ids to params and free vars first, in
order: params get ids 0..P-1, free vars get ids P..P+F-1.  The VCode
builder preserves these ids directly (MenaiCFGValue.id → MenaiVCodeReg.id).
The allocator relies on this invariant to pre-assign fixed slots to those
register ids without needing an explicit mapping.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass

from menai.menai_error import MenaiInternalError
from menai.vcode.menai_vcode import (
    MenaiVCodeApply,
    MenaiVCodeBuiltin,
    MenaiVCodeCall,
    MenaiVCodeFunction,
    MenaiVCodeInstr,
    MenaiVCodeJump,
    MenaiVCodeJumpIfFalse,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeLoadConst,
    MenaiVCodeMakeClosure,
    MenaiVCodeCopy,
    MenaiVCodePatchClosure,
    MenaiVCodeMakeStruct,
    MenaiVCodeMakeEnum,
    MenaiVCodeMakeList,
    MenaiVCodeMakeVector,
    MenaiVCodeMakeSet,
    MenaiVCodeMakeDict,
    MenaiVCodeStructGetIndexed,
    MenaiVCodeStructWithIndexed,
    MenaiVCodeReg,
    MenaiVCodeReturn,
    MenaiVCodeReturnIf,
    MenaiVCodeRaise,
    MenaiVCodeSwitchInteger,
    MenaiVCodeSwitchEnum,
    MenaiVCodeTailApply,
    MenaiVCodeTailCall,
    switch_labels,
)


@dataclass
class SlotMap:
    """Result of slot allocation for one MenaiVCodeFunction."""
    slots: dict[int, int]   # register id → slot index
    slot_count: int         # total slots needed (= local_count in CodeObject)
    local_count: int = 0    # scratch + fixed slots before the outgoing zone
                            # (= slot_count when there are no outgoing slots)

    def slot_of(self, reg: MenaiVCodeReg) -> int:
        """Return the slot assigned to reg.  Asserts it exists."""
        # This is the last line of defence before the VM reads a register that
        # no instruction defines.  It raises explicitly rather than asserting:
        # `assert` is stripped under `python -O`, which would let an undefined
        # register reach the VM and corrupt execution silently.
        if reg.id not in self.slots:
            raise MenaiInternalError(
                message=f"register {reg} has no assigned slot",
                phase="vcode slot allocation",
                context=(
                    "A register is read but no instruction defines it.  This "
                    "usually means a pass emitted a use of a value it never "
                    "produced."
                ),
                received=f"register {reg} (id {reg.id})",
                expected="a register with an assigned slot",
            )

        return self.slots[reg.id]


def allocate_slots(func: MenaiVCodeFunction) -> SlotMap:
    """
    Assign a slot index to every virtual register in func.

    Args:
        func: A MenaiVCodeFunction with virtual registers.

    Returns:
        A SlotMap mapping every register id to a slot index.
    """

    slots: dict[int, int] = {}
    next_new_slot = 0

    # Phase 1: scan the flat instruction list to compute per-definition
    # lifetimes.  A register id can be defined multiple times in the VCode
    # (e.g. a phi-elimination copy source that is redefined in each match arm).
    # Each definition has its own independent lifetime: from the definition
    # index to the last use before the next redefinition of the same register
    # id (or end of list).
    #
    # Phase 2 uses def_last_use via a current_def map that tracks which
    # definition is active for each register id as the scan progresses.
    # Phases 3 and 3b use reg_defs to find the active definition at a given
    # use index (the most recent def of the same reg_id at or before that
    # index), then check def_last_use for that definition.
    #
    # The defs and uses of every instruction are computed once here and reused
    # by the phases below; definition_lifetimes derives the same information
    # from the instruction list, and the two must agree by construction.
    instr_defs: list[list[int]] = []
    instr_uses: list[list[int]] = []
    reg_uses: dict[int, list[int]] = {}
    def_last_use, reg_defs = definition_lifetimes(func.instrs)
    for idx, instr in enumerate(func.instrs):
        defs, uses = _defs_uses(instr)
        instr_defs.append(defs)
        instr_uses.append(uses)
        for reg_id in uses:
            reg_uses.setdefault(reg_id, []).append(idx)

    # Pre-assign fixed slots for params and free vars.
    # The register IDs come from the VCode builder, which records them
    # explicitly from the CFG entry block's ParamInstr and FreeVarInstr.
    fixed_reg_ids: list[int] = (
        list(func.param_reg_ids) + list(func.free_var_reg_ids)
    )

    # Hoisted registers are permanently live (they survive across the
    # self-loop back-edge) but are not pre-assigned slots — the linear
    # scan allocates them when their defining instruction is reached.
    fixed_reg_id_set: set[int] = set(fixed_reg_ids) | set(func.hoisted_reg_ids)
    for slot_idx, reg_id in enumerate(fixed_reg_ids):
        slots[reg_id] = slot_idx

    # Loop-carried variables of a MenaiIRLoop are like function params: they
    # are written by the back-edge copies and read at the top of the next
    # iteration, so they get fixed slots that are live from the start of the
    # function and never reused.  Pre-assigning their slots (rather than
    # letting the linear scan allocate them at their defining copy) keeps them
    # from colliding with a closure result or a capture register that is read
    # after the closure is written.
    next_loop_slot = len(fixed_reg_ids)
    for reg_id in func.loop_param_reg_ids:
        if reg_id not in slots:
            slots[reg_id] = next_loop_slot
            next_loop_slot += 1

    fixed_reg_id_set |= set(func.loop_param_reg_ids)

    # Phase 2: linear scan allocation for all other registers.  Fixed slots
    # (params, free vars, and loop-carried variables) are permanently live and
    # never released for reuse.
    live: set[int] = set(fixed_reg_ids) | set(func.loop_param_reg_ids)
    current_def: dict[int, int] = {}

    def _free_slot() -> int:
        """Return the lowest slot index not currently occupied by a live register."""
        nonlocal next_new_slot
        occupied = {slots[rid] for rid in live if rid in slots}
        slot = 0
        while slot in occupied:
            slot += 1

        if slot >= next_new_slot:
            next_new_slot = slot + 1

        return slot

    def _kill_if_dead(reg_id: int, current_idx: int) -> None:
        """
        Remove reg_id from the live set if its current definition's last
        use is at or before current_idx.
        """
        if reg_id in fixed_reg_id_set:
            return

        d = current_def.get(reg_id)
        if d is not None and def_last_use.get(d, d) <= current_idx:
            live.discard(reg_id)

    for idx, instr in enumerate(func.instrs):
        if isinstance(instr, MenaiVCodeLabel):
            continue

        defs, uses = instr_defs[idx], instr_uses[idx]

        # Kill any register being redefined — its previous definition's
        # lifetime ends here, freeing its slot for reuse.
        for reg_id in defs:
            if reg_id not in fixed_reg_id_set and reg_id in live:
                live.discard(reg_id)

        # MenaiVCodeMakeClosure: allocate the result first, then kill dead
        # inputs.  The bytecode emitter reads captures after writing the
        # closure slot (via PATCH_CLOSURE), so the closure slot must not
        # overlap with any capture register.
        if isinstance(instr, MenaiVCodeMakeClosure):
            dst_id = instr.dst.id
            if dst_id not in slots:
                slots[dst_id] = _free_slot()

            live.add(dst_id)
            current_def[dst_id] = idx
            for reg_id in uses:
                _kill_if_dead(reg_id, idx)

            _kill_if_dead(dst_id, idx)
            continue

        # All other instructions: kill dead inputs first so the result can
        # reuse their slots, then allocate the result.
        for reg_id in uses:
            _kill_if_dead(reg_id, idx)

        for reg_id in defs:
            if reg_id not in slots:
                slots[reg_id] = _free_slot()

            live.add(reg_id)
            current_def[reg_id] = idx

        for reg_id in defs:
            _kill_if_dead(reg_id, idx)

    # A register that an instruction defines more than once is not a linear-scan
    # value, and the scan can silently damage one.  Phi elimination writes a phi
    # result once per arm, so the same register id has several definitions at
    # points the scan treats as separate lifetimes: the slot is released at the
    # end of each definition's lifetime and handed to whatever needs one next,
    # and the next copy then overwrites that value.  A single phi result gets
    # away with it because nothing else is live across its copies; a join holding
    # two does not, and the two results share a slot with both live.
    #
    # The optimistic slot is therefore kept unless another value is defined into
    # it between two of this register's own definitions, which is the case that
    # does the damage.  Such a register is moved to a slot above everything the
    # scan allocated; the slot it held simply becomes free, so a function with no
    # conflict is allocated exactly as it was without this repair.
    for reg_id, def_indices in sorted(reg_defs.items()):
        if len(def_indices) < 2 or reg_id in fixed_reg_id_set:
            continue

        if not _slot_written_between_definitions(
            instr_defs, slots, slots[reg_id], def_indices
        ):
            continue

        slots[reg_id] = next_new_slot
        next_new_slot += 1

    # Ensure slot_count covers all assigned slots.
    slot_count = next_new_slot
    for s in slots.values():
        if s >= slot_count:
            slot_count = s + 1

    local_count = slot_count

    # Phase 3: back-propagate outgoing slot assignments.  For each argument of
    # a call, tail-call, or make-* instruction (make-list, make-set, make-struct,
    # make-dict) that meets all safety conditions, reassign its scratch slot to
    # local_count + outgoing_offset so the bytecode emitter needs no COPY.
    #
    # The make-* instructions use the same outgoing-zone staging convention as
    # calls: the bytecode emitter copies each argument into local_count + offset
    # before emitting the opcode.  Back-propagating the slot assignment eliminates
    # those COPYs, just as it does for call arguments.
    #
    # Safety conditions:
    #   1. Not a fixed register (param or free var) — those have fixed slots.
    #   2. The consuming instruction is the last use of the register's current
    #      definition — the outgoing zone is clobbered when the instruction
    #      executes, so no later read is safe.
    #   3. No barrier between the register's definition and this instruction.
    #      A barrier is any instruction that implicitly uses the outgoing zone:
    #      a call, apply, or make-* marshals operands there, and a call's
    #      callee frame extends from local_count into it.  Any such
    #      instruction reached before the consuming instruction would clobber
    #      the staged value.  For call/apply result registers the defining
    #      instruction itself is not scanned — the range starts strictly after
    #      the definition index.
    #   4. No use of the register anywhere in its current definition's lifetime
    #      requires a local slot.  Branch conditions, switch scrutinees, call
    #      function registers, apply arg-list registers, and raise messages are
    #      validated against local_count, so a register used in any of those
    #      positions must not be assigned an outgoing-zone slot even when its
    #      final use is a call argument.  The outgoing zone is transient
    #      argument-staging space; a value read as persistent state must live
    #      in the local region.
    #
    #   Closure and capture registers are NOT excluded: PATCH_CLOSURE reads its
    #   operands from whatever slot they are assigned to, including outgoing
    #   zone slots.  The barrier check (condition 3) ensures no call or make-*
    #   clobbers the outgoing zone between the register's definition and the
    #   consuming instruction, which covers any PATCH_CLOSURE in that range.

    # Barrier types: any instruction that implicitly uses the outgoing zone and
    # therefore clobbers slots local_count..local_count+N.  This is exactly the
    # set of opcodes that marshall operands into the outgoing zone.  No other
    # opcode may use it: every other instruction addresses its operands by
    # explicit register.
    barrier_types = (
        MenaiVCodeCall, MenaiVCodeApply,
        MenaiVCodeTailCall, MenaiVCodeTailApply,
        MenaiVCodeMakeStruct, MenaiVCodeMakeList,
        MenaiVCodeMakeVector,
        MenaiVCodeMakeSet, MenaiVCodeMakeDict,
    )

    # Consuming types: instructions whose arguments are staged into the
    # outgoing zone by the bytecode emitter and are therefore eligible for
    # back-propagation.
    consuming_types = (
        MenaiVCodeCall, MenaiVCodeTailCall,
        MenaiVCodeMakeList, MenaiVCodeMakeSet,
        MenaiVCodeMakeVector,
        MenaiVCodeMakeStruct, MenaiVCodeMakeDict,
    )

    max_outgoing_index = -1
    for instr_idx, instr in enumerate(func.instrs):
        if not isinstance(instr, consuming_types):
            continue

        for arg, outgoing_offset in _outgoing_args(instr):
            reg_id = arg.id

            if reg_id in fixed_reg_id_set:
                continue

            # A register defined more than once shares one slot across all its
            # definitions.  Moving that slot to the transient outgoing zone
            # would place a later definition there too, where a use that needs a
            # local slot (a branch condition, a switch scrutinee, a callee) is
            # invalid, and where the outgoing zone would clobber it.  Only a
            # single-definition register can be safely back-propagated.
            if len(reg_defs.get(reg_id, [])) >= 2:
                continue

            reg_def = active_definition(reg_defs, reg_id, instr_idx)
            if reg_def is None or def_last_use.get(reg_def, reg_def) != instr_idx:
                continue

            barrier = False
            # Condition 3: scan for a barrier between def and use.
            for scan_idx in range(reg_def + 1, instr_idx):
                scan_instr = func.instrs[scan_idx]
                if isinstance(scan_instr, barrier_types):
                    barrier = True
                    break

            if barrier:
                continue

            # Condition 4: the register must not be used in any position that
            # requires a local slot anywhere in its current definition's
            # lifetime.  Such a use reads the register as persistent state,
            # which the outgoing zone cannot provide.
            local_required = False
            for scan_idx in range(reg_def, instr_idx + 1):
                scan_instr = func.instrs[scan_idx]
                if _use_requires_local_slot(scan_instr, reg_id):
                    local_required = True
                    break

            if local_required:
                continue

            slots[reg_id] = local_count + outgoing_offset
            max_outgoing_index = max(max_outgoing_index, outgoing_offset)

    if max_outgoing_index >= 0:
        slot_count = local_count + max_outgoing_index + 1

    # Block structure of the flat instruction list, used by the coalescing
    # passes below.  A coalescing decision is only safe when the destination
    # slot cannot be read on a path that bypasses the consuming copy, so the
    # passes need to know which block each instruction belongs to and how the
    # blocks are connected.
    block_of, successors = _block_graph(func.instrs)

    def _slot_read_on_bypassing_path(def_idx: int, copy_idx: int, slot: int) -> bool:
        """Return True if `slot` can be read without passing through copy_idx."""
        return _reads_slot_without_passing(
            block_of, successors, instr_uses, slots,
            def_idx, copy_idx, slot,
        )

    def _is_self_loop_group_member(instr: MenaiVCodeInstr) -> bool:
        """
        Return whether instr belongs to the copy group before a self-loop jump.

        The group is emitted as a contiguous run of MenaiVCodeCopy instructions,
        but fold_constants rewrites a copy of a constant into a LOAD_CONST
        before slot allocation.  A folded copy still targets a fixed (param or
        free-var) slot, so a LOAD_CONST to a fixed register is accepted as a
        group member.  Without this the folded instruction splits the run and
        hides the copies around it from Phases 3b and 3c.
        """
        if isinstance(instr, MenaiVCodeCopy):
            return True

        return isinstance(instr, MenaiVCodeLoadConst) and instr.dst.id in fixed_reg_id_set

    # Phase 3b: back-propagate param slot assignments for self-loop copies.
    # A self-loop is emitted as a group of MenaiVCodeCopy instructions
    # (one per param) immediately followed by a self-loop jump.  For each copy
    # whose source register meets the same safety conditions as Phase 3, we
    # reassign the source register's slot directly to the target param slot
    # so the definition writes straight into the param slot and the COPY
    # becomes a same-slot no-op, eliminated by the peephole pass.
    #
    # Safety conditions (parallel to Phase 3):
    #   1. Not a fixed register (param or free var).
    #   2. The self-loop copy is the last use of the register's current definition.
    #   3. No barrier between the register's definition and this copy.
    #   4. No instruction between the definition and this copy reads from param_slot.
    for jump_idx, instr in enumerate(func.instrs):
        if not isinstance(instr, MenaiVCodeJump) or not instr.is_self_loop:
            continue

        # Collect the contiguous copy group immediately before this JUMP.
        copy_start = jump_idx - 1
        while copy_start >= 0 and _is_self_loop_group_member(func.instrs[copy_start]):
            copy_start -= 1

        copy_start += 1

        for copy_idx in range(copy_start, jump_idx):
            copy = func.instrs[copy_idx]
            if not isinstance(copy, MenaiVCodeCopy):
                continue

            reg_id = copy.src.id
            param_slot = slots[copy.dst.id]

            if reg_id in fixed_reg_id_set:
                continue

            reg_def = active_definition(reg_defs, reg_id, copy_idx)
            if reg_def is None or def_last_use.get(reg_def, reg_def) != copy_idx:
                continue

            if not _has_no_other_copy(func.instrs, instr_uses, reg_id, reg_def, copy_idx):
                continue

            # The defining instruction itself must not read param_slot after
            # writing its result there (a MAKE_CLOSURE reads its captures after
            # writing the closure slot).
            if _def_reads_slot_after_write(func.instrs[reg_def], param_slot, slots):
                continue

            if _slot_read_on_bypassing_path(reg_def, copy_idx, param_slot):
                continue

            barrier = False
            for scan_idx in range(reg_def + 1, copy_idx):
                scan_instr = func.instrs[scan_idx]
                if isinstance(scan_instr, barrier_types):
                    barrier = True
                    break

                scan_uses = instr_uses[scan_idx]
                if any(slots.get(u, -1) == param_slot for u in scan_uses):
                    barrier = True
                    break

            if barrier:
                continue

            slots[reg_id] = param_slot

    # Phase 3c: back-propagate param slot assignments across call barriers.
    # Phase 3b treats any call/apply as a barrier because those instructions
    # clobber the outgoing zone.  A fixed slot (a function param or a
    # loop-carried variable), however, is never part of the outgoing zone
    # (which lives at local_count + offset, strictly above every param,
    # capture, local, and loop-carried slot), so a call cannot read or write
    # it.  The only way the destination slot's value can be observed between a
    # temp's definition and the back-edge copy is by an instruction in this
    # same function that reads it — which is exactly what condition 3 below
    # checks.
    #
    # This lets a loop-carried temp whose definition is separated from the
    # back-edge copy by a call (e.g. a predicate call in the loop body) still
    # be written straight into the param slot, eliminating the temp and the
    # copy.  Example: filter-vector's loop computes `i - 1`, calls the
    # predicate, then copies the result back into `i`.
    #
    # Safety conditions:
    #   1. Not a fixed register (param or free var).
    #   2. The self-loop copy is the last use of the register's current definition.
    #   3. No instruction between the definition and this copy reads from
    #      param_slot (condition 4 of Phase 3b; the barrier check is dropped).
    for jump_idx, instr in enumerate(func.instrs):
        if not isinstance(instr, MenaiVCodeJump) or not instr.is_self_loop:
            continue

        copy_start = jump_idx - 1
        while copy_start >= 0 and _is_self_loop_group_member(func.instrs[copy_start]):
            copy_start -= 1

        copy_start += 1

        for copy_idx in range(copy_start, jump_idx):
            copy = func.instrs[copy_idx]
            if not isinstance(copy, MenaiVCodeCopy):
                continue

            reg_id = copy.src.id
            param_slot = slots[copy.dst.id]

            if reg_id in fixed_reg_id_set:
                continue

            if copy.dst.id not in fixed_reg_id_set:
                continue

            reg_def = active_definition(reg_defs, reg_id, copy_idx)
            if reg_def is None or def_last_use.get(reg_def, reg_def) != copy_idx:
                continue

            if not _has_no_other_copy(func.instrs, instr_uses, reg_id, reg_def, copy_idx):
                continue

            # The defining instruction itself must not read param_slot after
            # writing its result there (a MAKE_CLOSURE reads its captures after
            # writing the closure slot).
            if _def_reads_slot_after_write(func.instrs[reg_def], param_slot, slots):
                continue

            reads_param = False
            for scan_idx in range(reg_def + 1, copy_idx):
                scan_uses = instr_uses[scan_idx]
                if any(slots.get(u, -1) == param_slot for u in scan_uses):
                    reads_param = True
                    break

            if reads_param:
                continue

            if _slot_read_on_bypassing_path(reg_def, copy_idx, param_slot):
                continue

            slots[reg_id] = param_slot

    # Phase 4: coalesce single-use sources of phi-elimination copies.
    # Phi elimination emits one copy per phi arm, copying the arm's incoming
    # value into the phi result register.  When an arm's incoming value is
    # produced solely to feed that arm (single definition, single use), the
    # producing instruction can write the phi result's slot directly, making
    # the copy a same-slot no-op.
    #
    # This is what removes the residual copy in a loop like filter-vector's,
    # where one phi arm feeds the phi from a computation (`list-prepend`) and
    # the phi result is itself coalesced into the loop parameter by Phase 3b.
    #
    # Safety conditions (parallel to Phase 3b):
    #   1. Not a fixed register (param or free var).
    #   2. The phi copy is the last use of the register's current definition.
    #   3. No barrier between the definition and this copy.
    #   4. No instruction between the definition and this copy reads from the
    #      phi result's slot.
    for copy_idx, copy in enumerate(func.instrs):
        if not isinstance(copy, MenaiVCodeCopy) or not copy.is_phi_copy:
            continue

        reg_id = copy.src.id
        dst_slot = slots.get(copy.dst.id)

        if dst_slot is None:
            continue

        if reg_id in fixed_reg_id_set:
            continue

        reg_def = active_definition(reg_defs, reg_id, copy_idx)
        if reg_def is None or def_last_use.get(reg_def, reg_def) != copy_idx:
            continue

        if not _has_no_other_copy(func.instrs, instr_uses, reg_id, reg_def, copy_idx):
            continue

        # The defining instruction itself must not read dst_slot after writing
        # its result there (a MAKE_CLOSURE reads its captures after writing the
        # closure slot).
        if _def_reads_slot_after_write(func.instrs[reg_def], dst_slot, slots):
            continue

        barrier = False
        for scan_idx in range(reg_def + 1, copy_idx):
            scan_instr = func.instrs[scan_idx]
            if isinstance(scan_instr, barrier_types):
                barrier = True
                break

            scan_uses = instr_uses[scan_idx]
            if any(slots.get(u, -1) == dst_slot for u in scan_uses):
                barrier = True
                break

        if barrier:
            continue

        if _slot_read_on_bypassing_path(reg_def, copy_idx, dst_slot):
            continue

        slots[reg_id] = dst_slot

    return SlotMap(slots=slots, slot_count=slot_count, local_count=local_count)


def _block_graph(
    instrs: tuple[MenaiVCodeInstr, ...],
) -> tuple[list[int], dict[int, set[int]]]:
    """
    Return (block_of, successors) for a flat VCode instruction list.

    `block_of[i]` is the block index of instruction i.  A block starts at each
    label and at instruction 0.  `successors[b]` is the set of block indices
    reachable by a single edge from block b.
    """
    block_of: list[int] = []
    label_block: dict[str, int] = {}
    block = 0
    for index, instr in enumerate(instrs):
        if isinstance(instr, MenaiVCodeLabel) and index > 0:
            block += 1

        if isinstance(instr, MenaiVCodeLabel):
            label_block[instr.name] = block

        block_of.append(block)

    successors: dict[int, set[int]] = {b: set() for b in range(block + 1)}

    def _target(label: str) -> int:
        # The "__entry__" sentinel names the function entry, which has no label.
        return label_block.get(label, 0)

    for index, instr in enumerate(instrs):
        here = block_of[index]
        next_block = block_of[index + 1] if index + 1 < len(instrs) else None

        if isinstance(instr, MenaiVCodeJump):
            successors[here].add(_target(instr.label))

        elif isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            successors[here].add(_target(instr.label))
            if next_block is not None and next_block != here:
                successors[here].add(next_block)

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            for label in switch_labels(instr):
                successors[here].add(_target(label))

    return block_of, successors


def _block_graph_with_fallthrough(
    instrs: tuple[MenaiVCodeInstr, ...],
) -> tuple[list[int], dict[int, set[int]]]:
    """
    Return (block_of, successors) with every fall-through edge included.

    `_block_graph` records only the edges a branch or jump states, because the
    coalescing passes only need those: a block that runs into the next one is
    handled by scanning them in instruction order.  A reachability walk needs
    the fall-through edge as well, or a block that is left by running off its
    end looks like a dead end.
    """
    block_of, successors = _block_graph(instrs)
    terminal = (
        MenaiVCodeJump, MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse,
        MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum,
        MenaiVCodeReturn, MenaiVCodeRaise,
        MenaiVCodeTailCall, MenaiVCodeTailApply,
    )

    for index, instr in enumerate(instrs):
        if index + 1 >= len(instrs) or isinstance(instr, terminal):
            continue

        here = block_of[index]
        following = block_of[index + 1]
        if here != following:
            successors[here].add(following)

    return block_of, successors


def _reads_slot_without_passing(
    block_of: list[int],
    successors: dict[int, set[int]],
    instr_uses: list[list[int]],
    slots: dict[int, int],
    def_idx: int,
    copy_idx: int,
    slot: int,
) -> bool:
    """
    Return True if `slot` can be read on a path from `def_idx` that does not
    pass through `copy_idx`.

    Coalescing makes the definition at `def_idx` write `slot`.  That is only
    safe when every read of `slot` that can follow the definition is reached
    through `copy_idx`, which rewrites the slot with the value the loop (or
    phi) actually wants.  A read reached by a path that bypasses the copy would
    observe the temporary instead.

    Reads between `def_idx` and `copy_idx` within the same block are the
    caller's existing barrier scan; this walk covers the rest of the graph.
    """
    def_block = block_of[def_idx]
    copy_block = block_of[copy_idx]

    if def_block == copy_block:
        return False

    pending = [def_block]
    seen: set[int] = {def_block}
    while pending:
        block = pending.pop()
        if block == copy_block:
            continue

        for index, owner in enumerate(block_of):
            if owner != block:
                continue

            if index > def_idx and any(slots.get(u, -1) == slot for u in instr_uses[index]):
                return True

        for succ in successors.get(block, ()):
            if succ not in seen:
                seen.add(succ)
                pending.append(succ)

    return False


def _def_reads_slot_after_write(
    instr: MenaiVCodeInstr,
    slot: int,
    slots: dict[int, int],
) -> bool:
    """
    Return True if instr reads `slot` after writing its own result to it.

    A MenaiVCodeMakeClosure writes its result slot and is then followed by one
    PATCH_CLOSURE per capture, each of which reads a capture register from its
    slot.  If the result is coalesced into a slot that a capture occupies, the
    MAKE_CLOSURE overwrites the captured value before it is patched, and the
    closure captures itself.

    Every other instruction reads its operands before writing its result, so a
    read of its own result slot is not a read-after-write and coalescing is
    safe.
    """
    if isinstance(instr, MenaiVCodeMakeClosure):
        return any(
            slots.get(c.reg.id, -1) == slot
            for c in instr.captures
            if c.reg is not None
        )

    return False


def _defs_uses(instr: MenaiVCodeInstr) -> tuple[list[int], list[int]]:
    """
    Return (defs, uses) — lists of register ids defined and used by instr.

    Labels define and use nothing.
    Instructions with a dst define that register.
    Jump instructions use their condition register (if any).
    """
    if isinstance(instr, MenaiVCodeLabel):
        return [], []

    if isinstance(instr, MenaiVCodeCopy):
        return [instr.dst.id], [instr.src.id]

    if isinstance(instr, MenaiVCodeLoadConst):
        return [instr.dst.id], []

    if isinstance(instr, MenaiVCodeBuiltin):
        return [instr.dst.id], [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeCall):
        func_uses = [instr.func.reg.id] if instr.func.reg is not None else []
        return [instr.dst.id], func_uses + [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeTailCall):
        func_uses = [instr.func.reg.id] if instr.func.reg is not None else []
        return [], func_uses + [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeApply):
        return [instr.dst.id], [instr.func.id, instr.arg_list.id]

    if isinstance(instr, MenaiVCodeTailApply):
        return [], [instr.func.id, instr.arg_list.id]

    if isinstance(instr, MenaiVCodeMakeClosure):
        capture_uses = [c.reg.id for c in instr.captures if c.reg is not None]
        return [instr.dst.id], capture_uses

    if isinstance(instr, MenaiVCodePatchClosure):
        value_uses = [instr.value.reg.id] if instr.value.reg is not None else []
        return [], [instr.closure.id] + value_uses

    if isinstance(instr, MenaiVCodeMakeStruct):
        return [instr.dst.id], [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeMakeEnum):
        # The enum type is an operand; it may be a register or a constant.
        type_uses = [instr.enum_type.reg.id] if instr.enum_type.reg is not None else []
        return [instr.dst.id], type_uses

    if isinstance(instr, MenaiVCodeMakeList):
        return [instr.dst.id], [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeMakeVector):
        return [instr.dst.id], [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeMakeSet):
        return [instr.dst.id], [a.reg.id for a in instr.args if a.reg is not None]

    if isinstance(instr, MenaiVCodeMakeDict):
        return [instr.dst.id], [
            operand.reg.id for k, v in instr.pairs for operand in (k, v)
            if operand.reg is not None
        ]

    if isinstance(instr, MenaiVCodeStructGetIndexed):
        return [instr.dst.id], [instr.struct.id]

    if isinstance(instr, MenaiVCodeStructWithIndexed):
        return [instr.dst.id], [instr.struct.id, instr.value.id]

    if isinstance(instr, MenaiVCodeJumpIfTrue):
        return [], [instr.cond.id]

    if isinstance(instr, MenaiVCodeJumpIfFalse):
        return [], [instr.cond.id]

    if isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
        return [], [instr.src.id]

    if isinstance(instr, MenaiVCodeReturn):
        value_uses = [instr.value.reg.id] if instr.value.reg is not None else []
        return [], value_uses

    if isinstance(instr, MenaiVCodeReturnIf):
        value_uses = [instr.value.reg.id] if instr.value.reg is not None else []
        return [], [instr.cond.id] + value_uses

    if isinstance(instr, MenaiVCodeRaise):
        message_uses = [instr.message.reg.id] if instr.message.reg is not None else []
        return [], message_uses

    # MenaiVCodeJump: no register references.
    return [], []


def _has_no_other_copy(
    instrs: tuple[MenaiVCodeInstr, ...],
    instr_uses: list[list[int]],
    reg_id: int,
    reg_def: int,
    copy_idx: int,
) -> bool:
    """
    Return True if `reg_id` feeds no copy other than the one at `copy_idx`
    strictly between its definition at `reg_def` and that copy.

    Combined with a check that the copy at `copy_idx` is the register's last
    use, this establishes that the copy is the register's only *copy* use.
    Slot coalescing (Phases 3b, 3c, 4) requires that: if the source feeds
    another copy, writing its definition straight into one destination's slot
    would clobber a value the other copy still needs.

    Non-copy reads of the register are harmless.  Coalescing writes the
    source's value into the destination slot, and a read before the copy
    simply observes that value there; only another copy would overwrite the
    destination slot before it is consumed.
    """
    for scan_idx in range(reg_def + 1, copy_idx):
        scan_instr = instrs[scan_idx]
        if not isinstance(scan_instr, MenaiVCodeCopy):
            continue

        scan_uses = instr_uses[scan_idx]
        if reg_id in scan_uses:
            return False

    return True


def _slot_written_between_definitions(
    instr_defs: Sequence[Sequence[int]],
    slots: dict[int, int],
    slot: int,
    def_indices: Sequence[int],
) -> bool:
    """
    Return True if an instruction between two of `def_indices` defines into `slot`.

    A register defined more than once keeps one slot for the value its last
    definition wrote, so a write into that slot between two of its own
    definitions destroys the value the earlier one was carrying.  A write
    elsewhere, or none at all, leaves the register the linear scan's slot to
    reuse and costs nothing.
    """
    for previous, following in zip(def_indices, def_indices[1:]):
        for idx in range(previous + 1, following):
            for defined_id in instr_defs[idx]:
                if slots.get(defined_id) == slot:
                    return True

    return False


def definition_lifetimes(
    instrs: Sequence[MenaiVCodeInstr],
) -> tuple[dict[int, int], dict[int, list[int]]]:
    """
    Return (def_last_use, reg_defs) for a flat instruction list.

    def_last_use maps a definition's instruction index to the last use of that
    definition: the last use of the same register id after the definition and
    before its next redefinition (or the end of the list).  A definition with no
    use maps to itself, so asking "is this index the last use of this
    definition?" is a single comparison.

    reg_defs maps a register id to its sorted definition indices, which
    active_definition needs in order to find the definition in force at a use.

    This is the same lifetime the slot allocator frees a slot on.  It is defined
    once and shared so the two cannot drift: anything that consumes a register
    must agree with the allocator about where that register's last use is.
    """
    def_last_use: dict[int, int] = {}
    reg_defs: dict[int, list[int]] = {}
    reg_uses: dict[int, list[int]] = {}

    for idx, instr in enumerate(instrs):
        defs, uses = _defs_uses(instr)
        for reg_id in defs:
            reg_defs.setdefault(reg_id, []).append(idx)

        for reg_id in uses:
            reg_uses.setdefault(reg_id, []).append(idx)

    # Uses are indexed per register, so the last use before the next definition
    # is found by bisecting the use list rather than scanning the instructions
    # in between.
    for reg_id, def_indices in reg_defs.items():
        uses = reg_uses.get(reg_id, [])
        for i, d in enumerate(def_indices):
            next_def = def_indices[i + 1] if i + 1 < len(def_indices) else len(instrs)
            last = d  # a definition with no uses dies immediately
            pos = bisect_right(uses, d)
            if pos < len(uses) and uses[pos] < next_def:
                last = uses[bisect_left(uses, next_def) - 1]

            def_last_use[d] = last

    return def_last_use, reg_defs


def active_definition(
    reg_defs: dict[int, list[int]],
    reg_id: int,
    use_idx: int,
) -> int | None:
    """
    Return the definition index of reg_id that is active at use_idx.

    The active definition is the most recent definition of reg_id at or
    before use_idx.  reg_defs[reg_id] is a sorted list of definition indices.
    Returns None if reg_id has no definition before use_idx.
    """
    defs = reg_defs.get(reg_id)
    if not defs:
        return None

    # Binary search for the largest def index <= use_idx.
    lo, hi = 0, len(defs) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if defs[mid] <= use_idx:
            lo = mid

        else:
            hi = mid - 1

    return defs[lo] if defs[lo] <= use_idx else None


def _use_requires_local_slot(instr: MenaiVCodeInstr, reg_id: int) -> bool:
    """
    Return True if instr reads reg_id from a position that the bytecode
    validator requires to be a local slot (index < local_count).

    The outgoing zone (slots local_count..local_count+N-1) is transient
    argument-staging space.  Instructions that read a register as persistent
    state rather than as a staged argument must therefore have that register
    in the local region:

      - JUMP_IF_TRUE / JUMP_IF_FALSE: condition register
      - SWITCH: scrutinee register
      - CALL / TAIL_CALL: function register
      - APPLY / TAIL_APPLY: function register and arg-list register
      - RAISE_ERROR: message register

    A register used in any of these positions cannot be back-propagated into
    the outgoing zone, even when its final use is a call argument.
    """
    if isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
        return instr.cond.id == reg_id

    if isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
        return instr.src.id == reg_id

    if isinstance(instr, (MenaiVCodeCall, MenaiVCodeTailCall)):
        return instr.func.reg is not None and instr.func.reg.id == reg_id

    if isinstance(instr, (MenaiVCodeApply, MenaiVCodeTailApply)):
        return reg_id in (instr.func.id, instr.arg_list.id)

    if isinstance(instr, MenaiVCodeRaise):
        return instr.message.reg is not None and instr.message.reg.id == reg_id

    if isinstance(instr, MenaiVCodeMakeEnum):
        return instr.enum_type.reg is not None and instr.enum_type.reg.id == reg_id

    return False


def _outgoing_args(instr: MenaiVCodeInstr) -> list[tuple[MenaiVCodeReg, int]]:
    """
    Return (register, outgoing_offset) pairs for instructions that stage
    arguments into the outgoing zone.

    The outgoing_offset is the index relative to local_count where the
    bytecode emitter will place the value.  This mirrors the staging logic
    in menai_bytecode_builder._emit_vcode:

      Call / TailCall:  args[j]           -> local_count + j
      MakeList / Vector / Set: args[j]    -> local_count + j
      MakeStruct:       args[j]           -> local_count + 1 + j  (slot 0 = type)
      MakeDict:         pairs[j] = (k,v)  -> local_count + j*2, local_count + j*2 + 1

    A constant operand needs no slot of its own — the emitter writes it straight
    into the outgoing-zone slot — so it contributes no register here.  Its
    position is still counted, because the offsets of the operands after it are
    derived from their own positions.
    """
    if isinstance(instr, (MenaiVCodeCall, MenaiVCodeTailCall, MenaiVCodeMakeList, MenaiVCodeMakeVector, MenaiVCodeMakeSet)):
        return [(arg.reg, j) for j, arg in enumerate(instr.args) if arg.reg is not None]

    if isinstance(instr, MenaiVCodeMakeStruct):
        return [(arg.reg, j + 1) for j, arg in enumerate(instr.args) if arg.reg is not None]

    if isinstance(instr, MenaiVCodeMakeEnum):
        return []

    if isinstance(instr, MenaiVCodeMakeDict):
        return [(operand.reg, j * 2 + offset)
                for j, (k, v) in enumerate(instr.pairs)
                for offset, operand in enumerate((k, v))
                if operand.reg is not None]

    return []

class SlotLiveness:
    """
    Whether a slot's contents are still needed after a given instruction.

    `definition_lifetimes` answers this positionally per register, which is
    enough to free a slot but not enough to consume a value.  Two things defeat
    it.  A loop re-executes the instructions in its body, so the last use in the
    list is not the last use at run time.  And a slot outlives the register in
    it: the allocator hands a freed slot to the next register that needs one, so
    two registers can share a slot without either being the other's last use.

    This is backward liveness over slots, computed from the block graph, so a
    caller can ask whether a transfer out of a slot is safe.  `live_out[i]` holds
    the slots that some path can read after instruction i, with the slot taken
    from the allocation, so it is the slot and not the register version of the
    value that it tracks.

    The graph is not sufficient on its own.  It models the re-execution of a
    block whose start a branch targets as a path that comes back to that start,
    but a block whose start a *later* instruction jumps back to runs again
    without any edge being followed, and a value read on its second pass has to
    be live in to that block.  No edge the graph has leads to it, so `live_out`
    does not see the read.  `_live_in` makes up the difference, which is why
    `is_dead_after` takes the instruction and not only the slot.
    """

    def __init__(
        self,
        instrs: list[MenaiVCodeInstr],
        slots: dict[int, int],
    ) -> None:
        self._block_of, self._successors = _block_graph_with_fallthrough(tuple(instrs))
        self._defs: list[set[int]] = []
        self._uses: list[set[int]] = []
        for instr in instrs:
            defs, uses = _defs_uses(instr)
            self._defs.append({slots[reg_id] for reg_id in defs if reg_id in slots})
            self._uses.append({slots[reg_id] for reg_id in uses if reg_id in slots})

        self._blocks: dict[int, list[int]] = {}
        for index, block in enumerate(self._block_of):
            self._blocks.setdefault(block, []).append(index)

        self._live_out = self._solve(len(instrs))

    def is_dead_after(self, slot: int, instr_idx: int) -> bool:
        """
        Return True when nothing can read `slot` after instr_idx.

        instr_idx must read the slot: the answer says what follows it.
        """
        return slot not in self._live_out[instr_idx] and not self._live_in_again(
            slot, instr_idx
        )

    def _live_in_again(self, slot: int, instr_idx: int) -> bool:
        """
        Return True when instr_idx's own block reads `slot` on a later pass.

        A block that runs again starts from its live-in, so the value has to
        survive unless something in the block has written the slot by then.
        Walking backwards from instr_idx is what bounds that: the first write
        reached is where the previous pass ended, and only the reads before it
        are re-executed with the value this transfer would clear.

        This is what stops a loop from transferring the source of one of its
        own back-edge copies.  The copies and the read that consumes them are
        all in one block, nothing else reads the slot, so nothing is live out
        of the copies, and only the block's own live-in notices that the value
        has to survive to the next iteration.
        """
        block_id = self._block_of[instr_idx]

        # Only a block that jumps back to its own start repeats without an edge
        # the graph has, so only there does anything before instr_idx run again.
        # A block re-entered from a later block is reached by an edge, and
        # `live_out` already carries both that entry state and the reads it
        # makes, so answering here would only reject transfers that are safe.
        if block_id not in self._successors.get(block_id, ()):
            return False

        block = self._blocks[block_id]
        position = block.index(instr_idx)
        for index in reversed(block[:position]):
            if slot in self._defs[index]:
                return False

            if slot in self._uses[index]:
                return True

        return slot in self._live_in(block[0], self._live_out)

    def _solve(self, count: int) -> list[set[int]]:
        """
        Return live_out for every instruction.

        A block is solved backwards from the union of its successors' live-in
        sets.  The sets only ever grow, so repeating until a pass changes nothing
        reaches the fixed point; a loop needs more than one pass and no more than
        the number of blocks.
        """
        live_out: list[set[int]] = [set() for _ in range(count)]

        changed = True
        while changed:
            changed = False
            for block in sorted(self._blocks, reverse=True):
                live: set[int] = set()
                for successor in self._successors.get(block, ()):
                    live |= self._live_in(self._blocks[successor][0], live_out)

                for index in reversed(self._blocks[block]):
                    live -= self._defs[index]
                    if live != live_out[index]:
                        live_out[index] = set(live)
                        changed = True

                    live |= self._uses[index]

        return live_out

    def _live_in(self, index: int, live_out: list[set[int]]) -> set[int]:
        """Return the slots live before instruction `index`."""
        return (live_out[index] - self._defs[index]) | self._uses[index]
