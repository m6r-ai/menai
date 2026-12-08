"""
Bytecode emitter for the Menai VM backend.

Translates a MenaiVCodeFunction into a CodeObject ready for execution by
the Menai VM.

This is the final pass of the VM backend pipeline:

    MenaiVCodeFunction
        → coalesce_constants   (deduplicate LOAD_CONST of the same value)
        → fold_constants       (fold constant loads into immediate operands)
        → allocate_slots      (assign virtual registers to slots)
        → peephole            (eliminate redundant copies and jumps)
        → MenaiBytecodeBuilder (emit CodeObject)  ← this file

The emitter has no knowledge of SSA, phi nodes, or liveness.  It simply walks
the flat VCode instruction list and emits the corresponding bytecode, resolving
label references to instruction indices in a back-patch phase.

Copy instructions are treated as a parallel assignment group whenever they
appear consecutively.  This is necessary because phi-elimination and self-loop
TCO both emit groups of copies that must be interpreted as simultaneous
assignments.  A sequencing algorithm detects cycles and breaks them with a
scratch slot so that the sequential bytecode COPY instructions are correct.
"""

import array
import struct
from dataclasses import dataclass, field

from menai.bytecode.menai_bytecode import CodeObject, Opcode, pack_instruction, make_instructions_array
from menai.menai_builtin_registry import BUILTINS
from menai.menai_error import MenaiCodegenError
from menai.menai_value import (
    MenaiBytes,
    MenaiBoolean,
    MenaiDict,
    MenaiFloat,
    MenaiFunction,
    MenaiInteger,
    MenaiList,
    MenaiNone,
    MenaiStructType,
    MenaiEnumType,
    MenaiVector,
    MenaiSet,
    MenaiString,
    MenaiValue,
)
from menai.vcode.menai_vcode import (
    MenaiVCodeApply,
    MenaiVCodeBuiltin,
    MenaiVCodeCall,
    MenaiVCodeFunction,
    MenaiVCodeGuard,
    MenaiVCodeJump,
    MenaiVCodeJumpIfFalse,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeLoadConst,
    MenaiVCodeMakeClosure,
    MenaiVCodeMakeDict,
    MenaiVCodeMakeList,
    MenaiVCodeMakeVector,
    MenaiVCodeMakeSet,
    MenaiVCodeMakeStruct,
    MenaiVCodeMakeEnum,
    MenaiVCodeStructGetIndexed,
    MenaiVCodeStructWithIndexed,
    MenaiVCodeCopy,
    MenaiVCodeOperand,
    MenaiVCodePatchClosure,
    MenaiVCodeRaise,
    MenaiVCodeSwitchInteger,
    MenaiVCodeSwitchEnum,
    MenaiVCodeReg,
    MenaiVCodeReturn,
    MenaiVCodeReturnIf,
    MenaiVCodeTailApply,
    MenaiVCodeTailCall,
)
from menai.vcode.menai_vcode_allocator import (
    SlotMap,
    SlotLiveness,
    allocate_slots,
)
from menai.vcode.menai_vcode_peephole import peephole
from menai.vcode.menai_vcode_peephole import coalesce_constants
from menai.vcode.menai_vcode_fold_constants import fold_constants

from menai.bytecode.menai_bytecode import (
    _OPCODE_SHIFT, _DEST_SHIFT, _SRC0_SHIFT, _SRC1_SHIFT,
    _FIELD_MASK, _OPCODE_MASK,
)


UNARY_OPS = {name: info.opcode for name, info in BUILTINS.items() if info.opcode_arity() == 1}
BINARY_OPS = {name: info.opcode for name, info in BUILTINS.items() if info.opcode_arity() == 2}
TERNARY_OPS = {name: info.opcode for name, info in BUILTINS.items() if info.opcode_arity() == 3}


"""
Maps Menai type names to the corresponding guard opcode.
"""
_GUARD_OPCODES: dict[str, Opcode] = {
    'none': Opcode.ASSERT_NONE,
    'boolean': Opcode.ASSERT_BOOLEAN,
    'integer': Opcode.ASSERT_INTEGER,
    'float': Opcode.ASSERT_FLOAT,
    'string': Opcode.ASSERT_STRING,
    'symbol': Opcode.ASSERT_SYMBOL,
    'list': Opcode.ASSERT_LIST,
    'dict': Opcode.ASSERT_DICT,
    'set': Opcode.ASSERT_SET,
    'function': Opcode.ASSERT_FUNCTION,
    'bytes': Opcode.ASSERT_BYTES,
    'struct': Opcode.ASSERT_STRUCT,
    'structtype': Opcode.ASSERT_STRUCTTYPE,
    'vector': Opcode.ASSERT_VECTOR,
    'enum': Opcode.ASSERT_ENUM,
    'enumtype': Opcode.ASSERT_ENUMTYPE,
}

_FIELD_NAMES = ('opcode', 'dest', 'src0', 'src1', 'src2')

