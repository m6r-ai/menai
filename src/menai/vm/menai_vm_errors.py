"""
VM error codes and the mapping from structured codes to MenaiError exceptions.

The C VM reports two categories of error:

- Runtime errors via a MenaiVMError struct containing a granular integer code
  plus diagnostic context (opcode, ip, call_depth).  The C bridge packages this
  into a _MenaiVMRuntimeError sentinel exception.  This module provides the
  Python-side table that maps each error code to the appropriate exception
  class, message, and optional suggestion/context.
- Bytecode validation errors via a MenaiValidationError struct.  The bridge
  constructs a ValidationError exception from this.

This is the single source of truth for error-code-to-message mapping.
The C bridge no longer contains any string formatting logic.
"""

from dataclasses import dataclass
from enum import Enum, IntEnum

from menai.bytecode.menai_bytecode import Opcode
from menai.bytecode.menai_type_codes import TYPE_NAMES
from menai.menai_error import MenaiCancelledException, MenaiError, MenaiEvalError
from menai.menai_value import MenaiString, MenaiValue


class ValidationErrorType(Enum):
    """Types of bytecode validation errors."""
    INVALID_JUMP_TARGET = "invalid_jump_target"
    INDEX_OUT_OF_BOUNDS = "index_out_of_bounds"
    MISSING_RETURN = "missing_return"
    INVALID_OPCODE = "invalid_opcode"
    INVALID_VARIABLE_ACCESS = "invalid_variable_access"
    UNINITIALIZED_VARIABLE = "uninitialized_variable"


@dataclass
class ValidationError(Exception):
    """Bytecode validation error with detailed context."""
    error_type: ValidationErrorType
    message: str
    instruction_index: int | None = None
    opcode: int | None = None
    context: str | None = None

    def __str__(self) -> str:
        parts = [f"Bytecode validation error: {self.message}"]
        if self.instruction_index is not None:
            parts.append(f"  at instruction {self.instruction_index}")

        if self.opcode is not None:
            parts.append(f"  opcode: {Opcode(self.opcode).name}")

        if self.context:
            parts.append(f"  context: {self.context}")

        return "\n".join(parts)


class VMErrorCode(IntEnum):
    """
    Integer error codes produced by the C VM.

    These mirror the MENAI_ERR_* #define constants in menai_vm_c.h.
    Keeping them in sync is an explicit invariant: the C header is the
    authoritative source, and this enum must match it exactly.
    """

    OK = 0
    NOMEM = -1
    VALUE = -2
    OVERFLOW = -3
    DIVISION_BY_ZERO = -4
    TYPE = -5
    EVAL = -6
    CANCELLED = -7
    TYPE_MISMATCH = -8
    NOT_SYMBOL = -9
    NOT_SYMBOL_PAIR = -10
    IF_NOT_BOOLEAN = -11
    ERROR_MSG_NOT_STRING = -12
    NOT_CALLABLE = -13
    APPLY_SECOND_NOT_LIST = -14
    APPLY_FIRST_NOT_FUNCTION = -15
    PATCH_CLOSURE_NOT_FUNCTION = -16
    INDEX_NOT_INTEGER = -17
    SLICE_INDICES_NOT_INTEGER = -18
    NOT_SINGLE_CHAR_STRING = -19
    RADIX_NOT_INTEGER = -20
    OFFSET_NOT_INTEGER = -21
    VALUE_NOT_INTEGER = -22
    LIST_ELEMENTS_NOT_INTEGERS = -23
    SLICE_START_NOT_INTEGER = -24
    SLICE_END_NOT_INTEGER = -25
    BYTE_NOT_INTEGER = -26
    LIST_TO_STRING_NOT_STRINGS = -27
    RANGE_NOT_INTEGER = -28
    INDEX_OUT_OF_RANGE = -30
    SLICE_START_OUT_OF_RANGE = -31
    SLICE_END_OUT_OF_RANGE = -32
    OFFSET_OUT_OF_BOUNDS = -33
    MODULO_BY_ZERO = -34
    INVALID_RADIX = -35
    VALUE_OUT_OF_RANGE = -36
    INVALID_CODEPOINT = -37
    NEGATIVE_SLICE_INDEX = -38
    NEGATIVE_EXPONENT = -39
    NEGATIVE_SHIFT = -40
    NEGATIVE_ARGUMENT = -41
    SHIFT_TOO_LARGE = -42
    INVALID_LOG_BASE = -43
    SLICE_START_AFTER_END = -44
    ARITY_MISMATCH = -45
    STRUCT_ARITY_MISMATCH = -46
    UNDEFINED_VARIABLE = -47
    STRUCT_FIELD_NOT_FOUND = -48
    EMPTY_LIST = -49
    CALL_DEPTH_EXCEEDED = -50
    UNHASHABLE_KEY = -51
    INVALID_UTF8 = -52
    HEX_EVEN_LENGTH = -53
    INVALID_HEX_CHAR = -54
    TRUNCATED_LEB128 = -55
    RANGE_ZERO_STEP = -56
    CLOSURE_INDEX_OUT_OF_RANGE = -57
    MISSING_RETURN = -58
    UNIMPLEMENTED_OPCODE = -59
    USER_ERROR = -60
    ENUM_VARIANT_NOT_FOUND = -61
    INVALID_RANGES = -62
    EXHAUSTIVE_SWITCH = -63
    BUDGET_EXCEEDED = -64


