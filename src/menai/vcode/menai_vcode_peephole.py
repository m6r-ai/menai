"""
Peephole optimiser for MenaiVCodeFunction.

Runs local pattern-matching optimisations over the flat VCode
instruction list.  Each sub-pass is applied repeatedly until no further
changes occur.

Sub-passes
----------
1. Self-copy elimination
   Removes MenaiVCodeCopy instructions where src and dst have been assigned
   the same slot by the allocator.  These are no-ops produced by phi
   elimination when the incoming value and the phi result already share a
   slot.

   Requires a SlotMap — must run after slot allocation.

2. Jump-over-jump elimination
   Replaces the pattern:

       JUMP_IF_TRUE  r, @L1
       JUMP @L2

   with:

       JUMP_IF_FALSE r, @L2

   (and symmetrically for JUMP_IF_FALSE followed by JUMP).

   This eliminates the redundant unconditional jump that arises when the
   CFG has an empty arm block that was not bypassed.  A block is left in place
   when a branch or switch predecessor reaches it and its target holds phi
   instructions, because absorbing it would move the target's edge copies
   ahead of the operand that predecessor's terminator reads (see
   `bypass_empty_blocks` in `menai_cfg_optimization_pass`).  With the VCode
   pipeline this pattern can also arise when the false block falls through
   but the true block does not, and neither is the immediately next block
   in RPO order.

   The pair is only rewritten while both instructions are in one block: a label
   between them that another jump targets begins a block control can enter
   without executing the conditional, so the jump that follows it is that
   block's exit rather than the conditional's other arm.

   Does not require a SlotMap: this sub-pass rewrites label strings, not
   instruction indices, so it is independent of slot allocation and can run
   either side of it.

3. Conditional-branch / load-const / return folding
   Replaces the pattern:

       JUMP_IF_TRUE  r, @L
       LOAD_CONST #f
       RETURN r2          (r2 is the same slot as r)

   with:

       JUMP_IF_TRUE  r, @L
       RETURN r

   (and symmetrically: JUMP_IF_FALSE / LOAD_CONST #t / RETURN → JUMP_IF_FALSE / RETURN)

   After BranchConstProp rewires a constant-false else-block to return #f
   directly, the vcode builder emits LOAD_CONST #f into a fresh register
   followed by RETURN that register.  But the condition register that was
   just tested already holds #f (we only reach this point because the branch
   was not taken, i.e. the condition was false).  The LOAD_CONST is therefore
   redundant — the RETURN can reuse the condition register directly.

   Requires a SlotMap — the slot comparison is needed to confirm that the
   LOAD_CONST destination and the RETURN value share the same slot as the
   branch condition (or that the RETURN value already is the condition
   register).

4. Jump threading
   Rewrites any jump (conditional or unconditional) that targets a label
   immediately followed by an unconditional JUMP to target the JUMP's
   destination directly, bypassing the intermediate jump.  After threading,
   labels that are no longer targeted by any jump are removed along with
   their now-dead JUMP instruction.

   This handles the common pattern where a CFG block that could not be
   bypassed is lowered to an empty block containing only a JUMP after phi
   elimination: it is a predecessor of a phi-bearing block, reached from a
   branch or switch, so absorbing it would move the edge copies ahead of the
   operand the terminator reads.  The phi-elimination copies are emitted in
   predecessor blocks, leaving the block itself as pure indirection.

   Transitive chains (A -> B -> C) are resolved to the ultimate target
   (A -> C) in a single pass.  The __entry__ sentinel label is never
   threaded through — it is always a valid direct target.

   Does not require a SlotMap — operates entirely on label strings.

5. Jump-to-return inlining
   Replaces any unconditional jump that targets a label immediately
   followed by a RETURN with the RETURN itself:

       JUMP @L            RETURN r
       ...          →     ...
       @L: RETURN r

   After inlining, labels that are no longer targeted by any jump (and are
   not reachable via fall-through) are removed along with their now-dead
   RETURN instruction.

   This is the terminal-instruction analogue of jump threading.  It arises
   when a CFG join block whose only content is a return is lowered to a
   label followed by RETURN, with predecessor blocks jumping to it.  Jump
   threading handles the case where the intermediate block ends in a JUMP;
   this pass handles the case where it ends in a RETURN.

   Only unconditional jumps are handled — a conditional jump to a RETURN
   cannot be inlined without duplicating the RETURN on the fall-through
   path, which is a different transformation.

   Does not require a SlotMap — operates entirely on label strings.

6. Conditional-return fusion
   Replaces a conditional jump that leads directly to a RETURN with a
   conditional-return instruction.  Two shapes are handled.

   Pattern A — the conditional's target is a RETURN block:

       JUMP_IF_FALSE cond, @L
       <other arm>
       @L: RETURN v

   with:

       RETURN_IF_FALSE cond, v
       <other arm>
       @L: RETURN v

   Pattern B — the conditional is immediately followed by a RETURN:

       JUMP_IF_TRUE cond, @T
       RETURN v
       ...
       @T:

   with:

       RETURN_IF_FALSE cond, v
       ...
       @T:

   In both cases the conditional jump is replaced by a conditional return:
   when the branch would have been taken (Pattern A) or not taken (Pattern B,
   where the fall-through returns), the fused instruction returns v directly.

   This is the conditional analogue of jump-to-return inlining, which handles
   only unconditional jumps.  A conditional jump to a RETURN cannot be
   inlined by duplicating the RETURN on the fall-through path, but it can be
   fused into a conditional return.

   After fusion, a target label that is no longer referenced and is not
   reachable by fall-through is dead, and its RETURN is removed along with it.

   Does not require a SlotMap — operates entirely on labels and registers.

7. Branch-on-loaded-constant folding
   Replaces a conditional jump whose condition register a preceding load set
   to a literal with the branch the literal decides:

       LOAD_CONST #t r        JUMP @L
       JUMP_IF_TRUE r, @L  →  ...

       LOAD_CONST #f r        (both removed)
       JUMP_IF_TRUE r, @L  →  ...

   (and symmetrically for JUMP_IF_FALSE, with the polarity inverted).

   The condition is known at compile time, so the branch either always jumps
   or never jumps.  A loop rotation peels the loop test into the header and
   copies it to the bottom, so a loop whose test operands are constants has a
   header test that folds to a literal; without this sub-pass that literal is
   loaded and branched on every time the loop is entered, for a direction
   that is already decided.

   The load and the branch must be in the same block, and the branch must read
   the register the load defined.  The load is removed only when the branch was
   the register's sole remaining use, so a register read elsewhere keeps its
   definition.

   Only labels that no jump targets may lie between the load and the branch.  A
   targeted label begins a block that control can enter without executing the
   load, so a load on one side of it does not determine a branch on the other.
   Folding across such a label would delete a load from a block that still
   needs it.

   Does not require a SlotMap — operates entirely on labels and registers.

8. Unreachable-code removal
   Drops the instructions no path from the function's entry can reach.

   A fold that makes a branch unconditional disconnects the arm it no longer
   takes, and that arm stays in the list: VCode has no blocks to remove, and every
   instruction the CFG laid out is emitted in layout order.  After sub-pass 7
   folds `LOAD_CONST #t` / `JUMP_IF_TRUE`, exactly that happens, and the dead arm
   is emitted after the branch that now skips it.  It never executes, but it is
   counted against the instruction budget and a reader of the disassembly has to
   work out which instructions can run.

   Reachability follows labels: a jump or switch edge makes its target reachable
   and a non-terminator falls through.  A conditional jump has both edges, which
   is the part that is easy to get wrong: modelled as a terminator, the arm it
   reaches only by falling through looks unreachable and is deleted.

The eight post-allocation sub-passes are composed and iterated to a joint
fixed point.

Pre-allocation passes
---------------------
coalesce_constants runs *before* slot allocation.  When the same constant
value is loaded by multiple MenaiVCodeLoadConst instructions in a function,
the pass keeps only the first load and replaces all uses of the subsequent
duplicate registers with the first register.  This reduces both the number
of LOAD_CONST instructions emitted and the number of slots needed.

Safety: a duplicate LOAD_CONST is only coalesced with an earlier one when
no labels (branch targets) appear between them in the linear instruction
list.  In VCode's RPO-linearised form with only forward jumps (besides
self-loop back-edges to the entry), the absence of labels between two
instructions means the first dominates the second — any path reaching the
duplicate must have fallen through the first load.  Since SSA guarantees
each register is defined exactly once, the first register's slot retains
the correct value at all use sites.


The instruction order the allocator sees is established earlier, by the CFG
pass MenaiCFGSchedule, which schedules each block into its latest legal order.
That pass is what places a loop-carried update immediately before the back-edge
copy group, which is the shape the allocator's Phase 3b and 3c coalescing
accepts.  This module therefore does no reordering of its own: it eliminates
the same-slot copies that the coalescing produces.
"""


