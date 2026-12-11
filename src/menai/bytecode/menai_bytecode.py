"""Bytecode definitions for Menai virtual machine."""

import array
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum

from menai.menai_value import MenaiValue


# Source-position foldability masks for _op.  _FOLD_SRC01 marks a two-source
# opcode whose src0 and src1 positions may each hold a constant-pool index.
# _FOLD_SRC0 marks a one-source opcode whose src0 position may.
# _FOLD_SRC012 marks a three-source opcode whose src0, src1, and src2
# positions may each hold a constant-pool index.
# _FOLD_SRC1 and _FOLD_SRC2 mark opcodes whose only foldable position is src1
# or src2 respectively (e.g. RETURN_IF_* folds its value but not its
# condition; PATCH_CLOSURE folds its value but not its closure).
_FOLD_SRC0 = 0b001
_FOLD_SRC1 = 0b010
_FOLD_SRC2 = 0b100
_FOLD_SRC01 = 0b011
_FOLD_SRC012 = 0b111


def _op(
    n: int,
    arg_count: int = 0,
    const_mask: int = 0,
    types: tuple[str | None, ...] = (),
) -> tuple[int, int, int, tuple[str | None, ...]]:
    """
    Helper to construct an Opcode value: (integer_value, arg_count, const_mask, types).

    arg_count is the number of instruction-stream arguments the opcode encodes

    const_mask is a 3-bit mask of which source positions may hold a
    constant-pool index instead of a register.  Bit i set means source position
    i is foldable.  A zero mask means the opcode takes registers only.

    types declares the type each source position must have, parallel to the
    opcode's operands and in the same order.  None (or 'any') means the opcode
    imposes no requirement on that position.  An empty tuple declares that the
    opcode imposes no requirement on any position.

    A declared type asserts two things about the position it names: that the
    opcode reads it on every path the instruction executes, and that the value
    there is a source operand rather than an immediate the instruction encodes.
    A check is emitted ahead of the instruction from this declaration, so a
    position read only on one path would raise on a correct program, and
    declaring a type for a count, index or jump target would check a field that
    holds a number rather than a value.

    The declaration is the opcode's half of the operand contract.  It is what
    a MENAI_DEBUG_TYPES build checks each operand read against, so an opcode
    that declares nothing has no check, and the build that emits the tables
    refuses to compile while one exists.  For every opcode-backed builtin the
    declaration must agree with the builtin's entry in the type-signature
    table, and a test asserts that it does: the signature table remains the
    authority, and this is its per-opcode projection into the VM.
    """
    return (n, arg_count, const_mask, types)