# Jump-table default target for a switch that has none: an enum switch whose arms
# cover every variant of the scrutinee's enum type.  No index can leave such a
# table, so the entry is never selected; the VM reports an internal fault rather
# than jump if one ever is.  A negative value cannot be a real instruction index.
_EXHAUSTIVE_SWITCH_DEFAULT = -1

_SHIFTS = {
    'opcode': _OPCODE_SHIFT,
    'dest':   _DEST_SHIFT,
    'src0':   _SRC0_SHIFT,
    'src1':   _SRC1_SHIFT,
    'src2':   0,
}
_MASKS = {
    'opcode': _OPCODE_MASK,
    'dest':   _FIELD_MASK,
    'src0':   _FIELD_MASK,
    'src1':   _FIELD_MASK,
    'src2':   _FIELD_MASK,
}


def _patch_instruction(instructions: 'array.array[int]', idx: int, field_name: str, value: int) -> None:
    """Patch a single field in a packed instruction word in-place."""
    shift = _SHIFTS[field_name]
    mask = _MASKS[field_name]
    word = instructions[idx]
    word = (word & ~(mask << shift)) | ((value & mask) << shift)
    instructions[idx] = word


@dataclass
class _EmitContext:
    """Mutable state for emitting one MenaiVCodeFunction into a CodeObject."""
    instructions: 'array.array[int]' = field(default_factory=make_instructions_array)
    constants: list[MenaiValue] = field(default_factory=list)
    code_objects: list[CodeObject] = field(default_factory=list)
    jump_tables: list[tuple[int, int, list[int]]] = field(default_factory=list)
    constant_map: dict[tuple, int] = field(default_factory=dict)
    slot_map: SlotMap = field(default_factory=lambda: SlotMap(slots={}, slot_count=0))
    max_outgoing_args: int = 0
    liveness: SlotLiveness | None = None

    def slot_of(self, reg: MenaiVCodeReg) -> int:
        """Get the slot index assigned to reg."""
        return self.slot_map.slot_of(reg)

    def transfers(self, reg: MenaiVCodeReg, instr_idx: int, dst_slot: int) -> bool:
        """
        Return True when reading reg at instr_idx into dst_slot consumes it.

        That is: nothing can observe the value in reg's slot once this
        instruction has read it, so a copy made at such a point can be a MOVE
        instead.

        A register already in dst_slot is not a transfer: moving a slot onto
        itself would clear the value it had just kept.

        The question is asked of the slot, not of the register's position in the
        instruction list.  Position answers it wrongly in both directions.  It
        says no for a parameter, free variable or loop-carried variable, which
        has no defining instruction in the list to be last used, and the whole
        frame is dead after a TAIL_CALL however the list continues.  And it says
        yes where the register's last use in the list sits on a path that does
        not reach this instruction, which is an ordinary shape once a loop's
        back-edge copy and a tail call in the same block read the same register.
        """
        src_slot = self.slot_of(reg)
        if src_slot == dst_slot:
            return False

        if self.liveness is None:
            return False

        return self.liveness.is_dead_after(src_slot, instr_idx)

    def emit(self, opcode: Opcode, src0: int = 0, src1: int = 0, dest: int = 0, src2: int = 0, tag: int = 0) -> int:
        """Emit an instruction and return its index."""
        idx = len(self.instructions)
        self.instructions.append(pack_instruction(int(opcode), dest, src0, src1, src2, tag))
        return idx

    def current_index(self) -> int:
        """Get the index of the next instruction to be emitted."""
        return len(self.instructions)

    def patch(self, instr_index: int, field_name: str, value: int) -> None:
        """Patch the specified field of an instruction."""
        _patch_instruction(self.instructions, instr_index, field_name, value)

    def emit_constant(self, value: MenaiValue, dest: int) -> None:
        """Emit instructions to load a constant value into dest."""
        if isinstance(value, MenaiNone):
            self.emit(Opcode.LOAD_NONE, dest=dest)
            return

        if isinstance(value, MenaiBoolean):
            self.emit(Opcode.LOAD_TRUE if value.value else Opcode.LOAD_FALSE, dest=dest)
            return

        if isinstance(value, MenaiList) and len(value.elements) == 0:
            self.emit(Opcode.LOAD_EMPTY_LIST, dest=dest)
            return

        if isinstance(value, MenaiDict) and len(value.pairs) == 0:
            self.emit(Opcode.LOAD_EMPTY_DICT, dest=dest)
            return

        if isinstance(value, MenaiSet) and len(value.elements) == 0:
            self.emit(Opcode.LOAD_EMPTY_SET, dest=dest)
            return

        if isinstance(value, MenaiVector) and len(value.elements) == 0:
            self.emit(Opcode.LOAD_EMPTY_VECTOR, dest=dest)
            return

        const_idx = self.add_constant(value)
        self.emit(Opcode.LOAD_CONST, const_idx, dest=dest)

    # Maximum index that fits in a 12-bit instruction field.
    _MAX_INDEX = 0xFFF

    def add_constant(self, value: MenaiValue) -> int:
        """Add value to the constant pool if not already present, and return its index."""
        key: tuple

        if isinstance(value, MenaiFloat):
            # A float is keyed by its bit pattern, not its value: 0.0 and -0.0
            # compare and hash equal in the host language, so value keying would
            # give them one pool entry and one literal would silently take the
            # other's sign.
            key = (type(value).__name__, struct.pack('<d', value.value))

        elif isinstance(value, (MenaiInteger, MenaiBoolean, MenaiString, MenaiBytes)):
            key = (type(value).__name__, value.value)

        elif isinstance(value, MenaiStructType):
            # Struct type descriptors are logically identified by their tag, which is
            # unique per struct declaration within a compilation.  Each constructor
            # call site lowers the declaration to a fresh descriptor object, so keying
            # by identity would give every site its own pool entry.
            key = (type(value).__name__, value.tag)

        elif isinstance(value, MenaiEnumType):
            # Enum type descriptors are keyed by tag for the same reason as struct
            # type descriptors: each constructor call site lowers the declaration to
            # a fresh descriptor object, so identity keying would duplicate them.
            key = (type(value).__name__, value.tag)

        else:
            key = (id(value),)

        if key in self.constant_map:
            return self.constant_map[key]

        idx = len(self.constants)
        if idx > self._MAX_INDEX:
            raise MenaiCodegenError(
                f"Constant pool overflow: cannot add constant at index {idx} "
                f"(maximum is {self._MAX_INDEX}). "
                f"Expression contains too many distinct constant values."
            )

        self.constants.append(value)
        self.constant_map[key] = idx
        return idx

    def add_code_object(self, code_obj: CodeObject) -> int:
        """
        Add a code object to the code object pool and return its index.

        A code object is added at most once.  A nested function can be reached
        both through a MAKE_CLOSURE (which emits MAKE_CLOSURE and registers the
        child) and through a folded call operand (which pools the child as a
        constant), so the same code object may be offered twice.  Registering it
        once keeps the C bridge's ordinal assignment in step with the Python
        code-object walk.
        """
        for idx, existing in enumerate(self.code_objects):
            if existing is code_obj:
                return idx

        idx = len(self.code_objects)
        if idx > self._MAX_INDEX:
            raise MenaiCodegenError(
                f"Code object pool overflow: cannot add code object at index {idx} "
                f"(maximum is {self._MAX_INDEX}). "
                f"Expression contains too many nested closures."
            )

        self.code_objects.append(code_obj)
        return idx

    def add_jump_table(self, table_min: int, default_target: int, targets: list[int]) -> int:
        """
        Add a jump table entry and return its index.

        `targets` entries are instruction indices; the caller back-patches
        them after all labels are resolved by mutating the list in place.
        """
        idx = len(self.jump_tables)
        if idx > self._MAX_INDEX:
            raise MenaiCodegenError(
                f"Jump table pool overflow: cannot add jump table at index {idx} "
                f"(maximum is {self._MAX_INDEX}). "
                f"Expression contains too many switch dispatches."
            )

        self.jump_tables.append((table_min, default_target, targets))
        return idx