class _MenaiVMRuntimeError(Exception):
    """
    Sentinel exception raised by the C bridge carrying structured error data.

    This is internal to the menai_vm module.  It is caught by MenaiVM.execute
    and translated into a proper MenaiEvalError (or Python built-in exception)
    using the error table below.  External code should never see this class.

    Attributes:
        code: VMErrorCode integer from the C VM.
        opcode: Opcode that was executing (0 if unknown).
        ip: Instruction pointer at time of error (0 if unknown).
        call_depth: Call stack depth at time of error.
        user_value: MenaiValue raised by (error ...) or variable name string
            for UNDEFINED_VARIABLE.
        backtrace: List of (name, source_line, source_file) tuples capturing
            the call stack at error time, or empty list if none.
        frame_dump: List of (name, ip, [register values]) tuples capturing the
            register contents of each live frame at error time (deepest frame
            first), or empty list if none.  Used to diagnose register-level
            errors such as "cannot call non-function value".
        expected_type: Type the failing operand check required, as the number
            the VM reports for it, or 0 when the raise was not an operand check.
        arity_expected: Parameter count the callee declared, or -1 when the
            error is not an arity error.
        arity_actual: Number of arguments the caller supplied, or -1.
        arity_callee: Name of the callee for an arity error, or "" if unknown.
    """

    def __init__(
        self,
        code: int,
        opcode: int = 0,
        ip: int = 0,
        call_depth: int = 0,
        user_value: MenaiValue | None = None,
        backtrace: list[tuple[str | None, int, str | None]] | None = None,
        frame_dump: list[tuple[str | None, int, list[MenaiValue]]] | None = None,
        expected_type: int = 0,
        arity_expected: int = -1,
        arity_actual: int = -1,
        arity_callee: str = "",
    ) -> None:
        self.code = code
        self.opcode = opcode
        self.ip = ip
        self.call_depth = call_depth
        self.user_value = user_value
        self.backtrace = backtrace or []
        self.frame_dump = frame_dump or []
        self.expected_type = expected_type
        self.arity_expected = arity_expected
        self.arity_actual = arity_actual
        self.arity_callee = arity_callee
        super().__init__(f"VM error {code}")


# Type alias for the error table entries.
# Each entry maps a VMErrorCode to:
#   exception_class: The exception class to raise
#   message: The error message string
#   suggestion: Optional suggestion string
_ErrorTableEntry = tuple[type[MenaiError], str, str | None]


def _eval_error_entry(message: str, suggestion: str | None = None) -> _ErrorTableEntry:
    """Build an error table entry that raises MenaiEvalError."""
    return (MenaiEvalError, message, suggestion)


