"""
VCode (Virtual Code) — the linear IR for the Menai VM backend.

VCode sits between the SSA CFG and the bytecode emitter.  It is produced by
lowering a MenaiCFGFunction and is consumed by the slot allocator, peephole
optimiser, and bytecode emitter.

Key properties
--------------
- Flat list of instructions per function — no block structure.
- No phi nodes — replaced by explicit MenaiVCodeCopy instructions inserted
  during CFG lowering.
- Labels and jumps replace CFG edges.
- Virtual registers (MenaiVCodeReg) are plain integer IDs.  Mapping them to
  concrete slots is the slot allocator's job, not VCode's.
- Nested functions are represented as MenaiVCodeFunction objects referenced
  from MenaiVCodeMakeClosure instructions, mirroring the CFG structure.
"""

from dataclasses import dataclass, field

from menai.menai_value import MenaiValue, MenaiStructType


@dataclass(frozen=True)
class MenaiVCodeReg:
    """
    A virtual register — the unit of value in VCode.

    `id` is unique within the enclosing MenaiVCodeFunction.
    `hint` is a human-readable label for debugging; it carries no semantic
    weight and two registers with the same hint are not the same register.
    """
    id: int
    hint: str = ""

    def __str__(self) -> str:
        if self.hint:
            return f"r{self.id}({self.hint})"

        return f"r{self.id}"

    def __repr__(self) -> str:
        return str(self)


@dataclass(frozen=True)
class MenaiVCodeOperand:
    """
    A source operand in VCode: a register, a compile-time constant, or a
    nested function.

    A register operand reads its value from the register's slot at run time.
    A constant operand is folded into the instruction as a constant-pool index
    by the fold_constants pass, so no register is allocated for it and no
    LOAD_CONST is emitted.

    A function operand names a nested MenaiVCodeFunction that is used as a
    value — a capture-less closure, which is a compile-time constant.  The
    MenaiFunction value does not exist until the child code object has been
    emitted, so the operand carries the VCode function and the emitter resolves
    it to a constant-pool index.  This lets a call whose callee is a
    capture-less closure fold the callee without allocating it a register.

    Exactly one of reg/value/function is set.
    """
    reg: MenaiVCodeReg | None = None
    value: MenaiValue | None = None
    function: 'MenaiVCodeFunction | None' = None

    @staticmethod
    def of_reg(reg: MenaiVCodeReg) -> 'MenaiVCodeOperand':
        """Return a register operand."""
        return MenaiVCodeOperand(reg=reg)

    @staticmethod
    def of_const(value: MenaiValue) -> 'MenaiVCodeOperand':
        """Return a constant operand."""
        return MenaiVCodeOperand(value=value)

    @staticmethod
    def of_function(function: 'MenaiVCodeFunction') -> 'MenaiVCodeOperand':
        """Return a nested-function operand."""
        return MenaiVCodeOperand(function=function)

    def is_const(self) -> bool:
        """
        Return True if this operand is a compile-time constant.

        A nested-function operand is also a compile-time constant: it is
        resolved to a constant-pool index by the emitter.
        """
        return self.value is not None or self.function is not None

    def __str__(self) -> str:
        if self.function is not None:
            return f"fn({self.function.binding_name or '<lambda>'})"

        if self.value is not None:
            return f"k({self.value!r})"

        return str(self.reg)


@dataclass
class MenaiVCodeLabel:
    """
    A label marking a jump target in the flat instruction list.

    Labels have no runtime effect; they exist solely so that jump instructions
    can refer to positions by name rather than by index.  The bytecode emitter
    resolves label references to instruction indices.
    """
    name: str


@dataclass
class MenaiVCodeCopy:
    """
    dst = src

    Explicit register-to-register copy.  Produced by phi elimination to
    materialise phi node semantics, and by a function-level self-loop to
    reassign params and free vars.  The bytecode emitter also uses the same
    opcode to stage an operand into the outgoing zone before a call or a
    make-* instruction.

    A copy retains its source: when it finishes, the value is reachable from
    both slots.  Staging an operand therefore leaves it referenced twice for as
    long as the callee runs, which is why a callee that updates the value in
    place needs it to be uniquely owned on some other path.

    The slot allocator may eliminate a copy where src and dst are assigned the
    same slot.

    `is_phi_copy` is True when this copy was emitted by phi elimination (one
    copy per phi arm).  The slot allocator uses it to coalesce a single-use
    arm value directly into the phi result's slot.
    """
    dst: MenaiVCodeReg
    src: MenaiVCodeReg
    is_phi_copy: bool = False