class MenaiBytecodeBuilder:
    """
    Generates a CodeObject from a MenaiVCodeFunction.

    Runs the VM-specific backend passes:
      1. Coalesce duplicate constants (coalesce_constants)
      2. Allocate slots (allocate_slots)
      3. Peephole optimise (peephole)
      4. Emit bytecode (this class)

    Usage::

        code_obj = MenaiBytecodeBuilder().build(vcode_function, name="<module>")
    """

    def __init__(self) -> None:
        self._lambda_counter = 0
        # id(MenaiVCodeFunction) → emitted CodeObject.  A nested function can be
        # reached through more than one path: a MAKE_CLOSURE that emits it and
        # registers the child, and a folded call operand that pools it as a
        # constant.  Emitting it once keeps the C bridge's ordinal assignment in
        # step with the Python code-object walk, which would otherwise see two
        # code objects for one logical function.
        #
        # Keyed by id because MenaiVCodeFunction is not hashable.  The functions
        # are held in _lambda_sources so their ids cannot be reused by a later
        # function while the cache entry is live.
        self._lambda_cache: dict[int, CodeObject] = {}
        self._lambda_sources: list[MenaiVCodeFunction] = []

    def build(self, func: MenaiVCodeFunction, name: str = "<module>") -> CodeObject:
        """
        Generate a top-level CodeObject from a MenaiVCodeFunction.

        Args:
            func: The VCode function to compile (top-level module body).
            name: Name for the resulting CodeObject.

        Returns:
            A CodeObject ready for execution by the Menai VM.
        """
        # The lambda counter numbers anonymous code objects.  It is per
        # compilation, not per builder: a builder is reused for every program a
        # caller compiles, and numbering that continued across them would make
        # the same program compile to differently named code objects depending
        # on what was compiled before it.
        self._lambda_counter = 0

        func = coalesce_constants(func)
        func = fold_constants(func)
        slot_map = allocate_slots(func)
        func = peephole(func, slot_map)

        ctx = _EmitContext(slot_map=slot_map)
        self._emit_vcode(func, ctx)
        return CodeObject(
            instructions=ctx.instructions,
            constants=tuple(ctx.constants),
            jump_tables=tuple(
                (t_min, t_default, array.array('Q', targets))
                for t_min, t_default, targets in ctx.jump_tables
            ),
            code_objects=tuple(ctx.code_objects),
            param_count=0,
            local_count=slot_map.local_count,
            outgoing_arg_slots=max(slot_map.slot_count - slot_map.local_count, ctx.max_outgoing_args),
            name=name,
        )

    def _emit_vcode(self, func: MenaiVCodeFunction, ctx: _EmitContext) -> None:
        """
        Emit all instructions of func into ctx.

        Phase 1: emit instructions, recording label positions and collecting
                 forward jump patch sites.
        Phase 2: back-patch all forward jump targets.
        """
        label_index: dict[str, int] = {}
        forward_jumps: list[tuple[int, str, str]] = []  # (instr_idx, label, field)
        forward_table_entries: list[tuple[int, int, str]] = []  # (table_idx, entry_idx, label)

        # The self-loop sentinel label resolves to instruction index 0 — the
        # start of the function body (after ENTER, which is emitted before
        # _emit_vcode is called for lambdas).
        entry_index = ctx.current_index()

        i = 0
        instrs = func.instrs

        # Liveness over this function's final instruction list and slot
        # allocation decides where a copy can be a transfer.
        ctx.liveness = SlotLiveness(list(instrs), ctx.slot_map.slots)

        while i < len(instrs):
            instr = instrs[i]

            if isinstance(instr, MenaiVCodeLabel):
                label_index[instr.name] = ctx.current_index()
                i += 1
                continue

            if isinstance(instr, MenaiVCodeCopy):
                # Collect all consecutive copies into a batch and emit them as
                # a parallel assignment group to avoid sequential-copy hazards.
                j = i
                copy_pairs: list[tuple[int, int, bool]] = []
                while j < len(instrs) and isinstance(instrs[j], MenaiVCodeCopy):
                    m = instrs[j]
                    assert isinstance(m, MenaiVCodeCopy)
                    dst_slot = ctx.slot_of(m.dst)
                    copy_pairs.append(
                        (dst_slot, ctx.slot_of(m.src), ctx.transfers(m.src, j, dst_slot))
                    )
                    j += 1

                _emit_parallel_copies(copy_pairs, ctx)
                i = j
                continue

            if isinstance(instr, MenaiVCodeLoadConst):
                ctx.emit_constant(instr.value, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeBuiltin):
                self._emit_builtin(instr, ctx)
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeStruct):
                local_count = ctx.slot_map.local_count
                n_fields = len(instr.args)
                # Stage the struct type descriptor into the outgoing zone slot 0,
                # then stage each field value into slots 1..n_fields.
                type_const_idx = ctx.add_constant(instr.struct_type)
                ctx.emit(Opcode.LOAD_CONST, type_const_idx, dest=local_count)
                _stage_operands(
                    [(arg, local_count + 1 + j) for j, arg in enumerate(instr.args)],
                    set(), i, ctx,
                )

                ctx.max_outgoing_args = max(ctx.max_outgoing_args, 1 + n_fields)
                ctx.emit(Opcode.MAKE_STRUCT, n_fields, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeEnum):
                # The enum type is an operand: a register, or a constant-pool index
                # when the fold pass has folded it.  Nothing is staged into the
                # outgoing zone.
                type_field, type_tag = self._operand_field(instr.enum_type, ctx, 0)
                ctx.emit(
                    Opcode.MAKE_ENUM, type_field, instr.variant_index,
                    dest=ctx.slot_of(instr.dst), tag=type_tag,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeStructGetIndexed):
                assert instr.index.value is not None
                ctx.emit(
                    Opcode.STRUCT_GET_INDEXED,
                    ctx.slot_of(instr.struct),
                    ctx.add_constant(instr.index.value),
                    dest=ctx.slot_of(instr.dst),
                    tag=0b010,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeStructWithIndexed):
                assert instr.index.value is not None
                ctx.emit(
                    Opcode.STRUCT_WITH_INDEXED,
                    ctx.slot_of(instr.struct),
                    ctx.add_constant(instr.index.value),
                    dest=ctx.slot_of(instr.dst),
                    src2=ctx.slot_of(instr.value),
                    tag=0b010,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeList):
                local_count = ctx.slot_map.local_count
                n_elems = len(instr.args)
                # Stage each element value into outgoing zone slots 0..n_elems-1.
                _stage_operands(
                    [(arg, local_count + j) for j, arg in enumerate(instr.args)],
                    set(), i, ctx,
                )

                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_elems)
                ctx.emit(Opcode.MAKE_LIST, n_elems, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeVector):
                local_count = ctx.slot_map.local_count
                n_elems = len(instr.args)
                # Stage each element value into outgoing zone slots 0..n_elems-1.
                _stage_operands(
                    [(arg, local_count + j) for j, arg in enumerate(instr.args)],
                    set(), i, ctx,
                )

                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_elems)
                ctx.emit(Opcode.MAKE_VECTOR, n_elems, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeSet):
                local_count = ctx.slot_map.local_count
                n_elems = len(instr.args)
                # Stage each element value into outgoing zone slots 0..n_elems-1.
                _stage_operands(
                    [(arg, local_count + j) for j, arg in enumerate(instr.args)],
                    set(), i, ctx,
                )

                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_elems)
                ctx.emit(Opcode.MAKE_SET, n_elems, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeDict):
                local_count = ctx.slot_map.local_count
                n_pairs = len(instr.pairs)
                # Stage pairs as (k0, v0, k1, v1, ...) into outgoing zone.
                _stage_operands(
                    [
                        (operand, local_count + j * 2 + offset)
                        for j, pair in enumerate(instr.pairs)
                        for offset, operand in enumerate(pair)
                    ],
                    set(), i, ctx,
                )

                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_pairs * 2)
                ctx.emit(Opcode.MAKE_DICT, n_pairs, dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeCall):
                local_count = ctx.slot_map.local_count
                callee_regs = {instr.func.reg.id} if instr.func.reg is not None else set()
                _stage_operands(
                    [(arg, local_count + j) for j, arg in enumerate(instr.args)],
                    callee_regs, i, ctx,
                )

                n_args = len(instr.args)
                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_args)
                func_field, func_tag = self._operand_field(instr.func, ctx)
                ctx.emit(
                    Opcode.CALL, func_field, n_args,
                    dest=ctx.slot_of(instr.dst), tag=func_tag,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeTailCall):
                local_count = ctx.slot_map.local_count
                callee_regs = {instr.func.reg.id} if instr.func.reg is not None else set()
                _stage_operands(
                    [(arg, local_count + j) for j, arg in enumerate(instr.args)],
                    callee_regs, i, ctx,
                )

                n_args = len(instr.args)
                ctx.max_outgoing_args = max(ctx.max_outgoing_args, n_args)
                func_field, func_tag = self._operand_field(instr.func, ctx)
                ctx.emit(Opcode.TAIL_CALL, func_field, n_args, tag=func_tag)
                i += 1
                continue

            if isinstance(instr, MenaiVCodeApply):
                ctx.emit(Opcode.APPLY, ctx.slot_of(instr.func), ctx.slot_of(instr.arg_list), dest=ctx.slot_of(instr.dst))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeTailApply):
                ctx.emit(Opcode.TAIL_APPLY, ctx.slot_of(instr.func), ctx.slot_of(instr.arg_list))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeMakeClosure):
                self._emit_make_closure(instr, ctx)
                i += 1
                continue

            if isinstance(instr, MenaiVCodePatchClosure):
                value_field, value_tag = self._operand_field(instr.value, ctx, 2)
                ctx.emit(
                    Opcode.PATCH_CLOSURE,
                    ctx.slot_of(instr.closure),
                    instr.capture_index,
                    src2=value_field,
                    tag=value_tag,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeReturn):
                value_field, value_tag = self._operand_field(instr.value, ctx, 0)
                ctx.emit(Opcode.RETURN, value_field, tag=value_tag)
                i += 1
                continue

            if isinstance(instr, MenaiVCodeReturnIf):
                opcode = Opcode.RETURN_IF_TRUE if instr.when_true else Opcode.RETURN_IF_FALSE
                value_field, value_tag = self._operand_field(instr.value, ctx, 1)
                ctx.emit(
                    opcode, ctx.slot_of(instr.cond), value_field, tag=value_tag,
                )
                i += 1
                continue

            if isinstance(instr, MenaiVCodeRaise):
                message_field, message_tag = self._operand_field(instr.message, ctx, 0)
                ctx.emit(Opcode.RAISE_ERROR, message_field, tag=message_tag)
                i += 1
                continue

            if isinstance(instr, MenaiVCodeGuard):
                guard_opcode = _GUARD_OPCODES.get(instr.expected_type)
                if guard_opcode is None:
                    raise ValueError(
                        f"MenaiBytecodeBuilder: no guard opcode for type {instr.expected_type!r}"
                    )

                ctx.emit(guard_opcode, ctx.slot_of(instr.value))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeJump):
                if instr.label == "__entry__":
                    # When the self-loop targets a split loop-entry block,
                    # the VCode builder emits a MenaiVCodeLabel(name="__entry__")
                    # for that block.  Use its resolved position if present;
                    # otherwise fall back to the function's entry instruction.
                    target = label_index.get("__entry__", entry_index)
                    ctx.emit(Opcode.JUMP, target)

                else:
                    jump_idx = ctx.emit(Opcode.JUMP, 0)
                    forward_jumps.append((jump_idx, instr.label, 'src0'))

                i += 1
                continue

            if isinstance(instr, MenaiVCodeJumpIfTrue):
                cond_slot = ctx.slot_of(instr.cond)
                jump_idx = ctx.emit(Opcode.JUMP_IF_TRUE, cond_slot, 0)
                forward_jumps.append((jump_idx, instr.label, 'src1'))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeJumpIfFalse):
                cond_slot = ctx.slot_of(instr.cond)
                jump_idx = ctx.emit(Opcode.JUMP_IF_FALSE, cond_slot, 0)
                forward_jumps.append((jump_idx, instr.label, 'src1'))
                i += 1
                continue

            if isinstance(instr, MenaiVCodeSwitchInteger):
                src_slot = ctx.slot_of(instr.src)
                table_targets: list[int] = [0] * len(instr.labels)
                default_target = label_index.get(instr.default_label, 0)
                table_idx = ctx.add_jump_table(instr.min, default_target, table_targets)
                ctx.emit(Opcode.SWITCH_INTEGER, src_slot, table_idx)
                if instr.default_label not in label_index:
                    forward_table_entries.append((table_idx, -1, instr.default_label))

                for slot_i, label in enumerate(instr.labels):
                    if label in label_index:
                        table_targets[slot_i] = label_index[label]

                    else:
                        forward_table_entries.append((table_idx, slot_i, label))

                i += 1
                continue

            if isinstance(instr, MenaiVCodeSwitchEnum):
                src_slot = ctx.slot_of(instr.src)
                enum_targets: list[int] = [0] * len(instr.labels)
                # A switch with no default (an exhaustive enum switch) points the
                # table's default at the sentinel: every variant is covered, so the
                # default is never selected, and the VM raises rather than jump if
                # one ever is.
                default_target = (
                    _EXHAUSTIVE_SWITCH_DEFAULT
                    if instr.default_label is None
                    else label_index.get(instr.default_label, 0)
                )
                # Variant indices are dense from 0, so the table min is always 0.
                table_idx = ctx.add_jump_table(0, default_target, enum_targets)
                ctx.emit(Opcode.SWITCH_ENUM, src_slot, table_idx)
                if instr.default_label is not None and instr.default_label not in label_index:
                    forward_table_entries.append((table_idx, -1, instr.default_label))

                for slot_i, label in enumerate(instr.labels):
                    if label in label_index:
                        enum_targets[slot_i] = label_index[label]

                    else:
                        forward_table_entries.append((table_idx, slot_i, label))

                i += 1
                continue

            raise TypeError(
                f"MenaiBytecodeBuilder: unhandled VCode instruction {type(instr).__name__}"
            )

        # Phase 2: back-patch forward jumps.
        for instr_idx, label, field_name in forward_jumps:
            assert label in label_index, (
                f"MenaiBytecodeBuilder: undefined label {label!r}"
            )
            ctx.patch(instr_idx, field_name, label_index[label])

        # Phase 2b: back-patch forward jump-table entries.
        for table_idx, entry_idx, label in forward_table_entries:
            assert label in label_index, (
                f"MenaiBytecodeBuilder: undefined label {label!r}"
            )
            if entry_idx < 0:
                t_min, _, targets = ctx.jump_tables[table_idx]
                ctx.jump_tables[table_idx] = (t_min, label_index[label], targets)

            else:
                ctx.jump_tables[table_idx][2][entry_idx] = label_index[label]

    def _emit_builtin(self, instr: MenaiVCodeBuiltin, ctx: _EmitContext) -> None:
        """Emit bytecode for a builtin operation, dispatching by arity."""
        op = instr.op
        args = instr.args
        dest = ctx.slot_of(instr.dst)

        info = BUILTINS.get(op)
        if info is None:
            raise ValueError(f"MenaiBytecodeBuilder: unknown builtin op {op!r}")

        opcode = info.opcode

        # Each operand resolves to either a register slot or a constant-pool
        # index.  A constant operand sets the corresponding tag bit so the VM
        # reads the constant pool instead of the register file.
        operand_values: list[int] = []
        tag = 0
        for i, arg in enumerate(args):
            field_value, arg_tag = self._operand_field(arg, ctx, i)
            operand_values.append(field_value)
            tag |= arg_tag

        def operand(i: int) -> int:
            return operand_values[i]

        if op in TERNARY_OPS:
            assert len(args) == 3
            ctx.emit(opcode, operand(0), operand(1), dest=dest, src2=operand(2), tag=tag)

        elif op in BINARY_OPS:
            assert len(args) == 2
            ctx.emit(opcode, operand(0), operand(1), dest=dest, tag=tag)

        elif op in UNARY_OPS:
            assert len(args) == 1
            ctx.emit(opcode, operand(0), dest=dest, tag=tag)

        else:
            raise ValueError(f"MenaiBytecodeBuilder: unhandled builtin op {op!r}")

    def _operand_field(self, operand: MenaiVCodeOperand, ctx: _EmitContext, position: int = 0) -> tuple[int, int]:
        """
        Resolve a VCode operand to (instruction field value, tag bit).

        A register operand resolves to its slot with tag 0.  A constant operand
        resolves to its constant-pool index with the tag bit for `position` set,
        so the VM reads the constant pool instead of the register file.

        A function operand names a capture-less closure, which is a constant
        MenaiFunction.  The value does not exist until the child code object has
        been emitted, so it is built and pooled here.
        """
        if operand.function is not None:
            return self._function_constant(operand.function, ctx), 1 << position

        if operand.value is not None:
            return ctx.add_constant(operand.value), 1 << position

        assert operand.reg is not None
        return ctx.slot_of(operand.reg), 0

    def _function_constant(self, function: MenaiVCodeFunction, ctx: _EmitContext) -> int:
        """
        Emit function's child code object and return its constant-pool index.

        The MenaiFunction value is pooled by child code object identity, so a
        function referenced more than once shares one pool entry.

        The child code object is registered in ctx.code_objects as well as being
        referenced from the constant.  The C bridge walks code objects through
        the children list, and a code object reachable only through a constant
        would be converted separately and stamped with a fresh ordinal, putting
        its trace counts on the wrong instruction.
        """
        child_code = self._emit_lambda(function)
        ctx.add_code_object(child_code)
        key = ('function', id(child_code))
        if key not in ctx.constant_map:
            ctx.constant_map[key] = len(ctx.constants)
            ctx.constants.append(MenaiFunction(
                parameters=tuple(child_code.param_names),
                name=child_code.name,
                bytecode=child_code,
                is_variadic=child_code.is_variadic,
            ))

        return ctx.constant_map[key]

    def _emit_make_closure(self, instr: MenaiVCodeMakeClosure, ctx: _EmitContext) -> None:
        """Emit bytecode for creating a closure from a lambda."""
        child_code = self._emit_lambda(instr.function)
        code_idx = ctx.add_code_object(child_code)

        capture_count = len(instr.captures)
        total_free_vars = len(instr.function.free_vars)

        if instr.needs_patching or capture_count > 0:
            closure_slot = ctx.slot_of(instr.dst)
            ctx.emit(Opcode.MAKE_CLOSURE, code_idx, 0, dest=closure_slot)
            outer_start = total_free_vars - capture_count
            for i, cap in enumerate(instr.captures):
                value_field, value_tag = self._operand_field(cap, ctx, 2)
                ctx.emit(
                    Opcode.PATCH_CLOSURE,
                    closure_slot,
                    outer_start + i,
                    src2=value_field,
                    tag=value_tag,
                )

            return

        const_idx = self._function_constant(instr.function, ctx)
        ctx.emit(Opcode.LOAD_CONST, const_idx, dest=ctx.slot_of(instr.dst))

    def _emit_lambda(self, func: MenaiVCodeFunction) -> CodeObject:
        """Recursively emit a nested lambda MenaiVCodeFunction to a CodeObject."""
        # The passes below rebind func, so key the cache on the original.
        source_func = func
        source_id = id(source_func)
        cached = self._lambda_cache.get(source_id)
        if cached is not None:
            return cached

        func = coalesce_constants(func)
        func = fold_constants(func)
        slot_map = allocate_slots(func)
        func = peephole(func, slot_map)

        child_ctx = _EmitContext(slot_map=slot_map)
        param_count = len(func.params)

        self._emit_vcode(func, child_ctx)

        if func.binding_name:
            lambda_name = func.binding_name

        else:
            lambda_name = f"<lambda-{self._lambda_counter}>"
            self._lambda_counter += 1

        param_word = "param" if param_count == 1 else "params"
        lambda_name = f"{lambda_name}({param_count} {param_word})"

        code_obj = CodeObject(
            instructions=child_ctx.instructions,
            constants=tuple(child_ctx.constants),
            jump_tables=tuple(
                (t_min, t_default, array.array('Q', targets))
                for t_min, t_default, targets in child_ctx.jump_tables
            ),
            code_objects=tuple(child_ctx.code_objects),
            free_vars=func.free_vars,
            param_names=func.params,
            param_count=param_count,
            local_count=slot_map.local_count,
            outgoing_arg_slots=max(slot_map.slot_count - slot_map.local_count, child_ctx.max_outgoing_args),
            is_variadic=func.is_variadic,
            name=lambda_name,
            source_line=func.source_line,
            source_file=func.source_file,
        )
        self._lambda_cache[source_id] = code_obj
        self._lambda_sources.append(source_func)
        return code_obj


