"""
The type names the generated opcode tables number.

The numbering is alphabetical and one-based, so that a zero byte means "no
information" and a type added at the end of the language's type list does not
renumber the rest.  `MENAI_OPT_*` in the generated header is this order.

`tools/gen_opcode_defs.py` reads this module with `ast` rather than importing it,
because it runs before the C extension exists and importing anything under `menai`
would fail.  This module must therefore stay pure data.
"""

TYPE_NAMES = (
    "boolean",
    "bytes",
    "dict",
    "enum",
    "enumtype",
    "float",
    "function",
    "integer",
    "list",
    "none",
    "set",
    "string",
    "struct",
    "structtype",
    "symbol",
    "vector",
)

# What each opcode that no builtin is backed by establishes for its destination,
# keyed by Opcode member name.  An entry of None means the opcode either writes
# no destination or establishes nothing.
#
# Nothing reads this at run time.  The generator checks that every opcode is
# accounted for by either this table or a builtin's signature, so that an opcode
# added without deciding what it produces fails the build rather than silently
# establishing nothing.
#
# LOAD_CONST, COPY and MOVE are absent: the first takes the type of the constant
# it loads, and the other two take the type their source proves.
INTERNAL_RESULT_TYPES = {
    "LOAD_NONE": "none",
    "LOAD_TRUE": "boolean",
    "LOAD_FALSE": "boolean",
    "LOAD_EMPTY_LIST": "list",
    "LOAD_EMPTY_DICT": "dict",
    "LOAD_EMPTY_SET": "set",
    "LOAD_EMPTY_VECTOR": "vector",
    "LOAD_CONST": None,
    "COPY": None,
    "MOVE": None,
    "JUMP": None,
    "JUMP_IF_FALSE": None,
    "JUMP_IF_TRUE": None,
    "RAISE_ERROR": None,
    "MAKE_CLOSURE": "function",
    "PATCH_CLOSURE": None,
    "CALL": None,
    "TAIL_CALL": None,
    "APPLY": None,
    "TAIL_APPLY": None,
    "RETURN": None,
    "MAKE_DICT": "dict",
    "MAKE_LIST": "list",
    "MAKE_SET": "set",
    "MAKE_STRUCT": "struct",
    "MAKE_VECTOR": "vector",
    "STRUCT_GET_INDEXED": None,
    "STRUCT_WITH_INDEXED": "struct",
    "ASSERT_NONE": None,
    "ASSERT_BOOLEAN": None,
    "ASSERT_INTEGER": None,
    "ASSERT_FLOAT": None,
    "ASSERT_STRING": None,
    "ASSERT_SYMBOL": None,
    "ASSERT_LIST": None,
    "ASSERT_DICT": None,
    "ASSERT_SET": None,
    "ASSERT_FUNCTION": None,
    "ASSERT_BYTES": None,
    "ASSERT_STRUCT": None,
    "ASSERT_STRUCTTYPE": None,
    "ASSERT_VECTOR": None,
    "ASSERT_ENUM": None,
    "ASSERT_ENUMTYPE": None,
    "SWITCH_INTEGER": None,
    "SWITCH_ENUM": None,
    "RETURN_IF_FALSE": None,
    "RETURN_IF_TRUE": None,
    "MAKE_ENUM": "enum",
}