@dataclass
class MenaiVCodeLoadConst:
    """dst = <constant value>"""
    dst: MenaiVCodeReg
    value: MenaiValue


@dataclass
class MenaiVCodeBuiltin:
    """
    dst = <builtin_op>(args...)

    `op` is the builtin name as it appears in the builtin registry.

    `args` are operands: each is a register or, after the fold_constants pass,
    a compile-time constant folded into a constant-pool index.
    """
    dst: MenaiVCodeReg
    op: str
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeCall:
    """
    dst = call func(args...)

    `func` is an operand: a capture-less closure and a struct type descriptor
    are both loaded from the constant pool, so the callee is frequently a
    compile-time constant.

    `args` are operands: each is staged into the outgoing zone just before the
    call, so a constant argument is written there by a LOAD_CONST rather than a
    COPY, and the constant fold pass can delete the register that held it.  A
    function operand never appears in an argument position.
    """
    dst: MenaiVCodeReg
    func: MenaiVCodeOperand
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeTailCall:
    """
    tail_call func(args...)  — no result, terminates the function.

    `func` is an operand for the same reason as MenaiVCodeCall.

    `args` are operands for the same reason as MenaiVCodeCall's.
    """
    func: MenaiVCodeOperand
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeApply:
    """dst = apply(func, arg_list)"""
    dst: MenaiVCodeReg
    func: MenaiVCodeReg
    arg_list: MenaiVCodeReg


@dataclass
class MenaiVCodeTailApply:
    """tail_apply(func, arg_list)  — no result, terminates the function."""
    func: MenaiVCodeReg
    arg_list: MenaiVCodeReg


@dataclass
class MenaiVCodeMakeClosure:
    """
    dst = make_closure(function, captures...)

    `function` is the nested MenaiVCodeFunction.
    `captures` are the outer values to capture, in order.  Each is an operand:
    a capture is frequently a compile-time constant (a lambda closing over a
    literal), so the emitter installs it with a constant PATCH_CLOSURE operand
    rather than loading it into a register first.
    `needs_patching` mirrors the CFG flag — the closure must be allocated
    even if captures is empty because PATCH_CLOSURE will fill sibling slots.
    """
    dst: MenaiVCodeReg
    function: 'MenaiVCodeFunction'
    captures: tuple[MenaiVCodeOperand, ...]
    needs_patching: bool = False


@dataclass
class MenaiVCodeMakeStruct:
    """
    dst = make_struct(struct_type, args...)

    Constructs a new MenaiStruct of type `struct_type` from a list of field
    values.  `struct_type` is the compile-time MenaiStructType descriptor,
    stored directly on the instruction rather than in a register.  The
    bytecode emitter stages the type descriptor and field values into the
    outgoing zone and emits MAKE_STRUCT.

    `args` are operands: a constant field is written into the outgoing zone by
    the emitter's LOAD_CONST, so no register is needed for it.
    """
    dst: MenaiVCodeReg
    struct_type: MenaiStructType
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeMakeEnum:
    """
    dst = make_enum enum_type, variant_index

    Constructs a new MenaiEnum of type `enum_type` at variant `variant_index`.

    `enum_type` is an operand: an enum type descriptor is loaded from the constant
    pool, so it is frequently a compile-time constant, but it may also be a
    computed value.  The constant fold pass rewrites it to a constant operand when
    the register has a unique constant definition.  `variant_index` is a
    compile-time immediate.  The bytecode emitter emits MAKE_ENUM.
    """
    dst: MenaiVCodeReg
    enum_type: MenaiVCodeOperand
    variant_index: int


@dataclass
class MenaiVCodeMakeList:
    """
    dst = make_list(args...)

    Constructs a new MenaiList from N element values.  The bytecode emitter
    stages element values into the outgoing zone and emits MAKE_LIST, which
    allocates the list in a single call.

    `args` are operands: a constant element is written into the outgoing zone
    by the emitter's LOAD_CONST, so no register is needed for it.
    """
    dst: MenaiVCodeReg
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeMakeVector:
    """
    dst = make_vector(args...)

    Constructs a new MenaiVector from N element values.  The bytecode emitter
    stages element values into the outgoing zone and emits MAKE_VECTOR, which
    allocates the vector in a single call.

    `args` are operands: a constant element is written into the outgoing zone
    by the emitter's LOAD_CONST, so no register is needed for it.
    """
    dst: MenaiVCodeReg
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeMakeSet:
    """
    dst = make_set(args...)

    Constructs a new MenaiSet from N element values.  The bytecode emitter
    stages element values into the outgoing zone and emits MAKE_SET, which
    allocates the set in a single call.

    `args` are operands: a constant element is written into the outgoing zone
    by the emitter's LOAD_CONST, so no register is needed for it.
    """
    dst: MenaiVCodeReg
    args: tuple[MenaiVCodeOperand, ...]