def _stage_operands(
    operands: list[tuple[MenaiVCodeOperand, int]],
    reserved: set[int],
    instr_idx: int,
    ctx: "_EmitContext",
) -> None:
    """
    Write operands into their outgoing-zone slots, in the order given.

    A register operand is copied, or moved when it is the last read of it.  A
    constant operand is emitted as a LOAD_CONST straight into the slot: that is
    what the constant fold pass folds a staged position *for*.  The constant's
    register then has no reader, so its defining load is deleted, and no slot is
    allocated for it.

    Only the last staged read of a register may be a MOVE.  An earlier one may
    not: its sibling still has to read the value, and a transfer would have
    cleared the slot it is in.  `(list v v)` is the shape this is about, and it
    is the reason a per-instruction last use is not enough on its own.

    `reserved` names the registers the instruction reads itself, before or after
    the staging.  A call reads its callee operand, so an argument that is also
    the callee has to be copied, not transferred.
    """
    for pos, (operand, dst_slot) in enumerate(operands):
        if operand.value is not None:
            ctx.emit_constant(operand.value, dest=dst_slot)
            continue

        assert operand.function is None, "a function operand cannot be staged"
        assert operand.reg is not None
        reg = operand.reg
        src = ctx.slot_of(reg)
        if src == dst_slot:
            continue

        read_later = any(
            later.reg is not None and later.reg.id == reg.id
            for later, _ in operands[pos + 1:]
        )
        consumes = (
            not read_later
            and reg.id not in reserved
            and ctx.transfers(reg, instr_idx, dst_slot)
        )
        ctx.emit(Opcode.MOVE if consumes else Opcode.COPY, src, dest=dst_slot)