import struct

from menai.vcode.menai_vcode import (
    MenaiVCodeFunction,
    MenaiVCodeInstr,
    MenaiVCodeJump,
    MenaiVCodeJumpIfFalse,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeLoadConst,
    MenaiVCodeCopy,
    MenaiVCodeReg,
    MenaiVCodeReturn,
    MenaiVCodeReturnIf,
    MenaiVCodeApply,
    MenaiVCodeBuiltin,
    MenaiVCodeCall,
    MenaiVCodeGuard,
    MenaiVCodeMakeClosure,
    MenaiVCodeMakeDict,
    MenaiVCodeMakeList,
    MenaiVCodeMakeVector,
    MenaiVCodeMakeSet,
    MenaiVCodeMakeStruct,
    MenaiVCodeMakeEnum,
    MenaiVCodePatchClosure,
    MenaiVCodeRaise,
    MenaiVCodeSwitchInteger,
    MenaiVCodeSwitchEnum,
    MenaiVCodeStructGetIndexed,
    MenaiVCodeStructWithIndexed,
    MenaiVCodeTailApply,
    MenaiVCodeTailCall,
    MenaiVCodeOperand,
    switch_labels,
)
from menai.menai_value import (
    MenaiBoolean,
    MenaiBytes,
    MenaiFloat,
    MenaiInteger,
    MenaiString,
    MenaiStructType,
    MenaiValue,
)
from menai.vcode.menai_vcode_allocator import SlotMap


def _const_key(value: MenaiValue) -> tuple:
    """
    Return a hashable key identifying a constant value for deduplication.

    Scalar types (integer, boolean, string, bytes) are keyed by
    (type_name, value) so that distinct values of the same type compare
    correctly.  A float is keyed by its bit pattern instead, because 0.0 and
    -0.0 compare and hash equal and value keying would give them one entry.
    Struct type descriptors are keyed by (type_name, tag) because they are
    logically identified by their tag and each constructor call site lowers the
    declaration to a fresh descriptor object.  All other types are keyed by
    object identity, matching the bytecode builder's add_constant logic.
    """
    if isinstance(value, MenaiFloat):
        return (type(value).__name__, struct.pack('<d', value.value))

    if isinstance(value, (MenaiInteger, MenaiBoolean, MenaiString, MenaiBytes)):
        return (type(value).__name__, value.value)

    if isinstance(value, MenaiStructType):
        return (type(value).__name__, value.tag)

    return (id(value),)


def _replace_operand(
    operand: MenaiVCodeOperand,
    old_id: int,
    new_reg: MenaiVCodeReg,
) -> MenaiVCodeOperand:
    """
    Return operand with its register replaced when that register is old_id.

    A constant operand names no register, so it is returned unchanged.
    """
    if operand.reg is not None and operand.reg.id == old_id:
        return MenaiVCodeOperand.of_reg(new_reg)

    return operand