class Opcode(IntEnum):
    """
    Bytecode operation codes.

    Each member's value is an (integer_value, arg_count, const_mask) tuple.
    The integer value is used for fast VM dispatch (IntEnum identity).
    The arg_count property returns the number of instruction-stream arguments.

    Encoding arg_count directly on the enum eliminates the error-prone
    no_arg_opcodes / two_arg_opcodes sets that previously lived in
    Instruction.arg_count().

    const_mask records which source positions the opcode can take as a
    constant-pool index rather than a register.  The instruction tag may only
    set a bit for a position the opcode's mask permits; the validator rejects
    any other tag.
    """

    _arg_count: int   # Set in __new__; declared here so mypy knows the attribute exists
    _const_mask: int  # Set in __new__; declared here so mypy knows the attribute exists
    _types: tuple[str | None, ...]  # Set in __new__; declared here so mypy knows it exists

    def __new__(
        cls,
        int_value: int,
        arg_count: int = 0,
        const_mask: int = 0,
        types: tuple[str | None, ...] = (),
    ) -> 'Opcode':
        obj = int.__new__(cls, int_value,)
        obj._value_ = int_value
        obj._arg_count = arg_count
        obj._const_mask = const_mask
        obj._types = types
        return obj

    def arg_count(self) -> int:
        """Number of instruction-stream arguments (0, 1, or 2)."""
        return self._arg_count

    def operand_types(self) -> tuple[str | None, ...]:
        """
        Return the declared type of each source operand, in operand order.

        An empty tuple means the opcode declares no requirement on any
        position.  A None entry means that position imposes no requirement.
        """
        return self._types

    def const_mask(self) -> int:
        """
        Return the 3-bit mask of source positions foldable to a constant.

        Bit i set means source position i may hold a constant-pool index
        instead of a register.  A zero mask means registers only.
        """
        return self._const_mask

    # Constants
    LOAD_NONE = _op(0)                  # r_dest = #none
    LOAD_TRUE = _op(1)                  # r_dest = #t
    LOAD_FALSE = _op(2)                 # r_dest = #f
    LOAD_EMPTY_LIST = _op(3)            # r_dest = []
    LOAD_EMPTY_DICT = _op(4)            # r_dest = {}
    LOAD_EMPTY_SET = _op(5)             # r_dest = #{}
    LOAD_CONST = _op(6, 1, 0, ('-',))              # r_dest = constants[src0]
    COPY = _op(7, 1, 0, ('-',))                    # r_dest = r_src0  (registers, refcounted)
    MOVE = _op(8, 1, 0, ('-',))                    # r_dest = r_src0, then r_src0 = #none  (transfer)

    # Control flow
    JUMP = _op(9, 1, 0, ('-',))                   # Unconditional jump: JUMP offset
    JUMP_IF_FALSE = _op(10, 2, 0, ('-',))          # JUMP_IF_FALSE r_src0, @src1 — jump to src1 if r_src0 is false
    JUMP_IF_TRUE = _op(11, 2, 0, ('-',))           # JUMP_IF_TRUE r_src0, @src1 — jump to src1 if r_src0 is true
    RAISE_ERROR = _op(12, 1, _FOLD_SRC0, ('-',))  # RAISE_ERROR r_src0 — raise error with a message

    # Functions
    MAKE_CLOSURE = _op(13, 1, 0, ('-',))           # r_dest = MAKE_CLOSURE code_objects[src0]
    PATCH_CLOSURE = _op(14, 3, _FOLD_SRC2, ('function', None, None))  # r_src0.captures[src1] = r_src2
    CALL = _op(15, 2, _FOLD_SRC0, ('-',))       # r_dest = CALL r_src0 src1 — func in src0, arity in src1, result to dest
    TAIL_CALL = _op(16, 2, _FOLD_SRC0, ('-',))  # TAIL_CALL r_src0 src1 — func in src0, arity in src1, no dest
    # r_dest = APPLY r_src0 r_src1 — func in src0, arg_list reg in src1, result to dest
    APPLY = _op(17, 2, 0, ('-',))
    TAIL_APPLY = _op(18, 2, 0, ('-',))             # TAIL_APPLY r_src0 r_src1 — func in src0, arg_list reg in src1, no dest
    RETURN = _op(19, 1, _FOLD_SRC0, ('-',))     # RETURN r_src0 — return value in r_src0

    # None operations
    NONE_P = _op(20, 1, 0, (None,))                 # r_dest = (none? r_src0)

    # Function operations
    FUNCTION_P = _op(21, 1, 0, (None,))             # r_dest = (function? r_src0)
    FUNCTION_EQ_P = _op(22, 2, 0, ('function', 'function'))          # r_dest = (function=? r_src0 r_src1)
    FUNCTION_NEQ_P = _op(23, 2, 0, ('function', 'function'))         # r_dest = (function!=? r_src0 r_src1)
    FUNCTION_MIN_ARITY = _op(24, 1, 0, ('function',))     # r_dest = (function-min-arity r_src0)
    FUNCTION_VARIADIC_P = _op(25, 1, 0, ('function',))    # r_dest = (function-variadic? r_src0)
    FUNCTION_ACCEPTS_P = _op(26, 2, 0, ('function', 'integer'))     # r_dest = (function-accepts? r_src0 r_src1)

    # Symbol operations
    SYMBOL_P = _op(27, 1, 0, (None,))               # r_dest = (symbol? r_src0)
    SYMBOL_EQ_P = _op(28, 2, 0, ('symbol', 'symbol'))            # r_dest = (symbol=? r_src0 r_src1)
    SYMBOL_NEQ_P = _op(29, 2, 0, ('symbol', 'symbol'))           # r_dest = (symbol!=? r_src0 r_src1)
    SYMBOL_TO_STRING = _op(30, 1, 0, ('symbol',))       # r_dest = (symbol->string r_src0)

    # Boolean operations
    BOOLEAN_P = _op(31, 1, 0, (None,))             # r_dest = (boolean? r_src0)
    BOOLEAN_EQ_P = _op(32, 2, 0, ('boolean', 'boolean'))          # r_dest = (boolean=? r_src0 r_src1)
    BOOLEAN_NEQ_P = _op(33, 2, 0, ('boolean', 'boolean'))         # r_dest = (boolean!=? r_src0 r_src1)
    BOOLEAN_NOT = _op(34, 1, 0, ('boolean',))           # r_dest = (boolean-not r_src0)

    # Integer operations
    INTEGER_P = _op(35, 1, _FOLD_SRC0, (None,))          # r_dest = (integer? r_src0)
    INTEGER_EQ_P = _op(36, 2, _FOLD_SRC01, ('integer', 'integer'))      # r_dest = (integer=? r_src0 r_src1)
    INTEGER_NEQ_P = _op(37, 2, _FOLD_SRC01, ('integer', 'integer'))     # r_dest = (integer!=? r_src0 r_src1)
    INTEGER_LT_P = _op(38, 2, _FOLD_SRC01, ('integer', 'integer'))      # r_dest = (integer<? r_src0 r_src1)
    INTEGER_GT_P = _op(39, 2, _FOLD_SRC01, ('integer', 'integer'))      # r_dest = (integer>? r_src0 r_src1)
    INTEGER_LTE_P = _op(40, 2, _FOLD_SRC01, ('integer', 'integer'))     # r_dest = (integer<=? r_src0 r_src1)
    INTEGER_GTE_P = _op(41, 2, _FOLD_SRC01, ('integer', 'integer'))     # r_dest = (integer>=? r_src0 r_src1)
    INTEGER_ABS = _op(42, 1, _FOLD_SRC0, ('integer',))        # r_dest = (integer-abs r_src0)
    INTEGER_ADD = _op(43, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer+ r_src0 r_src1)
    INTEGER_SUB = _op(44, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer- r_src0 r_src1)
    INTEGER_MUL = _op(45, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer* r_src0 r_src1)
    INTEGER_DIV = _op(46, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer/ r_src0 r_src1)
    INTEGER_MOD = _op(47, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer% r_src0 r_src1)
    INTEGER_NEG = _op(48, 1, _FOLD_SRC0, ('integer',))        # r_dest = (integer-neg r_src0)
    INTEGER_EXPN = _op(49, 2, _FOLD_SRC01, ('integer', 'integer'))      # r_dest = (integer-expn r_src0 r_src1)
    INTEGER_BIT_NOT = _op(50, 1, _FOLD_SRC0, ('integer',))    # r_dest = (integer-bit-not r_src0)
    INTEGER_BIT_SHIFT_LEFT = _op(51, 2, _FOLD_SRC01, ('integer', 'integer'))
                                        # r_dest = (integer-bit-shift-left r_src0 r_src1)
    INTEGER_BIT_SHIFT_RIGHT = _op(52, 2, _FOLD_SRC01, ('integer', 'integer'))
                                        # r_dest = (integer-bit-shift-right r_src0 r_src1)
    INTEGER_BIT_OR = _op(53, 2, _FOLD_SRC01, ('integer', 'integer'))    # r_dest = (integer-bit-or r_src0 r_src1)
    INTEGER_BIT_AND = _op(54, 2, _FOLD_SRC01, ('integer', 'integer'))   # r_dest = (integer-bit-and r_src0 r_src1)
    INTEGER_BIT_XOR = _op(55, 2, _FOLD_SRC01, ('integer', 'integer'))   # r_dest = (integer-bit-xor r_src0 r_src1)
    INTEGER_MIN = _op(56, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer-min r_src0 r_src1)
    INTEGER_MAX = _op(57, 2, _FOLD_SRC01, ('integer', 'integer'))       # r_dest = (integer-max r_src0 r_src1)
    INTEGER_TO_FLOAT = _op(58, 1, _FOLD_SRC0, ('integer',))   # r_dest = (integer->float r_src0)
    INTEGER_TO_STRING = _op(59, 2, _FOLD_SRC01, ('integer', 'integer'))   # r_dest = (integer->string r_src0 r_src1)
    INTEGER_CODEPOINT_TO_STRING = _op(60, 1, _FOLD_SRC0, ('integer',))
                                        # r_dest = (integer-codepoint->string r_src0)

    # Floating point operations
    FLOAT_P = _op(61, 1, _FOLD_SRC0, (None,))               # r_dest = (float? r_src0)
    FLOAT_EQ_P = _op(62, 2, _FOLD_SRC01, ('float', 'float'))            # r_dest = (float=? r_src0 r_src1)
    FLOAT_NEQ_P = _op(63, 2, _FOLD_SRC01, ('float', 'float'))           # r_dest = (float!=? r_src0 r_src1)
    FLOAT_LT_P = _op(64, 2, _FOLD_SRC01, ('float', 'float'))            # r_dest = (float<? r_src0 r_src1)
    FLOAT_GT_P = _op(65, 2, _FOLD_SRC01, ('float', 'float'))            # r_dest = (float>? r_src0 r_src1)
    FLOAT_LTE_P = _op(66, 2, _FOLD_SRC01, ('float', 'float'))           # r_dest = (float<=? r_src0 r_src1)
    FLOAT_GTE_P = _op(67, 2, _FOLD_SRC01, ('float', 'float'))           # r_dest = (float>=? r_src0 r_src1)
    FLOAT_NEG = _op(68, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-neg r_src0)
    FLOAT_ADD = _op(69, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float+ r_src0 r_src1)
    FLOAT_SUB = _op(70, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float- r_src0 r_src1)
    FLOAT_MUL = _op(71, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float* r_src0 r_src1)
    FLOAT_DIV = _op(72, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float/ r_src0 r_src1)
    FLOAT_FLOOR_DIV = _op(73, 2, _FOLD_SRC01, ('float', 'float'))       # r_dest = (float// r_src0 r_src1)
    FLOAT_MOD = _op(74, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float% r_src0 r_src1)
    FLOAT_EXP = _op(75, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-exp r_src0)
    FLOAT_EXPN = _op(76, 2, _FOLD_SRC01, ('float', 'float'))            # r_dest = (float-expn r_src0 r_src1)
    FLOAT_LOG = _op(77, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-log r_src0)
    FLOAT_LOG10 = _op(78, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-log10 r_src0)
    FLOAT_LOG2 = _op(79, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-log2 r_src0)
    FLOAT_LOGN = _op(80, 2, _FOLD_SRC01, ('float', 'float'))            # r_dest = (float-logn r_src0 r_src1)
    FLOAT_SIN = _op(81, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-sin r_src0)
    FLOAT_COS = _op(82, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-cos r_src0)
    FLOAT_TAN = _op(83, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-tan r_src0)
    FLOAT_SQRT = _op(84, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-sqrt r_src0)
    FLOAT_ABS = _op(85, 1, _FOLD_SRC0, ('float',))             # r_dest = (float-abs r_src0)
    FLOAT_TO_INTEGER = _op(86, 1, _FOLD_SRC0, ('float',))      # r_dest = (float->integer r_src0)
    FLOAT_TO_STRING = _op(87, 1, _FOLD_SRC0, ('float',))       # r_dest = (float->string r_src0)
    FLOAT_FLOOR = _op(88, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-floor r_src0)
    FLOAT_CEIL = _op(89, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-ceil r_src0)
    FLOAT_ROUND = _op(90, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-round r_src0)
    FLOAT_MIN = _op(91, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float-min r_src0 r_src1)
    FLOAT_MAX = _op(92, 2, _FOLD_SRC01, ('float', 'float'))             # r_dest = (float-max r_src0 r_src1)
    FLOAT_ATAN2 = _op(93, 2, _FOLD_SRC01, ('float', 'float'))           # r_dest = (float-atan2 r_src0 r_src1)
    FLOAT_COSH = _op(94, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-cosh r_src0)
    FLOAT_SINH = _op(95, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-sinh r_src0)
    FLOAT_TANH = _op(96, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-tanh r_src0)
    FLOAT_ASIN = _op(97, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-asin r_src0)
    FLOAT_ACOS = _op(98, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-acos r_src0)
    FLOAT_ATAN = _op(99, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-atan r_src0)
    FLOAT_HYPOT = _op(100, 2, _FOLD_SRC01, ('float', 'float'))           # r_dest = (float-hypot r_src0 r_src1)
    FLOAT_EXP2 = _op(101, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-exp2 r_src0)
    FLOAT_CBRT = _op(102, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-cbrt r_src0)
    FLOAT_EXPM1 = _op(103, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-expm1 r_src0)
    FLOAT_LOG1P = _op(104, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-log1p r_src0)
    FLOAT_TRUNC = _op(105, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-trunc r_src0)
    FLOAT_COPYSIGN = _op(106, 2, _FOLD_SRC01, ('float', 'float'))        # r_dest = (float-copysign r_src0 r_src1)

    # String operations
    STRING_P = _op(107, 1, _FOLD_SRC0, (None,))              # r_dest = (string? r_src0)
    STRING_EQ_P = _op(108, 2, _FOLD_SRC01, ('string', 'string'))           # r_dest = (string=? r_src0 r_src1)
    STRING_NEQ_P = _op(109, 2, _FOLD_SRC01, ('string', 'string'))          # r_dest = (string!=? r_src0 r_src1)
    STRING_LT_P = _op(110, 2, _FOLD_SRC01, ('string', 'string'))           # r_dest = (string<? r_src0 r_src1)
    STRING_GT_P = _op(111, 2, _FOLD_SRC01, ('string', 'string'))           # r_dest = (string>? r_src0 r_src1)
    STRING_LTE_P = _op(112, 2, _FOLD_SRC01, ('string', 'string'))          # r_dest = (string<=? r_src0 r_src1)
    STRING_GTE_P = _op(113, 2, _FOLD_SRC01, ('string', 'string'))          # r_dest = (string>=? r_src0 r_src1)
    STRING_LENGTH = _op(114, 1, _FOLD_SRC0, ('string',))         # r_dest = (string-length r_src0)
    STRING_UPCASE = _op(115, 1, _FOLD_SRC0, ('string',))         # r_dest = (string-upcase r_src0)
    STRING_DOWNCASE = _op(116, 1, _FOLD_SRC0, ('string',))       # r_dest = (string-downcase r_src0)
    STRING_TRIM = _op(117, 1, _FOLD_SRC0, ('string',))           # r_dest = (string-trim r_src0)
    STRING_TRIM_LEFT = _op(118, 1, _FOLD_SRC0, ('string',))      # r_dest = (string-trim-left r_src0)
    STRING_TRIM_RIGHT = _op(119, 1, _FOLD_SRC0, ('string',))     # r_dest = (string-trim-right r_src0)
    STRING_TO_INTEGER = _op(120, 2, _FOLD_SRC01, ('string', 'integer'))     # r_dest = (string->integer r_src0 r_src1)
    STRING_TO_FLOAT = _op(121, 1, _FOLD_SRC0, ('string',))       # r_dest = (string->float r_src0)
    STRING_TO_LIST = _op(122, 2, _FOLD_SRC01, ('string', 'string'))        # r_dest = (string->list r_src0 r_src1)
    STRING_NTH = _op(123, 2, _FOLD_SRC01, ('string', 'integer'))            # r_dest = (string-nth r_src0 r_src1)
    STRING_PREFIX_P = _op(124, 2, _FOLD_SRC01, ('string', 'string'))       # r_dest = (string-prefix? r_src0 r_src1)
    STRING_SUFFIX_P = _op(125, 2, _FOLD_SRC01, ('string', 'string'))       # r_dest = (string-suffix? r_src0 r_src1)
    STRING_CONCAT = _op(126, 2, _FOLD_SRC01, ('string', 'string'))         # r_dest = (string-concat r_src0 r_src1)
    # r_dest = (string-slice r_src0 r_src1 r_src2)
    STRING_SLICE = _op(127, 3, _FOLD_SRC012, ('string', 'integer', 'integer'))
    # r_dest = (string-replace r_src0 r_src1 r_src2)
    STRING_REPLACE = _op(128, 3, _FOLD_SRC012, ('string', 'string', 'string'))
    STRING_INDEX = _op(129, 2, _FOLD_SRC01, ('string', 'string'))          # r_dest = (string-index r_src0 r_src1)
    STRING_TO_INTEGER_CODEPOINT = _op(130, 1, _FOLD_SRC0, ('string',))
                                        # r_dest = (string->integer-codepoint r_src0)
    # Dictionary operations
    MAKE_DICT = _op(131, 1, 0, ('-',))             # r_dest = MAKE_DICT src0 — pair count; pairs staged at local_count
    DICT_P = _op(132, 1, _FOLD_SRC0, (None,))                # r_dest = (dict? r_src0)
    DICT_EQ_P = _op(133, 2, _FOLD_SRC01, ('dict', 'dict'))             # r_dest = (dict=? r_src0 r_src1)
    DICT_NEQ_P = _op(134, 2, _FOLD_SRC01, ('dict', 'dict'))            # r_dest = (dict!=? r_src0 r_src1)
    DICT_KEYS = _op(135, 1, _FOLD_SRC0, ('dict',))             # r_dest = (dict-keys r_src0)
    DICT_VALUES = _op(136, 1, _FOLD_SRC0, ('dict',))           # r_dest = (dict-values r_src0)
    DICT_LENGTH = _op(137, 1, _FOLD_SRC0, ('dict',))           # r_dest = (dict-length r_src0)
    DICT_HAS_P = _op(138, 2, _FOLD_SRC01, ('dict', None))            # r_dest = (dict-has? r_src0 r_src1)
    DICT_WITHOUT = _op(139, 2, _FOLD_SRC01, ('dict', None))          # r_dest = (dict-without r_src0 r_src1)
    DICT_MERGE = _op(140, 2, _FOLD_SRC01, ('dict', 'dict'))            # r_dest = (dict-merge r_src0 r_src1)
    DICT_WITH = _op(141, 3, _FOLD_SRC012, ('dict', None, None))             # r_dest = (dict-with r_src0 r_src1 r_src2)
    DICT_GET = _op(142, 3, _FOLD_SRC012, ('dict', None, None))              # r_dest = (dict-get r_src0 r_src1 r_src2)

    # List operations
    MAKE_LIST = _op(143, 1, 0, ('-',))             # r_dest = MAKE_LIST src0 — element count; elements staged at local_count
    LIST_P = _op(144, 1, _FOLD_SRC0, (None,))                # r_dest = (list? r_src0)
    LIST_EQ_P = _op(145, 2, _FOLD_SRC01, ('list', 'list'))             # r_dest = (list=? r_src0 r_src1)
    LIST_NEQ_P = _op(146, 2, _FOLD_SRC01, ('list', 'list'))            # r_dest = (list!=? r_src0 r_src1)
    LIST_PREPEND = _op(147, 2, _FOLD_SRC01, ('list', None))          # r_dest = (list-prepend r_src0 r_src1)
    LIST_APPEND = _op(148, 2, _FOLD_SRC01, ('list', None))           # r_dest = (list-append r_src0 r_src1)
    LIST_REVERSE = _op(149, 1, _FOLD_SRC0, ('list',))          # r_dest = (list-reverse r_src0)
    LIST_FIRST = _op(150, 1, _FOLD_SRC0, ('list',))            # r_dest = (list-first r_src0)
    LIST_REST = _op(151, 1, _FOLD_SRC0, ('list',))             # r_dest = (list-rest r_src0)
    LIST_LAST = _op(152, 1, _FOLD_SRC0, ('list',))             # r_dest = (list-last r_src0)
    LIST_LENGTH = _op(153, 1, _FOLD_SRC0, ('list',))           # r_dest = (list-length r_src0)
    LIST_NTH = _op(154, 2, _FOLD_SRC01, ('list', 'integer'))              # r_dest = (list-nth r_src0 r_src1)
    LIST_NULL_P = _op(155, 1, _FOLD_SRC0, ('list',))           # r_dest = (list-null? r_src0)
    LIST_MEMBER_P = _op(156, 2, _FOLD_SRC01, ('list', None))         # r_dest = (list-member? r_src0 r_src1)
    LIST_INDEX = _op(157, 2, _FOLD_SRC01, ('list', None))            # r_dest = (list-index r_src0 r_src1)
    LIST_SLICE = _op(158, 3, _FOLD_SRC012, ('list', 'integer', 'integer'))            # r_dest = (list-slice r_src0 r_src1 r_src2)
    LIST_WITHOUT = _op(159, 2, _FOLD_SRC01, ('list', None))          # r_dest = (list-without r_src0 r_src1)
    LIST_CONCAT = _op(160, 2, _FOLD_SRC01, ('list', 'list'))           # r_dest = (list-concat r_src0 r_src1)
    LIST_TO_STRING = _op(161, 2, _FOLD_SRC01, ('list', 'string'))        # r_dest = (list->string r_src0 r_src1)
    LIST_TO_SET = _op(162, 1, _FOLD_SRC0, ('list',))           # r_dest = (list->set r_src0)

    # Set operations
    MAKE_SET = _op(163, 1, 0, ('-',))              # r_dest = MAKE_SET src0 — element count; elements staged at local_count
    SET_P = _op(164, 1, _FOLD_SRC0, (None,))                 # r_dest = (set? r_src0)
    SET_EQ_P = _op(165, 2, _FOLD_SRC01, ('set', 'set'))              # r_dest = (set=? r_src0 r_src1)
    SET_NEQ_P = _op(166, 2, _FOLD_SRC01, ('set', 'set'))             # r_dest = (set!=? r_src0 r_src1)
    SET_MEMBER_P = _op(167, 2, _FOLD_SRC01, ('set', None))          # r_dest = (set-member? r_src0 r_src1)
    SET_WITH = _op(168, 2, _FOLD_SRC01, ('set', None))              # r_dest = (set-with r_src0 r_src1)
    SET_WITHOUT = _op(169, 2, _FOLD_SRC01, ('set', None))           # r_dest = (set-without r_src0 r_src1)
    SET_LENGTH = _op(170, 1, _FOLD_SRC0, ('set',))            # r_dest = (set-length r_src0)
    SET_UNION = _op(171, 2, _FOLD_SRC01, ('set', 'set'))             # r_dest = (set-union r_src0 r_src1)
    SET_INTERSECTION = _op(172, 2, _FOLD_SRC01, ('set', 'set'))      # r_dest = (set-intersection r_src0 r_src1)
    SET_DIFFERENCE = _op(173, 2, _FOLD_SRC01, ('set', 'set'))        # r_dest = (set-difference r_src0 r_src1)
    SET_SUBSET_P = _op(174, 2, _FOLD_SRC01, ('set', 'set'))          # r_dest = (set-subset? r_src0=superset r_src1=subset)
    SET_TO_LIST = _op(175, 1, _FOLD_SRC0, ('set',))           # r_dest = (set->list r_src0)

    # Struct operations
    MAKE_STRUCT = _op(176, 1, 0, ('-',))           # r_dest = MAKE_STRUCT src0 — field count; type at local_count, fields above
    STRUCT_P = _op(177, 1, _FOLD_SRC0, (None,))              # r_dest = (struct? r_src0)
    STRUCT_IS_INSTANCE_P = _op(178, 2, _FOLD_SRC01, ('struct', 'structtype'))  # r_dest = (struct-is-instance? r_src0 r_src1)
    # r_dest = (struct-get r_src0 field_sym) - field access by symbol name
    STRUCT_GET = _op(179, 2, _FOLD_SRC01, ('struct', 'symbol'))
    # r_dest = indexed field read at r_src1 (compiler-internal)
    STRUCT_GET_INDEXED = _op(180, 2, _FOLD_SRC01, ('struct', 'integer'))
    STRUCT_WITH = _op(181, 3, _FOLD_SRC012, ('struct', 'symbol', None))           # r_dest = (struct-with r_src0 field_sym r_src1)
    # r_dest = indexed field update of r_src0 at r_src1 (compiler-internal)
    STRUCT_WITH_INDEXED = _op(182, 3, _FOLD_SRC012, ('struct', 'integer', None))
    STRUCT_EQ_P = _op(183, 2, _FOLD_SRC01, ('struct', 'struct'))           # r_dest = (struct=? r_src0 r_src1)
    STRUCT_NEQ_P = _op(184, 2, _FOLD_SRC01, ('struct', 'struct'))          # r_dest = (struct!=? r_src0 r_src1)
    STRUCT_TYPE = _op(185, 1, _FOLD_SRC0, ('struct',))           # r_dest = (struct-type r_src0) → MenaiStructType value
    STRUCTTYPE_P = _op(186, 1, _FOLD_SRC0, (None,))          # r_dest = (structtype? r_src0)
    STRUCTTYPE_EQ_P = _op(187, 2, _FOLD_SRC01, ('structtype', 'structtype'))       # r_dest = (structtype=? r_src0 r_src1)
    STRUCTTYPE_NEQ_P = _op(188, 2, _FOLD_SRC01, ('structtype', 'structtype'))      # r_dest = (structtype!=? r_src0 r_src1)
    STRUCTTYPE_NAME = _op(189, 1, _FOLD_SRC0, ('structtype',))       # r_dest = (structtype-name r_src0) → string
    STRUCTTYPE_FIELDS = _op(190, 1, _FOLD_SRC0, ('structtype',))     # r_dest = (structtype-fields r_src0) → list of symbols

    # Generate integer range list
    RANGE = _op(191, 3, _FOLD_SRC012, ('integer', 'integer', 'integer'))                 # r_dest = (range r_src0 r_src1 r_src2)

    # Bytes operations — type foundation
    BYTES_P = _op(192, 1, _FOLD_SRC0, (None,))               # r_dest = (bytes? r_src0)
    BYTES_EQ_P = _op(193, 2, _FOLD_SRC01, ('bytes', 'bytes'))            # r_dest = (bytes=? r_src0 r_src1)
    BYTES_NEQ_P = _op(194, 2, _FOLD_SRC01, ('bytes', 'bytes'))           # r_dest = (bytes!=? r_src0 r_src1)
    BYTES_LENGTH = _op(195, 1, _FOLD_SRC0, ('bytes',))          # r_dest = (bytes-length r_src0)
    BYTES_NTH = _op(196, 2, _FOLD_SRC01, ('bytes', 'integer'))             # r_dest = (bytes-nth r_src0 r_src1)
    BYTES_APPEND_U8 = _op(197, 2, _FOLD_SRC01, ('bytes', 'integer'))       # r_dest = (bytes-append-u8 r_src0 r_src1)
    LIST_TO_BYTES = _op(198, 1, _FOLD_SRC0, ('list',))         # r_dest = (list->bytes r_src0)
    BYTES_SLICE = _op(199, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))           # r_dest = (bytes-slice r_src0 r_src1 r_src2)
    STRING_TO_BYTES = _op(200, 1, _FOLD_SRC0, ('string',))       # r_dest = (string->bytes r_src0)
    BYTES_TO_STRING = _op(201, 1, _FOLD_SRC0, ('bytes',))       # r_dest = (bytes->string r_src0)
    BYTES_TO_LIST = _op(202, 1, _FOLD_SRC0, ('bytes',))         # r_dest = (bytes->list r_src0)
    BYTES_TO_STRING_HEX = _op(203, 1, _FOLD_SRC0, ('bytes',))   # r_dest = (bytes->string-hex r_src0)
    STRING_HEX_TO_BYTES = _op(204, 1, _FOLD_SRC0, ('string',))  # r_dest = (string-hex->bytes r_src0)
    BYTES_CONCAT = _op(205, 2, _FOLD_SRC01, ('bytes', 'bytes'))          # r_dest = (bytes-concat r_src0 r_src1)
    BYTES_INDEX = _op(206, 2, _FOLD_SRC01, ('bytes', 'bytes'))           # r_dest = (bytes-index r_src0 r_src1)
    BYTES_INDEX_INT = _op(207, 2, _FOLD_SRC01, ('bytes', 'integer'))       # r_dest = (bytes-index-int r_src0 r_src1)
    BYTES_LT_P = _op(208, 2, _FOLD_SRC01, ('bytes', 'bytes'))            # r_dest = (bytes<? r_src0 r_src1)
    BYTES_GT_P = _op(209, 2, _FOLD_SRC01, ('bytes', 'bytes'))            # r_dest = (bytes>? r_src0 r_src1)
    BYTES_LTE_P = _op(210, 2, _FOLD_SRC01, ('bytes', 'bytes'))           # r_dest = (bytes<=? r_src0 r_src1)
    BYTES_GTE_P = _op(211, 2, _FOLD_SRC01, ('bytes', 'bytes'))           # r_dest = (bytes>=? r_src0 r_src1)
    BYTES_NTH_U16_LE = _op(212, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u16-le r_src0 r_src1)
    BYTES_NTH_U24_LE = _op(213, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u24-le r_src0 r_src1)
    BYTES_NTH_U32_LE = _op(214, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u32-le r_src0 r_src1)
    BYTES_NTH_U64_LE = _op(215, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u64-le r_src0 r_src1)
    BYTES_NTH_U16_BE = _op(216, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u16-be r_src0 r_src1)
    BYTES_NTH_U24_BE = _op(217, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u24-be r_src0 r_src1)
    BYTES_NTH_U32_BE = _op(218, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u32-be r_src0 r_src1)
    BYTES_NTH_U64_BE = _op(219, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-u64-be r_src0 r_src1)
    BYTES_NTH_I8 = _op(220, 2, _FOLD_SRC01, ('bytes', 'integer'))         # r_dest = (bytes-nth-i8 r_src0 r_src1)
    BYTES_NTH_I16_LE = _op(221, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i16-le r_src0 r_src1)
    BYTES_NTH_I24_LE = _op(222, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i24-le r_src0 r_src1)
    BYTES_NTH_I32_LE = _op(223, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i32-le r_src0 r_src1)
    BYTES_NTH_I64_LE = _op(224, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i64-le r_src0 r_src1)
    BYTES_NTH_I16_BE = _op(225, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i16-be r_src0 r_src1)
    BYTES_NTH_I24_BE = _op(226, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i24-be r_src0 r_src1)
    BYTES_NTH_I32_BE = _op(227, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i32-be r_src0 r_src1)
    BYTES_NTH_I64_BE = _op(228, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-i64-be r_src0 r_src1)
    BYTES_APPEND_U16_LE = _op(229, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u16-le r_src0 r_src1)
    BYTES_APPEND_U16_BE = _op(230, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u16-be r_src0 r_src1)
    BYTES_APPEND_U24_LE = _op(231, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u24-le r_src0 r_src1)
    BYTES_APPEND_U24_BE = _op(232, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u24-be r_src0 r_src1)
    BYTES_APPEND_U32_LE = _op(233, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u32-le r_src0 r_src1)
    BYTES_APPEND_U32_BE = _op(234, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u32-be r_src0 r_src1)
    BYTES_APPEND_U64_LE = _op(235, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u64-le r_src0 r_src1)
    BYTES_APPEND_U64_BE = _op(236, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-u64-be r_src0 r_src1)
    BYTES_APPEND_I8 = _op(237, 2, _FOLD_SRC01, ('bytes', 'integer'))       # r_dest = (bytes-append-i8 r_src0 r_src1)
    BYTES_APPEND_I16_LE = _op(238, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i16-le r_src0 r_src1)
    BYTES_APPEND_I16_BE = _op(239, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i16-be r_src0 r_src1)
    BYTES_APPEND_I24_LE = _op(240, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i24-le r_src0 r_src1)
    BYTES_APPEND_I24_BE = _op(241, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i24-be r_src0 r_src1)
    BYTES_APPEND_I32_LE = _op(242, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i32-le r_src0 r_src1)
    BYTES_APPEND_I32_BE = _op(243, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i32-be r_src0 r_src1)
    BYTES_APPEND_I64_LE = _op(244, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i64-le r_src0 r_src1)
    BYTES_APPEND_I64_BE = _op(245, 2, _FOLD_SRC01, ('bytes', 'integer'))   # r_dest = (bytes-append-i64-be r_src0 r_src1)
    # r_dest = (bytes-with-u8 r_src0 r_src1 r_src2)
    BYTES_WITH_U8 = _op(246, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u16-le r_src0 r_src1 r_src2)
    BYTES_WITH_U16_LE = _op(247, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u16-be r_src0 r_src1 r_src2)
    BYTES_WITH_U16_BE = _op(248, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u24-le r_src0 r_src1 r_src2)
    BYTES_WITH_U24_LE = _op(249, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u24-be r_src0 r_src1 r_src2)
    BYTES_WITH_U24_BE = _op(250, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u32-le r_src0 r_src1 r_src2)
    BYTES_WITH_U32_LE = _op(251, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u32-be r_src0 r_src1 r_src2)
    BYTES_WITH_U32_BE = _op(252, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u64-le r_src0 r_src1 r_src2)
    BYTES_WITH_U64_LE = _op(253, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-u64-be r_src0 r_src1 r_src2)
    BYTES_WITH_U64_BE = _op(254, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i8 r_src0 r_src1 r_src2)
    BYTES_WITH_I8 = _op(255, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i16-le r_src0 r_src1 r_src2)
    BYTES_WITH_I16_LE = _op(256, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i16-be r_src0 r_src1 r_src2)
    BYTES_WITH_I16_BE = _op(257, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i24-le r_src0 r_src1 r_src2)
    BYTES_WITH_I24_LE = _op(258, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i24-be r_src0 r_src1 r_src2)
    BYTES_WITH_I24_BE = _op(259, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i32-le r_src0 r_src1 r_src2)
    BYTES_WITH_I32_LE = _op(260, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i32-be r_src0 r_src1 r_src2)
    BYTES_WITH_I32_BE = _op(261, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i64-le r_src0 r_src1 r_src2)
    BYTES_WITH_I64_LE = _op(262, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    # r_dest = (bytes-with-i64-be r_src0 r_src1 r_src2)
    BYTES_WITH_I64_BE = _op(263, 3, _FOLD_SRC012, ('bytes', 'integer', 'integer'))
    BYTES_NTH_ULEB128 = _op(264, 2, _FOLD_SRC01, ('bytes', 'integer'))    # r_dest = (bytes-nth-uleb128 r_src0 r_src1)
    BYTES_APPEND_ULEB128 = _op(265, 2, _FOLD_SRC01, ('bytes', 'integer'))  # r_dest = (bytes-append-uleb128 r_src0 r_src1)
    BYTES_NTH_SLEB128 = _op(266, 2, _FOLD_SRC01, ('bytes', 'integer'))    # r_dest = (bytes-nth-sleb128 r_src0 r_src1)
    BYTES_APPEND_SLEB128 = _op(267, 2, _FOLD_SRC01, ('bytes', 'integer'))  # r_dest = (bytes-append-sleb128 r_src0 r_src1)

    # Type guard opcodes — assert runtime type, raise MENAI_ERR_TYPE_MISMATCH if wrong.
    ASSERT_NONE = _op(268, 1, 0, ('-',))           # Check r_src0 — assert r_src0 is none
    ASSERT_BOOLEAN = _op(269, 1, 0, ('-',))        # Check r_src0 — assert r_src0 is boolean
    ASSERT_INTEGER = _op(270, 1, 0, ('-',))        # Check r_src0 — assert r_src0 is integer
    ASSERT_FLOAT = _op(271, 1, 0, ('-',))          # Check r_src0 — assert r_src0 is float
    ASSERT_STRING = _op(272, 1, 0, ('-',))         # Check r_src0 — assert r_src0 is string
    ASSERT_SYMBOL = _op(273, 1, 0, ('-',))         # Check r_src0 — assert r_src0 is symbol
    ASSERT_LIST = _op(274, 1, 0, ('-',))           # Check r_src0 — assert r_src0 is list
    ASSERT_DICT = _op(275, 1, 0, ('-',))           # Check r_src0 — assert r_src0 is dict
    ASSERT_SET = _op(276, 1, 0, ('-',))            # Check r_src0 — assert r_src0 is set
    ASSERT_FUNCTION = _op(277, 1, 0, ('-',))       # Check r_src0 — assert r_src0 is function
    ASSERT_BYTES = _op(278, 1, 0, ('-',))          # Check r_src0 — assert r_src0 is bytes
    ASSERT_STRUCT = _op(279, 1, 0, ('-',))         # Check r_src0 — assert r_src0 is struct
    ASSERT_STRUCTTYPE = _op(280, 1, 0, ('-',))     # Check r_src0 — assert r_src0 is structtype

    # Vector operations
    LOAD_EMPTY_VECTOR = _op(281)        # r_dest = empty vector singleton
    MAKE_VECTOR = _op(282, 1, 0, ('-',))           # r_dest = MAKE_VECTOR src0 — element count; elements staged at local_count
    VECTOR_P = _op(283, 1, _FOLD_SRC0, (None,))              # r_dest = (vector? r_src0)
    VECTOR_EQ_P = _op(284, 2, _FOLD_SRC01, ('vector', 'vector'))           # r_dest = (vector=? r_src0 r_src1)
    VECTOR_NEQ_P = _op(285, 2, _FOLD_SRC01, ('vector', 'vector'))          # r_dest = (vector!=? r_src0 r_src1)
    VECTOR_NTH = _op(286, 2, _FOLD_SRC01, ('vector', 'integer'))            # r_dest = (vector-nth r_src0 r_src1)
    VECTOR_LENGTH = _op(287, 1, _FOLD_SRC0, ('vector',))         # r_dest = (vector-length r_src0)
    VECTOR_WITH = _op(288, 3, _FOLD_SRC012, ('vector', 'integer', None))           # r_dest = (vector-with r_src0 r_src1 r_src2)
    # r_dest = (vector-slice r_src0 r_src1 r_src2)
    VECTOR_SLICE = _op(289, 3, _FOLD_SRC012, ('vector', 'integer', 'integer'))
    VECTOR_CONCAT = _op(290, 2, _FOLD_SRC01, ('vector', 'vector'))         # r_dest = (vector-concat r_src0 r_src1)
    VECTOR_EMPTY_P = _op(291, 1, _FOLD_SRC0, ('vector',))        # r_dest = (vector-empty? r_src0)
    VECTOR_MEMBER_P = _op(292, 2, _FOLD_SRC01, ('vector', None))       # r_dest = (vector-member? r_src0 r_src1)
    VECTOR_INDEX = _op(293, 2, _FOLD_SRC01, ('vector', None))          # r_dest = (vector-index r_src0 r_src1)
    VECTOR_TO_LIST = _op(294, 1, _FOLD_SRC0, ('vector',))        # r_dest = (vector->list r_src0)
    LIST_TO_VECTOR = _op(295, 1, _FOLD_SRC0, ('list',))        # r_dest = (list->vector r_src0)
    ASSERT_VECTOR = _op(296, 1, 0, ('-',))         # Check r_src0 — assert r_src0 is vector

    # Bytes hashing operations
    BYTES_HASH_SHA2_256 = _op(297, 1, _FOLD_SRC0, ('bytes',))       # r_dest = (bytes-hash-sha2-256 r_src0)
    BYTES_HASH_SHA2_512 = _op(298, 1, _FOLD_SRC0, ('bytes',))       # r_dest = (bytes-hash-sha2-512 r_src0)
    BYTES_HASH_SHA2_512_256 = _op(299, 1, _FOLD_SRC0, ('bytes',))   # r_dest = (bytes-hash-sha2-512-256 r_src0)
    BYTES_HASH_SHA3_256 = _op(300, 1, _FOLD_SRC0, ('bytes',))       # r_dest = (bytes-hash-sha3-256 r_src0)

    # Bytes checksum operations
    BYTES_CRC32 = _op(301, 1, _FOLD_SRC0, ('bytes',))           # r_dest = (bytes-crc32 r_src0)

    # Bytes floating-point operations
    BYTES_NTH_F32_LE = _op(302, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-f32-le r_src0 r_src1)
    BYTES_NTH_F32_BE = _op(303, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-f32-be r_src0 r_src1)
    BYTES_NTH_F64_LE = _op(304, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-f64-le r_src0 r_src1)
    BYTES_NTH_F64_BE = _op(305, 2, _FOLD_SRC01, ('bytes', 'integer'))     # r_dest = (bytes-nth-f64-be r_src0 r_src1)
    BYTES_APPEND_F32_LE = _op(306, 2, _FOLD_SRC01, ('bytes', 'float'))   # r_dest = (bytes-append-f32-le r_src0 r_src1)
    BYTES_APPEND_F32_BE = _op(307, 2, _FOLD_SRC01, ('bytes', 'float'))   # r_dest = (bytes-append-f32-be r_src0 r_src1)
    BYTES_APPEND_F64_LE = _op(308, 2, _FOLD_SRC01, ('bytes', 'float'))   # r_dest = (bytes-append-f64-le r_src0 r_src1)
    BYTES_APPEND_F64_BE = _op(309, 2, _FOLD_SRC01, ('bytes', 'float'))   # r_dest = (bytes-append-f64-be r_src0 r_src1)
    # r_dest = (bytes-with-f32-le r_src0 r_src1 r_src2)
    BYTES_WITH_F32_LE = _op(310, 3, _FOLD_SRC012, ('bytes', 'integer', 'float'))
    # r_dest = (bytes-with-f32-be r_src0 r_src1 r_src2)
    BYTES_WITH_F32_BE = _op(311, 3, _FOLD_SRC012, ('bytes', 'integer', 'float'))
    # r_dest = (bytes-with-f64-le r_src0 r_src1 r_src2)
    BYTES_WITH_F64_LE = _op(312, 3, _FOLD_SRC012, ('bytes', 'integer', 'float'))
    # r_dest = (bytes-with-f64-be r_src0 r_src1 r_src2)
    BYTES_WITH_F64_BE = _op(313, 3, _FOLD_SRC012, ('bytes', 'integer', 'float'))

    # Control flow (jump table)
    SWITCH_INTEGER = _op(314, 2, 0, ('-',))        # SWITCH_INTEGER r_src0, jt[src1] — dense integer jump table dispatch

    # Conditional return — return a value if a condition holds, else fall through.
    RETURN_IF_FALSE = _op(315, 2, _FOLD_SRC1, ('-',))  # RETURN_IF_FALSE r_src0, r_src1 — return r_src1 if r_src0 is false
    RETURN_IF_TRUE = _op(316, 2, _FOLD_SRC1, ('-',))   # RETURN_IF_TRUE r_src0, r_src1 — return r_src1 if r_src0 is true

    # Enum construction
    MAKE_ENUM = _op(317, 2, _FOLD_SRC0, ('-',))  # MAKE_ENUM src0, variant_index — construct an enum value; src0 is the enum type

    # Enum operations
    ENUM_P = _op(318, 1, _FOLD_SRC0, (None,))                # r_dest = (enum? r_src0)
    ENUMTYPE_P = _op(319, 1, _FOLD_SRC0, (None,))            # r_dest = (enumtype? r_src0)
    ENUMTYPE_NAME = _op(320, 1, _FOLD_SRC0, ('enumtype',))         # r_dest = (enumtype-name r_src0) → string
    ENUMTYPE_VARIANTS = _op(321, 1, _FOLD_SRC0, ('enumtype',))     # r_dest = (enumtype-variants r_src0) → list of symbols
    ENUM_VARIANT = _op(322, 1, _FOLD_SRC0, ('enum',))          # r_dest = (enum-variant r_src0) → variant name symbol
    ENUM_EQ_P = _op(323, 2, _FOLD_SRC01, ('enum', 'enum'))            # r_dest = (enum=? r_src0 r_src1)
    ENUM_NEQ_P = _op(324, 2, _FOLD_SRC01, ('enum', 'enum'))           # r_dest = (enum!=? r_src0 r_src1)
    ASSERT_ENUM = _op(325, 1, 0, ('-',))                       # Check r_src0 — assert r_src0 is enum
    ASSERT_ENUMTYPE = _op(326, 1, 0, ('-',))                   # Check r_src0 — assert r_src0 is enumtype
    ENUMTYPE_EQ_P = _op(327, 2, _FOLD_SRC01, ('enumtype', 'enumtype'))        # r_dest = (enumtype=? r_src0 r_src1)
    ENUMTYPE_NEQ_P = _op(328, 2, _FOLD_SRC01, ('enumtype', 'enumtype'))       # r_dest = (enumtype!=? r_src0 r_src1)

    # Control flow (enum jump table)
    SWITCH_ENUM = _op(329, 2, 0, ('-',))                       # SWITCH_ENUM r_src0, jt[src1] — dense enum jump table dispatch

    ENUM_TYPE = _op(330, 1, _FOLD_SRC0, ('enum',))             # r_dest = (enum-type r_src0) → MenaiEnumType value
    ENUM_IS_INSTANCE_P = _op(331, 2, _FOLD_SRC01, ('enum', 'enumtype'))   # r_dest = (enum-is-instance? r_src0 r_src1)

    # Integer number-theory operations
    INTEGER_GCD = _op(332, 2, _FOLD_SRC01, ('integer', 'integer'))          # r_dest = (integer-gcd r_src0 r_src1)
    INTEGER_LCM = _op(333, 2, _FOLD_SRC01, ('integer', 'integer'))          # r_dest = (integer-lcm r_src0 r_src1)

    # Floating point classification and decomposition
    FLOAT_NAN_P = _op(334, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-nan? r_src0)
    FLOAT_INF_P = _op(335, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-inf? r_src0)
    FLOAT_FINITE_P = _op(336, 1, _FOLD_SRC0, ('float',))        # r_dest = (float-finite? r_src0)
    FLOAT_MODF = _op(337, 1, _FOLD_SRC0, ('float',))            # r_dest = (float-modf r_src0) -> (frac exp) pair
    FLOAT_FREXP = _op(338, 1, _FOLD_SRC0, ('float',))           # r_dest = (float-frexp r_src0) -> (mantissa exp) pair
    FLOAT_LDEXP = _op(339, 2, _FOLD_SRC01, ('float', 'integer'))          # r_dest = (float-ldexp r_src0 r_src1)

    # Character-set search
    STRING_INDEX_ANY = _op(340, 2, _FOLD_SRC01, ('string', 'vector'))     # r_dest = (string-index-any r_src0 r_src1)

    # Element updates
    LIST_WITH = _op(341, 3, _FOLD_SRC012, ('list', 'integer', None))           # r_dest = (list-with r_src0 r_src1 r_src2)
    STRING_WITH = _op(342, 3, _FOLD_SRC012, ('string', 'integer', 'string'))         # r_dest = (string-with r_src0 r_src1 r_src2)

    # Repeated construction
    VECTOR_FILL = _op(343, 2, _FOLD_SRC01, ('integer', None))          # r_dest = (vector-fill r_src0 r_src1)


# Packed instruction encoding
#
# Each instruction is stored as a single unsigned 64-bit word:
#
#   63  61 60        48 47      36 35      24 23      12 11       0
#   [tag] [  opcode  ] [  dest  ] [  src0  ] [  src1  ] [  src2  ]
#    3b      13 bits     12 bits    12 bits    12 bits    12 bits
#
# The 12-bit fields support up to 4096 register slots, which is far more
# than the slot allocator ever produces.  The 13-bit opcode field gives
# ample room for future expansion.
#
# The 3-bit tag describes the shape of the instruction's source operands.
# Bit i set means source position i holds a constant-pool index rather than a
# register.  The dest field is never tagged: a destination is always a write
# to a register.  Which positions may be tagged is constrained per opcode by
# the foldable mask on the Opcode member; a tag bit set for a position the
# opcode does not permit is a validation error.

_TAG_SHIFT = 61
_TAG_MASK = 0b111
_OPCODE_SHIFT = 48
_DEST_SHIFT = 36
_SRC0_SHIFT = 24
_SRC1_SHIFT = 12
_FIELD_MASK = 0xFFF
_OPCODE_MASK = 0x1FFF


def pack_instruction(opcode: int, dest: int, src0: int, src1: int, src2: int, tag: int = 0) -> int:
    """
    Pack six integer fields into a single unsigned 64-bit instruction word.

    `tag` is the 3-bit source-operand shape descriptor: bit i set means source
    position i holds a constant-pool index rather than a register.
    """
    return (
        (tag & _TAG_MASK) << _TAG_SHIFT
        | (opcode & _OPCODE_MASK) << _OPCODE_SHIFT
        | (dest & _FIELD_MASK) << _DEST_SHIFT
        | (src0 & _FIELD_MASK) << _SRC0_SHIFT
        | (src1 & _FIELD_MASK) << _SRC1_SHIFT
        | (src2 & _FIELD_MASK)
    )


def unpack_instruction(word: int) -> 'Instruction':
    """
    Unpack a 64-bit instruction word into an Instruction object.

    Used by the validator and disassembler.
    """
    return Instruction(
        opcode=(word >> _OPCODE_SHIFT) & _OPCODE_MASK,
        dest=(word >> _DEST_SHIFT) & _FIELD_MASK,
        src0=(word >> _SRC0_SHIFT) & _FIELD_MASK,
        src1=(word >> _SRC1_SHIFT) & _FIELD_MASK,
        src2= word & _FIELD_MASK,
        tag=(word >> _TAG_SHIFT) & _TAG_MASK,
    )


def make_instructions_array(words: list[int] | None = None) -> 'array.array[int]':
    """
    Create an unsigned 64-bit array for storing packed instructions.

    Args:
        words: Optional initial list of packed instruction words.

    Returns:
        An array.array('Q') — the canonical storage type for CodeObject.instructions.
    """
    return array.array('Q', words if words is not None else [])


def reg_name(slot: int, code: 'CodeObject') -> str:
    """
    Return the symbolic register name for a slot index within a CodeObject.

    Slot layout (all boundaries are fields on CodeObject):
      i0..i(P-1)   inputs     slots 0..P-1
      c0..c(F-1)   captures   slots P..P+F-1
      l0..l(L-1)   locals     slots P+F..P+F+L-1
      o0..o(O-1)   outputs    slots P+F+L..P+F+L+O-1
    """
    p = code.param_count
    f = len(code.free_vars)
    l = code.local_count - p - f
    if slot < p:
        return f"i{slot}"

    if slot < p + f:
        return f"c{slot - p}"

    if slot < p + f + l:
        return f"l{slot - p - f}"

    return f"o{slot - p - f - l}"


@dataclass(slots=True)
class Instruction:
    """
    Single bytecode instruction.

    Stores opcode and arguments for easier debugging and manipulation.

    Register fields:
      dest  — destination register written by this instruction (0 if unused)
      src0  — first source register or instruction-stream immediate
      src1  — second source register or instruction-stream immediate
      src2  — third source register or instruction-stream immediate

    tag is the 3-bit source-operand shape descriptor: bit i set means source
    position i holds a constant-pool index rather than a register.  It is
    constrained per opcode by the foldable mask on the Opcode member.
    """
    opcode: int  # Plain int (Opcode integer value) for fast VM dispatch table indexing
    dest: int = 0   # destination register (written by MAKE_CLOSURE, POP, and load ops)
    src0: int = 0   # first immediate / source operand (was arg1)
    src1: int = 0   # second immediate / source operand (was arg2)
    src2: int = 0   # third source operand (used by PATCH_CLOSURE for value_reg)
    tag: int = 0    # 3-bit source-operand shape: bit i set ⇒ source i is a constant-pool index

    def arg_count(self) -> int:
        """
        Return the number of instruction-stream immediates this instruction takes (0, 1, or 2).

        For PUSH: 1 (src0 is the register index, encoded in the stream).
        For POP:  0 (dest is the register index, encoded in the stream as dest, not src0).
        For most other ops: 0, 1, or 2 as before.
        """
        return Opcode(self.opcode).arg_count()

    def __repr__(self) -> str:
        """
        Return a human-readable disassembly using raw slot indices (r0, r1, …).

        For fully symbolic register names (rp*, rc*, rs*, ro*) use
        `format(code)` with a CodeObject.
        """
        return self._disassemble(lambda slot: f"r{slot}")

    def format(self, code: 'CodeObject') -> str:
        """
        Return a symbolic disassembly string using register names derived from code.

        Register naming convention:
          rp0..rp(P-1)   params         slots 0..P-1
          rc0..rc(F-1)   captures       slots P..P+F-1
          rs0..rs(L-1)   scratch locals slots P+F..P+F+L-1
          ro0..ro(O-1)   outgoing args  slots P+F+L..P+F+L+O-1

        """
        return self._disassemble(lambda slot: reg_name(slot, code))

    def _disassemble(self, rn: 'Callable[[int], str]') -> str:
        """Format this instruction using rn to convert slot indices to names."""
        opcode = Opcode(self.opcode)
        name = opcode.name

        if opcode in (Opcode.LOAD_NONE, Opcode.LOAD_TRUE,
                      Opcode.LOAD_FALSE, Opcode.LOAD_EMPTY_LIST,
                      Opcode.LOAD_EMPTY_DICT):
            return f"{rn(self.dest)} = {name}"

        if opcode == Opcode.LOAD_CONST:
            return f"{rn(self.dest)} = LOAD_CONST k{self.src0}"

        if opcode == Opcode.COPY:
            return f"{rn(self.dest)} = COPY {rn(self.src0)}"

        if opcode == Opcode.MOVE:
            return f"{rn(self.dest)} = MOVE {rn(self.src0)}"

        if opcode == Opcode.JUMP:
            return f"JUMP @{self.src0}"

        if opcode == Opcode.JUMP_IF_FALSE:
            return f"JUMP_IF_FALSE {rn(self.src0)}, @{self.src1}"

        if opcode == Opcode.JUMP_IF_TRUE:
            return f"JUMP_IF_TRUE {rn(self.src0)}, @{self.src1}"

        if opcode == Opcode.SWITCH_INTEGER:
            return f"SWITCH_INTEGER {rn(self.src0)}, jt{self.src1}"

        if opcode == Opcode.SWITCH_ENUM:
            return f"SWITCH_ENUM {rn(self.src0)}, jt{self.src1}"

        if opcode == Opcode.ENUMTYPE_EQ_P:
            return f"{rn(self.dest)} = ENUMTYPE_EQ_P {self._src_name(0, rn)}, {self._src_name(1, rn)}"

        if opcode == Opcode.ENUMTYPE_NEQ_P:
            return f"{rn(self.dest)} = ENUMTYPE_NEQ_P {self._src_name(0, rn)}, {self._src_name(1, rn)}"

        if opcode == Opcode.MAKE_CLOSURE:
            return f"{rn(self.dest)} = MAKE_CLOSURE x{self.src0}"

        if opcode in (Opcode.MAKE_LIST, Opcode.MAKE_SET, Opcode.MAKE_VECTOR,
                      Opcode.MAKE_DICT, Opcode.MAKE_STRUCT):
            return f"{rn(self.dest)} = {name} {self.src0}"

        if opcode == Opcode.MAKE_ENUM:
            return f"{rn(self.dest)} = MAKE_ENUM {self._src_name(0, rn)}, {self.src1}"

        if opcode == Opcode.PATCH_CLOSURE:
            return f"PATCH_CLOSURE {rn(self.src0)}, {self.src1}, {self._src_name(2, rn)}"

        if opcode == Opcode.RETURN:
            return f"RETURN {self._src_name(0, rn)}"

        if opcode == Opcode.RETURN_IF_FALSE:
            return f"RETURN_IF_FALSE {rn(self.src0)}, {self._src_name(1, rn)}"

        if opcode == Opcode.RETURN_IF_TRUE:
            return f"RETURN_IF_TRUE {rn(self.src0)}, {self._src_name(1, rn)}"

        if opcode == Opcode.CALL:
            return f"{rn(self.dest)} = CALL {self._src_name(0, rn)}, {self.src1}"

        if opcode == Opcode.TAIL_CALL:
            return f"TAIL_CALL {self._src_name(0, rn)}, {self.src1}"

        if opcode == Opcode.APPLY:
            return f"{rn(self.dest)} = APPLY {rn(self.src0)} {rn(self.src1)}"

        if opcode == Opcode.TAIL_APPLY:
            return f"TAIL_APPLY {rn(self.src0)} {rn(self.src1)}"

        if opcode == Opcode.RAISE_ERROR:
            return f"RAISE_ERROR {self._src_name(0, rn)}"

        if opcode in (Opcode.ASSERT_NONE, Opcode.ASSERT_BOOLEAN,
                      Opcode.ASSERT_INTEGER, Opcode.ASSERT_FLOAT,
                      Opcode.ASSERT_STRING,
                      Opcode.ASSERT_SYMBOL, Opcode.ASSERT_LIST,
                      Opcode.ASSERT_DICT, Opcode.ASSERT_SET,
                      Opcode.ASSERT_FUNCTION, Opcode.ASSERT_BYTES,
                      Opcode.ASSERT_STRUCT, Opcode.ASSERT_STRUCTTYPE,
                      Opcode.ASSERT_VECTOR,
                      Opcode.ASSERT_ENUM, Opcode.ASSERT_ENUMTYPE):
            return f"{name} {rn(self.src0)}"

        n = self.arg_count()
        srcs = [self._src_name(i, rn) for i in range(n)]
        src_str = (", ".join(srcs) + " " if srcs else "")
        return f"{rn(self.dest)} = {name} {src_str}".rstrip()

    def _src_name(self, position: int, rn: 'Callable[[int], str]') -> str:
        """
        Render source operand `position` (0, 1, or 2) for disassembly.

        A tagged position holds a constant-pool index and is rendered as k<n>;
        an untagged position holds a register and is rendered via rn.
        """
        value = (self.src0, self.src1, self.src2)[position]
        if (self.tag >> position) & 1:
            return f"k{value}"

        return rn(value)


@dataclass(slots=True)
class CodeObject:
    """
    Compiled code object containing bytecode and metadata.

    This represents a compiled Menai expression or function body.
    """

    # Bytecode instructions
    instructions: 'array.array[int]'

    # Constant pool (for LOAD_CONST)
    constants: tuple[MenaiValue, ...]

    # Nested code objects (for lambdas/closures)
    code_objects: tuple['CodeObject', ...]

    # Jump tables (for SWITCH_INTEGER): each entry is (min, default_target, targets)
    # where targets[i] is the instruction index for the value min + i and
    # default_target is the instruction index for any other value (below min,
    # above max, or bignum).  The opcode's src1 field indexes this list.
    jump_tables: tuple[tuple[int, int, 'array.array[int]'], ...] = field(default_factory=tuple)

    # Function metadata
    free_vars: tuple[str, ...] = field(default_factory=tuple)  # Free variables to capture
    param_names: tuple[str, ...] = field(default_factory=tuple)  # Parameter names (in order, parallel to param_count)
    param_count: int = 0  # Number of parameters (for functions)
    local_count: int = 0  # Number of local variables
    outgoing_arg_slots: int = 0  # Max args passed in any single call
    is_variadic: bool = False  # True if last param is a rest parameter (packs excess args into a list)
    name: str = "<module>"  # Name for debugging
    source_line: int = 0  # Line number in source code where this function is defined
    source_file: str = ""  # Source file name (if available)

    # Populated by the C VM at convert time; invisible to all Python-level operations.
    _closure_cache: object = field(default=None, init=False, repr=False, compare=False, hash=False)
    _code_caches: object = field(default=None, init=False, repr=False, compare=False, hash=False)
    _constants_converted: object = field(default=None, init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        """
        Convert a plain list of Instruction objects to a packed array if needed.

        This allows test code and other callers to construct CodeObject with
        instructions=[Instruction(...), ...] and have it automatically converted
        to the packed array.array('Q') format the VM and validator expect.
        """
        if isinstance(self.instructions, list):
            packed = make_instructions_array()
            for instr in self.instructions:
                packed.append(pack_instruction(instr.opcode, instr.dest, instr.src0, instr.src1, instr.src2, instr.tag))

            self.instructions = packed

    def __repr__(self) -> str:
        """Human-readable representation."""
        lines = [f"CodeObject: {self.name}"]
        lines.append(f"  Parameters: {self.param_count}")
        lines.append(f"  Locals: {self.local_count}")
        lines.append(f"  Constants: {len(self.constants)}")
        lines.append("  Instructions:")
        for i, word in enumerate(self.instructions):
            lines.append(f"    {i:3d}: {unpack_instruction(word)}")

        return "\n".join(lines)

    def disassemble(self) -> str:
        """Return disassembled bytecode for debugging."""
        return repr(self)