@dataclass
class MenaiVCodeMakeDict:
    """
    dst = make_dict(pairs...)

    Constructs a new MenaiDict from N key-value pairs.  The bytecode emitter
    stages pairs into the outgoing zone as (k0, v0, k1, v1, ...) and emits
    MAKE_DICT, which allocates the dict in a single call.

    Each key and value is an operand: a constant is written into the outgoing
    zone by the emitter's LOAD_CONST, so no register is needed for it.
    """
    dst: MenaiVCodeReg
    pairs: tuple[tuple[MenaiVCodeOperand, MenaiVCodeOperand], ...]


@dataclass
class MenaiVCodeStructGetIndexed:
    """
    dst = struct_get_indexed(struct, index)

    Reads the field at `index` from `struct`.  `index` is a constant operand:
    the field index is known at compile time, so it is encoded directly in the
    instruction as a constant-pool index and needs no register slot.
    """
    dst: MenaiVCodeReg
    struct: MenaiVCodeReg
    index: MenaiVCodeOperand


@dataclass
class MenaiVCodeStructWithIndexed:
    """
    dst = struct_with_indexed(struct, index, value)

    Returns a new struct with the field at `index` set to `value`.  `index` is
    a constant operand: the field index is known at compile time, so it is
    encoded directly in the instruction as a constant-pool index and needs no
    register slot.
    """
    dst: MenaiVCodeReg
    struct: MenaiVCodeReg
    index: MenaiVCodeOperand
    value: MenaiVCodeReg


@dataclass
class MenaiVCodePatchClosure:
    """
    patch_closure(closure, capture_index, value)

    Installs value into capture slot capture_index of closure.
    Used exclusively during $letrec initialisation.

    `value` is an operand: the patched value is frequently a compile-time
    constant (a literal sibling binding in the $letrec group).
    """
    closure: MenaiVCodeReg
    capture_index: int
    value: MenaiVCodeOperand


@dataclass
class MenaiVCodeJump:
    """
    Unconditional jump to label.

    `is_self_loop` marks the back-edge of a self-loop.  The slot allocator
    and peephole recognise self-loop back-edges by this flag rather than by
    the jump's label, so a rotated loop can target a per-back-edge test block
    with an ordinary label instead of the shared `__entry__` sentinel.
    """
    label: str
    is_self_loop: bool = False


@dataclass
class MenaiVCodeJumpIfTrue:
    """Jump to label if cond is true."""
    cond: MenaiVCodeReg
    label: str


@dataclass
class MenaiVCodeJumpIfFalse:
    """Jump to label if cond is false."""
    cond: MenaiVCodeReg
    label: str


@dataclass
class MenaiVCodeSwitchInteger:
    """
    Dense integer switch: jump to labels[i - min] when src holds the integer
    min + i, else to default_label.  Entries for absent arms point at
    default_label.  Lowered to SWITCH_INTEGER with a jump-table index.
    """
    src: MenaiVCodeReg
    min: int
    labels: tuple[str, ...]
    default_label: str


@dataclass
class MenaiVCodeSwitchEnum:
    """
    Dense enum switch: jump to labels[src.variant_index] when src holds an enum
    value, else to default_label.  Variant indices are dense (0..n-1) by
    construction, so there is no `min` and no absent-arm entries.  Lowered to
    SWITCH_ENUM with a jump-table index.

    `default_label` is None when the arms cover every variant of the scrutinee's
    enum type, so no index can leave the table and there is no default edge.  The
    emitted table then carries a sentinel default target that the VM refuses to
    jump to.
    """
    src: MenaiVCodeReg
    labels: tuple[str, ...]
    default_label: str | None


@dataclass
class MenaiVCodeReturn:
    """
    Return value from the current function.

    `value` is an operand: a function may return a compile-time constant.
    """
    value: MenaiVCodeOperand


@dataclass
class MenaiVCodeReturnIf:
    """
    Return value from the current function if a condition holds, else fall
    through to the next instruction.

    `when_true` selects the condition polarity: True lowers to RETURN_IF_TRUE
    (return when cond is true), False lowers to RETURN_IF_FALSE (return when
    cond is false).

    `cond` is a register — it is the branch condition.  `value` is an operand:
    a function may return a compile-time constant.
    """
    cond: MenaiVCodeReg
    value: MenaiVCodeOperand
    when_true: bool