def _replace_reg(
    instr: MenaiVCodeInstr,
    old_id: int,
    new_reg: MenaiVCodeReg,
) -> MenaiVCodeInstr:
    """
    Return a copy of instr with every register whose id matches old_id
    replaced by new_reg.  The destination register of a LOAD_CONST is never
    replaced (it is a definition, not a use).
    """
    if isinstance(instr, MenaiVCodeLabel):
        return instr

    if isinstance(instr, MenaiVCodeJump):
        return instr

    if isinstance(instr, MenaiVCodeCopy):
        return MenaiVCodeCopy(
            dst=instr.dst,
            src=new_reg if instr.src.id == old_id else instr.src,
        )

    if isinstance(instr, MenaiVCodeLoadConst):
        return instr

    if isinstance(instr, MenaiVCodeBuiltin):
        return MenaiVCodeBuiltin(
            dst=instr.dst,
            op=instr.op,
            args=tuple(
                MenaiVCodeOperand.of_reg(new_reg)
                if a.reg is not None and a.reg.id == old_id
                else a
                for a in instr.args
            ),
        )

    if isinstance(instr, MenaiVCodeCall):
        return MenaiVCodeCall(
            dst=instr.dst,
            func=MenaiVCodeOperand.of_reg(new_reg)
            if instr.func.reg is not None and instr.func.reg.id == old_id
            else instr.func,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeTailCall):
        return MenaiVCodeTailCall(
            func=MenaiVCodeOperand.of_reg(new_reg)
            if instr.func.reg is not None and instr.func.reg.id == old_id
            else instr.func,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeApply):
        return MenaiVCodeApply(
            dst=instr.dst,
            func=new_reg if instr.func.id == old_id else instr.func,
            arg_list=new_reg if instr.arg_list.id == old_id else instr.arg_list,
        )

    if isinstance(instr, MenaiVCodeTailApply):
        return MenaiVCodeTailApply(
            func=new_reg if instr.func.id == old_id else instr.func,
            arg_list=new_reg if instr.arg_list.id == old_id else instr.arg_list,
        )

    if isinstance(instr, MenaiVCodeMakeClosure):
        return MenaiVCodeMakeClosure(
            dst=instr.dst,
            function=instr.function,
            captures=tuple(
                MenaiVCodeOperand.of_reg(new_reg)
                if c.reg is not None and c.reg.id == old_id
                else c
                for c in instr.captures
            ),
            needs_patching=instr.needs_patching,
        )

    if isinstance(instr, MenaiVCodePatchClosure):
        return MenaiVCodePatchClosure(
            closure=new_reg if instr.closure.id == old_id else instr.closure,
            capture_index=instr.capture_index,
            value=MenaiVCodeOperand.of_reg(new_reg)
            if instr.value.reg is not None and instr.value.reg.id == old_id
            else instr.value,
        )

    if isinstance(instr, MenaiVCodeMakeStruct):
        return MenaiVCodeMakeStruct(
            dst=instr.dst,
            struct_type=instr.struct_type,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeMakeEnum):
        if instr.enum_type.reg is None or instr.enum_type.reg.id != old_id:
            return instr

        return MenaiVCodeMakeEnum(
            dst=instr.dst,
            enum_type=MenaiVCodeOperand.of_reg(new_reg),
            variant_index=instr.variant_index,
        )

    if isinstance(instr, MenaiVCodeMakeList):
        return MenaiVCodeMakeList(
            dst=instr.dst,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeMakeVector):
        return MenaiVCodeMakeVector(
            dst=instr.dst,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeMakeSet):
        return MenaiVCodeMakeSet(
            dst=instr.dst,
            args=tuple(_replace_operand(a, old_id, new_reg) for a in instr.args),
        )

    if isinstance(instr, MenaiVCodeMakeDict):
        return MenaiVCodeMakeDict(
            dst=instr.dst,
            pairs=tuple(
                (
                    _replace_operand(k, old_id, new_reg),
                    _replace_operand(v, old_id, new_reg),
                )
                for k, v in instr.pairs
            ),
        )

    if isinstance(instr, MenaiVCodeStructGetIndexed):
        return MenaiVCodeStructGetIndexed(
            dst=instr.dst,
            struct=new_reg if instr.struct.id == old_id else instr.struct,
            index=instr.index,
        )

    if isinstance(instr, MenaiVCodeStructWithIndexed):
        return MenaiVCodeStructWithIndexed(
            dst=instr.dst,
            struct=new_reg if instr.struct.id == old_id else instr.struct,
            index=instr.index,
            value=new_reg if instr.value.id == old_id else instr.value,
        )

    if isinstance(instr, MenaiVCodeJumpIfTrue):
        return MenaiVCodeJumpIfTrue(
            cond=new_reg if instr.cond.id == old_id else instr.cond,
            label=instr.label,
        )

    if isinstance(instr, MenaiVCodeJumpIfFalse):
        return MenaiVCodeJumpIfFalse(
            cond=new_reg if instr.cond.id == old_id else instr.cond,
            label=instr.label,
        )

    if isinstance(instr, MenaiVCodeSwitchInteger):
        return MenaiVCodeSwitchInteger(
            src=new_reg if instr.src.id == old_id else instr.src,
            min=instr.min,
            labels=instr.labels,
            default_label=instr.default_label,
        )

    if isinstance(instr, MenaiVCodeSwitchEnum):
        return MenaiVCodeSwitchEnum(
            src=new_reg if instr.src.id == old_id else instr.src,
            labels=instr.labels,
            default_label=instr.default_label,
        )

    if isinstance(instr, MenaiVCodeReturn):
        return MenaiVCodeReturn(
            value=MenaiVCodeOperand.of_reg(new_reg)
            if instr.value.reg is not None and instr.value.reg.id == old_id
            else instr.value,
        )

    if isinstance(instr, MenaiVCodeReturnIf):
        return MenaiVCodeReturnIf(
            cond=new_reg if instr.cond.id == old_id else instr.cond,
            value=MenaiVCodeOperand.of_reg(new_reg)
            if instr.value.reg is not None and instr.value.reg.id == old_id
            else instr.value,
            when_true=instr.when_true,
        )

    if isinstance(instr, MenaiVCodeRaise):
        return MenaiVCodeRaise(
            message=MenaiVCodeOperand.of_reg(new_reg)
            if instr.message.reg is not None and instr.message.reg.id == old_id
            else instr.message,
        )

    if isinstance(instr, MenaiVCodeGuard):
        return MenaiVCodeGuard(
            value=new_reg if instr.value.id == old_id else instr.value,
            expected_type=instr.expected_type,
        )

    raise TypeError(
        f"coalesce_constants: unhandled instruction {type(instr).__name__}"
    )


def coalesce_constants(func: MenaiVCodeFunction) -> MenaiVCodeFunction:
    """
    Coalesce duplicate LOAD_CONST instructions in a VCode function.

    When the same constant value is loaded multiple times, keep only the
    first load and replace all uses of subsequent duplicate registers with
    the first register.  This reduces the number of LOAD_CONST instructions
    and the number of slots needed.

    A duplicate is only coalesced with an earlier load when no labels (branch
    targets) appear between them, ensuring the first load dominates the
    duplicate (see the module docstring for the full safety argument).

    Args:
        func: The VCode function to optimise (before slot allocation).

    Returns:
        A new MenaiVCodeFunction with duplicate constants coalesced.
        Returns func unchanged if no coalescing applies.
    """
    # Map from const key to (reg, instr_index) of the first LOAD_CONST.
    first_load: dict[tuple, tuple[MenaiVCodeReg, int]] = {}

    # Map from duplicate reg id → canonical reg to replace with.
    replacements: dict[int, MenaiVCodeReg] = {}

    # Indices of LOAD_CONST instructions to remove.
    remove_indices: set[int] = set()

    # Hoisted registers survive across self-loop back-edges.  Replacing a
    # hoisted register's uses with a non-hoisted canonical register is unsafe
    # because the slot allocator may reuse the canonical's slot between the
    # back-edge and the next use, corrupting the value on subsequent iterations.
    hoisted_ids: set[int] = set(func.hoisted_reg_ids)

    for idx, instr in enumerate(func.instrs):
        if isinstance(instr, MenaiVCodeLabel):
            # A label is a potential branch target — any first_load entry
            # before this label no longer dominates instructions after it.
            first_load.clear()
            continue

        if not isinstance(instr, MenaiVCodeLoadConst):
            continue

        key = _const_key(instr.value)
        existing = first_load.get(key)
        if existing is None:
            first_load[key] = (instr.dst, idx)
            continue

        canonical_reg, _ = existing
        if instr.dst.id in hoisted_ids and canonical_reg.id not in hoisted_ids:
            continue

        replacements[instr.dst.id] = canonical_reg
        remove_indices.add(idx)

    if not replacements:
        return func

    new_instrs: list[MenaiVCodeInstr] = []
    for idx, instr in enumerate(func.instrs):
        if idx in remove_indices:
            continue

        # Check if this instruction uses any register being replaced.
        _, uses = _defs_uses(instr)
        if not any(r_id in replacements for r_id in uses):
            new_instrs.append(instr)
            continue

        # Replace all relevant registers.  When multiple replacements apply
        # to one instruction, apply them one at a time.
        result = instr
        for old_id, new_reg in replacements.items():
            if old_id in uses:
                result = _replace_reg(result, old_id, new_reg)

        new_instrs.append(result)

    return MenaiVCodeFunction(
        instrs=tuple(new_instrs),
        params=func.params,
        free_vars=func.free_vars,
        param_reg_ids=func.param_reg_ids,
        free_var_reg_ids=func.free_var_reg_ids,
        loop_param_reg_ids=func.loop_param_reg_ids,
        hoisted_reg_ids=func.hoisted_reg_ids,
        is_variadic=func.is_variadic,
        binding_name=func.binding_name,
        reg_count=func.reg_count,
        source_line=func.source_line,
        source_file=func.source_file,
    )


# Instruction types that unconditionally transfer control and do not
# fall through to the next instruction.
_no_fallthrough_types = (
    MenaiVCodeJump,
    MenaiVCodeSwitchInteger,
    MenaiVCodeSwitchEnum,
    MenaiVCodeReturn,
    MenaiVCodeTailCall,
    MenaiVCodeTailApply,
    MenaiVCodeRaise,
)