def _emit_parallel_copies(
    copies: list[tuple[int, int, bool]],
    ctx: "_EmitContext",
) -> None:
    """
    Emit parallel copies (dst_slot, src_slot, consumes) as safe sequential
    COPYs and MOVEs.

    A naive sequential emission is incorrect when copies form a cycle, e.g.:
      slot0 ← slot1
      slot1 ← slot0
    The second copy would read the value already overwritten by the first.

    This function detects cycles and breaks them using a scratch slot
    (slot_map.slot_count), extending slot_count by 1 if any cycle is found.
    A copy whose src and dst are the same slot is skipped as a no-op.

    A pair marked `consumes` is emitted as a MOVE on the ready path.  The cycle
    path's walk and close are transfers whatever `consumes` says: a cycle is a
    permutation of the slots it names, so each source is read once by the step
    that moves it on, and the scratch slot is read only by the close.  The save
    is gated on `consumes`, because it leaves its source in place for the walk
    to overwrite and the pair that reads the saved value is redirected to the
    scratch slot rather than rewritten here.

    A pair is also only a transfer while no pair still to be emitted reads the
    same source.  `consumes` is a property of the instruction, but the ready
    path emits in dependency order, so a pair that is not the last in the group
    can be emitted before another pair that reads the same slot.  Emitting both
    as transfers would clear the slot the second one reads.

    Args:
        copies: (dst_slot, src_slot, consumes) triples to emit as parallel
                copies.
        ctx:    Emit context; ctx.slot_map.slot_count is extended if a scratch
                slot is needed.
    """
    # Filter no-ops.
    pending: dict[int, tuple[int, bool]] = {}
    for dst, src, consumes in copies:
        if dst != src:
            pending[dst] = (src, consumes)

    if not pending:
        return

    scratch_used = False

    while pending:
        # A copy is safe to emit when its destination is not needed as a source
        # by any other pending copy — emitting it cannot corrupt another copy's
        # input.
        srcs: set[int] = {src for src, _ in pending.values()}
        ready = [dst for dst in pending if dst not in srcs]

        if ready:
            for dst in ready:
                src, consumes = pending.pop(dst)
                if consumes and any(s == src for s, _ in pending.values()):
                    consumes = False

                ctx.emit(Opcode.MOVE if consumes else Opcode.COPY, src, dest=dst)

        else:
            # All remaining copies form cycles, which means every remaining slot
            # is the source of exactly one of them: a slot read twice would need
            # its second reader's destination to be a source too, and that chain
            # has to end at a destination that is not one, which the ready path
            # would have emitted first.  Break one cycle by saving a source into
            # the scratch slot, then unrolling it.
            scratch = ctx.slot_map.slot_count
            if not scratch_used:
                ctx.slot_map.slot_count += 1
                scratch_used = True

            # The walk below overwrites the saved source's slot, so the save is a
            # transfer only when `consumes` says nothing reads that slot once this
            # pair has: the pair that goes on to read the saved value is
            # redirected to the scratch slot rather than rewritten here.
            cycle_dst = next(iter(pending))
            cycle_src, consumes = pending[cycle_dst]
            ctx.emit(Opcode.MOVE if consumes else Opcode.COPY, cycle_src, dest=scratch)

            # Follow the cycle, moving each value on to the slot that reads it,
            # until we reach cycle_dst again.  Every step transfers: this is the
            # only read of its source, and the step overwrites it.
            cur = cycle_src
            while cur != cycle_dst:
                next_src = pending.pop(cur)[0]
                ctx.emit(Opcode.MOVE, next_src, dest=cur)
                cur = next_src

            # Close the cycle: the scratch slot is read only here, so this is
            # always a transfer.
            pending.pop(cycle_dst)
            ctx.emit(Opcode.MOVE, scratch, dest=cycle_dst)