# The error table.  Each VMErrorCode maps to (exception_class, message, suggestion).
# USER_ERROR is handled specially — its message comes from user_value, not the table.
_ERROR_TABLE: dict[VMErrorCode, _ErrorTableEntry] = {
    VMErrorCode.NOMEM: _eval_error_entry("out of memory"),
    VMErrorCode.OVERFLOW: _eval_error_entry("integer overflow"),
    VMErrorCode.VALUE: _eval_error_entry("invalid value"),
    VMErrorCode.TYPE: _eval_error_entry("type error"),
    VMErrorCode.CANCELLED: _eval_error_entry("Execution was cancelled"),

    VMErrorCode.TYPE_MISMATCH: _eval_error_entry("type mismatch"),
    VMErrorCode.NOT_SYMBOL: _eval_error_entry("argument must be a symbol"),
    VMErrorCode.NOT_SYMBOL_PAIR: _eval_error_entry("arguments must be symbols"),
    VMErrorCode.IF_NOT_BOOLEAN: _eval_error_entry("if condition must be boolean"),
    VMErrorCode.NOT_CALLABLE: _eval_error_entry("cannot call non-function value"),
    VMErrorCode.APPLY_SECOND_NOT_LIST: _eval_error_entry("apply: second argument must be a list"),
    VMErrorCode.APPLY_FIRST_NOT_FUNCTION: _eval_error_entry("apply: first argument must be a function"),
    VMErrorCode.PATCH_CLOSURE_NOT_FUNCTION: _eval_error_entry("patch-closure requires a function"),
    VMErrorCode.INDEX_NOT_INTEGER: _eval_error_entry("index must be an integer"),
    VMErrorCode.SLICE_INDICES_NOT_INTEGER: _eval_error_entry("slice indices must be integers"),
    VMErrorCode.NOT_SINGLE_CHAR_STRING: _eval_error_entry("requires a single-character string"),
    VMErrorCode.RADIX_NOT_INTEGER: _eval_error_entry("radix must be an integer"),
    VMErrorCode.OFFSET_NOT_INTEGER: _eval_error_entry("offset must be an integer"),
    VMErrorCode.VALUE_NOT_INTEGER: _eval_error_entry("value must be an integer"),
    VMErrorCode.LIST_ELEMENTS_NOT_INTEGERS: _eval_error_entry("list elements must be integers"),
    VMErrorCode.SLICE_START_NOT_INTEGER: _eval_error_entry("slice start must be an integer"),
    VMErrorCode.SLICE_END_NOT_INTEGER: _eval_error_entry("slice end must be an integer"),
    VMErrorCode.BYTE_NOT_INTEGER: _eval_error_entry("byte must be an integer"),
    VMErrorCode.LIST_TO_STRING_NOT_STRINGS: _eval_error_entry("list->string: all elements must be strings"),
    VMErrorCode.RANGE_NOT_INTEGER: _eval_error_entry("range requires integer arguments"),
    VMErrorCode.INDEX_OUT_OF_RANGE: _eval_error_entry("index out of range"),
    VMErrorCode.SLICE_START_OUT_OF_RANGE: _eval_error_entry("slice start index out of range"),
    VMErrorCode.SLICE_END_OUT_OF_RANGE: _eval_error_entry("slice end index out of range"),
    VMErrorCode.OFFSET_OUT_OF_BOUNDS: _eval_error_entry("offset out of bounds"),
    VMErrorCode.DIVISION_BY_ZERO: _eval_error_entry("division by zero"),
    VMErrorCode.MODULO_BY_ZERO: _eval_error_entry("modulo by zero"),
    VMErrorCode.INVALID_RADIX: _eval_error_entry("radix must be 2, 8, 10, or 16"),
    VMErrorCode.VALUE_OUT_OF_RANGE: _eval_error_entry("value out of range"),
    VMErrorCode.INVALID_CODEPOINT: _eval_error_entry("invalid Unicode scalar value"),
    VMErrorCode.NEGATIVE_SLICE_INDEX: _eval_error_entry("slice index cannot be negative"),
    VMErrorCode.NEGATIVE_EXPONENT: _eval_error_entry("exponent must be non-negative"),
    VMErrorCode.NEGATIVE_SHIFT: _eval_error_entry("shift amount must be non-negative"),
    VMErrorCode.NEGATIVE_ARGUMENT: _eval_error_entry("argument must be non-negative"),
    VMErrorCode.SHIFT_TOO_LARGE: _eval_error_entry("shift amount too large"),
    VMErrorCode.INVALID_LOG_BASE: _eval_error_entry("invalid log base"),
    VMErrorCode.SLICE_START_AFTER_END: _eval_error_entry(
        "slice start index cannot be greater than end index"
    ),
    VMErrorCode.ARITY_MISMATCH: _eval_error_entry("arity mismatch"),
    VMErrorCode.STRUCT_ARITY_MISMATCH: _eval_error_entry(
        "struct constructor called with wrong number of arguments"
    ),
    VMErrorCode.UNDEFINED_VARIABLE: _eval_error_entry("undefined variable"),
    VMErrorCode.STRUCT_FIELD_NOT_FOUND: _eval_error_entry("struct has no such field"),
    VMErrorCode.EMPTY_LIST: _eval_error_entry("requires a non-empty list"),
    VMErrorCode.CALL_DEPTH_EXCEEDED: _eval_error_entry("maximum call depth exceeded"),
    VMErrorCode.UNHASHABLE_KEY: _eval_error_entry("unhashable type for dict/set key"),
    VMErrorCode.INVALID_UTF8: _eval_error_entry("invalid UTF-8 sequence"),
    VMErrorCode.HEX_EVEN_LENGTH: _eval_error_entry("hex string must have even length"),
    VMErrorCode.INVALID_HEX_CHAR: _eval_error_entry("invalid hex character"),
    VMErrorCode.TRUNCATED_LEB128: _eval_error_entry("truncated LEB128"),
    VMErrorCode.RANGE_ZERO_STEP: _eval_error_entry("range: step cannot be zero"),
    VMErrorCode.CLOSURE_INDEX_OUT_OF_RANGE: _eval_error_entry("closure index out of range"),
    VMErrorCode.MISSING_RETURN: _eval_error_entry(
        "frame execution ended without RETURN instruction"
    ),
    VMErrorCode.UNIMPLEMENTED_OPCODE: _eval_error_entry("unimplemented opcode"),
    VMErrorCode.ENUM_VARIANT_NOT_FOUND: _eval_error_entry(
        "enum has no such variant"
    ),
    VMErrorCode.INVALID_RANGES: _eval_error_entry(
        "character set must be a non-empty even-length vector of ascending codepoint range pairs"
    ),
    VMErrorCode.EXHAUSTIVE_SWITCH: _eval_error_entry(
        "switch index out of range in a switch compiled as exhaustive"
    ),
    VMErrorCode.BUDGET_EXCEEDED: _eval_error_entry(
        "instruction budget exhausted"
    ),
}


