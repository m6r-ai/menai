"""
Menai AST Desugarer - transforms complex constructs into core language.

The desugarer takes a full AST (including match, and, or) and transforms it
into a core AST containing only:
- Literals (numbers, strings, booleans)
- Variables (symbols)
- If expressions
- Let expressions
- Lambda expressions
- Function calls

This simplifies the compiler and enables better optimization.
"""

from dataclasses import dataclass
from typing import Any, cast

from menai.ast.menai_ast import (
    MenaiASTNode, MenaiASTSymbol, MenaiASTList, MenaiASTInteger,
    MenaiASTFloat, MenaiASTString, MenaiASTBoolean, MenaiASTNone,
    MenaiASTStruct, MenaiASTEnum, MenaiASTBytes, MenaiASTNamespace,
    MenaiASTConstant,
)
from menai.ast.menai_ast_dependency_analyzer import MenaiASTDependencyAnalyzer
from menai.menai_builtin_registry import MenaiBuiltinRegistry
from menai.menai_error import MenaiEvalError
from menai.menai_value import MenaiEnum


# Builtin names recognised by the name-based rewrites below.  These are module
# constants rather than per-call literals: `desugar` runs once per AST node, and
# rebuilding the membership lists on every call allocates dozens of strings for
# a test that almost always fails.
_VARIADIC_ARITHMETIC = frozenset({
    'integer+', 'integer-', 'integer*', 'integer/',
    'float+', 'float-', 'float*', 'float/',
})

_FOLD_VARIADIC = frozenset({
    'integer-bit-or', 'integer-bit-and', 'integer-bit-xor',
    'integer-min', 'integer-max',
    'float-min', 'float-max',
    'list-concat',
    'string-concat',
    'bytes-concat',
    'vector-concat',
})

# Concatenations are folded right-associated rather than left-associated.
#
# These operations are associative and Menai is pure, so associating the fold
# either way computes the same value.  Association is not neutral for cost: a
# left fold puts the accumulator in the deepest call, so every link's receiver
# is a fresh temporary.  The in-place append path of OP_STRING_CONCAT,
# OP_BYTES_CONCAT and OP_VECTOR_CONCAT requires the result to be written back
# into the receiver's own slot (dest == src0), which a temporary's slot is not,
# so a left-folded chain copies the whole accumulator once per extra argument.
# A loop that appends several pieces per iteration is then quadratic in its
# output length.
#
# Right-associated, the accumulator is the receiver of the outermost link —
# the value the loop already carries — so that link appends in place.  The
# nested calls build one short temporary from the remaining arguments, which
# costs their combined length per iteration rather than the accumulator's.
#
# The first argument is the accumulator by convention, and that only pays when
# it is a value the program owns.  A literal is not: it is shared from the
# constant pool, so the outermost link cannot append to it and allocates a
# buffer for the literal plus the whole nested tail.  A call site that builds
# output behind a literal prefix — (string-concat "<" tag ... ) — would copy
# its tail once per link, and a recursive encoder that copies its child's
# result at every level is quadratic in the nesting depth.  The left fold is
# never worse there: its first link builds a temporary and each later link
# extends that temporary in place.  Such a call site keeps the left fold.
_RIGHT_ASSOCIATIVE_FOLD = frozenset({
    'list-concat', 'string-concat', 'bytes-concat', 'vector-concat',
})

_CONCAT_LITERAL_TYPES = (MenaiASTString, MenaiASTBytes)


def _is_concat_literal(expr: MenaiASTNode) -> bool:
    """Return True when expr is a constant that a concatenation link cannot grow."""
    if isinstance(expr, _CONCAT_LITERAL_TYPES):
        return True

    if not isinstance(expr, MenaiASTList) or expr.is_empty():
        return False

    head = expr.first()
    return isinstance(head, MenaiASTSymbol) and head.name == 'quote'


_COMPARISON_CHAIN = frozenset({
    'integer<?', 'integer>?', 'integer<=?', 'integer>=?',
    'float<?',   'float>?',   'float<=?',   'float>=?',
    'string<?',  'string>?',  'string<=?',  'string>=?',
    'bytes<?',   'bytes>?',   'bytes<=?',   'bytes>=?',
})

_STRICT_EQUALITY = frozenset({
    'boolean=?', 'integer=?', 'float=?', 'string=?', 'list=?', 'dict=?', 'bytes=?',
})

_STRICT_INEQUALITY = frozenset({
    'boolean!=?', 'integer!=?', 'float!=?', 'string!=?', 'list!=?', 'dict!=?', 'bytes!=?',
})

# Slice builtins whose end index defaults to the collection's length.
_SLICE_LENGTH_FNS = {
    'string-slice': 'string-length',
    'list-slice': 'list-length',
    'bytes-slice': 'bytes-length',
    'vector-slice': 'vector-length',
}

# The largest desugared form a single match expression may expand to, counted in
# AST nodes.  A list pattern expands to a list?/list-length/list-nth test chain,
# and the expansion grows super-linearly with the number of arms and the nesting
# depth of the patterns, so a modest-looking match can expand to an enormous
# tree.  The limit is a compile-time error rather than a silent acceptance: the
# expanded tree would otherwise be handed to the later passes, whose cost is
# super-linear in its size.  The largest match in the standard library expands to
# 290 nodes, so the limit leaves ample room for hand-written code.
MAX_DESUGARED_MATCH_NODES = 4096


def _constant_default(cls: type, value: Any, *, has_value: bool = True) -> Any:
    """Return a factory building a default node of `cls` holding `value`."""
    def build(*, line: int, column: int, source_file: str) -> MenaiASTNode:
        if has_value:
            return cls(value, line=line, column=column, source_file=source_file)

        return cls(line=line, column=column, source_file=source_file)

    return build


# Builtins with an optional trailing argument whose omission is completed with a
# constant default.  Maps the builtin name to a factory that builds the default
# node at the call site's position.
_CONSTANT_DEFAULTS = {
    'integer->string': _constant_default(MenaiASTInteger, 10),
    'string->integer': _constant_default(MenaiASTInteger, 10),
    'string->list': _constant_default(MenaiASTString, ""),
    'list->string': _constant_default(MenaiASTString, ""),
    'dict-get': _constant_default(MenaiASTNone, None, has_value=False),
    'range': _constant_default(MenaiASTInteger, 1),
}


@dataclass(frozen=True)
class _NamespaceBinding:
    """
    A namespace in the desugarer's scope.

    members maps each export key to the renamed binding name it resolves to.
    declarations maps each renamed binding name to its declaration node, so a
    member whose declaration is a struct type can be recognised as one.
    bindings is the module's full set of renamed (name, value) pairs, emitted
    once as a $letrec so the module's declarations can reference their siblings.
    """
    members: dict[str, str]
    declarations: dict[str, MenaiASTNode]
    bindings: tuple[tuple[str, MenaiASTNode], ...]


def _namespace_binding(namespace: MenaiASTNamespace) -> _NamespaceBinding:
    """Build a desugarer namespace binding from a resolved namespace node."""
    declarations = dict(namespace.bindings)
    return _NamespaceBinding(
        members=dict(namespace.members),
        declarations=declarations,
        bindings=namespace.bindings,
    )


def _namespace_member_access(expr: MenaiASTNode) -> tuple[str, str] | None:
    """
    Return (namespace name, member name) if expr is a (:: namespace member) form.

    Both operands must be symbols; the shape check is purely structural and does
    not verify that the namespace name is in scope.
    """
    if not isinstance(expr, MenaiASTList) or len(expr.elements) != 3:
        return None

    head, namespace_expr, member_expr = expr.elements
    if not (isinstance(head, MenaiASTSymbol) and head.name == '::'):
        return None

    if not (isinstance(namespace_expr, MenaiASTSymbol) and isinstance(member_expr, MenaiASTSymbol)):
        return None

    return namespace_expr.name, member_expr.name


def _count_ast_nodes(expr: MenaiASTNode) -> int:
    """
    Count the nodes in an AST subtree.

    Used to bound the size of a desugared match.  A list node counts as one
    plus its elements; every other node counts as one.
    """
    if isinstance(expr, MenaiASTList):
        return 1 + sum(_count_ast_nodes(e) for e in expr.elements)

    return 1


def _quoted_symbol_name(expr: MenaiASTNode) -> str | None:
    """
    Return the symbol name if expr is a quoted symbol, or None.

    A quoted symbol is written 'name, which the reader produces as the two-element
    form (quote name).  The shape check is purely structural and does not verify
    that the name is bound to anything.
    """
    if not isinstance(expr, MenaiASTList) or len(expr.elements) != 2:
        return None

    head, name_expr = expr.elements
    if not (isinstance(head, MenaiASTSymbol) and head.name == 'quote'):
        return None

    if not isinstance(name_expr, MenaiASTSymbol):
        return None

    return name_expr.name


# Builtin ordered types that support fixed-arity structural destructuring.  Each
# entry maps the type name used in a pattern head to the predicate and accessor
# that decompose a value of that type.  See ADR-0057: a type qualifies if it has
# an ordered shape with a runtime-determinable length, which is why dict and set
# are absent.
_BUILTIN_SEQUENCE_PATTERN_TYPES: dict[str, tuple[str, str, str]] = {
    'list': ('$list?', '$list-length', '$list-nth'),
    'vector': ('$vector?', '$vector-length', '$vector-nth'),
}


def _is_type_pattern_head(expr: MenaiASTNode) -> bool:
    """
    Return True when expr is the reserved ':' head of a type pattern.

    A type pattern is written (: TypeName ...), mirroring the predicate pattern
    (? pred var).  The ':' is a separate head symbol, not part of the type name,
    so the shape of the form decides its meaning.
    """
    return isinstance(expr, MenaiASTSymbol) and expr.name == ':'


def _normalise_type_pattern(pattern: MenaiASTNode) -> MenaiASTNode:
    """
    Return the internal (TypeName ...) form of a written (: TypeName ...) pattern.

    A type pattern is written with the reserved ':' head symbol, mirroring the
    predicate pattern (? pred var).  Every consumer downstream of _desugar_pattern
    works on the normalised (TypeName ...) shape, in which the type name is the
    head element.  Normalising once at the single entry point keeps the ':' head
    known to exactly one place, so a change to the written form cannot leave a
    downstream consumer behind.

    A pattern that is not a type pattern is returned unchanged.
    """
    if not isinstance(pattern, MenaiASTList) or pattern.is_empty():
        return pattern

    if not _is_type_pattern_head(pattern.elements[0]):
        return pattern

    return MenaiASTList(
        pattern.elements[1:],
        line=pattern.line, column=pattern.column, source_file=pattern.source_file,
    )


def _enum_pattern_variant_name(pattern: MenaiASTList) -> str | None:
    """
    Return the variant name of a normalised enum variant pattern (TypeName 'variant).

    The pattern is expected to be in the normalised shape, which is what
    _desugar_pattern produces before any consumer sees it.
    """
    if len(pattern.elements) != 2:
        return None

    return _quoted_symbol_name(pattern.elements[1])