def _defs_uses(instr: MenaiVCodeInstr) -> tuple[list[int], list[int]]:
    """
    Return (defs, uses) — lists of register ids defined and used by instr.

    This mirrors the allocator's _defs_uses but is duplicated here to keep
    the peephole module self-contained and avoid a cross-module dependency
    on an internal helper.
    """
    if isinstance(instr, MenaiVCodeLabel):
        return [], []

    if isinstance(instr, MenaiVCodeCopy):
        return [instr.dst.id], [instr.src.id]

    if isinstance(instr, MenaiVCodeLoadConst):
        return [instr.dst.id], []

    if isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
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

    if isinstance(instr, MenaiVCodeGuard):
        return [], [instr.value.id]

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

    # MenaiVCodeJump: no register references.
    return [], []


def peephole(func: MenaiVCodeFunction, slot_map: SlotMap) -> MenaiVCodeFunction:
    """
    Apply peephole optimisations to func, iterating to a fixed point.

    Args:
        func:     The VCode function to optimise.
        slot_map: The slot allocation for func (needed for copy elimination).

    Returns:
        A new MenaiVCodeFunction with redundant instructions removed.
        Returns func unchanged if no optimisations apply.
    """
    instrs = list(func.instrs)
    changed = True
    while changed:
        changed = False
        instrs, c = _eliminate_self_copies(instrs, slot_map)
        changed = changed or c
        instrs, c = _eliminate_entry_fallthrough(instrs)
        changed = changed or c
        instrs, c = _eliminate_jump_over_jump(instrs)
        changed = changed or c
        instrs, c = _fold_branch_on_loaded_constant(instrs)
        changed = changed or c
        instrs, c = _fold_branch_load_return(instrs, slot_map)
        changed = changed or c
        instrs, c = _thread_jumps(instrs)
        changed = changed or c
        instrs, c = _inline_jump_to_return(instrs)
        changed = changed or c
        instrs, c = _fold_conditional_return(instrs)
        changed = changed or c
        instrs, c = _fold_branch_on_constant(instrs)
        changed = changed or c
        instrs, c = _remove_unreachable(instrs)
        changed = changed or c

    if instrs is func.instrs:
        return func

    return MenaiVCodeFunction(
        instrs=tuple(instrs),
        params=func.params,
        free_vars=func.free_vars,
        param_reg_ids=func.param_reg_ids,
        free_var_reg_ids=func.free_var_reg_ids,
        loop_param_reg_ids=func.loop_param_reg_ids,
        hoisted_reg_ids=func.hoisted_reg_ids,
        is_variadic=func.is_variadic,
        binding_name=func.binding_name,
        reg_count=func.reg_count,
        source_line=func.source_line,
        source_file=func.source_file,
    )