@dataclass
class MenaiVCodeRaise:
    """
    Raise a runtime error with a message.

    `message` is an operand: an error message is usually a compile-time
    constant string.
    """
    message: MenaiVCodeOperand


@dataclass
class MenaiVCodeGuard:
    """
    Guard: assert that a register's value has a specific Menai type.

    Lowered to a ASSERT_* opcode (e.g. ASSERT_INTEGER, ASSERT_STRING).
    """
    value: MenaiVCodeReg
    expected_type: str


# Union of all VCode instruction types.
MenaiVCodeInstr = (  # pylint: disable=invalid-name
    MenaiVCodeLabel
    | MenaiVCodeCopy
    | MenaiVCodeLoadConst
    | MenaiVCodeBuiltin
    | MenaiVCodeCall
    | MenaiVCodeTailCall
    | MenaiVCodeApply
    | MenaiVCodeTailApply
    | MenaiVCodeMakeClosure
    | MenaiVCodePatchClosure
    | MenaiVCodeMakeStruct
    | MenaiVCodeMakeEnum
    | MenaiVCodeMakeList
    | MenaiVCodeMakeVector
    | MenaiVCodeMakeSet
    | MenaiVCodeMakeDict
    | MenaiVCodeStructGetIndexed
    | MenaiVCodeStructWithIndexed
    | MenaiVCodeJump
    | MenaiVCodeJumpIfTrue
    | MenaiVCodeJumpIfFalse
    | MenaiVCodeSwitchInteger
    | MenaiVCodeSwitchEnum
    | MenaiVCodeReturn
    | MenaiVCodeReturnIf
    | MenaiVCodeRaise
    | MenaiVCodeGuard
)


@dataclass
class MenaiVCodeFunction:
    """
    The VCode for a single lambda or the top-level module body.

    `instrs` is a flat list of instructions including labels and jumps.
    There is no block structure — control flow is expressed entirely through
    MenaiVCodeLabel, MenaiVCodeJump, MenaiVCodeJumpIfTrue, and
    MenaiVCodeJumpIfFalse.

    `params` and `free_vars` mirror the corresponding CFG fields and are used
    by the slot allocator to assign fixed slots to parameters and captures.

    `param_reg_ids` and `free_var_reg_ids` record the virtual register IDs
    that correspond to params and free vars, so the slot allocator can assign
    them fixed slots without assuming IDs 0..P+F-1.

    `reg_count` is the number of virtual registers allocated during lowering,
    used by the slot allocator as the upper bound on register IDs.

    `loop_param_reg_ids` records the virtual register IDs of the loop-carried
    variables of a MenaiIRLoop (the phi results in the loop-entry block).  They
    are written by the back-edge copies and read at the top of the next
    iteration, so the slot allocator treats them like function params: fixed
    slots that are live for the entire function body and never reused.

    `hoisted_reg_ids` records the virtual register IDs of values that LICM
    has hoisted into a loop preamble.  Like params and free vars, these are
    permanently live for the entire function body (they survive across the
    self-loop back-edge), so the slot allocator assigns them fixed slots that
    are never reused for loop-body temporaries.
    """
    instrs: tuple[MenaiVCodeInstr, ...] = field(default_factory=tuple)
    params: tuple[str, ...] = field(default_factory=tuple)
    free_vars: tuple[str, ...] = field(default_factory=tuple)
    param_reg_ids: tuple[int, ...] = field(default_factory=tuple)
    free_var_reg_ids: tuple[int, ...] = field(default_factory=tuple)
    loop_param_reg_ids: tuple[int, ...] = field(default_factory=tuple)
    hoisted_reg_ids: tuple[int, ...] = field(default_factory=tuple)
    is_variadic: bool = False
    binding_name: str | None = None
    reg_count: int = 0
    source_line: int = 0
    source_file: str = ""

    def param_count(self) -> int:
        """Return the number of parameters for this VCode function."""
        return len(self.params)

    def __repr__(self) -> str:
        """Return a human-readable representation of the VCode function."""
        name = self.binding_name or "<lambda>"
        lines = [f"MenaiVCodeFunction {name}({', '.join(self.params)}):"]
        if self.free_vars:
            lines.append(f"  free_vars: {self.free_vars}")

        for instr in self.instrs:
            lines.append(f"  {_fmt_instr(instr)}")

        return "\n".join(lines)