# Each type a check can require, phrased to complete "type mismatch: expects
# ...".  The VM numbers the types in the order TYPE_NAMES lists them, so the
# identifier an operand check reports selects the phrase from that order.
_TYPE_EXPECTATIONS: dict[str, str] = {
    "none": "#none",
    "boolean": "a boolean",
    "integer": "an integer",
    "float": "a float",
    "string": "a string",
    "symbol": "a symbol",
    "list": "a list",
    "dict": "a dict",
    "set": "a set",
    "function": "a function",
    "bytes": "a bytes value",
    "struct": "a struct",
    "structtype": "a structtype",
    "vector": "a vector",
    "enum": "an enum",
    "enumtype": "an enumtype",
}

def _type_mismatch_message(expected_type: int) -> str:
    """
    Format a type mismatch, naming the type the failing check required.

    Args:
        expected_type: The type the failing operand check required, as the
            number the VM reports for it, or 0 when the raise was not an
            operand check.

    Returns:
        The error message.  A mismatch that names no type keeps the bare
        "type mismatch".
    """
    if 1 <= expected_type <= len(TYPE_NAMES):
        return f"type mismatch: expects {_TYPE_EXPECTATIONS[TYPE_NAMES[expected_type - 1]]}"

    return "type mismatch"


def translate_vm_error(
    code: int,
    opcode: int = 0,
    ip: int = 0,
    call_depth: int = 0,
    user_value: MenaiValue | None = None,
    backtrace: list[tuple[str | None, int, str | None]] | None = None,
    frame_dump: list[tuple[str | None, int, list[MenaiValue]]] | None = None,
    expected_type: int = 0,
    arity_expected: int = -1,
    arity_actual: int = -1,
    arity_callee: str = "",
) -> Exception:
    """
    Translate a structured VM error into the appropriate MenaiError exception.

    This is called by MenaiVM.execute when it catches a _MenaiVMRuntimeError.
    It looks up the error code in the table and constructs the appropriate
    exception instance.  For MenaiEvalError subclasses, the structured
    diagnostic fields (opcode, ip, call_depth) are attached as attributes.

    For USER_ERROR, the user-supplied message becomes the exception message.

    Args:
        code: The VMErrorCode integer from the C VM.
        opcode: The opcode that was executing.
        ip: The instruction pointer at time of error.
        call_depth: The call stack depth at time of error.
        user_value: MenaiValue raised by (error ...) for USER_ERROR, or
            MenaiString containing the variable name for UNDEFINED_VARIABLE.
        backtrace: List of (name, source_line, source_file) tuples from the
            C VM call stack at error time, or None if unavailable.
        frame_dump: List of (name, ip, [register values]) tuples from the C VM
            capturing each live frame's registers at error time, or None.
        expected_type: Type the failing operand check required, as the number
            the VM reports for it, or 0 when the raise was not an operand
            check.
        arity_expected: Parameter count the callee declared, or -1 when the
            error is not an arity error.
        arity_actual: Number of arguments the caller supplied, or -1.
        arity_callee: Name of the callee for an arity error, or "" if unknown.

    Returns:
        An exception instance ready to be raised.
    """
    # USER_ERROR is special — the message comes from the raised value.
    if code == VMErrorCode.USER_ERROR:
        if isinstance(user_value, MenaiString):
            msg = user_value.to_python()

        elif user_value is not None:
            msg = user_value.describe()

        else:
            msg = "user error"

        return MenaiEvalError(
            msg,
            error_code=code,
            error_value=user_value,
            vm_opcode=opcode,
            vm_ip=ip,
            vm_call_depth=call_depth,
            backtrace=backtrace,
            frame_dump=frame_dump,
        )

    # CANCELLED maps to MenaiCancelledException.
    if code == VMErrorCode.CANCELLED:
        return MenaiCancelledException(
            error_code=code,
            vm_opcode=opcode,
            vm_ip=ip,
            vm_call_depth=call_depth,
            backtrace=backtrace,
            frame_dump=frame_dump,
        )

    # Look up in the error table.
    try:
        vm_code = VMErrorCode(code)

    except ValueError:
        return RuntimeError(f"unknown VM error code: {code}")

    entry = _ERROR_TABLE.get(vm_code)
    if entry is None:
        return RuntimeError(f"unhandled VM error code: {code}")

    exc_class, message, suggestion = entry

    if user_value is not None and code == VMErrorCode.UNDEFINED_VARIABLE:
        message = f"undefined variable: {user_value.to_python()}"

    if code == VMErrorCode.TYPE_MISMATCH:
        message = _type_mismatch_message(expected_type)

    elif code == VMErrorCode.ARITY_MISMATCH:
        callee = f'"{arity_callee}" ' if arity_callee else ""
        message = (
            f"arity mismatch: {callee}expects {arity_expected} "
            f"argument{'s' if arity_expected != 1 else ''} but got {arity_actual}"
        )

    elif code == VMErrorCode.STRUCT_ARITY_MISMATCH:
        message = (
            f"struct constructor expects {arity_expected} "
            f"field{'s' if arity_expected != 1 else ''} but got {arity_actual}"
        )

    return exc_class(
        message,
        suggestion=suggestion,
        error_code=code,
        vm_opcode=opcode,
        vm_ip=ip,
        vm_call_depth=call_depth,
        backtrace=backtrace,
        frame_dump=frame_dump,
    )