def _eliminate_self_copies(
    instrs: list[MenaiVCodeInstr],
    slot_map: SlotMap,
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Remove MenaiVCodeCopy instructions where src and dst share a slot.

    These are produced by phi elimination when the incoming value and the
    phi result were assigned the same slot by the allocator.

    Copying a slot onto itself is the no-op this pass relies on.  A copy
    that consumed its source would not be one, so the rule belongs to the
    copy and not to the shape of the instruction.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    for instr in instrs:
        if (
            isinstance(instr, MenaiVCodeCopy)
            and slot_map.slots.get(instr.dst.id) == slot_map.slots.get(instr.src.id)
        ):
            changed = True

        else:
            result.append(instr)

    return result, changed


def _eliminate_entry_fallthrough(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Remove a self-loop jump that falls through to its target label.

    Loop rotation places a rotated test block immediately after the loop body
    block that back-edges to it, so the self-loop's jump is a fall-through to
    that block's label.  Removing the jump lets the rotated test run directly
    with no branch, which is the point of the rotation.  A loop with several
    back-edges has one such test block per back-edge, each eliminated
    independently.

    The jump is only removed when its target label is the next thing in the
    stream (possibly with other labels in between).  When the self-loop
    targets the function entry (the unrotated case), the jump targets the
    "__entry__" sentinel, which has no label in the stream, so the jump is
    left untouched.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    i = 0
    while i < len(instrs):
        instr = instrs[i]
        if isinstance(instr, MenaiVCodeJump) and instr.is_self_loop:
            j = i + 1
            falls_through = False
            while j < len(instrs):
                next_instr = instrs[j]
                if not isinstance(next_instr, MenaiVCodeLabel):
                    break

                if next_instr.name == instr.label:
                    falls_through = True

                j += 1

            if falls_through:
                changed = True
                i += 1
                continue

        result.append(instr)
        i += 1

    return result, changed


def _eliminate_jump_over_jump(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Replace JUMP_IF_TRUE/FALSE @L1 immediately followed by JUMP @L2 with
    the inverted conditional JUMP_IF_FALSE/TRUE @L2, removing the JUMP.

    The conditional and the unconditional jump must be in the same block, so the
    scan skips intervening labels only while no jump targets them.  A targeted
    label begins a block that control can enter without executing the
    conditional, and the jump that follows it is that block's own exit rather
    than the conditional's not-taken arm.  Consuming it here would strip the
    block of its exit, so that entering it at the label runs on into whatever
    the jump's own target block was followed by.

    The inversion is only valid when the conditional's not-taken target is
    the block that follows the removed JUMP.  The original pair is

        JUMP_IF_FALSE cond, @F
        JUMP @T

    whose false path goes to @F and whose true path goes to @T.  Inverting
    to JUMP_IF_TRUE cond, @T leaves the false path to fall through, so the
    fall-through block must be @F (and symmetrically for JUMP_IF_TRUE).  If
    it is not — or there is no following label at all, so the fall-through
    would run off the end of the function — the pattern is not rewritten.

    After removing the unconditional jump, any labels that pointed to it
    are left in place (they now point to the next real instruction), which
    is correct.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    targets = _jump_targets(instrs)
    i = 0
    while i < len(instrs):
        instr = instrs[i]
        if isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            # Look ahead past any labels to find the next non-label instruction,
            # stopping at a label another jump targets.
            j = i + 1
            entered_elsewhere = False
            while j < len(instrs) and isinstance(instrs[j], MenaiVCodeLabel):
                label = instrs[j]
                assert isinstance(label, MenaiVCodeLabel)
                if label.name in targets:
                    entered_elsewhere = True
                    break

                j += 1

            if (
                not entered_elsewhere
                and j < len(instrs)
                and isinstance(instrs[j], MenaiVCodeJump)
            ):
                jump = instrs[j]
                assert isinstance(jump, MenaiVCodeJump)
                if jump.is_self_loop:
                    result.append(instr)
                    i += 1
                    continue

                # The fall-through target is the first label after the JUMP.
                # The inversion is only safe when it matches the conditional's
                # not-taken target.
                fallthrough_label: str | None = None
                k = j + 1
                while k < len(instrs):
                    candidate = instrs[k]
                    if isinstance(candidate, MenaiVCodeLabel):
                        fallthrough_label = candidate.name
                        break

                    k += 1

                if fallthrough_label != instr.label:
                    result.append(instr)
                    i += 1
                    continue

                # Found the pattern — invert the conditional and drop the JUMP.
                if isinstance(instr, MenaiVCodeJumpIfTrue):
                    result.append(MenaiVCodeJumpIfFalse(
                        cond=instr.cond, label=jump.label
                    ))

                else:
                    result.append(MenaiVCodeJumpIfTrue(
                        cond=instr.cond, label=jump.label
                    ))

                # Emit any intervening labels (they now sit between the new
                # conditional and whatever follows the removed JUMP).
                for k in range(i + 1, j):
                    result.append(instrs[k])

                # Skip past the JUMP.
                i = j + 1
                changed = True
                continue

        result.append(instr)
        i += 1

    return result, changed


def _fold_branch_load_return(
    instrs: list[MenaiVCodeInstr],
    slot_map: SlotMap,
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Fold JUMP_IF_TRUE/FALSE r / LOAD_CONST bool / RETURN r2 into
    JUMP_IF_TRUE/FALSE r / RETURN r.

    When a conditional branch is immediately followed by a LOAD_CONST of the
    complementary boolean and then a RETURN of that constant, the load is
    redundant: the condition register already holds the correct value (we only
    reach the load because the branch was not taken, meaning the condition was
    false for JUMP_IF_TRUE, or true for JUMP_IF_FALSE).

    The LOAD_CONST destination and RETURN source must share a slot so that
    we know the RETURN is returning the loaded constant and nothing else.
    The loaded constant must be the boolean value the condition register is
    known to hold at that point (#f after JUMP_IF_TRUE, #t after
    JUMP_IF_FALSE).

    The three instructions must be in one block.  The premise above is that the
    load is reached only by falling through the branch, so a label between them
    that any jump targets ends the scan: control can enter there without
    executing the branch, and the load and the return it feeds are then not the
    branch's not-taken arm.  The branch's own target label counts here for the
    same reason — entering at it means the branch was taken.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    targets = _jump_targets(instrs)
    i = 0

    while i < len(instrs):
        instr = instrs[i]

        if not isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            result.append(instr)
            i += 1
            continue

        # JUMP_IF_TRUE  r: taken when r is true  → fall-through when r is #f
        # JUMP_IF_FALSE r: taken when r is false → fall-through when r is #t
        expected_bool = not isinstance(instr, MenaiVCodeJumpIfTrue)

        # Find the LOAD_CONST that follows the branch in its block.
        j = _next_instr_in_block(instrs, i, targets)
        if j is None or not isinstance(instrs[j], MenaiVCodeLoadConst):
            result.append(instr)
            i += 1
            continue

        load = instrs[j]
        assert isinstance(load, MenaiVCodeLoadConst)

        # The loaded constant must be the expected boolean.
        if not (isinstance(load.value, MenaiBoolean) and load.value.value == expected_bool):
            result.append(instr)
            i += 1
            continue

        # Find the RETURN that follows the load in the same block.
        k = _next_instr_in_block(instrs, j, targets)
        if k is None or not isinstance(instrs[k], MenaiVCodeReturn):
            result.append(instr)
            i += 1
            continue

        ret = instrs[k]
        assert isinstance(ret, MenaiVCodeReturn)

        # The RETURN source must share a slot with the LOAD_CONST destination
        # (they may be different registers that the allocator assigned the same slot).
        load_slot = slot_map.slots.get(load.dst.id)
        # A constant return value has no register slot, so this pattern cannot
        # apply — the value is already folded into the RETURN.
        ret_slot = (
            slot_map.slots.get(ret.value.reg.id)
            if ret.value.reg is not None
            else None
        )
        if load_slot != ret_slot:
            result.append(instr)
            i += 1
            continue

        # Pattern matched.  Emit the branch unchanged, emit any intervening
        # labels between the branch and the LOAD_CONST, drop the LOAD_CONST,
        # emit any intervening labels between LOAD_CONST and RETURN, then
        # emit RETURN using the condition register directly.
        result.append(instr)
        for m in range(i + 1, j):
            result.append(instrs[m])   # labels between branch and load

        for m in range(j + 1, k):
            result.append(instrs[m])   # labels between load and return

        result.append(MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(instr.cond)))
        i = k + 1
        changed = True

    return result, changed


def _fold_branch_on_constant(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Fold a branch on a register that a preceding load set to a constant.

    `LOAD_TRUE r` / `JUMP_IF_TRUE r label` is an unconditional jump to label:
    the condition is known.  `LOAD_FALSE r` / `JUMP_IF_TRUE r label` never
    jumps, so both instructions are removed and control falls through.

    The load and the branch must be in the same block, and the branch must read
    the register the load defined.  The load is removed only when the branch is
    the register's sole remaining use, so a register read elsewhere keeps its
    definition.

    Only labels that no jump targets may lie between the load and the branch.
    A targeted label begins a block that control can enter without executing
    the load, so a load on one side of it does not determine a branch on the
    other: the two are unrelated, and folding would delete the load from a
    block that still needs it.

    This is the branch counterpart of _fold_branch_load_return: that pass folds
    a branch whose fall-through returns the complement of its condition, while
    this one folds a branch whose condition is a literal.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    i = 0
    targets = _jump_targets(instrs)

    while i < len(instrs):
        instr = instrs[i]

        if not isinstance(instr, MenaiVCodeLoadConst):
            result.append(instr)
            i += 1
            continue

        if not isinstance(instr.value, MenaiBoolean):
            result.append(instr)
            i += 1
            continue

        j = _next_instr_in_block(instrs, i, targets)
        if j is None:
            result.append(instr)
            i += 1
            continue

        branch = instrs[j]
        if not isinstance(branch, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            result.append(instr)
            i += 1
            continue

        if branch.cond.id != instr.dst.id:
            result.append(instr)
            i += 1
            continue

        # The load must be the register's only definition reaching the branch,
        # and the branch its only use, so removing the load cannot strand a
        # reader.
        if _count_uses(instrs, instr.dst.id) != 1:
            result.append(instr)
            i += 1
            continue

        taken = instr.value.value
        if isinstance(branch, MenaiVCodeJumpIfFalse):
            taken = not taken

        # Labels between the load and the branch stay: a jump may target them.
        result.extend(instrs[i + 1:j])
        if taken:
            result.append(MenaiVCodeJump(label=branch.label))

        i = j + 1
        changed = True

    return result, changed


def _remove_unreachable(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Drop the instructions no path from the function's entry can reach.

    A fold that makes a branch unconditional disconnects the arm it no longer
    takes, and that arm stays in the list: VCode has no blocks to remove, and
    every instruction the CFG laid out is emitted in layout order.  Those
    instructions are then reachable only from an entry point nothing jumps to, so
    they never execute — but they are emitted, they count against the instruction
    budget, and a reader of the disassembly has to work out for itself which of
    them can run.

    Reachability follows the labels: a jump or a switch edge makes its target
    reachable, and an instruction that is not a terminator falls through to the
    next.  A label is kept exactly when control can arrive at it.

    Nothing is removed unless every label a surviving instruction names is still
    present.  A function whose jumps name labels that are not in the list is
    already malformed, and deleting on incomplete reachability information would
    turn that into silently missing code.
    """
    if not instrs:
        return instrs, False

    label_index: dict[str, int] = {}
    for index, instr in enumerate(instrs):
        if isinstance(instr, MenaiVCodeLabel):
            label_index[instr.name] = index

    reachable: set[int] = set()
    pending = [0]
    while pending:
        index = pending.pop()
        if index in reachable or index >= len(instrs) or index < 0:
            continue

        reachable.add(index)
        targets, falls_through = _successors(instrs[index])
        if falls_through:
            pending.append(index + 1)

        for name in targets:
            target = label_index.get(name)
            if target is None:
                return instrs, False

            pending.append(target)

    if len(reachable) == len(instrs):
        return instrs, False

    kept = [instr for index, instr in enumerate(instrs) if index in reachable]
    return kept, True


def _successors(instr: MenaiVCodeInstr) -> tuple[tuple[str, ...], bool]:
    """
    Return the labels this instruction can jump to, and whether it falls through.

    The fall-through flag is not optional bookkeeping: a conditional jump has
    both edges, and a pass that models it as a terminal deletes the arm it
    reaches by falling through.  Every instruction that is not a terminator
    falls through to the next one.
    """
    if isinstance(instr, MenaiVCodeJump):
        return (instr.label,), False

    if isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
        return (instr.label,), True

    if isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
        return switch_labels(instr), False

    if isinstance(
        instr,
        (MenaiVCodeReturn, MenaiVCodeRaise, MenaiVCodeTailCall, MenaiVCodeTailApply),
    ):
        return (), False

    return (), True


def _fold_branch_on_loaded_constant(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Fold a conditional jump whose condition a preceding load set to a literal.

    `LOAD_CONST #t r` / `JUMP_IF_TRUE r label` is an unconditional jump to
    label: the condition is known.  `LOAD_CONST #f r` / `JUMP_IF_TRUE r label`
    never jumps, so both instructions are removed and control falls through.
    JUMP_IF_FALSE is handled by inverting the polarity.

    The load and the branch must be in the same block, and the branch must read
    the register the load defined.  The load is removed only when the branch is
    the register's sole remaining use, so a register read elsewhere keeps its
    definition.

    Only labels that no jump targets may lie between the load and the branch.
    A targeted label begins a block that control can enter without executing
    the load, so a load on one side of it does not determine a branch on the
    other: the two are unrelated, and folding would delete the load from a
    block that still needs it.

    This is the loaded-literal counterpart of _fold_branch_on_constant, which
    folds a branch whose condition is a literal operand.  A branch condition is
    always a register (the bytecode encodes it as a slot), so a condition that
    is known only because a preceding load made it so reaches here rather than
    there.  It is what removes the peeled header test of a rotated loop whose
    test operands are constants.
    """
    result: list[MenaiVCodeInstr] = []
    changed = False
    i = 0
    targets = _jump_targets(instrs)

    while i < len(instrs):
        instr = instrs[i]

        if not isinstance(instr, MenaiVCodeLoadConst):
            result.append(instr)
            i += 1
            continue

        if not isinstance(instr.value, MenaiBoolean):
            result.append(instr)
            i += 1
            continue

        j = _next_instr_in_block(instrs, i, targets)
        if j is None:
            result.append(instr)
            i += 1
            continue

        branch = instrs[j]
        if not isinstance(branch, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            result.append(instr)
            i += 1
            continue

        if branch.cond.id != instr.dst.id:
            result.append(instr)
            i += 1
            continue

        # The load must be the register's only remaining use, so removing it
        # cannot strand a reader.
        if _count_uses(instrs, instr.dst.id) != 1:
            result.append(instr)
            i += 1
            continue

        taken = instr.value.value
        if isinstance(branch, MenaiVCodeJumpIfFalse):
            taken = not taken

        # Labels between the load and the branch stay: a jump may target them.
        result.extend(instrs[i + 1:j])
        if taken:
            result.append(MenaiVCodeJump(label=branch.label))

        i = j + 1
        changed = True

    return result, changed


def _jump_targets(instrs: list[MenaiVCodeInstr]) -> set[str]:
    """
    Return the names of every label that an instruction in instrs can jump to.

    This covers the targets of unconditional and conditional jumps and both
    arms of a switch.  The "__entry__" sentinel is not included: it is resolved
    by the bytecode emitter rather than appearing as a label in the stream, so
    it can never be an intervening label here.
    """
    targets: set[str] = set()
    for instr in instrs:
        if isinstance(instr, (MenaiVCodeJump, MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            targets.add(instr.label)

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            targets.update(switch_labels(instr))

    return targets


def _next_instr_in_block(
    instrs: list[MenaiVCodeInstr],
    index: int,
    targets: set[str],
) -> int | None:
    """
    Return the index of the instruction that follows instrs[index] in its block.

    Labels carry no runtime effect, so the scan steps over them.  It stops,
    returning None, at a label that a jump targets: such a label begins a block
    that control can enter without executing instrs[index], so the instruction
    beyond it is not reached from here.  It also returns None if the scan runs
    off the end of the list.

    Callers that pair an instruction with a later one use this to require that
    both are in the same block.  Treating a targeted label as transparent would
    let an instruction be paired with one in an unrelated block.
    """
    j = index + 1
    while j < len(instrs):
        instr = instrs[j]
        if not isinstance(instr, MenaiVCodeLabel):
            return j

        if instr.name in targets:
            return None

        j += 1

    return None


def _count_uses(instrs: list[MenaiVCodeInstr], reg_id: int) -> int:
    """Return the number of instructions that read reg_id."""
    count = 0
    for instr in instrs:
        _, uses = _defs_uses(instr)
        if reg_id in uses:
            count += 1

    return count


def _thread_jumps(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Thread jumps through labels that are immediately followed by an
    unconditional JUMP.

    When a label L is immediately followed by JUMP @M (with no other
    instructions between them), every jump targeting L can be rewritten to
    target M directly, bypassing the intermediate JUMP.  After rewriting,
    labels that are no longer targeted by any jump are removed along with
    their now-dead JUMP instruction.

    Transitive chains (L -> M -> N) are resolved to the ultimate target in
    a single pass by following the redirect map to a fixed point per label.

    The __entry__ sentinel label is never threaded through — it is always
    a valid direct target and may not appear as a label instruction in the
    stream (it is resolved specially by the bytecode emitter).
    """
    # Build a map: label name -> index of the next non-label instruction.
    label_to_target: dict[str, str | None] = {}

    for i, instr in enumerate(instrs):
        if not isinstance(instr, MenaiVCodeLabel):
            continue

        # Find the next non-label instruction after this label.
        j = i + 1
        while j < len(instrs) and isinstance(instrs[j], MenaiVCodeLabel):
            j += 1

        if j < len(instrs) and isinstance(instrs[j], MenaiVCodeJump):
            jump = instrs[j]
            assert isinstance(jump, MenaiVCodeJump)
            label_to_target[instr.name] = jump.label

        else:
            label_to_target[instr.name] = None

    if not any(v is not None for v in label_to_target.values()):
        return instrs, False

    # Resolve transitive chains to their ultimate target.
    def resolve(label: str, seen: set[str] | None = None) -> str:
        if seen is None:
            seen = set()

        if label in seen or label not in label_to_target:
            return label

        target = label_to_target[label]
        if target is None:
            return label

        seen.add(label)
        return resolve(target, seen)

    redirect: dict[str, str] = {}
    for label, target in label_to_target.items():
        if target is None:
            continue

        ultimate = resolve(target)
        if ultimate != label:
            redirect[label] = ultimate

    if not redirect:
        return instrs, False

    # Collect all labels still reachable after rewriting — either targeted
    # by some jump or reachable via fall-through from the preceding
    # instruction.  A label reachable via fall-through cannot be removed
    # even if no jump targets it, because execution falls into it.
    targeted_labels: set[str] = set()

    # Labels targeted by jumps (using rewritten targets).
    for instr in instrs:
        if isinstance(instr, MenaiVCodeJump):
            targeted_labels.add(redirect.get(instr.label, instr.label))

        elif isinstance(instr, MenaiVCodeJumpIfTrue):
            targeted_labels.add(redirect.get(instr.label, instr.label))

        elif isinstance(instr, MenaiVCodeJumpIfFalse):
            targeted_labels.add(redirect.get(instr.label, instr.label))

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            targeted_labels.update(
                redirect.get(label, label) for label in switch_labels(instr)
            )

    # Labels reachable via fall-through.  A label is reachable via
    # fall-through if the preceding non-label instruction is not an
    # unconditional control transfer.  Conditional jumps DO fall through.
    #
    # A label at the start of the instruction list is the function entry:
    # execution begins there unconditionally, so it is reachable even though
    # there is no preceding instruction to fall through from.
    prev: MenaiVCodeInstr | None = None
    for index, instr in enumerate(instrs):
        if isinstance(instr, MenaiVCodeLabel):
            if index == 0:
                targeted_labels.add(instr.name)

            elif prev is not None and not isinstance(prev, _no_fallthrough_types):
                targeted_labels.add(instr.name)

        else:
            prev = instr

    # Emit the new instruction list, rewriting jump targets and removing
    # dead labels + their associated JUMP.
    result: list[MenaiVCodeInstr] = []
    changed = False
    i = 0
    while i < len(instrs):
        instr = instrs[i]

        if isinstance(instr, MenaiVCodeLabel):
            # If this label is followed by a JUMP and is no longer targeted
            # after rewriting, remove both the label and the JUMP.
            if instr.name in redirect:
                j = i + 1
                while j < len(instrs) and isinstance(instrs[j], MenaiVCodeLabel):
                    j += 1

                if j < len(instrs) and isinstance(instrs[j], MenaiVCodeJump):
                    if instr.name not in targeted_labels:
                        changed = True
                        i = j + 1
                        continue

                    # Label is still targeted — keep it, but rewrite the
                    # following JUMP to its ultimate target.
                    result.append(instr)
                    jump = instrs[j]
                    assert isinstance(jump, MenaiVCodeJump)
                    new_label = redirect.get(jump.label, jump.label)
                    if new_label != jump.label:
                        changed = True
                        result.append(MenaiVCodeJump(label=new_label))

                    else:
                        result.append(jump)

                    i = j + 1
                    continue

                result.append(instr)
                i += 1
                continue

            result.append(instr)
            i += 1
            continue

        if isinstance(instr, MenaiVCodeJump):
            new_label = redirect.get(instr.label, instr.label)
            if new_label != instr.label:
                changed = True
                result.append(MenaiVCodeJump(label=new_label))

            else:
                result.append(instr)

        elif isinstance(instr, MenaiVCodeJumpIfTrue):
            new_label = redirect.get(instr.label, instr.label)
            if new_label != instr.label:
                changed = True
                result.append(MenaiVCodeJumpIfTrue(cond=instr.cond, label=new_label))

            else:
                result.append(instr)

        elif isinstance(instr, MenaiVCodeJumpIfFalse):
            new_label = redirect.get(instr.label, instr.label)
            if new_label != instr.label:
                changed = True
                result.append(MenaiVCodeJumpIfFalse(cond=instr.cond, label=new_label))

            else:
                result.append(instr)

        elif isinstance(instr, MenaiVCodeSwitchInteger):
            new_default = redirect.get(instr.default_label, instr.default_label)
            new_labels = tuple(redirect.get(l, l) for l in instr.labels)
            if new_default != instr.default_label or any(
                nl != l for nl, l in zip(new_labels, instr.labels)
            ):
                changed = True
                result.append(MenaiVCodeSwitchInteger(
                    src=instr.src,
                    min=instr.min,
                    labels=new_labels,
                    default_label=new_default,
                ))

            else:
                result.append(instr)

        elif isinstance(instr, MenaiVCodeSwitchEnum):
            new_enum_default = (
                redirect.get(instr.default_label, instr.default_label)
                if instr.default_label is not None
                else None
            )
            new_labels = tuple(redirect.get(l, l) for l in instr.labels)
            if new_enum_default != instr.default_label or any(
                nl != l for nl, l in zip(new_labels, instr.labels)
            ):
                changed = True
                result.append(MenaiVCodeSwitchEnum(
                    src=instr.src,
                    labels=new_labels,
                    default_label=new_enum_default,
                ))

            else:
                result.append(instr)

        else:
            result.append(instr)

        i += 1

    return result, changed


def _inline_jump_to_return(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Inline an unconditional JUMP that targets a label immediately followed
    by a RETURN.

    When a label L is immediately followed (possibly after further labels)
    by RETURN r, every unconditional JUMP @L can be replaced by RETURN r
    directly, eliminating the jump.  After rewriting, labels that are no
    longer targeted by any jump (and are not reachable via fall-through)
    are removed along with their now-dead RETURN instruction.

    This is the terminal-instruction analogue of jump threading: where
    jump threading retargets a jump through a label followed by another
    JUMP, this pass replaces the jump outright with the terminal RETURN
    that the label introduces.  It arises when a CFG join block whose only
    content is a return is lowered to a label followed by RETURN, with
    predecessor blocks jumping to it.

    Only unconditional jumps are handled.  A conditional jump to a RETURN
    cannot be inlined without duplicating the RETURN on the fall-through
    path, which is a different transformation and not performed here.

    The __entry__ sentinel label is never threaded through — it is always
    a valid direct target and may not appear as a label instruction in the
    stream (it is resolved specially by the bytecode emitter).
    """
    # Build a map: label name -> the RETURN instruction that immediately
    # follows the label (skipping any further consecutive labels).
    label_to_return: dict[str, MenaiVCodeReturn] = {}

    for i, instr in enumerate(instrs):
        if not isinstance(instr, MenaiVCodeLabel):
            continue

        if instr.name == "__entry__":
            continue

        j = i + 1
        while j < len(instrs) and isinstance(instrs[j], MenaiVCodeLabel):
            j += 1

        if j >= len(instrs):
            continue

        target = instrs[j]
        if isinstance(target, MenaiVCodeReturn):
            label_to_return[instr.name] = target

    if not label_to_return:
        return instrs, False

    # Rewrite unconditional jumps whose target introduces a RETURN.
    rewritten: list[MenaiVCodeInstr] = []
    changed = False
    for instr in instrs:
        if isinstance(instr, MenaiVCodeJump) and instr.label in label_to_return:
            ret = label_to_return[instr.label]
            rewritten.append(MenaiVCodeReturn(value=ret.value))
            changed = True

        else:
            rewritten.append(instr)

    if not changed:
        return instrs, False

    # Compute the set of labels that are still live after rewriting: either
    # targeted by some jump/switch, or reachable via fall-through from the
    # preceding non-label instruction.
    live_labels: set[str] = set()

    for instr in rewritten:
        if isinstance(instr, MenaiVCodeJump):
            live_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfTrue):
            live_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfFalse):
            live_labels.add(instr.label)

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            live_labels.update(switch_labels(instr))

    # A label at the start of the instruction list is the function entry:
    # execution begins there unconditionally, so it is live even though there
    # is no preceding instruction to fall through from.  Without this the
    # leading label run is treated as dead, and the run and the RETURN it
    # introduces are dropped — deleting the whole function body.
    prev: MenaiVCodeInstr | None = None
    for index, instr in enumerate(rewritten):
        if isinstance(instr, MenaiVCodeLabel):
            if index == 0:
                live_labels.add(instr.name)

            elif prev is not None and not isinstance(prev, _no_fallthrough_types):
                live_labels.add(instr.name)

        else:
            prev = instr

    # Emit the final instruction list, dropping any run of consecutive
    # labels followed by a RETURN when none of the labels is live.  The
    # RETURN is dead in that case because it is only reachable through the
    # dropped labels.
    result: list[MenaiVCodeInstr] = []
    i = 0
    while i < len(rewritten):
        instr = rewritten[i]

        if isinstance(instr, MenaiVCodeLabel):
            j = i
            run_is_live = False
            while j < len(rewritten):
                label = rewritten[j]
                if not isinstance(label, MenaiVCodeLabel):
                    break

                if label.name in live_labels:
                    run_is_live = True

                j += 1

            if (
                j < len(rewritten)
                and isinstance(rewritten[j], MenaiVCodeReturn)
                and not run_is_live
            ):
                i = j + 1
                continue

            # The whole run of consecutive labels is one unit: if any label
            # in it is live, every label in the run and the RETURN that
            # follows must be kept.  Dropping the RETURN because a later
            # label in the same run is not itself targeted would leave the
            # live label with no instruction after it, so a jump to it would
            # resolve past the end of the function.
            result.extend(rewritten[i:j])
            i = j
            continue

        result.append(instr)
        i += 1

    return result, True


def _fold_conditional_return(
    instrs: list[MenaiVCodeInstr],
) -> tuple[list[MenaiVCodeInstr], bool]:
    """
    Fuse a conditional jump that leads directly to a RETURN into a single
    conditional-return instruction.

    Two shapes are handled.  In both, the RETURN that the conditional reaches
    is folded into the conditional, replacing the conditional jump with a
    conditional return.

    Pattern A — the conditional's target is a RETURN block:

        JUMP_IF_FALSE cond, @L
        <other arm>
        @L: RETURN v

    becomes:

        RETURN_IF_FALSE cond, v
        <other arm>
        @L: RETURN v

    Here the taken path returns v directly instead of jumping to a block whose
    only content is `RETURN v`.  The `@L: RETURN v` block is left in place: it
    remains correct for any other predecessor that jumps to @L, and when @L is
    no longer targeted it is removed by the dead-label cleanup below.

    Pattern B — the conditional is immediately followed by a RETURN:

        JUMP_IF_TRUE cond, @T
        RETURN v
        ...
        @T:

    becomes:

        RETURN_IF_FALSE cond, v
        ...
        @T:

    Here the fall-through path returns v, so the polarity inverts: the fused
    instruction returns when the branch would NOT have been taken.  The RETURN
    is consumed by the fused instruction.  This shape is only matched when no
    label sits between the conditional and the RETURN, so the RETURN is
    reachable only by fall-through and no other predecessor can target it.

    This is the conditional analogue of jump-to-return inlining, which handles
    only unconditional jumps.  A conditional jump to a RETURN cannot be inlined
    by duplicating the RETURN on the fall-through path, but it can be fused
    into a conditional return, which is what this pass does.
    """
    # Map: label name -> the RETURN that immediately follows it (skipping any
    # further consecutive labels).
    label_to_return: dict[str, MenaiVCodeReturn] = {}

    # Set of labels targeted by any jump or switch.  Used to decide whether a
    # label between a conditional and a RETURN makes the RETURN reachable from
    # elsewhere (in which case Pattern B must not consume it).
    targeted_labels: set[str] = set()

    for i, instr in enumerate(instrs):
        if isinstance(instr, MenaiVCodeJump):
            targeted_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfTrue):
            targeted_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfFalse):
            targeted_labels.add(instr.label)

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            targeted_labels.update(switch_labels(instr))

        if not isinstance(instr, MenaiVCodeLabel):
            continue

        j = i + 1
        while j < len(instrs) and isinstance(instrs[j], MenaiVCodeLabel):
            j += 1

        if j < len(instrs):
            target = instrs[j]
            if isinstance(target, MenaiVCodeReturn):
                label_to_return[instr.name] = target

    rewritten: list[MenaiVCodeInstr] = []
    changed = False
    i = 0

    while i < len(instrs):
        instr = instrs[i]

        if not isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse)):
            rewritten.append(instr)
            i += 1
            continue

        # Pattern A: the conditional's target is a label immediately followed
        # by a RETURN.  Fuse with that RETURN; the target block is left in
        # place (and cleaned up later if it becomes dead).
        if instr.label in label_to_return:
            ret = label_to_return[instr.label]
            rewritten.append(MenaiVCodeReturnIf(
                cond=instr.cond,
                value=ret.value,
                when_true=isinstance(instr, MenaiVCodeJumpIfTrue),
            ))
            changed = True
            i += 1
            continue

        # Pattern B: the conditional is immediately followed by a RETURN (no
        # targeted label in between, so the RETURN is reachable only by
        # fall-through), and the conditional's target label immediately
        # follows the RETURN.  The fall-through path returns the value, so the
        # polarity inverts: JUMP_IF_TRUE followed by RETURN becomes
        # RETURN_IF_FALSE, and vice versa.  The intervening labels and the
        # RETURN are consumed by the fused instruction, so its fall-through
        # lands on the conditional's target.
        j = i + 1
        while j < len(instrs):
            skipped = instrs[j]
            if not isinstance(skipped, MenaiVCodeLabel):
                break

            if skipped.name in targeted_labels:
                break

            j += 1

        fallthrough_ret: MenaiVCodeInstr | None = instrs[j] if j < len(instrs) else None
        if isinstance(fallthrough_ret, MenaiVCodeReturn):
            k = j + 1
            target_follows_return = False
            while k < len(instrs):
                following = instrs[k]
                if not isinstance(following, MenaiVCodeLabel):
                    break

                if following.name == instr.label:
                    target_follows_return = True

                k += 1

            if target_follows_return:
                rewritten.append(MenaiVCodeReturnIf(
                    cond=instr.cond,
                    value=fallthrough_ret.value,
                    when_true=isinstance(instr, MenaiVCodeJumpIfFalse),
                ))
                changed = True
                i = j + 1
                continue

        rewritten.append(instr)
        i += 1

    if not changed:
        return instrs, False

    # The fused conditional no longer jumps to @L, so @L may now be dead.  A
    # label is live if some remaining jump/switch targets it, or if it is
    # reachable by fall-through from the preceding non-label instruction.
    live_labels: set[str] = set()

    for instr in rewritten:
        if isinstance(instr, MenaiVCodeJump):
            live_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfTrue):
            live_labels.add(instr.label)

        elif isinstance(instr, MenaiVCodeJumpIfFalse):
            live_labels.add(instr.label)

        elif isinstance(instr, (MenaiVCodeSwitchInteger, MenaiVCodeSwitchEnum)):
            live_labels.update(switch_labels(instr))

    prev: MenaiVCodeInstr | None = None
    for instr in rewritten:
        if isinstance(instr, MenaiVCodeLabel):
            if prev is not None and not isinstance(prev, _no_fallthrough_types):
                live_labels.add(instr.name)

        else:
            prev = instr

    # Drop any run of consecutive labels followed by a RETURN when none of the
    # labels is live.  The RETURN is then unreachable: it can only be entered
    # through one of the dropped labels.
    result: list[MenaiVCodeInstr] = []
    i = 0
    while i < len(rewritten):
        instr = rewritten[i]

        if isinstance(instr, MenaiVCodeLabel):
            j = i
            run_is_live = False
            while j < len(rewritten):
                label = rewritten[j]
                if not isinstance(label, MenaiVCodeLabel):
                    break

                if label.name in live_labels:
                    run_is_live = True

                j += 1

            if (
                j < len(rewritten)
                and isinstance(rewritten[j], MenaiVCodeReturn)
                and not run_is_live
            ):
                i = j + 1
                continue

            result.extend(rewritten[i:j])
            i = j
            continue

        result.append(instr)
        i += 1

    return result, True