class MenaiASTDesugarer:
    """Transforms complex Menai constructs into core language."""

    def __init__(self) -> None:
        self.temp_counter = 0  # For generating unique temp variable names

        # Lexical scope for ordinary variable bindings, innermost frame last.
        # Each frame is the set of names bound by one binder (let/
        # lambda/match).  A name-based builtin rewrite must not fire when the
        # name is bound by any enclosing frame, because the binding shadows the
        # builtin/prelude function the rewrite assumes.
        self._scope_stack: list[set[str]] = []

        # Struct type names in lexical scope, innermost frame last, parallel to
        # _scope_stack.  A struct name is a constructor/pattern head only within
        # the scope that binds it.  Struct recognition is keyed by name within
        # that scope; a struct type is never visible outside the binder that
        # declared it.
        self._struct_scope_stack: list[dict[str, MenaiASTStruct]] = []

        # Enum types in lexical scope, innermost frame last.  A parallel stack to
        # the struct one rather than a generalisation of it: the struct path is
        # working and there is no reason to disturb it.  Enum types are lexically
        # scoped and hoisted exactly as struct types are.
        self._enum_scope_stack: list[dict[str, MenaiASTEnum]] = []

        # Namespace names in lexical scope, innermost frame last.  Each frame
        # maps a namespace name to its export map (export key -> renamed binding
        # name).  A namespace is compile-time only: the binding that introduces
        # it is replaced by the module's renamed $letrec, and member access
        # resolves to the renamed binding.
        self._namespace_stack: list[dict[str, _NamespaceBinding]] = []

    def _push_scope(self, names: set[str], structs: dict[str, MenaiASTStruct] | None = None) -> None:
        """Push a lexical scope frame binding the given names, struct and enum types."""
        self._scope_stack.append(names)
        self._struct_scope_stack.append(structs if structs is not None else {})
        self._enum_scope_stack.append({})

    def _set_scope_enums(self, enums: dict[str, MenaiASTEnum]) -> None:
        """Record the enum types declared in the innermost lexical scope frame."""
        self._enum_scope_stack[-1] = enums

    def _pop_scope(self) -> None:
        """Pop the innermost lexical scope frame."""
        self._scope_stack.pop()
        self._struct_scope_stack.pop()
        self._enum_scope_stack.pop()

    def _is_shadowed(self, name: str) -> bool:
        """Return True if name is bound by any enclosing lexical scope frame."""
        return any(name in frame for frame in self._scope_stack)

    def _lookup_struct(self, name: str) -> MenaiASTStruct | None:
        """Return the struct type bound to name in scope, or None."""
        for frame in reversed(self._struct_scope_stack):
            if name in frame:
                return frame[name]

        return None

    def _struct_from_value(self, value_expr: MenaiASTNode) -> MenaiASTStruct | None:
        """
        Return the struct declaration a binding value denotes, if any.

        A binding value denotes a struct when it is a struct declaration
        directly, or a namespace member access whose member declaration is a
        struct type.  Used to hoist struct declarations, including imported
        ones, so they are available as constructors and pattern heads.
        """
        if isinstance(value_expr, MenaiASTStruct):
            return value_expr

        member_access = _namespace_member_access(value_expr)
        if member_access is not None:
            namespace_name, member_name = member_access
            namespace = self._lookup_namespace(namespace_name)
            if namespace is not None:
                renamed = namespace.members.get(member_name)
                declaration = namespace.declarations.get(renamed) if renamed is not None else None
                if isinstance(declaration, MenaiASTStruct):
                    return declaration

        return None

    def _lookup_enum(self, name: str) -> MenaiASTEnum | None:
        """Return the enum type bound to name in scope, or None."""
        for frame in reversed(self._enum_scope_stack):
            if name in frame:
                return frame[name]

        return None

    def _enum_from_value(self, value_expr: MenaiASTNode) -> MenaiASTEnum | None:
        """
        Return the enum declaration a binding value denotes, if any.

        A binding value denotes an enum when it is an enum declaration directly,
        or a namespace member access whose member declaration is an enum type.
        Used to hoist enum declarations, including imported ones, so they are
        available as constructors and pattern heads.
        """
        if isinstance(value_expr, MenaiASTEnum):
            return value_expr

        member_access = _namespace_member_access(value_expr)
        if member_access is not None:
            namespace_name, member_name = member_access
            namespace = self._lookup_namespace(namespace_name)
            if namespace is not None:
                renamed = namespace.members.get(member_name)
                declaration = namespace.declarations.get(renamed) if renamed is not None else None
                if isinstance(declaration, MenaiASTEnum):
                    return declaration

        return None

    def _push_namespace_scope(
        self, namespaces: dict[str, "_NamespaceBinding"]
    ) -> None:
        """Push a lexical scope frame binding the given namespace member maps."""
        self._namespace_stack.append(namespaces)

    def _pop_namespace_scope(self) -> None:
        """Pop the innermost namespace scope frame."""
        self._namespace_stack.pop()

    def _lookup_namespace(self, name: str) -> "_NamespaceBinding | None":
        """Return the binding bound to a namespace name in scope, or None."""
        for frame in reversed(self._namespace_stack):
            if name in frame:
                return frame[name]

        return None

    def _make_symbol(self, name: str, source_node: MenaiASTNode) -> MenaiASTSymbol:
        """Create a symbol with source location from another node."""
        return MenaiASTSymbol(
            name,
            line=source_node.line,
            column=source_node.column,
            source_file=source_node.source_file
        )

    def _make_list(self, elements: tuple, source_node: MenaiASTNode) -> MenaiASTList:
        """Create a list with source location from another node."""
        return MenaiASTList(
            elements,
            line=source_node.line,
            column=source_node.column,
            source_file=source_node.source_file
        )

    def _make_and(self, exprs: list[MenaiASTNode], source_node: MenaiASTNode) -> MenaiASTNode:
        """
        Construct (and exprs...) as a lowered if-chain without going through desugar().

        Used internally when building AST nodes that must already be in desugared
        form (e.g. inside _desugar_pattern, _desugar_fixed_list_pattern).

        (and)      -> #t
        (and A)    -> A
        (and A B+) -> (if A (and B+) #f)
        """
        if not exprs:
            return MenaiASTBoolean(
                True,
                line=source_node.line,
                column=source_node.column,
                source_file=source_node.source_file
            )

        if len(exprs) == 1:
            return exprs[0]

        return self._make_list((
            self._make_symbol('if', source_node),
            exprs[0],
            self._make_and(exprs[1:], source_node),
            MenaiASTBoolean(
                False,
                line=source_node.line,
                column=source_node.column,
                source_file=source_node.source_file
            ),
        ), source_node)

    def _make_or(self, exprs: list[MenaiASTNode], source_node: MenaiASTNode) -> MenaiASTNode:
        """
        Construct (or exprs...) as a lowered if-chain without going through desugar().

        Used internally when building AST nodes that must already be in desugared
        form (e.g. inside _desugar_strict_equality_chain).

        (or)      -> #f
        (or A)    -> A
        (or A B+) -> (if A #t (or B+))
        """
        if not exprs:
            return MenaiASTBoolean(
                False,
                line=source_node.line,
                column=source_node.column,
                source_file=source_node.source_file
            )

        if len(exprs) == 1:
            return exprs[0]

        return self._make_list((
            self._make_symbol('if', source_node),
            exprs[0],
            MenaiASTBoolean(
                True,
                line=source_node.line,
                column=source_node.column,
                source_file=source_node.source_file
            ),
            self._make_or(exprs[1:], source_node),
        ), source_node)

    def _desugar_and(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar (and A B ...) to a right-folded if-chain.

        (and)      -> #t
        (and A)    -> (desugar A)
        (and A B+) -> (if (desugar A) (desugar (and B+)) #f)
        """
        args = list(expr.elements[1:])
        if not args:
            return MenaiASTBoolean(True, line=expr.line, column=expr.column, source_file=expr.source_file)

        if len(args) == 1:
            return self.desugar(args[0])

        desugared_first = self.desugar(args[0])
        rest_expr = self._make_list((self._make_symbol('and', expr),) + tuple(args[1:]), expr)
        desugared_rest = self._desugar_and(rest_expr)
        return self._make_list((
            self._make_symbol('if', expr),
            desugared_first,
            desugared_rest,
            MenaiASTBoolean(False, line=expr.line, column=expr.column, source_file=expr.source_file),
        ), expr)

    def _desugar_or(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar (or A B ...) to a right-folded if-chain.

        (or)      -> #f
        (or A)    -> (desugar A)
        (or A B+) -> (if (desugar A) #t (desugar (or B+)))
        """
        args = list(expr.elements[1:])
        if not args:
            return MenaiASTBoolean(False, line=expr.line, column=expr.column, source_file=expr.source_file)

        if len(args) == 1:
            return self.desugar(args[0])

        desugared_first = self.desugar(args[0])
        rest_expr = self._make_list((self._make_symbol('or', expr),) + tuple(args[1:]), expr)
        desugared_rest = self._desugar_or(rest_expr)
        return self._make_list((
            self._make_symbol('if', expr),
            desugared_first,
            MenaiASTBoolean(True, line=expr.line, column=expr.column, source_file=expr.source_file),
            desugared_rest,
        ), expr)

    def desugar(self, expr: MenaiASTNode) -> MenaiASTNode:
        """
        Desugar an expression recursively.

        Args:
            expr: AST to desugar

        Returns:
            Desugared AST (core language only)
        """
        # Lists need inspection - anything else does not
        if not isinstance(expr, MenaiASTList):
            # MenaiASTStruct nodes are already fully resolved — pass through as-is.
            # A struct node only ever appears as a let binding value,
            # and the binder registers its type name in the scope it introduces.
            return expr

        if expr.is_empty():
            return expr

        first = expr.first()
        if isinstance(first, MenaiASTSymbol):
            name = first.name

            # Namespace member access: (:: namespace member).  Resolves to the
            # declaration the member denotes, so struct types, function
            # identities, and result types all cross the module boundary.
            if name == '::':
                return self._desugar_namespace_access(expr)

            # Match expression - desugar it!
            if name == 'match':
                return self._desugar_match(expr)

            # Core constructs - desugar children only
            if name == 'if':
                return self._desugar_if(expr)

            if name == 'let':
                return self._desugar_let(expr)

            # $let and $letrec are internal only.  The desugarer emits them for
            # binding groups it has already classified, so they must not be
            # re-split -- but their children may still be raw (the match builders
            # emit raw clause bodies), so desugar those in place.
            if name in ('$let', '$letrec'):
                return self._desugar_internal_binding(expr)

            if name == 'lambda':
                return self._desugar_lambda(expr)

            if name == 'quote':
                # Quote: don't desugar the quoted expression
                return expr

            if name == 'export':
                # The module resolver consumes a module's export form before
                # desugaring, so an export reaching here is not a module body.
                return self._reject_stray_export(expr)

            if name == 'and':
                return self._desugar_and(expr)

            if name == 'or':
                return self._desugar_or(expr)

            # Fixed-arity opcode rewrite: if this call is to a known builtin
            # with exactly its primitive arity, rewrite the function name to the
            # $-prefixed primitive form.  This fires before
            # the variadic/comparison/equality rewrites so that e.g.
            # (integer+ a b) → ($integer+ a b) directly, while
            # (integer+ a b c) still falls through to _desugar_variadic_arithmetic.
            #
            # Several builtins have optional trailing arguments whose opcodes
            # always require the full argument count.  When the user omits the
            # optional argument(s) the desugarer synthesises the missing default
            # so that the $-prefixed opcode call is always fully saturated:
            #
            #   Constant defaults (1-arg min, 2-arg opcode):
            #     (integer->string n)      → ($integer->string n 10)
            #     (string->integer s)      → ($string->integer s 10)
            #     (string->list s)         → ($string->list s "")
            #     (list->string l)         → ($list->string l "")
            #
            #   Constant defaults (2-arg min, 3-arg opcode):
            #     (dict-get d k)           → ($dict-get d k #none)
            #     (range start end)        → ($range start end 1)
            #
            #   Computed defaults (2-arg min, 3-arg opcode):
            #     (string-slice s start)   → (let ((#:t s)) ($string-slice #:t start ($string-length #:t)))
            #     (list-slice   l start)   → (let ((#:t l)) ($list-slice #:t start ($list-length #:t)))
            #
            # The computed-default cases bind the collection argument to a temp
            # to avoid evaluating it twice.
            primitive_arity = MenaiBuiltinRegistry.get_primitive_arity(name)

            # A name bound by an enclosing lexical binding shadows the builtin,
            # so no rewrite may fire: the call must resolve to the local binding.
            if primitive_arity is not None and not self._is_shadowed(name):
                n_args = len(expr.elements) - 1
                if n_args == primitive_arity:
                    dollar_name = '$' + name
                    desugared_args = [self.desugar(arg) for arg in expr.elements[1:]]
                    return self._make_list(
                        (self._make_symbol(dollar_name, expr),) + tuple(desugared_args),
                        expr
                    )

                # Constant-default completions.
                if name in _CONSTANT_DEFAULTS and n_args == primitive_arity - 1:
                    default = _CONSTANT_DEFAULTS[name](
                        line=expr.line, column=expr.column, source_file=expr.source_file
                    )
                    desugared_args = [self.desugar(arg) for arg in expr.elements[1:]]
                    return self._make_list(
                        (self._make_symbol('$' + name, expr),) + tuple(desugared_args) + (default,),
                        expr
                    )
                # Computed-default completions: bind the collection to a temp to
                # avoid double-evaluation, then synthesise the length call.
                if name in ('string-slice', 'list-slice', 'bytes-slice', 'vector-slice') and n_args == 2:
                    length_fn = _SLICE_LENGTH_FNS[name]
                    coll_arg = self.desugar(expr.elements[1])
                    start_arg = self.desugar(expr.elements[2])
                    temp = self._gen_temp()
                    temp_sym = self._make_symbol(temp, expr)
                    length_call = self._make_list((
                        self._make_symbol('$' + length_fn, expr),
                        temp_sym,
                    ), expr)
                    slice_call = self._make_list((
                        self._make_symbol('$' + name, expr),
                        temp_sym,
                        start_arg,
                        length_call,
                    ), expr)
                    return self._make_list((
                        self._make_symbol('$let', expr),
                        self._make_list((
                            self._make_list((temp_sym, coll_arg), expr),
                        ), expr),
                        slice_call,
                    ), expr)

            # Check for typed variadic arithmetic operations
            if name in _VARIADIC_ARITHMETIC and not self._is_shadowed(name):
                return self._desugar_variadic_arithmetic(expr)

            # Fold-reducible variadic operations
            if name in _FOLD_VARIADIC and not self._is_shadowed(name):
                return self._desugar_fold_variadic(expr)

            # Variadic comparison chains (short-circuit with 'and' is correct)
            if name in _COMPARISON_CHAIN and not self._is_shadowed(name):
                return self._desugar_comparison_chain(expr)

            # Strict equality predicates
            if name in _STRICT_EQUALITY and not self._is_shadowed(name):
                return self._desugar_strict_equality(expr)

            # Strict inequality predicates
            if name in _STRICT_INEQUALITY and not self._is_shadowed(name):
                return self._desugar_strict_inequality(expr)

            # Struct constructor call: (TypeName field1 field2 ...)
            # Detected when the function position names a struct type in scope.
            struct_node = self._lookup_struct(name)
            if struct_node is not None:
                return self._desugar_struct_constructor(expr, struct_node)

            # Enum constructor call: (TypeName 'variant)
            # Detected when the function position names an enum type in scope.
            enum_node = self._lookup_enum(name)
            if enum_node is not None:
                return self._desugar_enum_constructor(expr, enum_node)

        # Regular function call - desugar all elements
        return self._desugar_call(expr)

    def _desugar_if(self, expr: MenaiASTList) -> MenaiASTNode:
        """Desugar if expression by desugaring its subexpressions."""
        # Validation already done by semantic analyzer
        assert len(expr.elements) == 4, "If expression should have exactly 4 elements (validated by semantic analyzer)"

        _, condition, then_expr, else_expr = expr.elements

        # Desugar all subexpressions
        desugared_condition = self.desugar(condition)
        desugared_then = self.desugar(then_expr)
        desugared_else = self.desugar(else_expr)

        return self._make_list((
            self._make_symbol('if', expr),
            desugared_condition, desugared_then, desugared_else
        ), expr)

    def _desugar_internal_binding(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar the children of an internal $let/$letrec node, in place.

        The desugarer emits $let and $letrec for binding groups it has already
        classified, so the split must not be recomputed.  The children, however,
        may still be raw: the match-clause builders emit raw clause bodies and
        binding values, which are desugared by the caller's desugar() call.
        Desugaring the values and the body here keeps that contract.

        The extraction bindings built for nested list patterns are sequential:
        each temp is defined in terms of an earlier temp.  Each name is therefore
        pushed into scope before the next value is desugared, so those references
        resolve.  Names are unique by construction (they are generated temps), so
        this cannot mask a duplicate-binding error.

        Args:
            expr: A ($let|$letrec ((name value) ...) body) form.

        Returns:
            The same form with its binding values and body desugared.
        """
        assert len(expr.elements) == 3, "Internal binding form should have exactly 3 elements"

        kind, bindings_list, body = expr.elements
        assert isinstance(bindings_list, MenaiASTList), "Binding list should be a list"

        desugared_bindings = []
        bound_names: list[str] = []
        self._push_scope(set())
        try:
            for binding in bindings_list.elements:
                assert isinstance(binding, MenaiASTList) and len(binding.elements) == 2
                name_expr, value_expr = binding.elements
                assert isinstance(name_expr, MenaiASTSymbol)
                desugared_bindings.append(
                    self._make_list((name_expr, self.desugar(value_expr)), binding)
                )
                self._push_scope({name_expr.name})
                bound_names.append(name_expr.name)

            desugared_body = self.desugar(body)

        finally:
            for _ in bound_names:
                self._pop_scope()

            self._pop_scope()

        return self._make_list((
            kind,
            self._make_list(tuple(desugared_bindings), bindings_list),
            desugared_body,
        ), expr)

    def _desugar_let(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar let by splitting its bindings into nested $let/$letrec forms.

        A let is transformed into a sequence of $let/$letrec forms in
        topological order:

          - Acyclic binding group (lambda or non-lambda) -> $let
          - Recursive group (always lambdas after splitting) -> $letrec

        For example:

          (let ((a (list 1 2 3))
                (f (lambda (x) ... a ...))
                (g (lambda (x) ... f ...)))
            body)

        becomes:

          ($let ((a (list 1 2 3)))
            ($letrec ((f (lambda (x) ... a ...))
                      (g (lambda (x) ... f ...)))
              body))

        After splitting, every remaining $letrec contains only a genuine mutually-
        recursive group of lambdas, and all non-lambda values live in $let
        bindings where they belong.

        Desugaring of binding values and body happens as the split nodes are built,
        so no separate desugaring pass over the result is needed.
        """
        assert len(expr.elements) == 3, "Let expression should have exactly 3 elements (validated by semantic analyzer)"

        bindings_list = expr.elements[1]
        assert isinstance(bindings_list, MenaiASTList), "Binding list should be a list (validated by semantic analyzer)"

        # Extract raw (name, value_expr) pairs for dependency analysis.
        # The analyzer only inspects symbol names, so raw (pre-desugared) AST is correct here.
        raw_pairs: list[tuple[str, MenaiASTNode]] = []
        namespace_bindings: dict[str, _NamespaceBinding] = {}
        namespace_modules: list[tuple[tuple[str, MenaiASTNode], ...]] = []
        for binding in bindings_list.elements:
            assert isinstance(binding, MenaiASTList) and len(binding.elements) == 2
            name_expr, value_expr = binding.elements
            assert isinstance(name_expr, MenaiASTSymbol)

            # A namespace binding is compile-time only: it introduces no
            # runtime binding and is not part of the recursive binding graph.
            if isinstance(value_expr, MenaiASTNamespace):
                namespace_bindings[name_expr.name] = _namespace_binding(value_expr)
                namespace_modules.append(value_expr.bindings)
                continue

            raw_pairs.append((name_expr.name, value_expr))

        raw_dict = dict(raw_pairs)

        # Compute topological binding groups (already in dependency order).
        binding_groups = MenaiASTDependencyAnalyzer().analyze_bindings(raw_pairs)

        # Every let binding (and any struct type it declares) is visible to
        # every sibling value and to the body, so all names are in scope
        # throughout.
        binding_names = {name for name, _ in raw_pairs}
        self._push_namespace_scope(namespace_bindings)
        binding_structs = {name: struct_node for name, value in raw_pairs
                           if (struct_node := self._struct_from_value(value)) is not None}
        binding_enums = {name: enum_node for name, value in raw_pairs
                         if (enum_node := self._enum_from_value(value)) is not None}
        self._push_scope(binding_names, binding_structs)
        self._set_scope_enums(binding_enums)
        try:
            result = self._desugar_let_body(expr, raw_dict, binding_groups)

        finally:
            self._pop_scope()
            self._pop_namespace_scope()

        return self._wrap_namespace_modules(namespace_modules, result, expr)

    def _desugar_let_body(
        self,
        expr: MenaiASTList,
        raw_dict: dict[str, MenaiASTNode],
        binding_groups: list,
    ) -> MenaiASTNode:
        """
        Desugar a let body and binding values into nested $let/$letrec forms.

        Called with the let's binding names already pushed onto the scope
        stack, so binding values and the body resolve those names as ordinary
        lexical references.
        """
        body = expr.elements[2]

        # Desugar the body, then wrap it in binding forms from innermost outward
        # (i.e. process groups in reverse topological order so each group's body
        # is the already-built inner expression).
        #
        # Consecutive non-recursive groups are sub-partitioned into flat lets:
        # bindings that are mutually independent (no sibling references) are
        # batched into a single let; only when a binding depends on an earlier
        # sibling does a new nested let begin.  This keeps nesting depth
        # proportional to the number of inter-sibling dependencies, not the
        # total number of bindings — which matters for large lets like a
        # library module where almost all bindings are independent.
        result: MenaiASTNode = self.desugar(body)

        # Build a flat list of (kind, [group, ...]) entries in topological order,
        # then process in reverse so each entry wraps the already-built inner result.
        #
        # For non-recursive groups we sub-partition greedily: accumulate bindings
        # into the current batch as long as none of them reference a name already
        # in the batch.  When a dependency on a batch-sibling is detected, close
        # the current batch and start a new one.  Each batch becomes one let.
        runs: list[tuple] = []
        current_batch: list = []
        current_batch_names: set[str] = set()

        for group in binding_groups:
            if group.is_recursive:
                if current_batch:
                    runs.append(('$let', current_batch))
                    current_batch = []
                    current_batch_names = set()

                runs.append(('$letrec', [group]))

            else:
                # Check whether this group's binding references any name already
                # in the current batch.  Non-recursive singletons have exactly
                # one name, but we use group.depends_on for the dependency check
                # since the dependency analyser already computed it.
                if group.depends_on & current_batch_names:
                    # Dependency on a batch sibling — close current batch first.
                    runs.append(('$let', current_batch))
                    current_batch = [group]
                    current_batch_names = set(group.names)

                else:
                    current_batch.append(group)
                    current_batch_names.update(group.names)

        if current_batch:
            runs.append(('$let', current_batch))

        for kind, run_groups in reversed(runs):
            combined_bindings: list[MenaiASTNode] = []
            for group in run_groups:
                for name in group.names:
                    name_sym = self._make_symbol(name, expr)
                    desugared_value = self.desugar(raw_dict[name])
                    combined_bindings.append(self._make_list((name_sym, desugared_value), expr))

            binding_list_node = self._make_list(tuple(combined_bindings), expr)
            result = self._make_list((
                self._make_symbol(kind, expr),
                binding_list_node,
                result,
            ), expr)

        return result

    def _desugar_lambda(self, expr: MenaiASTList) -> MenaiASTNode:
        """Desugar lambda expression by desugaring its body."""
        # Validation already done by semantic analyzer
        assert len(expr.elements) == 3, "Lambda expression should have exactly 3 elements (validated by semantic analyzer)"

        lambda_symbol, params_list, body = expr.elements

        # The parameter names (including any rest parameter) are in scope in the
        # body; the '.' marker that introduces a rest parameter is not a name.
        assert isinstance(params_list, MenaiASTList), "Lambda params should be a list (validated by semantic analyzer)"
        param_names = {
            param.name for param in params_list.elements
            if isinstance(param, MenaiASTSymbol) and param.name != '.'
        }

        self._push_scope(param_names)
        try:
            desugared_body = self.desugar(body)

        finally:
            self._pop_scope()

        return self._make_list((lambda_symbol, params_list, desugared_body), expr)

    def _desugar_call(self, expr: MenaiASTList) -> MenaiASTNode:
        """Desugar function call by desugaring all elements."""
        desugared_elements = []
        for elem in expr.elements:
            desugared_elements.append(self.desugar(elem))

        return self._make_list(tuple(desugared_elements), expr)

    def _reject_stray_export(self, expr: MenaiASTList) -> MenaiASTNode:
        """Reject an export form outside a module body."""
        raise MenaiEvalError(
            message="export is only valid as a module body",
            received=f"export used in: {expr.describe()}",
            expected="A module ends with (export name1 name2 ...)",
            example="(let ((f (lambda (x) x))) (export f))",
            suggestion="Move the export form to the end of a module body",
            line=expr.line,
            column=expr.column,
            source_file=expr.source_file,
        )

    def _desugar_namespace_access(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Resolve a namespace member access (:: namespace member) to its binding.

        The member key is looked up in the namespace's export map, which maps
        it to the renamed name under which the module's binding was emitted.
        A member whose declaration is a struct type resolves to that struct
        node, so binding it to a local name makes it available as a constructor
        and pattern head (struct recognition is lexical).  Every other member
        resolves to a reference to its renamed binding, so a function keeps its
        identity and result types flow across the boundary.
        """
        namespace_expr = expr.elements[1]
        assert isinstance(namespace_expr, MenaiASTSymbol), "Namespace should be a symbol (validated by semantic analyzer)"
        namespace_name = namespace_expr.name
        binding = self._lookup_namespace(namespace_name)
        assert binding is not None, "Namespace access reached without a bound namespace"

        member_expr = expr.elements[2]
        assert isinstance(member_expr, MenaiASTSymbol), "Member should be a symbol (validated by semantic analyzer)"
        member_key = member_expr.name

        renamed = binding.members.get(member_key)
        if renamed is None:
            raise MenaiEvalError(
                message=f"Namespace '{namespace_name}' has no member '{member_key}'",
                received=f"Member: {member_key}",
                expected="A name the module exports",
                example=f"(:: {namespace_name} some-exported-name)",
                suggestion="Check the module's export form for the member name",
                line=expr.line,
                column=expr.column,
                source_file=expr.source_file,
            )

        declaration = binding.declarations[renamed]
        if isinstance(declaration, MenaiASTStruct):
            return declaration

        return MenaiASTSymbol(
            renamed, line=expr.line, column=expr.column, source_file=expr.source_file,
        )

    def _wrap_namespace_modules(
        self,
        modules: list[tuple[tuple[str, MenaiASTNode], ...]],
        body: MenaiASTNode,
        source_node: MenaiASTNode,
    ) -> MenaiASTNode:
        """
        Wrap a body in the renamed bindings of each imported module.

        Each module's bindings are emitted once as a surface let, named with the
        module's rename prefix, so the module's exported declarations can
        reference their siblings.  Modules are wrapped innermost-first so that
        an earlier module's bindings are visible to a later module's body.

        The wrapper is desugared through the ordinary path, so a module binding
        whose value is itself an import (a nested namespace) is handled the
        same way as any other namespace binding.
        """
        result = body
        for bindings in reversed(modules):
            binding_forms = [
                self._make_list(
                    (self._make_symbol(name, source_node), value),
                    source_node,
                )
                for name, value in bindings
            ]
            # Emit a surface `let` so self.desugar() processes this wrapper: the
            # module bindings are still raw AST and must be desugared, and the
            # recursive split must run over them.  The body is already
            # desugared, and desugaring it again is a no-op.
            let = self._make_list((
                self._make_symbol('let', source_node),
                self._make_list(tuple(binding_forms), source_node),
                result,
            ), source_node)
            result = self.desugar(let)

        return result

    def _desugar_variadic_arithmetic(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar variadic arithmetic operations to nested binary operations.

        Examples:
            (+ 1 2 3) → (+ (+ 1 2) 3)
            (- 5) → (- 0 5)  [unary negation]
            (* 2 3 4) → (* (* 2 3) 4)
            (+ 1) → 1  [identity]
            (+) → 0  [zero-arg identity]

        Args:
            expr: Arithmetic expression to desugar

        Returns:
            Desugared expression (binary operations only)
        """
        op_symbol = expr.first()
        assert isinstance(op_symbol, MenaiASTSymbol)
        op_name = op_symbol.name

        args = list(expr.elements[1:])

        # Determine identity elements and sub operator for this family.
        if op_name in ('integer+', 'integer-', 'integer*', 'integer/'):
            zero: MenaiASTNode = MenaiASTInteger(0, line=expr.line, column=expr.column, source_file=expr.source_file)
            one: MenaiASTNode = MenaiASTInteger(1, line=expr.line, column=expr.column, source_file=expr.source_file)

        elif op_name in ('float+', 'float-', 'float*', 'float/'):
            zero = MenaiASTFloat(0.0, line=expr.line, column=expr.column, source_file=expr.source_file)
            one = MenaiASTFloat(1.0, line=expr.line, column=expr.column, source_file=expr.source_file)

        else:
            assert False, f"Unexpected operator in _desugar_variadic_arithmetic: {op_name!r}"

        is_add = op_name in ('integer+', 'float+')
        is_mul = op_name in ('integer*', 'float*')

        # Handle zero-argument cases
        if len(args) == 0:
            if is_add:
                # (+) / (integer+) / (float+) → identity element
                return zero

            if is_mul:
                # (*) / (integer*) / (float*) → identity element
                return one

            # subtraction/division with no args are errors — fall through to runtime
            return self._desugar_call(expr)

        # Handle single-argument cases
        if len(args) == 1:
            desugared_arg = self.desugar(args[0])

            if is_add or is_mul:
                # (+ x) → x, (* x) → x [identity]
                return desugared_arg

            # subtraction/division with one arg is an error - fall through to runtime
            return self._desugar_call(expr)

        # Handle binary case (already optimal)
        if len(args) == 2:
            desugared_args = [self.desugar(arg) for arg in args]
            return self._make_list(
                (self._make_symbol('$' + op_name, expr),) + tuple(desugared_args), expr
            )

        # Handle variadic case (3+ arguments) - fold left to right
        # (+ 1 2 3 4) → (+ (+ (+ 1 2) 3) 4)
        desugared_args = [self.desugar(arg) for arg in args]

        # Start with first two arguments
        result = self._make_list((
            self._make_symbol('$' + op_name, expr),
            desugared_args[0],
            desugared_args[1]
        ), expr)

        # Fold remaining arguments left-to-right
        for arg in desugared_args[2:]:
            result = self._make_list((
                self._make_symbol('$' + op_name, expr),
                result,
                arg
            ), expr)

        return result

    def _desugar_fold_variadic(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar fold-reducible variadic operations to nested binary operations.

        These are operations where (f a b c) means (f (f a b) c) — a left fold.
        Each operation has a natural identity element for the 0-arg case.
        """
        op_symbol = expr.first()
        assert isinstance(op_symbol, MenaiASTSymbol)
        op_name = op_symbol.name

        args = list(expr.elements[1:])

        # 0-arg identity cases
        if len(args) == 0:
            if op_name == 'integer-bit-or':
                return MenaiASTInteger(0, line=expr.line, column=expr.column, source_file=expr.source_file)

            if op_name == 'integer-bit-and':
                return MenaiASTInteger(0, line=expr.line, column=expr.column, source_file=expr.source_file)

            if op_name == 'integer-bit-xor':
                return MenaiASTInteger(0, line=expr.line, column=expr.column, source_file=expr.source_file)

            if op_name == 'string-concat':
                return MenaiASTString("", line=expr.line, column=expr.column, source_file=expr.source_file)

            if op_name == 'list-concat':
                return self._make_list((self._make_symbol('quote', expr), self._make_list((), expr)), expr)

            if op_name == 'bytes-concat':
                return MenaiASTBytes(b'', line=expr.line, column=expr.column, source_file=expr.source_file)

            if op_name == 'vector-concat':
                return self._make_list((self._make_symbol('vector', expr),), expr)

            # min/max with 0 args: let runtime raise the error
            return self._desugar_call(expr)

        # 1-arg: identity — return the single argument as-is
        if len(args) == 1:
            return self.desugar(args[0])

        # 2-arg: already binary, emit directly
        if len(args) == 2:
            return self._make_list(
                (op_symbol, self.desugar(args[0]), self.desugar(args[1])), expr
            )

        # 3+ args: fold, associating to the right for the concatenations.
        desugared_args = [self.desugar(arg) for arg in args]
        fold_op = self._make_symbol('$' + op_name, expr)
        if op_name in _RIGHT_ASSOCIATIVE_FOLD and not _is_concat_literal(desugared_args[0]):
            result = desugared_args[-1]
            for arg in reversed(desugared_args[1:-1]):
                result = self._make_list((fold_op, arg, result), expr)

            return self._make_list((fold_op, desugared_args[0], result), expr)

        result = self._make_list(
            (fold_op, desugared_args[0], desugared_args[1]), expr
        )
        for arg in desugared_args[2:]:
            result = self._make_list((fold_op, result, arg), expr)

        return result

    def _desugar_comparison_chain(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Desugar variadic comparison/equality operations to pairwise binary comparisons.

        (op a b c) means (and (op a b) (op b c)), not a fold.
        Each argument is evaluated once; the desugared form uses let bindings to
        avoid double-evaluation when there are 3+ arguments.

        The 2-arg case emits the binary opcode directly. The 3+-arg case wraps
        intermediate values in let bindings and chains with 'and'.
        For != the pairwise connector is 'or' rather than 'and'.
        """
        op_symbol = expr.first()
        assert isinstance(op_symbol, MenaiASTSymbol)
        op_name = op_symbol.name

        args = list(expr.elements[1:])

        # 2-arg: emit binary opcode directly (most common case)
        if len(args) == 2:
            return self._make_list(
                (op_symbol, self.desugar(args[0]), self.desugar(args[1])), expr
            )

        # 3+ args: (op a b c d) → (and (op a b) (op b c) (op c d))
        # For != the connector is 'or' instead of 'and': any consecutive pair
        # differing is sufficient to make the whole expression true.
        # Bind each arg to a temp to avoid double-evaluation, then chain pairwise.
        desugared_args = [self.desugar(arg) for arg in args]
        temps = [self._gen_temp() for _ in args]

        # Build pairwise comparisons
        pairs: list[MenaiASTNode] = [
            self._make_list((self._make_symbol('$' + op_name, expr),
                             self._make_symbol(temps[i], expr),
                             self._make_symbol(temps[i + 1], expr)), expr)
            for i in range(len(temps) - 1)
        ]

        # Chain with 'and' for ordered comparisons
        body: MenaiASTNode = self._make_and(pairs, expr)

        # Wrap in $let bindings from innermost outward
        for temp, desugared_arg in reversed(list(zip(temps, desugared_args))):
            body = self._make_list((
                self._make_symbol('$let', expr),
                self._make_list((
                    self._make_list((self._make_symbol(temp, expr), desugared_arg), expr),
                ), expr),
                body
            ), expr)

        return self.desugar(body)

    def _desugar_strict_equality_chain(self, expr: MenaiASTList, check_eq: bool) -> MenaiASTNode:
        """
        Desugar strict type-specific equality predicates.

        The 2-arg case is desugared to a binary opcode directly.

        The 3+-arg case binds each argument to a temp (to avoid double-evaluation)
        then chains pairwise binary calls with 'and' (for equality) or 'or' (for
        inequality), which short-circuits left-to-right — consistent with the
        prelude lambda and with _desugar_comparison_chain.

        For example, (integer=? a b c) becomes:
            (let ((t0 a) (t1 b) (t2 c))
              (and (integer=? t0 t1)
                   (integer=? t1 t2)))

        The 0-arg and 1-arg cases fall through to a regular call, which
        resolves to the prelude lambda that raises the arity error.
        """
        op_symbol = expr.first()
        assert isinstance(op_symbol, MenaiASTSymbol)
        op_name = op_symbol.name

        args = list(expr.elements[1:])

        if len(args) == 2:
            return self._make_list(
                (op_symbol, self.desugar(args[0]), self.desugar(args[1])), expr
            )

        if len(args) >= 3:
            # Desugar all args first
            desugared_args = [self.desugar(arg) for arg in args]

            # Generate temps for each arg to avoid double-evaluation
            temps = [self._gen_temp() for _ in args]

            # Build pairwise binary calls directly: (op ti ti+1)
            pairs: list[MenaiASTNode] = [
                self._make_list((self._make_symbol('$' + op_name, expr),
                                 self._make_symbol(temps[i], expr),
                                 self._make_symbol(temps[i + 1], expr)), expr)
                for i in range(len(args) - 1)
            ]

            # Body: and/or of the pair calls directly — short-circuits left-to-right,
            # consistent with the prelude lambda and _desugar_comparison_chain.
            body: MenaiASTNode = (self._make_and(pairs, expr) if check_eq
                                  else self._make_or(pairs, expr))

            # Wrap arg values in $let bindings (innermost first)
            for temp, desugared_arg in reversed(list(zip(temps, desugared_args))):
                body = self._make_list((
                    self._make_symbol('$let', expr),
                    self._make_list((
                        self._make_list((self._make_symbol(temp, expr), desugared_arg), expr),
                    ), expr),
                    body
                ), expr)

            return self.desugar(body)

        # 0-arg or 1-arg: fall through to regular call → prelude lambda raises arity error
        return self._desugar_call(expr)

    def _desugar_strict_equality(self, expr: MenaiASTList) -> MenaiASTNode:
        """Desugar strict type-specific equality predicates."""
        return self._desugar_strict_equality_chain(expr, check_eq=True)

    def _desugar_strict_inequality(self, expr: MenaiASTList) -> MenaiASTNode:
        """Desugar strict type-specific inequality predicates."""
        return self._desugar_strict_equality_chain(expr, check_eq=False)

    def _desugar_match(self, expr: MenaiASTList) -> MenaiASTNode:
        """
        Transform match expression into if/let expressions.

        Args:
            expr: Match expression AST

        Returns:
            Desugared if/let AST
        """
        # Validation already done by semantic analyzer
        assert len(expr.elements) >= 3, "Match expression should have at least 3 elements (validated by semantic analyzer)"

        value_expr = expr.elements[1]
        clauses = list(expr.elements[2:])

        # Desugar the value expression
        desugared_value = self.desugar(value_expr)

        # If the scrutinee is already a simple variable, use it directly — no
        # temp binding needed.  The temp exists solely to avoid re-evaluating a
        # compound expression; a variable reference is free to repeat.
        if isinstance(desugared_value, MenaiASTSymbol):
            match_logic = self._build_match_clauses(desugared_value.name, clauses)
            self._check_match_size(match_logic, expr)
            return self.desugar(match_logic)

        # Scrutinee is a compound expression: bind it once to a temp so that
        # each pattern test references the same evaluated value.
        temp_var = self._gen_temp()
        match_logic = self._build_match_clauses(temp_var, clauses)
        self._check_match_size(match_logic, expr)
        result = MenaiASTList((
            MenaiASTSymbol('$let'),
            MenaiASTList((
                MenaiASTList((MenaiASTSymbol(temp_var), desugared_value)),
            )),
            match_logic
        ))
        return self.desugar(result)

    def _check_match_size(self, match_logic: MenaiASTNode, expr: MenaiASTList) -> None:
        """
        Reject a match whose desugared form is larger than MAX_DESUGARED_MATCH_NODES.

        A list pattern expands to a list?/list-length/list-nth test chain, and
        the expansion grows super-linearly with the number of arms and the
        nesting depth of the patterns.  Without a bound, a modest-looking match
        can expand to a tree whose size makes every later pass impractically
        expensive.  The bound is a compile-time error so the cause is reported
        at the match, rather than surfacing as an unexplained slow compile.
        """
        size = _count_ast_nodes(match_logic)
        if size <= MAX_DESUGARED_MATCH_NODES:
            return

        raise MenaiEvalError(
            message="Match expression expands to too large a form",
            received=f"Desugared match is {size} nodes",
            expected=f"At most {MAX_DESUGARED_MATCH_NODES} nodes",
            example="(match v ((a b) ...) ((a b c) ...) (_ ...))",
            suggestion=(
                "Reduce the number of arms or the nesting depth of the patterns. "
                "A list pattern expands to a list?/list-length/list-nth test "
                "chain, which grows super-linearly with nesting, so a deeply "
                "nested match can expand enormously."
            ),
            line=expr.line,
            column=expr.column,
        )

    def _build_match_clauses(self, temp_var: str, clauses: list[MenaiASTNode]) -> MenaiASTNode:
        """
        Build nested if/let structure for match clauses.

        Args:
            temp_var: Name of temp variable holding the match value
            clauses: Non-empty list of (pattern, result) clauses (validated by semantic analyzer)

        Returns:
            Nested if/let AST
        """
        # Partition clauses into groups.  A group is either:
        #   - A maximal contiguous run of literal arms sharing the same type
        #     (integer, float, boolean, string).  These can share a
        #     single hoisted type guard, with bare equality checks per arm.
        #   - A maximal contiguous run of enum variant arms naming the same enum
        #     type.  These likewise share a single hoisted enum guard, with bare
        #     equality checks per arm.
        #   - A single non-literal arm (wildcard, variable binding, predicate
        #     pattern, list/cons pattern) processed individually as before.
        #
        # We build the result right-to-left so each group's else branch is the
        # already-built remainder.

        no_match_error: MenaiASTNode = MenaiASTList((
            MenaiASTSymbol('error'),
            MenaiASTString("No patterns matched in match expression")
        ))

        # Partition into groups: list of (group_type, [clause, ...])
        # group_type is the Python AST class for literal groups, the MenaiASTEnum
        # for enum groups, or None for singles.
        groups: list[tuple[Any, list[MenaiASTNode]]] = []
        i = 0
        while i < len(clauses):
            clause = clauses[i]
            assert isinstance(clause, MenaiASTList)
            pattern = clause.elements[0]
            lit_type = self._literal_pattern_type(pattern)

            if lit_type is not None:
                # Start or extend a literal group of this type
                group: list[MenaiASTNode] = [clause]
                j = i + 1
                while j < len(clauses):
                    next_clause = clauses[j]
                    assert isinstance(next_clause, MenaiASTList)
                    if not self._literal_pattern_type(next_clause.elements[0]) is lit_type:
                        break

                    group.append(next_clause)
                    j += 1

                groups.append((lit_type, group))
                i = j

            elif (enum_type := self._enum_pattern_type(_normalise_type_pattern(pattern))) is not None:
                # Start or extend an enum group of this enum type.  Grouping is
                # by enum type identity so the hoisted guard proves the right
                # type for every arm it covers.
                group = [clause]
                j = i + 1
                while j < len(clauses):
                    next_clause = clauses[j]
                    assert isinstance(next_clause, MenaiASTList)
                    if self._enum_pattern_type(
                            _normalise_type_pattern(next_clause.elements[0])) is not enum_type:
                        break

                    group.append(next_clause)
                    j += 1

                groups.append((enum_type, group))
                i = j

            else:
                groups.append((None, [clause]))
                i += 1

        # Build right-to-left: start with the no-match error as the base.
        result: MenaiASTNode = no_match_error

        for group_type, group_clauses in reversed(groups):
            if group_type is not None:
                if isinstance(group_type, MenaiASTEnum):
                    # Enum group: hoist a single enum guard over all arms.
                    result = self._build_enum_group(temp_var, group_clauses, result)

                else:
                    # Literal group: hoist a single type guard over all arms.
                    result = self._build_literal_group(temp_var, group_type, group_clauses, result)

            else:
                # Single non-literal clause: use the original per-arm path.
                clause = group_clauses[0]
                assert isinstance(clause, MenaiASTList)
                pattern = clause.elements[0]

                # The result is left undesugared here: the whole generated
                # structure is desugared once by _desugar_match, at which point
                # the pattern's bindings are in scope for the result expression.
                desugared_result = clause.elements[1]
                test_expr, bindings = self._desugar_pattern(pattern, temp_var)
                result = self._build_clause_with_bindings(
                    test_expr, bindings, desugared_result, result
                )

        return result

    def _literal_pattern_type(self, pattern: MenaiASTNode) -> type | None:
        """
        Return the Python AST class for a literal pattern, or None if the
        pattern is not a simple literal (i.e. it is a wildcard, variable,
        predicate pattern, or list/cons pattern).

        Only the types that have a safe typed equality operator are included:
        boolean, integer, float, string.  MenaiASTNone is excluded
        because (none? tmp) is already a singleton predicate with no equality
        check needed — grouping adds no benefit there.
        """
        if isinstance(pattern, (MenaiASTBoolean, MenaiASTInteger,
                                MenaiASTFloat, MenaiASTString, MenaiASTBytes)):
            return type(pattern)

        return None

    def _enum_pattern_type(self, pattern: MenaiASTNode) -> MenaiASTEnum | None:
        """
        Return the MenaiASTEnum for an enum variant pattern (TypeName 'variant),
        or None if the pattern is not an enum variant pattern.

        Grouping is by enum type identity, not by the pattern's Python class:
        two arms naming the same enum type share one hoisted (enum? tmp) guard,
        while arms naming different enum types must not, because the guard
        establishes the scrutinee's type for the arms it covers.

        The pattern is expected in the normalised (TypeName 'variant) shape.
        Callers normalise a written (: TypeName 'variant) first, so this
        predicate never needs to know about the ':' head.
        """
        if not isinstance(pattern, MenaiASTList):
            return None

        if len(pattern.elements) != 2:
            return None

        name_expr = pattern.elements[0]
        if not isinstance(name_expr, MenaiASTSymbol):
            return None

        enum_node = self._lookup_enum(name_expr.name)
        if enum_node is None:
            return None

        if _quoted_symbol_name(pattern.elements[1]) is None:
            return None

        return enum_node

    def _build_literal_group(
        self,
        temp_var: str,
        lit_type: type,
        clauses: list[MenaiASTNode],
        else_expr: MenaiASTNode,
    ) -> MenaiASTNode:
        """
        Build a type-guarded block for a run of same-type literal arms.

        Emits:
            (if (type? tmp)
                (if (type=? tmp lit0) result0
                (if (type=? tmp lit1) result1
                    ...
                    else_expr))
                else_expr)

        The type guard is emitted once.  Each arm uses only the bare equality
        check, with no per-arm type predicate.
        """
        # Map AST literal class → (type-predicate name, equality-op name)
        _type_info: dict[type, tuple[str, str]] = {
            MenaiASTBoolean: ('$boolean?', '$boolean=?'),
            MenaiASTInteger: ('$integer?', '$integer=?'),
            MenaiASTFloat: ('$float?', '$float=?'),
            MenaiASTString: ('$string?', '$string=?'),
            MenaiASTBytes: ('$bytes?', '$bytes=?'),
        }
        type_pred, eq_op = _type_info[lit_type]
        tmp_sym = MenaiASTSymbol(temp_var)

        # Build the inner equality chain right-to-left, falling through to else_expr.
        inner: MenaiASTNode = else_expr
        for clause in reversed(clauses):
            assert isinstance(clause, MenaiASTList)
            pattern = clause.elements[0]

            # Left undesugared: the generated structure is desugared once by
            # _desugar_match, with the pattern's bindings in scope.
            desugared_result = clause.elements[1]
            eq_test = MenaiASTList((MenaiASTSymbol(eq_op), tmp_sym, pattern))
            inner = MenaiASTList((MenaiASTSymbol('if'), eq_test, desugared_result, inner))

        # Wrap in the single type guard.
        type_test = MenaiASTList((MenaiASTSymbol(type_pred), tmp_sym))
        return MenaiASTList((MenaiASTSymbol('if'), type_test, inner, else_expr))

    def _build_enum_group(
        self,
        temp_var: str,
        clauses: list[MenaiASTNode],
        else_expr: MenaiASTNode,
    ) -> MenaiASTNode:
        """
        Build a type-guarded block for a run of enum variant arms of one enum type.

        Emits:
            (if ($enum? tmp)
                (if ($enum-is-instance? tmp TypeName)
                    (if ($enum=? tmp variant0) result0
                    (if ($enum=? tmp variant1) result1
                        ...
                        else_expr))
                    else_expr)
                else_expr)

        The enum guard is emitted once, exactly as _build_literal_group hoists
        the type guard over a run of literal arms.  Each arm uses only the bare
        equality check, so the emitted chain is the const / enum=? / branch shape
        MenaiCFGEnumSwitchDispatch recognises and fuses into a SWITCH_ENUM jump
        table.

        The guard has two parts, mirroring the struct pattern's
        (and ($struct? tmp) ($struct-is-instance? tmp TypeName)):

          - ($enum? tmp) makes the test total.  enum-is-instance? raises on a
            non-enum first argument, exactly as struct-is-instance? raises on a
            non-struct one, so the kind guard must short-circuit it.

          - ($enum-is-instance? tmp TypeName) is the type-IDENTITY test.  It is
            what makes the fused SWITCH_ENUM safe: the switch dispatches on the
            variant index alone and never reads the enum type, so a value of a
            different enum type whose variant index is in range would otherwise
            jump to the wrong arm.  Variant indices are meaningful only relative
            to their enum type, so identity must be established before the index
            is used.

        A scrutinee that is not an enum, or is an enum of a different type, fails
        a guard and falls through to else_expr, keeping the pattern total.
        """
        tmp_sym = MenaiASTSymbol(temp_var)

        # The type test references the name the enum is in scope under, which is
        # the pattern head (a local name, possibly an imported enum bound to a
        # local name), not the enum's original declaration name.  Every arm in
        # the group names the same enum type, so the head of the first arm's
        # pattern is the name to use.
        first_clause = clauses[0]
        assert isinstance(first_clause, MenaiASTList)
        first_pattern = _normalise_type_pattern(first_clause.elements[0])
        assert isinstance(first_pattern, MenaiASTList)
        head = first_pattern.elements[0]
        assert isinstance(head, MenaiASTSymbol)
        type_sym = self._make_symbol(head.name, first_clause)

        # Build the inner equality chain right-to-left, falling through to else_expr.
        inner: MenaiASTNode = else_expr
        for clause in reversed(clauses):
            assert isinstance(clause, MenaiASTList)
            pattern = _normalise_type_pattern(clause.elements[0])
            assert isinstance(pattern, MenaiASTList)
            enum_node = self._enum_pattern_type(pattern)
            assert enum_node is not None

            variant_name = _enum_pattern_variant_name(pattern)
            assert variant_name is not None

            variant_const = MenaiASTConstant(
                value=MenaiEnum(
                    enum_node.to_runtime_value(),
                    enum_node.variant_names.index(variant_name),
                ),
                line=pattern.line,
                column=pattern.column,
                source_file=pattern.source_file,
            )

            # Left undesugared: the generated structure is desugared once by
            # _desugar_match, with the pattern's bindings in scope.
            desugared_result = clause.elements[1]
            eq_test = MenaiASTList((MenaiASTSymbol('$enum=?'), tmp_sym, variant_const))
            inner = MenaiASTList((MenaiASTSymbol('if'), eq_test, desugared_result, inner))

        # Wrap in the single enum guard: a kind check that makes the identity
        # check total, then the identity check itself.
        enum_test = MenaiASTList((MenaiASTSymbol('$enum?'), tmp_sym))
        instance_test = MenaiASTList((
            MenaiASTSymbol('$enum-is-instance?'),
            tmp_sym,
            type_sym,
        ))
        guarded_inner = MenaiASTList((MenaiASTSymbol('if'), instance_test, inner, else_expr))
        return MenaiASTList((MenaiASTSymbol('if'), enum_test, guarded_inner, else_expr))

    def _build_clause_with_bindings(
        self,
        test_expr: MenaiASTNode,
        bindings: list[tuple[str, Any]],  # Pattern variable bindings or special markers
        result_expr: MenaiASTNode,
        else_expr: MenaiASTNode
    ) -> MenaiASTNode:
        """
        Build if/let structure for a single clause.

        Args:
            test_expr: Expression that tests if pattern matches
            bindings: List of (var_name, value_expr) to bind if pattern matches
            result_expr: Expression to evaluate if pattern matches
            else_expr: Expression to evaluate if pattern doesn't match

        Returns:
            (if test_expr
                (let (bindings...) result_expr)
                else_expr)
        """
        # Check if this is a list pattern (special marker)
        if (bindings and len(bindings) == 1 and bindings[0][0].startswith('__LIST_PATTERN_')):
            # This is a list pattern - use special building logic
            element_info = bindings[0][1]
            return self._build_list_pattern_clause(
                test_expr,
                element_info,
                result_expr,
                else_expr
            )

        # Check if this is a cons pattern (special marker)
        if (bindings and len(bindings) == 1 and bindings[0][0].startswith('__CONS_PATTERN_')):
            # This is a cons pattern - use same building logic as list pattern
            element_info = bindings[0][1]
            return self._build_list_pattern_clause(
                test_expr,
                element_info,
                result_expr,
                else_expr
            )

        # All bindings here are pattern variable bindings (user-defined names).
        # They must go inside the then branch (only evaluated after test passes).

        # Short-circuit: a constant #t test always matches — no branch needed.
        # This is the wildcard (_) and unconditional variable-binding case.
        if isinstance(test_expr, MenaiASTBoolean) and test_expr.value:
            if bindings:
                return MenaiASTList((
                    MenaiASTSymbol('$let'),
                    MenaiASTList(tuple(MenaiASTList((MenaiASTSymbol(vn), ve)) for vn, ve in bindings)),
                    result_expr
                ))

            return result_expr

        if bindings:
            binding_list = [MenaiASTList((MenaiASTSymbol(vn), ve)) for vn, ve in bindings]

            then_expr: MenaiASTNode = MenaiASTList((
                MenaiASTSymbol('$let'),
                MenaiASTList(tuple(binding_list)),
                result_expr
            ))

        else:
            then_expr = result_expr

        # Build if expression
        return MenaiASTList((
            MenaiASTSymbol('if'),
            test_expr,
            then_expr,
            else_expr
        ))

    def _desugar_pattern(
        self,
        pattern: MenaiASTNode,
        temp_var: str
    ) -> tuple[MenaiASTNode, list[tuple[str, MenaiASTNode]]]:
        """
        Desugar a pattern into (test_expr, bindings).

        Args:
            pattern: Pattern AST
            temp_var: Name of temp variable holding the match value

        Returns:
            (test_expression, [(var_name, value_expr), ...])

        Example:
            Pattern: (? number? n)
            Temp: "#:match-tmp-1"
            Returns: ((number? #:match-tmp-1), [("n", #:match-tmp-1)])  ; pred called directly
        """
        # Type pattern: (: TypeName ...).  The head is the reserved symbol ':'
        # and the next element is the type name, mirroring the predicate pattern
        # (? pred var).  A type pattern is recognised by its shape and never by
        # resolving a bare head name against the scope, so the meaning of a
        # pattern does not depend on what types are in scope.
        #
        # This is the single point at which the written ':' head is interpreted.
        # The pattern is normalised to (TypeName ...) before it reaches any
        # consumer, so no other code needs to know about the ':' head.
        is_type_pattern = (
            isinstance(pattern, MenaiASTList)
            and not pattern.is_empty()
            and _is_type_pattern_head(pattern.elements[0])
        )
        if is_type_pattern:
            normalised = _normalise_type_pattern(pattern)
            assert isinstance(normalised, MenaiASTList)
            return self._desugar_type_pattern(normalised, temp_var)

        # Literal patterns: #none, booleans, numbers, strings
        #
        # Each literal pattern is compiled as:
        #   (and (type? tmp) (type=? tmp literal))
        #
        # The type-guard is essential for correctness: without it, presenting a
        # value of the wrong type to the equality operator raises a type error
        # instead of simply not matching.  The guard short-circuits via `and`
        # so the equality check is only reached when the type is known correct.
        #
        # #none is the sole exception — (none? tmp) is already a safe predicate
        # that returns #f for any non-none value, so no separate equality check
        # is needed.

        if isinstance(pattern, MenaiASTNone):
            # ($none? tmp) — singleton predicate, inherently type-safe
            test_expr: MenaiASTNode = MenaiASTList((
                MenaiASTSymbol('$none?'),
                MenaiASTSymbol(temp_var),
            ))
            return (test_expr, [])

        if isinstance(pattern, MenaiASTBoolean):
            # (and ($boolean? tmp) ($boolean=? tmp literal))
            test_expr = self._make_and([
                MenaiASTList((MenaiASTSymbol('$boolean?'), MenaiASTSymbol(temp_var))),
                MenaiASTList((MenaiASTSymbol('$boolean=?'), MenaiASTSymbol(temp_var), pattern)),
            ], pattern)
            return (test_expr, [])

        if isinstance(pattern, MenaiASTInteger):
            # (and ($integer? tmp) ($integer=? tmp literal))
            test_expr = self._make_and([
                MenaiASTList((MenaiASTSymbol('$integer?'), MenaiASTSymbol(temp_var))),
                MenaiASTList((MenaiASTSymbol('$integer=?'), MenaiASTSymbol(temp_var), pattern)),
            ], pattern)
            return (test_expr, [])

        if isinstance(pattern, MenaiASTFloat):
            # (and ($float? tmp) ($float=? tmp literal))
            test_expr = self._make_and([
                MenaiASTList((MenaiASTSymbol('$float?'), MenaiASTSymbol(temp_var))),
                MenaiASTList((MenaiASTSymbol('$float=?'), MenaiASTSymbol(temp_var), pattern)),
            ], pattern)
            return (test_expr, [])

        if isinstance(pattern, MenaiASTString):
            # (and ($string? tmp) ($string=? tmp literal))
            test_expr = self._make_and([
                MenaiASTList((MenaiASTSymbol('$string?'), MenaiASTSymbol(temp_var))),
                MenaiASTList((MenaiASTSymbol('$string=?'), MenaiASTSymbol(temp_var), pattern)),
            ], pattern)
            return (test_expr, [])

        if isinstance(pattern, MenaiASTBytes):
            # (and ($bytes? tmp) ($bytes=? tmp literal))
            test_expr = self._make_and([
                MenaiASTList((MenaiASTSymbol('$bytes?'), MenaiASTSymbol(temp_var))),
                MenaiASTList((MenaiASTSymbol('$bytes=?'), MenaiASTSymbol(temp_var), pattern)),
            ], pattern)
            return (test_expr, [])

        # Variable pattern: binds the value
        if isinstance(pattern, MenaiASTSymbol):
            if pattern.name == '_':
                # Wildcard - always matches, no binding
                return (MenaiASTBoolean(True), [])

            # Variable binding - always matches, binds variable
            return (
                MenaiASTBoolean(True),
                [(pattern.name, MenaiASTSymbol(temp_var))]
            )

        # List patterns
        if isinstance(pattern, MenaiASTList):
            return self._desugar_list_pattern(pattern, temp_var)

        # Should never reach here - semantic analyzer validates patterns
        assert False, f"Unknown pattern type: {type(pattern).__name__} (should be validated by semantic analyzer)"

    def _desugar_list_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str
    ) -> tuple[MenaiASTNode, list[tuple[str, MenaiASTNode]]]:
        """
        Desugar a list pattern.

        Args:
            pattern: List pattern AST
            temp_var: Name of temp variable holding the match value

        Returns:
            (test_expression, bindings)
        """
        # Empty list pattern: ()
        if pattern.is_empty():
            # Test: ($list-null? temp_var)
            test_expr = MenaiASTList((
                MenaiASTSymbol('$list-null?'),
                MenaiASTSymbol(temp_var)
            ))
            return (test_expr, [])

        # Check for predicate test pattern: (? pred var)
        if (len(pattern.elements) == 3 and
            isinstance(pattern.elements[0], MenaiASTSymbol) and
            pattern.elements[0].name == '?'):

            pred_expr = pattern.elements[1]
            var_pattern = pattern.elements[2]

            assert isinstance(var_pattern, MenaiASTSymbol), \
                "Predicate pattern variable should be a symbol (validated by semantic analyzer)"

            # Test: (pred temp_var) — pred can be any expression
            test_expr = MenaiASTList((
                pred_expr,
                MenaiASTSymbol(temp_var)
            ))

            # Binding: bind the variable to temp_var (unless wildcard)
            bindings: list[tuple[str, MenaiASTNode]] = []
            if var_pattern.name != '_':
                bindings.append((var_pattern.name, MenaiASTSymbol(temp_var)))

            return (test_expr, bindings)

        # Check for cons pattern: (head . tail) or (a b . rest)
        dot_positions = []
        for i, elem in enumerate(pattern.elements):
            if isinstance(elem, MenaiASTSymbol) and elem.name == '.':
                dot_positions.append(i)

        # Validation already done by semantic analyzer
        assert len(dot_positions) <= 1, "Pattern should have at most one dot (validated by semantic analyzer)"

        # If we have a dot, use cons pattern
        if dot_positions:
            dot_position = dot_positions[0]
            return self._desugar_cons_pattern(pattern, temp_var, dot_position)

        # A bare fixed-arity list pattern is not a destructuring form.  See
        # ADR-0057: fixed-arity destructuring names its type with a : head, so
        # list destructuring is written (: list a b c).  A bare (a b c) is a
        # list pattern whose head is the symbol a, which binds a and matches
        # nothing — the same meaning any other list whose head is a symbol has.
        head = pattern.elements[0]
        if isinstance(head, MenaiASTSymbol) and head.name != '?':
            raise MenaiEvalError(
                message="A bare list pattern is not a destructuring pattern",
                received=f"Pattern: {pattern}",
                expected="A typed destructuring pattern, e.g. (: list a b c)",
                example="(: list a b c) or (: vector a b c)",
                suggestion=(
                    "Write (: list ...) to destructure a list, or (: vector ...) "
                    "to destructure a vector"
                ),
                line=pattern.line,
                column=pattern.column,
            )

        return self._desugar_fixed_list_pattern(pattern, temp_var)

    def _desugar_fixed_list_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar a fixed-length list pattern like (a b c).

        Args:
            pattern: List pattern AST
            temp_var: Name of temp variable holding the match value

        Returns:
            (test_expression, bindings)
        """
        num_elements = len(pattern.elements)

        # Test: (and (list? temp_var) (= (length temp_var) num_elements))
        # We'll build this as nested ifs for simplicity

        # First test: (list? temp_var)
        list_test = MenaiASTList((
            MenaiASTSymbol('$list?'),
            MenaiASTSymbol(temp_var)
        ))

        # Second test: (= (length temp_var) num_elements)
        length_test = MenaiASTList((
            MenaiASTSymbol('$integer=?'),
            MenaiASTList((
                MenaiASTSymbol('$list-length'),
                MenaiASTSymbol(temp_var)
            )),
            MenaiASTInteger(num_elements)
        ))

        # Combine with and (lowered to if-chain)
        combined_test = self._make_and([list_test, length_test], MenaiASTList(()))

        # For fixed-length list patterns, we need a special structure:
        # (and (list? x) (= (length x) n))  <- basic test
        # Then INSIDE the then branch:
        #   - Extract elements
        #   - Test element patterns
        #   - Bind pattern variables
        #
        # We can't return this as (test, bindings) because element tests
        # reference element temp vars which must be bound after length check.
        #
        # Solution: Return a special marker that tells the caller to use
        # a different building strategy.

        # Collect element pattern info
        element_info: list[tuple[MenaiASTNode, str, MenaiASTNode]] = []  # List of (pattern, temp_var, extraction_expr)

        for i, elem_pattern in enumerate(pattern.elements):
            # Generate temp var for this element
            elem_temp = self._gen_temp()

            # Extract element: (list-nth temp_var i)
            elem_value = MenaiASTList((
                MenaiASTSymbol('$list-nth'),
                MenaiASTSymbol(temp_var),
                MenaiASTInteger(i)
            ))

            element_info.append((elem_pattern, elem_temp, elem_value))

        # Return the basic test and a special marker with element info
        # The caller will use this to build the proper nested structure
        # Use a unique marker name to avoid duplicates in nested patterns
        marker_name = f'__LIST_PATTERN_{self._gen_temp()}__'
        return (combined_test, [(marker_name, element_info)])

    def _flatten_nested_pattern(
        self,
        pattern: MenaiASTNode,
        temp_var: str,
        extraction_bindings: list[tuple[str, MenaiASTNode]],
        element_tests: list[MenaiASTNode],
        pattern_bindings: list[tuple[str, MenaiASTNode]]
    ) -> None:
        """
        Recursively flatten a nested pattern into the given lists.

        Args:
            pattern: Pattern to flatten
            temp_var: Temp variable holding the value to match
            extraction_bindings: List to append extraction bindings to
            element_tests: List to append tests to
            pattern_bindings: List to append pattern variable bindings to
        """
        # Desugar the pattern
        test, bindings = self._desugar_pattern(pattern, temp_var)

        # Check if this is a list/cons pattern (special marker)
        if (bindings and len(bindings) == 1 and
            (bindings[0][0].startswith('__LIST_PATTERN_') or
             bindings[0][0].startswith('__CONS_PATTERN_'))):
            # This is a nested list/cons pattern - flatten it
            # Cast to the expected type for element_info
            nested_element_info = cast(list[tuple[MenaiASTNode, str, MenaiASTNode]], bindings[0][1])

            # Add the length/type test
            if not (isinstance(test, MenaiASTBoolean) and test.value):
                element_tests.append(test)

            # Recursively flatten each element
            for elem_pattern, elem_temp, elem_value in nested_element_info:
                # Add extraction binding
                extraction_bindings.append((elem_temp, elem_value))

                # Recursively flatten this element
                self._flatten_nested_pattern(
                    elem_pattern,
                    elem_temp,
                    extraction_bindings,
                    element_tests,
                    pattern_bindings
                )

        else:
            # Regular pattern - add test and bindings
            if not (isinstance(test, MenaiASTBoolean) and test.value):
                element_tests.append(test)

            pattern_bindings.extend(bindings)

    def _build_list_pattern_clause(
        self,
        length_test: MenaiASTNode,
        element_info: list,
        result_expr: MenaiASTNode,
        else_expr: MenaiASTNode
    ) -> MenaiASTNode:
        """
        Build a clause for a list pattern with proper nesting.

        Args:
            length_test: Test for list? and length
            element_info: List of (pattern, temp_var, extraction_expr)
            result_expr: Result expression to evaluate if pattern matches
            else_expr: Expression to evaluate if pattern doesn't match

        Returns:
            Properly nested if/let structure
        """
        # Build: (if length_test
        #          (let ((#:tmp-2 (list-nth x 0)) ...)
        #            (if (and elem-test-1 elem-test-2 ...)
        #                (let ((a #:tmp-2) (b #:tmp-3) ...)
        #                  result)
        #                else))
        #          else)

        # Extract elements
        extraction_bindings: list[tuple[str, MenaiASTNode]] = []
        element_tests: list[MenaiASTNode] = []
        pattern_bindings: list[tuple[str, MenaiASTNode]] = []

        for elem_pattern, elem_temp, elem_value in element_info:
            # Add extraction binding
            extraction_bindings.append((elem_temp, elem_value))

            # Desugar element pattern
            elem_test, elem_bindings = self._desugar_pattern(elem_pattern, elem_temp)

            # Check if element pattern is itself a list/cons pattern (special marker)
            if (elem_bindings and len(elem_bindings) == 1 and
                    (elem_bindings[0][0].startswith('__LIST_PATTERN_') or
                     elem_bindings[0][0].startswith('__CONS_PATTERN_'))):
                # Nested list/cons pattern - use helper to recursively flatten it
                self._flatten_nested_pattern(
                    elem_pattern,
                    elem_temp,
                    extraction_bindings,
                    element_tests,
                    pattern_bindings
                )

            else:
                # Regular pattern
                # Collect element test (unless it's just #t)
                if not (isinstance(elem_test, MenaiASTBoolean) and elem_test.value):
                    element_tests.append(elem_test)

                # Collect pattern bindings
                pattern_bindings.extend(elem_bindings)

        # Build the inner structure (after element extraction)
        if element_tests:
            # We have element tests - need nested if
            elem_test_combined = self._make_and(element_tests, MenaiASTList(()))

            # Build pattern bindings let
            if pattern_bindings:
                binding_list = [MenaiASTList((MenaiASTSymbol(vn), ve)) for vn, ve in pattern_bindings]
                pattern_let: MenaiASTNode = MenaiASTList((
                    MenaiASTSymbol('$let'),
                    MenaiASTList(tuple(binding_list)),
                    result_expr
                ))

            else:
                pattern_let = result_expr

            # Build element test if
            inner_if: MenaiASTNode = MenaiASTList((
                MenaiASTSymbol('if'),
                elem_test_combined,
                pattern_let,
                else_expr
            ))

        else:
            # No element tests - just bind pattern vars
            if pattern_bindings:
                binding_list = [MenaiASTList((MenaiASTSymbol(vn), ve)) for vn, ve in pattern_bindings]
                inner_if = MenaiASTList((
                    MenaiASTSymbol('$let'),
                    MenaiASTList(tuple(binding_list)),
                    result_expr
                ))

            else:
                inner_if = result_expr

        # Wrap in element extraction let
        extraction_binding_list = [MenaiASTList((MenaiASTSymbol(vn), ve)) for vn, ve in extraction_bindings]
        extraction_let = MenaiASTList((
            MenaiASTSymbol('$let'),
            MenaiASTList(tuple(extraction_binding_list)),
            inner_if
        ))

        # Build outer if with length test
        return MenaiASTList((
            MenaiASTSymbol('if'),
            length_test,
            extraction_let,
            else_expr
        ))

    def _desugar_cons_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str,
        dot_position: int
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar a cons pattern like (head . tail) or (a b . rest).

        Args:
            pattern: List pattern AST
            temp_var: Name of temp variable holding the match value
            dot_position: Index of the dot in the pattern

        Returns:
            (test_expression, bindings)
        """
        # Validation already done by semantic analyzer
        assert dot_position > 0, "Dot should not be at beginning (validated by semantic analyzer)"
        assert dot_position < len(pattern.elements) - 1, "Dot should not be at end (validated by semantic analyzer)"
        assert dot_position == len(pattern.elements) - 2, \
            "Should have exactly one element after dot (validated by semantic analyzer)"

        # Test: (and (list? temp_var) (>= (length temp_var) dot_position))
        list_test = MenaiASTList((
            MenaiASTSymbol('$list?'),
            MenaiASTSymbol(temp_var)
        ))

        length_test = MenaiASTList((
            MenaiASTSymbol('$integer>=?'),
            MenaiASTList((
                MenaiASTSymbol('$list-length'),
                MenaiASTSymbol(temp_var)
            )),
            MenaiASTInteger(dot_position)
        ))
        combined_test = self._make_and([list_test, length_test], MenaiASTList(()))

        # Collect head element info
        head_elements: list[tuple[MenaiASTNode, str, MenaiASTNode]] = []

        for i in range(dot_position):
            elem_pattern = pattern.elements[i]
            elem_temp = self._gen_temp()

            # Extract element: (list-nth temp_var i)
            elem_value = MenaiASTList((
                MenaiASTSymbol('$list-nth'),
                MenaiASTSymbol(temp_var),
                MenaiASTInteger(i)
            ))

            head_elements.append((elem_pattern, elem_temp, elem_value))

        # Build binding for tail
        tail_pattern = pattern.elements[dot_position + 1]
        tail_temp = self._gen_temp()

        # Extract tail: (list-slice temp-var dot_position)
        tail_value = MenaiASTList((
            MenaiASTSymbol('$list-slice'),
            MenaiASTSymbol(temp_var),
            MenaiASTInteger(dot_position),
            MenaiASTList((
                MenaiASTSymbol('$list-length'),
                MenaiASTSymbol(temp_var)
            ))
        ))

        # Add tail to element info
        all_elements = head_elements + [(tail_pattern, tail_temp, tail_value)]

        # Return special marker for cons pattern
        # Use a unique marker name to avoid duplicates in nested patterns
        marker_name = f'__CONS_PATTERN_{self._gen_temp()}__'
        return (combined_test, [(marker_name, all_elements)])

    def _gen_temp(self) -> str:
        """Generate unique temporary variable name."""
        self.temp_counter += 1
        return f"#:match-tmp-{self.temp_counter}"

    def _desugar_struct_constructor(
        self,
        expr: MenaiASTList,
        struct_node: MenaiASTStruct
    ) -> MenaiASTNode:
        """
        Desugar a struct constructor call (TypeName field1 field2 ...).

        Validates arity against the struct definition and emits a
        (MenaiASTStruct field1 field2 ...) list where the MenaiASTStruct node
        sits directly in the function position.  The IR builder recognises this
        and produces MenaiIRBuildStruct without any magic symbol indirection.

        Args:
            expr: The constructor call AST, e.g. (Point 1 2)
            struct_node: The MenaiASTStruct for this type

        Returns:
            Desugared constructor call
        """
        n_args = len(expr.elements) - 1
        n_fields = len(struct_node.field_names)

        if n_args != n_fields:
            raise MenaiEvalError(
                message=f"Struct constructor '{struct_node.name}' called with wrong number of arguments",
                received=f"Got {n_args} argument{'s' if n_args != 1 else ''}",
                expected=f"Exactly {n_fields} argument{'s' if n_fields != 1 else ''} for fields: {list(struct_node.field_names)}",
                example=f"({struct_node.name} {' '.join(struct_node.field_names)})",
                line=expr.line,
                column=expr.column,
            )

        desugared_args = [self.desugar(arg) for arg in expr.elements[1:]]
        return self._make_list(
            (struct_node,) + tuple(desugared_args),
            expr
        )

    def _desugar_enum_constructor(
        self,
        expr: MenaiASTList,
        enum_node: MenaiASTEnum,
    ) -> MenaiASTNode:
        """
        Desugar an enum constructor call (TypeName 'variant).

        Validates that the argument is a quoted symbol naming a declared variant,
        and emits a (MenaiASTEnum 'variant) list where the MenaiASTEnum node sits
        directly in the function position.  The IR builder recognises this and
        resolves the variant name to its compile-time index.

        Args:
            expr: The constructor call AST, e.g. (State 'idle)
            enum_node: The MenaiASTEnum for this type

        Returns:
            Desugared constructor call
        """
        n_args = len(expr.elements) - 1

        if n_args != 1:
            raise MenaiEvalError(
                message=f"Enum constructor '{enum_node.name}' called with wrong number of arguments",
                received=f"Got {n_args} argument{'s' if n_args != 1 else ''}",
                expected="Exactly 1 argument: a quoted variant name",
                example=f"({enum_node.name} '{enum_node.variant_names[0]})",
                line=expr.line,
                column=expr.column,
            )

        variant_arg = expr.elements[1]
        variant_name = _quoted_symbol_name(variant_arg)

        if variant_name is None:
            raise MenaiEvalError(
                message=f"Enum constructor '{enum_node.name}' expects a quoted variant name",
                received=f"Got {variant_arg.type_name()}",
                expected="A quoted symbol naming a declared variant of this enum",
                example=f"({enum_node.name} '{enum_node.variant_names[0]})",
                suggestion="Quote the variant name: (State 'idle), not (State idle)",
                line=variant_arg.line,
                column=variant_arg.column,
            )

        if variant_name not in enum_node.variant_names:
            raise MenaiEvalError(
                message=f"Enum '{enum_node.name}' has no variant '{variant_name}'",
                received=f"Variant '{variant_name}' is not declared",
                expected=f"One of: {list(enum_node.variant_names)}",
                example=f"({enum_node.name} '{enum_node.variant_names[0]})",
                suggestion="Use a variant declared by the enum definition",
                line=variant_arg.line,
                column=variant_arg.column,
            )

        return self._make_list(
            (enum_node, variant_arg),
            expr
        )

    def _desugar_enum_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str,
        enum_node: MenaiASTEnum,
        variant_name: str,
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar an enum variant pattern (TypeName 'variant).

        Emits an (and ($enum? tmp) ($enum=? tmp VariantConst)) test, where
        VariantConst is the compile-time enum value for the variant.  The
        enum? guard makes the test total, exactly as the integer literal
        pattern's ($integer? tmp) guard does: enum=? raises on a non-enum
        operand, so the guard short-circuits it for a value of the wrong type.

        The enum=? test is the shape MenaiCFGEnumSwitchDispatch recognises, so a
        match whose arms are all enum patterns is fused into a SWITCH_ENUM jump
        table.

        Args:
            pattern: The enum pattern, e.g. (State 'idle)
            temp_var: Name of temp variable holding the match value
            enum_node: The MenaiASTEnum for this type
            variant_name: The variant being matched

        Returns:
            (test_expression, []) — an enum pattern binds nothing.
        """
        variant_const = MenaiASTConstant(
            value=MenaiEnum(enum_node.to_runtime_value(), enum_node.variant_names.index(variant_name)),
            line=pattern.line,
            column=pattern.column,
            source_file=pattern.source_file,
        )

        enum_test = MenaiASTList((
            MenaiASTSymbol('$enum?'),
            MenaiASTSymbol(temp_var),
        ))

        eq_test = MenaiASTList((
            MenaiASTSymbol('$enum=?'),
            MenaiASTSymbol(temp_var),
            variant_const,
        ))

        combined_test = self._make_and([enum_test, eq_test], pattern)
        return (combined_test, [])

    def _desugar_type_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str,
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar a normalised type pattern (TypeName ...).

        The head names a struct or enum type in scope.  A struct pattern is
        (TypeName field1 ...) and an enum pattern is (TypeName 'variant).  The
        caller has already stripped the written ':' head, so the type name is
        the head element here.

        The type name is resolved here, so a head that does not name a type in
        scope is a compile-time error rather than a list pattern.

        Args:
            pattern: The normalised type pattern, e.g. (Point x y) or (state 'idle)
            temp_var: Name of temp variable holding the match value

        Returns:
            (test_expression, bindings)
        """
        type_name_expr = pattern.elements[0]
        assert isinstance(type_name_expr, MenaiASTSymbol)
        type_name = type_name_expr.name

        enum_node = self._lookup_enum(type_name)
        if enum_node is not None:
            variant_name = _quoted_symbol_name(pattern.elements[1])
            if variant_name is None:
                raise MenaiEvalError(
                    message=f"Enum pattern for '{type_name}' must name a quoted variant",
                    received=f"Pattern: {pattern}",
                    expected=f"A quoted variant name, one of: {list(enum_node.variant_names)}",
                    example=f"(: {type_name} '{enum_node.variant_names[0]})",
                    suggestion="Quote the variant name after the enum type",
                    line=pattern.line,
                    column=pattern.column,
                )

            return self._desugar_enum_pattern(pattern, temp_var, enum_node, variant_name)

        struct_node = self._lookup_struct(type_name)
        if struct_node is not None:
            n_patterns = len(pattern.elements) - 1
            n_fields = len(struct_node.field_names)
            if n_patterns != n_fields:
                raise MenaiEvalError(
                    message=f"Struct pattern for '{type_name}' has the wrong number of field patterns",
                    received=f"Got {n_patterns} field pattern{'s' if n_patterns != 1 else ''}",
                    expected=f"Exactly {n_fields} for fields: {list(struct_node.field_names)}",
                    example=f"(: {type_name} {' '.join(struct_node.field_names)})",
                    suggestion="Match the field pattern count to the struct's field count",
                    line=pattern.line,
                    column=pattern.column,
                )

            return self._desugar_struct_pattern(pattern, temp_var)

        # Builtin structural types: (: list ...) and (: vector ...).  These have no
        # type binding in scope, so they are resolved by name here, after the struct
        # and enum lookups so that a user type of the same name wins.  A builtin
        # head is recognised before any list-pattern fallback, so it can never
        # silently degrade to a list destructuring pattern.
        #
        # The name must not be shadowed by an enclosing lexical binder.  A binding
        # of `list` is an ordinary binding, but it is not a type, so a `(: list ...)`
        # head that resolves to it cannot mean anything.  Falling through to the
        # error below is the only honest outcome: treating the head as the builtin
        # would silently ignore the user's binding and match against a type the
        # program never mentioned.
        if type_name in _BUILTIN_SEQUENCE_PATTERN_TYPES and not self._is_shadowed(type_name):
            return self._desugar_builtin_sequence_pattern(
                pattern, temp_var, type_name
            )

        raise MenaiEvalError(
            message=f"'{type_name}' does not name a struct or enum type in scope",
            received=f"Pattern: {pattern}",
            expected="The name of a struct or enum type in scope",
            example="(: Point x y) or (: state 'idle)",
            suggestion="Check the type name, or remove the : head to write a list pattern",
            line=pattern.line,
            column=pattern.column,
        )

    def _desugar_builtin_sequence_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str,
        type_name: str,
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar a fixed-arity builtin sequence pattern, (: list ...) or (: vector ...).

        Both types decompose identically: test the type, test the length, extract
        each element positionally, then match the element patterns.  Only the
        predicate and accessor differ, so the two share one implementation driven
        by _BUILTIN_SEQUENCE_PATTERN_TYPES.

        The returned bindings use the same __LIST_PATTERN_ marker as a fixed-arity
        list pattern, because the marker carries element extraction info and
        _build_list_pattern_clause consumes it without caring which accessor
        produced the elements.

        Args:
            pattern: The normalised pattern, e.g. (vector a b) for (: vector a b)
            temp_var: Name of temp variable holding the match value
            type_name: The builtin type name, 'list' or 'vector'

        Returns:
            (test_expression, [marker]) where marker defers element extraction
        """
        type_pred, length_fn, nth_fn = _BUILTIN_SEQUENCE_PATTERN_TYPES[type_name]
        element_patterns = pattern.elements[1:]

        type_test = MenaiASTList((
            MenaiASTSymbol(type_pred),
            MenaiASTSymbol(temp_var),
        ))

        length_test = MenaiASTList((
            MenaiASTSymbol('$integer=?'),
            MenaiASTList((
                MenaiASTSymbol(length_fn),
                MenaiASTSymbol(temp_var),
            )),
            MenaiASTInteger(len(element_patterns)),
        ))

        combined_test = self._make_and([type_test, length_test], pattern)

        element_info: list[tuple[MenaiASTNode, str, MenaiASTNode]] = []
        for i, elem_pattern in enumerate(element_patterns):
            elem_temp = self._gen_temp()
            elem_value = MenaiASTList((
                MenaiASTSymbol(nth_fn),
                MenaiASTSymbol(temp_var),
                MenaiASTInteger(i),
            ))
            element_info.append((elem_pattern, elem_temp, elem_value))

        marker_name = f'__LIST_PATTERN_{self._gen_temp()}__'
        return (combined_test, [(marker_name, element_info)])

    def _desugar_struct_pattern(
        self,
        pattern: MenaiASTList,
        temp_var: str,
    ) -> tuple[MenaiASTNode, list[tuple[str, Any]]]:
        """
        Desugar a struct destructuring pattern (TypeName field1 field2 ...).

        Emits an (and ($struct? tmp) ($struct-is-instance? tmp TypeName)) test, then
        uses the same list-pattern machinery to extract and bind each field
        via a name-based ($struct-get tmp 'field) call.  The interprocedural
        type analysis resolves the field name to a constant index, because the
        struct-is-instance? test proves the receiver's type on the match branch.

        Args:
            pattern: The struct pattern, e.g. (Point x y)
            temp_var: Name of temp variable holding the match value

        Returns:
            (test_expression, bindings) using the list-pattern marker convention
        """
        # The type test references the name the struct is in scope under, which
        # is the pattern head (a local name, possibly an imported struct bound
        # to a local name), not the struct's original declaration name.
        head = pattern.elements[0]
        assert isinstance(head, MenaiASTSymbol)
        type_sym = self._make_symbol(head.name, pattern)

        # Guard: check tmp is a struct before checking its type
        struct_test = MenaiASTList((
            MenaiASTSymbol('$struct?'),
            MenaiASTSymbol(temp_var),
        ))

        type_test = MenaiASTList((
            MenaiASTSymbol('$struct-is-instance?'),
            MenaiASTSymbol(temp_var),
            type_sym,
        ))

        combined_test = self._make_and([struct_test, type_test], pattern)

        field_patterns = list(pattern.elements[1:])
        element_info: list[tuple[MenaiASTNode, str, MenaiASTNode]] = []

        struct_decl = self._lookup_struct(head.name)
        assert struct_decl is not None
        for i, field_pattern in enumerate(field_patterns):
            elem_temp = self._gen_temp()
            field_name = struct_decl.field_names[i]
            field_get = MenaiASTList((
                MenaiASTSymbol('$struct-get'),
                MenaiASTSymbol(temp_var),
                self._make_list((
                    MenaiASTSymbol('quote'),
                    MenaiASTSymbol(field_name),
                ), pattern),
            ))
            element_info.append((field_pattern, elem_temp, field_get))

        marker_name = f'__LIST_PATTERN_{self._gen_temp()}__'
        return (combined_test, [(marker_name, element_info)])