def _fmt_regs(regs: tuple[MenaiVCodeReg | MenaiVCodeOperand, ...]) -> str:
    """
    Format a list of VCode registers or operands as a bracketed
    comma-separated string.
    """
    return "[" + ", ".join(str(r) for r in regs) + "]"


def switch_labels(instr: MenaiVCodeSwitchInteger | MenaiVCodeSwitchEnum) -> tuple[str, ...]:
    """
    Return every label a switch instruction can jump to.

    An exhaustive enum switch contributes only its arm labels, because it has no
    default edge.  The passes that walk labels for liveness, redirects and block
    reachability all ask this rather than reading the fields, so the absence of a
    default is stated once.
    """
    if isinstance(instr, MenaiVCodeSwitchEnum):
        if instr.default_label is None:
            return instr.labels

        return (*instr.labels, instr.default_label)

    return (*instr.labels, instr.default_label)


def _fmt_instr(instr: MenaiVCodeInstr) -> str:
    """One-line human-readable representation of a VCode instruction."""
    if isinstance(instr, MenaiVCodeLabel):
        return f"{instr.name}:"

    if isinstance(instr, MenaiVCodeCopy):
        return f"{instr.dst} = COPY {instr.src}"

    if isinstance(instr, MenaiVCodeLoadConst):
        return f"{instr.dst} = LOAD_CONST {instr.value!r}"

    if isinstance(instr, MenaiVCodeBuiltin):
        return f"{instr.dst} = {instr.op} [{' , '.join(str(a) for a in instr.args)}]"

    if isinstance(instr, MenaiVCodeCall):
        return f"{instr.dst} = CALL {instr.func} {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeTailCall):
        return f"TAIL_CALL {instr.func} {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeApply):
        return f"{instr.dst} = APPLY {instr.func} {instr.arg_list}"

    if isinstance(instr, MenaiVCodeTailApply):
        return f"TAIL_APPLY {instr.func} {instr.arg_list}"

    if isinstance(instr, MenaiVCodeMakeClosure):
        name = instr.function.binding_name or "<lambda>"
        return f"{instr.dst} = MAKE_CLOSURE {name!r} {_fmt_regs(instr.captures)}"

    if isinstance(instr, MenaiVCodePatchClosure):
        return f"PATCH_CLOSURE {instr.closure} [{instr.capture_index}] = {instr.value}"

    if isinstance(instr, MenaiVCodeMakeStruct):
        return f"{instr.dst} = MAKE_STRUCT {instr.struct_type.name!r} {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeMakeEnum):
        return f"{instr.dst} = MAKE_ENUM {instr.enum_type} {instr.variant_index}"

    if isinstance(instr, MenaiVCodeMakeList):
        return f"{instr.dst} = MAKE_LIST {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeMakeVector):
        return f"{instr.dst} = MAKE_VECTOR {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeMakeSet):
        return f"{instr.dst} = MAKE_SET {_fmt_regs(instr.args)}"

    if isinstance(instr, MenaiVCodeMakeDict):
        return f"{instr.dst} = MAKE_DICT {[(str(k), str(v)) for k, v in instr.pairs]}"

    if isinstance(instr, MenaiVCodeStructGetIndexed):
        return f"{instr.dst} = STRUCT_GET_INDEXED {instr.struct} [{instr.index}]"

    if isinstance(instr, MenaiVCodeStructWithIndexed):
        return f"{instr.dst} = STRUCT_WITH_INDEXED {instr.struct} [{instr.index}] = {instr.value}"

    if isinstance(instr, MenaiVCodeJump):
        return f"JUMP {instr.label}"

    if isinstance(instr, MenaiVCodeJumpIfTrue):
        return f"JUMP_IF_TRUE {instr.cond} {instr.label}"

    if isinstance(instr, MenaiVCodeJumpIfFalse):
        return f"JUMP_IF_FALSE {instr.cond} {instr.label}"

    if isinstance(instr, MenaiVCodeSwitchInteger):
        return f"SWITCH {instr.src} min={instr.min} {instr.labels} default {instr.default_label}"

    if isinstance(instr, MenaiVCodeReturn):
        return f"RETURN {instr.value}"

    if isinstance(instr, MenaiVCodeReturnIf):
        op = "RETURN_IF_TRUE" if instr.when_true else "RETURN_IF_FALSE"
        return f"{op} {instr.cond}, {instr.value}"

    if isinstance(instr, MenaiVCodeRaise):
        return f"RAISE {instr.message}"

    if isinstance(instr, MenaiVCodeGuard):
        return f"GUARD {instr.value} is {instr.expected_type}"

    return f"<unknown instr {type(instr).__name__}>"
