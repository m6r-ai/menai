"""
Tests for MenaiCFGInterprocTypeAnalysis.

Covers:
  1. Struct field access through a function parameter is rewritten to the
     index-based form when every call site passes the same struct type.
  2. Struct field access stays symbol-based when the function is called with
     two different struct types (the receiver's type identity is not proven).
  3. Struct field access stays symbol-based when the receiver's type is not a
     struct at all.
  4. struct-with through a parameter is rewritten to the indexed form.
  5. The rewritten and non-rewritten forms produce identical results.
  6. The type fact lattice join rules.
  7. Guards are eliminated for parameters whose types are proven, and kept
     for parameters whose call-site types are ambiguous.
  8. A parameter reached only by calls inside a recursion cycle is not proven
     from those calls, so its guard is retained.
  9. A receiver whose type is proven only by a struct-is-instance? refinement
     (including the phi an (and ...) guard lowers to) is rewritten too, and
     nested struct destructuring resolves every field read.  This holds when
     the struct type is a free variable captured from an enclosing scope, not
     only when it is a local constant.
 10. A parameter fed two different struct types by two functions inside the
     same recursion component is ambiguous, so its field access stays
     symbol-based and the result is correct.
 11. A function that escapes — stored in a container and fetched back out, or
     captured by a closure that escapes — may be called from a call site the
     analysis cannot resolve, so its parameter is not proven and its field
     access stays symbol-based.  A call with a value of another type raises a
     type error rather than reading a non-struct as a struct.
 12. A call through a function-valued parameter resolves to the functions that
     actually reach that parameter.  When every such function returns the same
     struct type, a field access on the call result is rewritten to the index
     form.  This is the higher-order case: the callee is a parameter, not a
     closure created at the call site.
 13. A function-valued parameter that may also receive a function the analysis
     cannot name (an unnamed argument, or a parameter of an escaping function)
     is not resolved to its known subset alone: a call through it returns a
     value of any type, so a field access on the result stays symbol-based and a
     call with a value of another type raises rather than miscompiles.
 14. A function-valued parameter fed two functions that return different struct
     types loses the type identity, so a field access on the call result stays
     symbol-based.
 15. An apply's result carries the return fact of the functions it may call, in
     tail and non-tail position alike, and is of any type when the callee cannot
     be named.
 16. A closure passed only by a direct self tail call reaches the same function's
     parameter, so a call through that parameter is not narrowed to the closures
     passed from outside.  A retry branch that tests the call's result with
     none?  is retained and the retry happens.
 17. A parameter that may receive a function the analysis cannot name keeps that
     flag when it is passed on to another function's parameter, however many
     call hops away.  A continuation fetched from a container may return #none,
     so a call through it is not resolved to its known subset alone.
 18. The analysis visits functions in an order the program defines, so a program
     compiles to the same bytecode however many times it is compiled in one
     process.
"""

import pytest

from menai import Menai, MenaiError
from menai.cfg.menai_cfg import (
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGGuardInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
)
from menai.cfg import menai_cfg_interproc_type_analysis as interproc
from menai.cfg.menai_cfg_interproc_type_analysis import (
    MenaiCFGInterprocTypeAnalysis,
    _FunctionInfo,
    _call_graph_sccs,
    _parent_map,
)
from menai.cfg.menai_cfg_optimization_pass import collect_functions
from menai.cfg.menai_cfg_type_fact import (
    ANY,
    BOTTOM,
    ContainerFact,
    TypeFact,
    _MAX_FACT_DEPTH,
    fact_for_value,
    join,
    make_union,
)
from menai.menai_compiler import MenaiCompiler
from menai.menai_value import MenaiDict, MenaiInteger, MenaiList, MenaiStructType, MenaiSymbol, MenaiVector


def _build_cfg(source: str):
    """Compile source through the full CFG pass pipeline and return the CFG."""
    compiler = MenaiCompiler()
    return compiler.compile_to_cfg(source)


def _analysis_state(source: str):
    """
    Return (analysis, infos, info_of) for a program, without changing its facts.

    The analysis object carries the call graph's recursion components, which is
    what the step budget's valve reads.
    """
    cfg = _build_cfg(source)
    infos = [_FunctionInfo(func) for func in collect_functions(cfg)]
    info_of = {id(info.func): info for info in infos}
    analysis = MenaiCFGInterprocTypeAnalysis()
    analysis._scc_of = _call_graph_sccs(infos)

    return analysis, infos, info_of


def _nested(depth: int, fact: TypeFact) -> TypeFact:
    """Return `fact` wrapped in `depth` levels of vector container facts."""
    for _ in range(depth):
        fact = TypeFact(kind='vector', container=ContainerFact(element=fact))

    return fact


def _holds_any_member(fact: TypeFact) -> bool:
    """True if `fact` is a union, at any depth, that holds ANY as a member."""
    if fact.is_union() and any(member.is_any() for member in fact.members):
        return True

    container = fact.container
    if container is None:
        return any(_holds_any_member(member) for member in fact.members)

    return (
        any(_holds_any_member(member) for member in fact.members)
        or _holds_any_member(container.element)
        or any(_holds_any_member(value) for _, value in container.entries)
    )


def _field_ops(cfg) -> list[tuple[str, list]]:
    """
    Collect (op, args) for every struct field access in the module.

    Name-based accesses are reported under their builtin name ('struct-get',
    'struct-with'); the index-based structural instructions the type analysis
    emits are reported as 'struct-indexed-get' and 'struct-indexed-set', so a caller can
    treat the two forms uniformly.
    """
    result: list[tuple[str, list]] = []
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGStructGetIndexedInstr):
                    result.append(('struct-indexed-get', [instr.struct]))
                elif isinstance(instr, MenaiCFGStructWithIndexedInstr):
                    result.append(('struct-indexed-set', [instr.struct, instr.value]))
                elif isinstance(instr, MenaiCFGBuiltinInstr) and instr.op in {
                    'struct-get', 'struct-with',
                }:
                    result.append((instr.op, instr.args))

    return result


def _ops(cfg) -> list[str]:
    """Collect the op names of every struct field-access builtin in the module."""
    return [op for op, _ in _field_ops(cfg)]


def _nested_ops(cfg, root) -> list[str]:
    """
    Collect the field-access op names of every function except *root*.

    A function that escapes keeps its own code object, and that copy is the one the
    analysis must leave symbol-based.  A call site in *root* that inlines the same
    function with a known receiver is a separate, substituted copy and may resolve
    the access to an index, so the two are asserted separately.
    """
    result: list[str] = []
    for func in collect_functions(cfg):
        if func is root:
            continue

        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGStructGetIndexedInstr):
                    result.append('struct-indexed-get')

                elif isinstance(instr, MenaiCFGBuiltinInstr) and instr.op in {'struct-get', 'struct-with'}:
                    result.append(instr.op)

    return result
def _indexed_gets(cfg) -> list:
    """Return every index-based struct-get instruction in the module."""
    result = []
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGStructGetIndexedInstr):
                    result.append(instr)

    return result


def _indexed_get_functions(cfg) -> set[str]:
    """Return the binding names of functions containing an index-based struct-get."""
    result: set[str] = set()
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGStructGetIndexedInstr):
                    result.add(func.binding_name)

    return result


def _indexed_get_count(cfg) -> int:
    """Count index-based struct-get instructions across the module."""
    n = 0
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGStructGetIndexedInstr):
                    n += 1

    return n


def _symbol_const_count(cfg) -> int:
    """Count constant instructions defining a quoted symbol across the module."""
    n = 0
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGConstInstr) and isinstance(instr.value, MenaiSymbol):
                    n += 1

    return n


MONOMORPHIC_SRC = """
(let ((point (struct (x y)))
         (get-x (lambda (p) (struct-get p 'x))))
  (get-x (point 1 2)))
"""


class TestMonormorphicStructFieldAccess:
    """A parameter proven to be one struct type resolves to index access."""

    def test_struct_get_through_parameter_becomes_indexed_get(self):
        cfg = _build_cfg(MONOMORPHIC_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_resolved_index_is_constant_zero_for_first_field(self):
        cfg = _build_cfg(MONOMORPHIC_SRC)
        gets = _indexed_gets(cfg)
        assert len(gets) == 1
        assert gets[0].index == 0


POLYMORPHIC_SRC = """
(let ((point (struct (x y)))
         (vec (struct (x y)))
         (get-x (lambda (p n)
                  (if (integer<=? n 0)
                      (struct-get p 'x)
                      (get-x p (integer- n 1))))))
  (integer+ (get-x (point 1 2) 1) (get-x (vec 3 4) 1)))
"""


class TestPolymorphicStructFieldAccess:
    """A parameter used at two struct types cannot be resolved."""

    def test_struct_get_stays_symbol_based(self):
        cfg = _build_cfg(POLYMORPHIC_SRC)
        assert 'struct-get' in _ops(cfg)
        assert 'struct-indexed-get' not in _ops(cfg)


NON_STRUCT_SRC = """
(let ((get-x (lambda (d) (struct-get d 'x))))
  (get-x (dict "x" 1)))
"""


class TestNonStructReceiver:
    """A receiver that is not a struct is left unchanged."""

    def test_struct_get_stays_symbol_based(self):
        cfg = _build_cfg(NON_STRUCT_SRC)
        assert 'struct-get' in _ops(cfg)
        assert 'struct-indexed-get' not in _ops(cfg)


STRUCT_SET_SRC = """
(let ((point (struct (x y)))
         (with-x (lambda (p) (struct-with p 'x 10))))
  (with-x (point 1 2)))
"""


class TestStructSetThroughParameter:
    """struct-with through a proven parameter resolves to the indexed form."""

    def test_struct_with_becomes_indexed_set(self):
        cfg = _build_cfg(STRUCT_SET_SRC)
        assert 'struct-indexed-set' in _ops(cfg)
        assert 'struct-with' not in _ops(cfg)


class TestOrphanedSymbolConstantsRemoved:
    """
    The symbol constant that fed a rewritten field access is removed.

    Once struct-get/struct-with is rewritten to its index-based form the field
    symbol argument is no longer read by any instruction, so the constant that
    defined it is dead and must not survive into the backend.
    """

    def test_struct_get_symbol_constant_removed(self):
        cfg = _build_cfg(MONOMORPHIC_SRC)
        assert _symbol_const_count(cfg) == 0

    def test_struct_with_symbol_constant_removed(self):
        cfg = _build_cfg(STRUCT_SET_SRC)
        assert _symbol_const_count(cfg) == 0

    def test_unresolved_field_access_keeps_symbol_constant(self):
        cfg = _build_cfg(POLYMORPHIC_SRC)
        assert 'struct-get' in _ops(cfg)
        assert _symbol_const_count(cfg) > 0


RETURN_CHAIN_SRC = """
(let ((cube (struct (x y z)))
         (make-cube (lambda (a b c) (cube a b c)))
         (move (lambda (c n)
                 (if (integer<=? n 0)
                     (cube (struct-get c 'y) (struct-get c 'z) (struct-get c 'x))
                     (move (cube (struct-get c 'y) (struct-get c 'z) (struct-get c 'x))
                           (integer- n 1))))))
  (move (move (make-cube 1 2 3) 1) 1))
"""


class TestStructTypeThroughReturnValues:
    """
    A struct type that enters a call chain through return values resolves.

    The receiver of each struct-get is either a function parameter fed by
    another function's return value or the result of a nested call, never a
    constructor at the call site.  Resolving these requires return-type
    propagation.
    """

    def test_struct_get_through_return_chain_becomes_indexed_get(self):
        cfg = _build_cfg(RETURN_CHAIN_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_return_chain_result(self, menai):
        assert menai.evaluate_and_format(RETURN_CHAIN_SRC) == "(cube 2 3 1)"


RETURN_ONLY_SRC = """
(let ((cube (struct (x y z)))
         (make (lambda (n)
                 (if (integer<=? n 0) (cube 1 2 3) (make (integer- n 1)))))
         (pass (lambda (c n)
                 (if (integer<=? n 0) c (pass c (integer- n 1)))))
         (read-x (lambda (c n)
                   (if (integer<=? n 0) (struct-get c 'x) (read-x c (integer- n 1))))))
  (read-x (pass (make 3) 2) 0))
"""


class TestStructTypeOnlyThroughReturns:
    """
    A struct type that reaches a field read only through return values.

    The cube is constructed inside `make`; `pass` forwards its parameter and
    returns it; `read-x` reads a field of its parameter.  Every function is
    recursive so none is inlined, and no call site passes a constructor.  The
    struct type can only reach `read-x`'s parameter through return-type
    propagation.
    """

    def test_struct_get_becomes_indexed_get(self):
        cfg = _build_cfg(RETURN_ONLY_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(RETURN_ONLY_SRC) == "1"


SIBLING_SRC = """
(let ((cube (struct (x y)))
         (make (lambda (n)
                 (if (integer<=? n 0) (cube 1 2) (make (integer- n 1)))))
         (build (lambda (n)
                  (if (integer<=? n 0) (make 1) (build (integer- n 1)))))
         (read-x (lambda (n)
                   (if (integer<=? n 0)
                       (struct-get (build 1) 'x)
                       (read-x (integer- n 1))))))
  (read-x 1))
"""


class TestStructTypeThroughSiblingCall:
    """
    A struct type that reaches a field read through a call to a letrec sibling.

    `read-x` calls `build` and `build` calls `make`; both are letrec siblings,
    so each is reached through a captured free variable rather than a local
    make_closure.  The struct type flows make -> build -> the receiver of the
    struct-get, so resolving the field access requires resolving the sibling
    callees.
    """

    def test_struct_get_becomes_indexed_get(self):
        cfg = _build_cfg(SIBLING_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(SIBLING_SRC) == "1"


CAPTURED_RECEIVER_SRC = """
(let ((cube (struct (x y)))
         (read-x (lambda (c) (struct-get c 'x)))
         (outer (lambda (c)
                  (let ((loop (lambda () (read-x c))))
                    (loop)))))
  (outer (cube 1 2)))
"""


class TestStructTypeThroughCapturedVariable:
    """
    A struct type that reaches a field read through a captured free variable.

    `outer`'s parameter is proven to be a cube by its call site.  `loop`
    captures that parameter and passes it to `read-x`, so `read-x`'s receiver
    is only ever fed by a free variable.  Resolving the field access requires
    deriving the free variable's fact from the value captured in the parent.

    The fixture's fields are constants, so the resolved read is folded to the
    constant it proves rather than left as an indexed read: no field access of
    either kind survives.  The resolution the class tests for is what makes the
    fold possible, and the result is asserted separately.
    """

    def test_struct_get_is_resolved(self):
        cfg = _build_cfg(CAPTURED_RECEIVER_SRC)
        assert 'struct-get' not in _ops(cfg)
        assert 'struct-indexed-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(CAPTURED_RECEIVER_SRC) == "1"


CAPTURED_SIBLING_RECEIVER_SRC = """
(let ((cube (struct (x y)))
         (read-x (lambda (c) (struct-get c 'x)))
         (outer (lambda (c)
                  (let ((helper (lambda () (read-x c)))
                           (loop (lambda () (helper))))
                    (loop)))))
  (outer (cube 1 2)))
"""


class TestStructTypeThroughCapturedSiblingVariable:
    """
    A captured free variable that is itself captured by a nested closure.

    `outer`'s proven cube parameter is captured by `helper`, and `helper` is
    captured by `loop` as a letrec sibling.  The struct type must flow through
    two capture levels for `read-x`'s receiver to resolve.

    As in the single-capture case, constant fields mean the resolved read folds
    to its constant, so neither form of field access survives.
    """

    def test_struct_get_is_resolved(self):
        cfg = _build_cfg(CAPTURED_SIBLING_RECEIVER_SRC)
        assert 'struct-get' not in _ops(cfg)
        assert 'struct-indexed-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(CAPTURED_SIBLING_RECEIVER_SRC) == "1"


class TestResultsUnchanged:
    """Rewritten and non-rewritten forms produce identical results."""

    def test_monomorphic_result(self, menai):
        assert menai.evaluate_and_format(MONOMORPHIC_SRC) == "1"

    def test_polymorphic_result(self, menai):
        assert menai.evaluate_and_format(POLYMORPHIC_SRC) == "4"

    def test_struct_with_result(self, menai):
        assert menai.evaluate_and_format(STRUCT_SET_SRC) == "(point 10 2)"


REFINED_RECEIVER_SRC = """
(let ((point (struct (x y)))
       (box (struct (item tag))))
  (let ((inner (struct-get (box (point 1 2) 9) 'item)))
    (if (struct-is-instance? inner point)
        (struct-get inner 'x)
        0)))
"""


class TestStructTypeThroughRefinement:
    """
    A receiver whose type is proven only by a struct-is-instance? refinement.

    `inner` is produced by a struct-get, so its definition-site fact is unknown.
    Its type is established only by the struct-is-instance? test on the branch
    that reads its field.  The rewrite must consult the block-local refined
    facts, not just the global per-value facts, for this access to resolve.
    """

    def test_struct_get_becomes_indexed_get(self):
        cfg = _build_cfg(REFINED_RECEIVER_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(REFINED_RECEIVER_SRC) == "1"


REFINED_SET_RECEIVER_SRC = """
(let ((point (struct (x y)))
       (box (struct (item tag))))
  (let ((inner (struct-get (box (point 1 2) 9) 'item)))
    (if (struct-is-instance? inner point)
        (struct-get (struct-with inner 'x 7) 'x)
        0)))
"""


class TestStructSetThroughRefinement:
    """
    A struct-with on a receiver whose type is proven only by a refinement.

    Mirrors TestStructTypeThroughRefinement for the update form: the receiver's
    type comes from the struct-is-instance? test, so the rewrite must read the
    block-local refined facts.
    """

    def test_struct_with_becomes_indexed_set(self):
        cfg = _build_cfg(REFINED_SET_RECEIVER_SRC)
        assert 'struct-indexed-set' in _ops(cfg)
        assert 'struct-with' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(REFINED_SET_RECEIVER_SRC) == "7"


FREE_VAR_STRUCT_TYPE_SRC = """
(let ((point (struct (x y)))
      (box (struct (item tag))))
  (let ((pick (lambda (inner) (if (struct-is-instance? inner point)
                                     (struct-get inner 'x)
                                     0))))
    (pick (struct-get (box (point 1 2) 9) 'item))))
"""


class TestStructTypeThroughFreeVariable:
    """
    A struct-is-instance? test whose struct type is a free variable.

    The struct type `point` is declared in an enclosing let, so inside `pick`
    it is a free variable rather than a constant.  The receiver `inner` comes
    from a struct-get, so its type is proven only by the struct-is-instance?
    test.  The rewrite must resolve the structtype argument through the value
    it captures, not only when it is a local constant.
    """

    def test_struct_get_becomes_indexed_get(self):
        cfg = _build_cfg(FREE_VAR_STRUCT_TYPE_SRC)
        assert 'struct-indexed-get' in _ops(cfg)
        assert 'struct-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(FREE_VAR_STRUCT_TYPE_SRC) == "1"


NESTED_DESTRUCTURE_SRC = """
(let ((point (struct (x y)))
       (box (struct (item tag))))
  (match (box (point 1 2) 9)
    ((: box inner tag) (match inner ((: point a b) (integer+ a b))))
    (_ 0)))
"""


class TestNestedDestructuring:
    """
    Nested struct destructuring resolves every field read.

    The desugarer lowers each destructured field to a name-based struct-get.
    The outer pattern's field comes from a constructor; the inner pattern's
    receiver is that extracted field, whose type is proven only by the inner
    struct-is-instance? test.  Every field read must resolve to the index form.
    """

    def test_all_field_reads_become_indexed_get(self):
        cfg = _build_cfg(NESTED_DESTRUCTURE_SRC)
        assert _ops(cfg).count('struct-indexed-get') == 3
        assert 'struct-get' not in _ops(cfg)

    def test_result(self, menai):
        assert menai.evaluate_and_format(NESTED_DESTRUCTURE_SRC) == "3"


class TestTypeFactJoin:
    """The type fact lattice join rules."""

    def test_bottom_is_identity(self):
        integer = TypeFact(kind='integer')
        assert join(BOTTOM, integer) == integer
        assert join(integer, BOTTOM) == integer

    def test_any_absorbs(self):
        integer = TypeFact(kind='integer')
        assert join(ANY, integer) == ANY
        assert join(integer, ANY) == ANY

    def test_same_kind_joins_to_that_kind(self):
        assert join(TypeFact(kind='integer'), TypeFact(kind='integer')) == TypeFact(kind='integer')

    def test_different_kinds_join_to_a_union(self):
        fact = join(TypeFact(kind='integer'), TypeFact(kind='list'))
        assert fact.is_union()
        assert {member.kind for member in fact.members} == {'integer', 'list'}

    def test_a_union_deduplicates_members_of_the_same_kind(self):
        fact = make_union([TypeFact(kind='integer'), TypeFact(kind='integer')])
        assert fact == TypeFact(kind='integer')

    def test_a_join_of_equal_facts_returns_that_fact(self):
        """
        Joining equal facts yields them unchanged, container component included.

        A join is idempotent, and the operands are equal but not identical: the
        one that comes back must not have been rebuilt, because rebuilding a
        container at the nesting bound would have replaced a described element
        with ANY.
        """
        left = _nested(3, TypeFact(kind='integer'))
        right = _nested(3, TypeFact(kind='integer'))
        assert left is not right
        assert join(left, right) is left
        assert join(TypeFact(kind='integer'), TypeFact(kind='integer')) == TypeFact(kind='integer')

    def test_a_union_flattens_nested_unions(self):
        inner = make_union([TypeFact(kind='integer'), TypeFact(kind='none')])
        fact = make_union([inner, TypeFact(kind='string')])
        assert fact.is_union()
        assert {member.kind for member in fact.members} == {'integer', 'none', 'string'}

    def test_a_union_beyond_the_arm_limit_is_any(self):
        fact = make_union([
            TypeFact(kind='integer'),
            TypeFact(kind='float'),
            TypeFact(kind='string'),
            TypeFact(kind='boolean'),
            TypeFact(kind='list'),
        ])
        assert fact == ANY

    def test_same_kind_containers_join_their_element_facts(self):
        left = TypeFact(kind='vector', container=ContainerFact(element=TypeFact(kind='integer')))
        right = TypeFact(kind='vector', container=ContainerFact(element=TypeFact(kind='none')))
        fact = join(left, right)
        assert fact.kind == 'vector'
        assert fact.element_fact().is_union()
        assert {member.kind for member in fact.element_fact().members} == {'integer', 'none'}

    def test_a_container_without_a_component_joins_to_no_component(self):
        known = TypeFact(kind='vector', container=ContainerFact(element=TypeFact(kind='integer')))
        unknown = TypeFact(kind='vector')
        assert join(known, unknown).container is None

    def test_a_true_edge_narrows_a_union(self):
        fact = make_union([TypeFact(kind='integer'), TypeFact(kind='none')])
        assert fact.with_kind('integer') == TypeFact(kind='integer')
        assert fact.with_kind('none') == TypeFact(kind='none')

    def test_a_false_edge_removes_the_tested_kind(self):
        fact = make_union([TypeFact(kind='integer'), TypeFact(kind='none')])
        assert fact.without_kind('none') == TypeFact(kind='integer')
        assert fact.without_kind('integer') == TypeFact(kind='none')

    def test_a_true_edge_narrows_any_to_the_tested_kind(self):
        assert ANY.with_kind('integer') == TypeFact(kind='integer')

    def test_a_union_that_would_hold_any_is_any(self):
        """ANY absorbs a union arm, so the union is ANY rather than a union."""
        assert make_union([ANY, TypeFact(kind='integer')]) == ANY
        assert make_union([TypeFact(kind='integer'), ANY]) == ANY
        assert make_union([make_union([ANY, TypeFact(kind='integer')])]) == ANY

    def test_a_constant_vector_records_its_element_fact(self):
        fact = fact_for_value(MenaiVector(elements=(MenaiInteger(1), MenaiInteger(2))))
        assert fact.kind == 'vector'
        assert fact.element_fact() == TypeFact(kind='integer')

    def test_a_constant_dict_records_its_entries(self):
        fact = fact_for_value(MenaiDict(((
            MenaiSymbol('k'),
            MenaiList(elements=(MenaiInteger(1),)),
        ),)))
        assert fact.kind == 'dict'
        assert fact.entry_fact(MenaiSymbol('k')).kind == 'list'

    def test_an_empty_constant_container_has_a_bottom_element_fact(self):
        fact = fact_for_value(MenaiVector())
        assert fact.element_fact() == BOTTOM

    def test_same_struct_type_joins_to_that_type(self):
        point = MenaiStructType('point', 1, ('x', 'y'))
        assert join(TypeFact(kind='struct', struct_type=point),
                    TypeFact(kind='struct', struct_type=point)) == TypeFact(kind='struct', struct_type=point)

    def test_different_struct_types_join_to_tagless_struct(self):
        point = MenaiStructType('point', 1, ('x', 'y'))
        vec = MenaiStructType('vec', 2, ('x', 'y'))
        assert join(TypeFact(kind='struct', struct_type=point),
                    TypeFact(kind='struct', struct_type=vec)) == TypeFact(kind='struct')

    def test_a_join_never_builds_a_union_holding_any(self):
        """
        A join never builds a union with an ANY member, at any nesting depth.

        ANY absorbs every fact, so a union holding it describes nothing that its
        other members name, and two unions that differ only in which ANY members
        they hold are each below the other.  A fixed point over such facts does
        not converge, so the join must produce ANY itself instead.
        """
        integer = TypeFact(kind='integer')
        text = TypeFact(kind='string')
        mixed = make_union([integer, text])
        for depth in range(_MAX_FACT_DEPTH + 2):
            for left, right in [
                (integer, text),
                (_nested(depth, integer), _nested(depth, text)),
                (_nested(depth, integer), _nested(depth + 1, text)),
                (_nested(depth, integer), integer),
                (_nested(depth, integer), TypeFact(kind='vector')),
                (_nested(depth, mixed), _nested(depth, integer)),
                (_nested(depth, integer), _nested(depth, mixed)),
                (_nested(depth, mixed), _nested(depth, make_union([text, integer]))),
            ]:
                assert not _holds_any_member(join(left, right))

    def test_a_union_merge_at_the_nesting_bound_is_any(self):
        """
        Merging two members of the same kind at the nesting bound yields ANY.

        The merged member cannot be described, so the union cannot be either;
        keeping ANY as the member would leave a fact that joins to nothing.
        """
        left = TypeFact(kind='string')
        right = TypeFact(kind='boolean')
        assert make_union([left, right, left, right], _MAX_FACT_DEPTH - 1) == ANY


MEMOISED_LITERAL_SRC = """
(let ((row (vector 1 2 3))
      (grid (vector (vector 1 2 3) (vector 4 5 6))))
  (integer+ (vector-nth row 0) (vector-nth (vector-nth grid 1) 2)))
"""


RECURSIVE_HELPER_SRC = """
(let ((fib (lambda (n)
             (if (integer<=? n 1)
                 n
                 (integer+ (fib (integer- n 1)) (fib (integer- n 2)))))))
  (fib 6))
"""


class TestConstantFactMemoisation:
    """A constant value's fact is walked once per module, however often it is read."""

    def test_one_walk_per_distinct_constant_value(self, monkeypatch):
        """
        The same literal reached from several functions is described once.

        Inlining copies a constant instruction into every function that reads
        it, and the analysis revisits a function as its inputs change, so
        without the cache the walk repeats once per copy per visit.
        """
        walked = []
        original = interproc.fact_for_value

        def record(value):
            walked.append(value)
            return original(value)

        monkeypatch.setattr(interproc, 'fact_for_value', record)
        _build_cfg(MEMOISED_LITERAL_SRC)

        assert walked, "the program's literals were never described"
        assert len(walked) == len({id(value) for value in walked})

    def test_the_same_value_is_described_once(self, monkeypatch):
        """A value already described is not walked again."""
        calls = []
        original = interproc.fact_for_value

        def record(value):
            calls.append(value)
            return original(value)

        monkeypatch.setattr(interproc, 'fact_for_value', record)
        analysis = MenaiCFGInterprocTypeAnalysis()
        value = MenaiVector(elements=(MenaiInteger(1), MenaiInteger(2)))

        assert analysis._constant_fact(value) == analysis._constant_fact(value)
        assert calls == [value]


class TestStepBudgetValve:
    """The step budget widens only the functions that are still changing."""

    def test_only_the_moving_function_is_saturated(self):
        """
        A function that has settled keeps its facts when another does not.

        Widening every function would erase the type information of a program
        because of one function it cannot analyse, which is what the valve cost
        before it was local.
        """
        analysis, infos, info_of = _analysis_state(RECURSIVE_HELPER_SRC)
        helper = next(info for info in infos if info.func.binding_name == 'fib')
        other = [info for info in infos if info is not helper]
        assert other

        assert analysis._saturate_moving(infos, info_of, {id(helper.func)}) == {id(helper.func)}
        assert helper.return_fact == ANY
        assert all(info.return_fact == BOTTOM for info in other)

    def test_the_whole_recursion_component_is_saturated(self):
        """
        A recursive function and the functions it recurses with are widened together.

        They feed each other's facts, so widening one alone would leave the
        other able to restore it.
        """
        analysis, infos, info_of = _analysis_state(RECURSIVE_HELPER_SRC)
        helper = next(info for info in infos if info.func.binding_name == 'fib')

        saturated = analysis._saturate_moving(infos, info_of, {id(helper.func)})

        component = {func_id for func_id in (id(info.func) for info in infos)
                     if analysis._scc_of[func_id] == analysis._scc_of[id(helper.func)]}
        assert saturated == component

    def test_an_exhausted_budget_still_compiles_and_runs(self, menai, monkeypatch):
        """
        Exhausting the budget only widens facts, so the program still runs.

        A widened fact emits a guard where a proof is missing; it never changes
        what the program computes.
        """
        monkeypatch.setattr(interproc, '_MAX_ANALYSIS_STEPS_PER_FUNCTION', 0)
        assert menai.evaluate_and_format(RECURSIVE_HELPER_SRC) == "8"


SHARED_CALLEE_SRC = """
(let ((leaf (lambda (n) (if (integer=? n 0) 0 (leaf (integer- n 1)))))
      (c1 (lambda (n) (if (integer=? n 0) (leaf n) (c1 (integer- n 1)))))
      (c2 (lambda (n) (if (integer=? n 0) (leaf n) (c2 (integer- n 1)))))
      (c3 (lambda (n) (if (integer=? n 0) (leaf n) (c3 (integer- n 1)))))
      (c4 (lambda (n) (if (integer=? n 0) (leaf n) (c4 (integer- n 1))))))
  (integer+ (c1 3) (integer+ (c2 3) (integer+ (c3 3) (c4 3)))))
"""


def _visit_order(source: str) -> list[tuple[str, int]]:
    """Compile a program and return the functions the analysis visited, in order."""
    visited: list[tuple[str, int]] = []
    original = MenaiCFGInterprocTypeAnalysis._intra_propagate_memoised

    def record(self, info, info_of):
        visited.append((info.func.binding_name, info.func.source_line))
        return original(self, info, info_of)

    MenaiCFGInterprocTypeAnalysis._intra_propagate_memoised = record
    try:
        MenaiCompiler().compile(source)
    finally:
        MenaiCFGInterprocTypeAnalysis._intra_propagate_memoised = original

    return visited


class TestDeterministicWorklistOrder:
    """
    The analysis visits functions in an order the program defines.

    Functions are identified internally by `id()`, so a worklist built from a
    set of them runs in the order the allocator handed out addresses.  While the
    analysis converges that is invisible, but where the step budget runs out it
    decides which functions are still changing and are therefore widened to ANY,
    and so which guards the program is compiled with.  The same source would then
    compile to different bytecode in different processes.

    `SHARED_CALLEE_SRC` has four callers of one function, so the four are queued
    together when its return fact moves, and an address-ordered worklist puts
    them in a different order on every compilation.
    """

    def test_repeated_compilation_visits_the_functions_in_the_same_order(self):
        """Two compilations of one program visit its functions in the same order."""
        first = _visit_order(SHARED_CALLEE_SRC)
        second = _visit_order(SHARED_CALLEE_SRC)

        assert first == second

    def test_repeated_compilation_emits_identical_code(self):
        """Two compilations of one program emit the same bytecode."""
        menai = Menai()
        first = menai.compile(SHARED_CALLEE_SRC)
        for _ in range(20):
            again = menai.compile(SHARED_CALLEE_SRC)
            assert again.instructions == first.instructions
            assert again.constants == first.constants
            assert again.code_objects == first.code_objects


SHADOWED_DICT_SRC = """
(let ((p (struct (x y)))
      (q (struct (y x)))
      (f (lambda (n) (p 10 20)))
      (g (lambda (n) (q 30 40))))
  (let ((build (lambda (suffix n)
                    (if (integer<=? n 0)
                        (let ((d (dict (string-concat "k" suffix) f "k" g)))
                          (struct-get ((dict-get d "k") 0) 'x))
                        (build suffix (integer- n 1))))))
    (build "" 1)))
"""


class TestDictGetShadowedKey:
    """
    A dict-get whose constant key shadows an earlier computed key.

    The dict is last-wins, so the later constant "k" determines the result,
    not the earlier computed key.  The field read produces the value from the
    second function's struct.
    """

    def test_result_is_from_last_pair(self, menai):
        assert menai.evaluate_and_format(SHADOWED_DICT_SRC) == "40"


def _guard_count(cfg) -> int:
    """Count guard instructions across all functions in the module."""
    n = 0
    for func in collect_functions(cfg):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGGuardInstr):
                    n += 1

    return n


PROVABLE_PARAM_SRC = """
(let ((add (lambda (a b n)
                (if (integer<=? n 0)
                    (integer+ a b)
                    (add a b (integer- n 1))))))
  (add 1 2 3))
"""


UNPROVABLE_PARAM_SRC = """
(let ((add (lambda (a b n)
                (if (integer<=? n 0)
                    (integer+ a b)
                    (add a b (integer- n 1)))))
         (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
         (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1))))))
  (add (flip 0) (flip 0) (flip 0)))
"""


class TestGuardElimination:
    """
    Guards are eliminated for parameters whose types the interprocedural
    analysis proves.
    """

    def test_provable_param_guards_eliminated(self):
        """Every call site passes an integer, so no integer guards are needed."""
        cfg = _build_cfg(PROVABLE_PARAM_SRC)
        assert _guard_count(cfg) == 0

    def test_unprovable_param_guards_inserted(self):
        """Ambiguous call-site types leave the parameters unprovable, so guards remain."""
        cfg = _build_cfg(UNPROVABLE_PARAM_SRC)
        assert _guard_count(cfg) > 0

    def test_provable_param_result_correct(self, menai):
        assert menai.evaluate_and_format(PROVABLE_PARAM_SRC) == "3"

    def test_unprovable_param_result_correct(self, menai):
        assert menai.evaluate_and_format(UNPROVABLE_PARAM_SRC) == "0"


SELF_RECURSIVE_NO_CALLER_SRC = """
(let ((walk (lambda (lst)
                 (if (list-null? lst)
                     (list)
                     (walk (list-rest lst))))))
  (list walk))
"""


MUTUAL_RECURSIVE_NO_CALLER_SRC = """
(let ((ping (lambda (lst)
                 (if (list-null? lst) (list) (pong (list-rest lst)))))
         (pong (lambda (lst)
                 (if (list-null? lst) (list) (ping (list-rest lst))))))
  (list ping pong))
"""


SELF_RECURSIVE_CONSTANT_BACK_EDGE_SRC = """
(let ((f (lambda (x)
              (if (list-null? x) x (f (list 1))))))
  (list f))
"""


class TestRecursiveParameterNotProvenFromCycle:
    """
    A parameter reached only by calls inside a recursion cycle is not proven
    from those calls.

    The arguments of a call inside a cycle are computed from the parameters
    the call is used to infer, so they describe a later iteration rather than
    the first invocation.  With no call site outside the cycle the first
    invocation's argument is unconstrained and the guard must be retained.
    """

    def test_self_recursive_no_caller_keeps_guard(self):
        cfg = _build_cfg(SELF_RECURSIVE_NO_CALLER_SRC)
        assert _guard_count(cfg) > 0

    def test_mutual_recursive_no_caller_keeps_guard(self):
        cfg = _build_cfg(MUTUAL_RECURSIVE_NO_CALLER_SRC)
        assert _guard_count(cfg) > 0

    def test_self_recursive_constant_back_edge_keeps_guard(self):
        cfg = _build_cfg(SELF_RECURSIVE_CONSTANT_BACK_EDGE_SRC)
        assert _guard_count(cfg) > 0

    def test_self_recursive_no_caller_rejects_non_list(self, menai):
        with pytest.raises(MenaiError):
            menai.evaluate(SELF_RECURSIVE_NO_CALLER_SRC.replace("(list walk)", '(walk "abc")'))

    def test_self_recursive_no_caller_accepts_list(self, menai):
        assert menai.evaluate_and_format(SELF_RECURSIVE_NO_CALLER_SRC.replace("(list walk)", "(walk (list 1 2 3))")) == "()"


GROUNDED_RECURSIVE_SRC = """
(let ((walk (lambda (lst)
                 (if (list-null? lst)
                     (list)
                     (walk (list-rest lst))))))
  (walk (list 1 2 3)))
"""


DEGRADED_RECURSIVE_SRC = """
(let ((result-type (struct (value)))
         (make-result (lambda (v) (result-type v)))
         (search-loop
          (lambda (bound)
            (if (integer>? bound 100)
                (list 1)
                (search-loop (struct-get (make-result (integer+ bound 1)) 'value))))))
  (search-loop 0))
"""


class TestRecursiveParameterGrounding:
    """
    An external call site grounds a parameter; a cycle call site can then
    degrade it but cannot ground it.
    """

    def test_grounded_parameter_guard_eliminated(self):
        cfg = _build_cfg(GROUNDED_RECURSIVE_SRC)
        assert _guard_count(cfg) == 0

    def test_grounded_parameter_result_correct(self, menai):
        assert menai.evaluate_and_format(GROUNDED_RECURSIVE_SRC) == "()"

    def test_cycle_degrading_grounded_parameter_keeps_guard(self):
        cfg = _build_cfg(DEGRADED_RECURSIVE_SRC)
        assert _guard_count(cfg) > 0

    def test_cycle_degrading_grounded_parameter_result_correct(self, menai):
        assert menai.evaluate_and_format(DEGRADED_RECURSIVE_SRC) == "(1)"


def _runtime_int(value: int) -> str:
    """
    Return Menai source for an integer the compiler cannot decide at compile time.

    A literal discriminator lets an inlined recursion unroll and the whole call fold
    to a constant, which removes the functions and the field reads under test.  A
    struct field read is not constant-folded when the struct is constructed locally,
    and its type is not tracked, so the value stays opaque.
    """
    return f'(let ((k (integer->string (bytes-length (string->bytes "ab"))))) (dict-get (dict-with (dict) k {value}) k))'


AMBIGUOUS_INNER_PARAM_SRC = f"""
(let
  ((Point (struct (x y)))
   (Other (struct (y x)))
   (a
    (lambda (p n)
      (if (integer=? n 0)
          (struct-get p 'x)
          (b p (integer- n 1)))))
   (b
    (lambda (p n)
      (if (integer=? n 0)
          (struct-get p 'x)
          (if (integer=? n 1)
              (c (Other 777 888) 5)
              (c p 0)))))
   (c
    (lambda (p n)
      (if (integer=? n 0)
          (struct-get p 'x)
          (b p 0)))))
  (a (Point 1 2) {_runtime_int(2)}))
"""


class TestAmbiguousInnerParameter:
    """
    A parameter fed two different struct types by two functions inside the
    same recursion component is ambiguous, so its field access stays
    symbol-based.

    `b` is called with a Point from `a` and with an Other from `c`.  Both
    functions are in the same recursion component, so neither call site is
    external.  The receiver's struct type is not proven and the field read
    must not be resolved to a constant index.

    `a` is called only from outside the component, with a Point, so its own
    field read is resolved; only `b` and `c` are ambiguous.

    `a` is inlined into the module, so its resolved field read is found in the
    module function rather than in a function named `a`.  The names reported are
    therefore the functions the reads ended up in: the module for `a`, and none
    for `b` and `c`.
    """

    def test_ambiguous_inner_parameters_stay_symbol_based(self):
        cfg = _build_cfg(AMBIGUOUS_INNER_PARAM_SRC)
        # Exactly one field read is resolved, and it is the one from `a`; the
        # reads in `b` and `c` stay symbol-based.
        assert _indexed_get_count(cfg) == 1
        assert _indexed_get_functions(cfg) == {None}

    def test_ambiguous_inner_parameter_result_correct(self, menai):
        assert menai.evaluate_and_format(AMBIGUOUS_INNER_PARAM_SRC) == "888"


def _non_entry_guard_count(cfg) -> int:
    """Count guard instructions in blocks other than a function's entry block."""
    n = 0
    for func in collect_functions(cfg):
        for block in func.blocks[1:]:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGGuardInstr):
                    n += 1

    return n


LOOP_CARRIED_FACT_SRC = """
(let ((outer (lambda (limit)
                  (let ((search (lambda (lo hi)
                                     (if (integer<=? (integer- hi lo) 1)
                                         lo
                                         (let ((mid (integer+ lo (integer/ (integer- hi lo) 2))))
                                           (if (integer=? mid lo)
                                               (search mid hi)
                                               (search lo mid)))))))
                    (search 0 limit)))))
  (outer 8))
"""


class TestLoopCarriedValueFact:
    """
    A loop-carried value whose only proven-typed definition is in a block that
    dominates the back-edge predecessor, rather than in the predecessor itself,
    still receives its proven type.

    `search`'s `hi` parameter is fed `mid`, which is computed in the loop body
    before the branch.  The two self-loop back-edge blocks contain no
    instructions of their own, so `hi`'s incoming value is defined in a block
    that dominates the back-edge block rather than in the back-edge block.  The
    join must still see `mid`'s integer fact, so no runtime guard is needed for
    `hi` inside the loop.

    `outer` is called with an integer, so its `limit` parameter is proven and
    the fact reaches `search`'s `hi` through the call.  No guard is needed
    anywhere in the loop.
    """

    def test_loop_carried_value_has_no_guard(self):
        cfg = _build_cfg(LOOP_CARRIED_FACT_SRC)
        assert _non_entry_guard_count(cfg) == 0

    def test_loop_carried_value_result_correct(self, menai):
        assert menai.evaluate_and_format(LOOP_CARRIED_FACT_SRC) == "0"


ESCAPE_VIA_CONTAINER_SRC = """
(let ((point (struct (x y)))
         (get-x (lambda (p)
                  (let ((a (struct-get p 'x))
                        (b (struct-get p 'x))
                        (c (struct-get p 'x))
                        (d (struct-get p 'x))
                        (e (struct-get p 'x))
                        (f (struct-get p 'x))
                        (g (struct-get p 'x))
                        (h (struct-get p 'x)))
                    (integer+ a b c d e f g h)))))
  (let ((direct (get-x (point 1 2)))
         (boxed (list get-x))
         (fetched ((list-first boxed) "hello")))
    (list direct fetched)))
"""


ESCAPE_VIA_CAPTURE_SRC = """
(let ((point (struct (x y)))
         (get-x (lambda (p)
                  (let ((a (struct-get p 'x))
                        (b (struct-get p 'x))
                        (c (struct-get p 'x))
                        (d (struct-get p 'x))
                        (e (struct-get p 'x))
                        (f (struct-get p 'x))
                        (g (struct-get p 'x))
                        (h (struct-get p 'x)))
                    (integer+ a b c d e f g h))))
         (wrapper (lambda (v) (get-x v))))
  (let ((direct (get-x (point 1 2))))
    wrapper))
"""

# A function stored into a vector with vector-with and fetched back out with
# vector-nth.  Every builtin that moves a value into or out of a container must
# be covered, not only the list ones.
ESCAPE_VIA_VECTOR_SRC = """
(let ((point (struct (x y)))
         (get-x (lambda (p)
                  (let ((a (struct-get p 'x))
                        (b (struct-get p 'x))
                        (c (struct-get p 'x))
                        (d (struct-get p 'x))
                        (e (struct-get p 'x))
                        (f (struct-get p 'x))
                        (g (struct-get p 'x))
                        (h (struct-get p 'x)))
                    (integer+ a b c d e f g h)))))
  (let ((direct (get-x (point 1 2)))
         (boxed (vector-with (vector #f) 0 get-x))
         (fetched ((vector-nth boxed 0) "hello")))
    (list direct fetched)))
"""

# A function returned to the host.  The host may call it with a value of any
# type, so its parameter must not be proven even though its only in-program
# call site passes a Point.  The direct call's result feeds the returned value
# so the call site survives dead-binding elimination.
ESCAPE_VIA_RETURN_SRC = """
(let ((point (struct (x y)))
         (get-x (lambda (p)
                  (let ((a (struct-get p 'x))
                        (b (struct-get p 'x))
                        (c (struct-get p 'x))
                        (d (struct-get p 'x))
                        (e (struct-get p 'x))
                        (f (struct-get p 'x))
                        (g (struct-get p 'x))
                        (h (struct-get p 'x)))
                    (integer+ a b c d e f g h)))))
  (let ((direct (get-x (point 1 2))))
    (if (integer=? direct 8)
        get-x
        (list direct))))
"""


class TestEscapingFunction:
    """
    A function that can be called from a call site the analysis cannot resolve
    must not have its parameter type proven.

    A function value stored in a container and fetched back out, or captured by
    a closure that escapes, may be invoked with a value of any type.  The
    analysis cannot see that call site, so the parameter must be left
    unconstrained: the field access stays symbol-based and its guard is kept.
    Proving the type from the visible call sites alone would rewrite the access
    to an index and omit the guard, so a call with a value of another type would
    read a non-struct as a struct.
    """

    def test_container_fetched_function_stays_symbol_based(self):
        """
        The escaping copy of the function keeps its symbol-based read.

        The escaping function is fetched from a list and called with a string, which
        the analysis cannot see, so its own copy must not be rewritten to an index.
        The direct call site in the module inlines the function with a known Point
        and is a separate copy, so it may resolve.
        """
        cfg = _build_cfg(ESCAPE_VIA_CONTAINER_SRC)
        assert "struct-get" in _nested_ops(cfg, cfg)
        assert "struct-indexed-get" not in _nested_ops(cfg, cfg)

    def test_container_fetched_function_type_error_not_miscompile(self, menai):
        with pytest.raises(MenaiError, match="type mismatch"):
            menai.evaluate_and_format(ESCAPE_VIA_CONTAINER_SRC)

    def test_captured_escaping_function_stays_symbol_based(self):
        cfg = _build_cfg(ESCAPE_VIA_CAPTURE_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_vector_stored_function_stays_symbol_based(self):
        """The copy stored in a vector keeps its symbol-based read."""
        cfg = _build_cfg(ESCAPE_VIA_VECTOR_SRC)
        assert "struct-get" in _nested_ops(cfg, cfg)
        assert "struct-indexed-get" not in _nested_ops(cfg, cfg)

    def test_returned_function_stays_symbol_based(self):
        """The copy returned to the host keeps its symbol-based read."""
        cfg = _build_cfg(ESCAPE_VIA_RETURN_SRC)
        assert "struct-get" in _nested_ops(cfg, cfg)
        assert "struct-indexed-get" not in _nested_ops(cfg, cfg)

    def test_non_escaping_function_is_still_rewritten(self):
        cfg = _build_cfg(MONOMORPHIC_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)


def _none_predicate_count(cfg) -> int:
    """Count none? builtin instructions across all functions in the module."""
    n = 0
    for func in collect_functions(cfg):
        n += _none_predicate_count_in(func)

    return n


def _none_predicate_count_in(func) -> int:
    """Count none? builtin instructions in one function."""
    n = 0
    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGBuiltinInstr) and instr.op == 'none?':
                n += 1

    return n


RETURN_THROUGH_FUNCTION_PARAM_SRC = """
(let
  ((walk
    (lambda (i k)
      (if (integer>? i 3)
          #none
          (if (integer=? i 2)
              (k i)
              (walk (integer+ i 1) k)))))

   (scan
    (lambda (i)
      (if (integer>? i 5)
          #none
          (let ((end (walk i (lambda (v) v))))
            (if (none? end)
                (scan (integer+ i 1))
                (list i end)))))))

  (scan 0))
"""


class TestReturnThroughFunctionParameter:
    """
    A function whose return flows through a function-valued parameter it cannot
    resolve may return a value of any type, so its return fact must not be
    narrowed to the types of its other return paths.

    The analysis cannot resolve a call through a function-valued parameter, so
    such a call's result is ANY.  Treating it as BOTTOM instead would drop it
    from the return-fact join, leaving only the function's literal returns and
    reporting a return type that is more precise than reality.
    """

    def test_none_predicate_retained(self):
        cfg = _build_cfg(RETURN_THROUGH_FUNCTION_PARAM_SRC)
        assert _none_predicate_count(cfg) > 0

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(RETURN_THROUGH_FUNCTION_PARAM_SRC) == "(0 2)"


HIGHER_ORDER_CALLEE_SRC = """
(let ((point (struct (x y)))
      (make (lambda (n) (point 1 2)))
      (apply-fn (lambda (f p n)
                  (if (integer<=? n 0)
                      (f p)
                      (apply-fn f p (integer- n 1)))))
      (read-x (lambda (v) (struct-get v 'x))))
  (read-x (apply-fn make (point 7 8) 2)))
"""


class TestHigherOrderCalleeResolves:
    """
    A call through a function-valued parameter resolves to the functions that
    reach it.

    `apply-fn` is recursive, so it is not inlined, and its callee `f` is a
    parameter.  The only function passed into that parameter is `make`, whose
    return fact is a `point`.  Resolving `(f p)` to `make` lets the call result
    carry the `point` type, so the field read on it is rewritten to the index
    form.
    """

    def test_field_access_becomes_indexed(self):
        cfg = _build_cfg(HIGHER_ORDER_CALLEE_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_CALLEE_SRC) == "1"


HIGHER_ORDER_TURN_APPLY_SRC = """
(let ((cube-repr (struct (U D F B L R)))
      (move-U (lambda (cube) (cube-repr 1 2 3 4 5 6)))
      (move-R (lambda (cube) (cube-repr 6 5 4 3 2 1)))
      (turn-apply (lambda (rotate-cw cube n)
                    (if (integer<=? n 0)
                        (rotate-cw cube)
                        (turn-apply rotate-cw (rotate-cw cube) (integer- n 1)))))
      (read-u (lambda (cube) (struct-get cube 'U))))
  (read-u (turn-apply move-U (cube-repr 0 0 0 0 0 0) 2)))
"""


class TestHigherOrderDispatchThroughParameter:
    """
    A dispatch helper that applies a function-valued parameter resolves.

    This mirrors the shape of a cube solver's `turn-apply`: the helper calls
    `rotate-cw`, a function-valued parameter, and every function passed into it
    returns the same struct type.  Resolving the parameter lets the helper's
    return type be proven, so a field read on its result is rewritten.
    """

    def test_field_access_becomes_indexed(self):
        cfg = _build_cfg(HIGHER_ORDER_TURN_APPLY_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_TURN_APPLY_SRC) == "1"


HIGHER_ORDER_TWO_TYPES_SRC = """
(let ((point (struct (x y)))
      (other (struct (x y)))
      (make-point (lambda (n) (point 1 2)))
      (make-other (lambda (n) (other 3 4)))
      (apply-fn (lambda (f n)
                  (if (integer<=? n 0)
                      (f n)
                      (apply-fn f (integer- n 1)))))
      (driver (lambda (flag)
                (struct-get (apply-fn (if (boolean? flag) make-point make-other) 1) 'x))))
  (driver #t))
"""


class TestHigherOrderParameterTwoTypes:
    """
    A function-valued parameter fed two functions returning different struct
    types loses the type identity.

    `apply-fn`'s `f` parameter may denote either `make-point` or `make-other`,
    which return different struct types, so a call through it returns a value
    whose struct type identity is not proven.  The field read must stay
    symbol-based.
    """

    def test_field_access_stays_symbol_based(self):
        cfg = _build_cfg(HIGHER_ORDER_TWO_TYPES_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_TWO_TYPES_SRC) == "1"


HIGHER_ORDER_SAME_TYPE_SRC = """
(let ((point (struct (x y)))
      (make-a (lambda (n) (point 1 2)))
      (make-b (lambda (n) (point 3 4)))
      (apply-fn (lambda (f n)
                  (if (integer<=? n 0)
                      (f n)
                      (apply-fn f (integer- n 1)))))
      (driver (lambda (flag)
                (struct-get (apply-fn (if (boolean? flag) make-a make-b) 1) 'x))))
  (driver #t))
"""


class TestHigherOrderParameterTwoFunctionsSameType:
    """
    A function-valued parameter fed two functions returning the same struct type
    keeps the type identity.

    `make-a` and `make-b` both return a `point`, so joining them preserves the
    struct type identity.  The field read on the call result is rewritten.
    """

    def test_field_access_becomes_indexed(self):
        cfg = _build_cfg(HIGHER_ORDER_SAME_TYPE_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_SAME_TYPE_SRC) == "1"


HIGHER_ORDER_ESCAPING_FN_SRC = """
(let ((point (struct (x y)))
      (make (lambda (n) (point 1 2)))
      (apply-fn (lambda (f p n)
                  (if (integer<=? n 0)
                      (f p)
                      (apply-fn f p (integer- n 1)))))
      (driver (lambda ()
                (let ((direct (struct-get (apply-fn make (point 1 2) 1) 'x)))
                  (list direct apply-fn)))))
  (driver))
"""


class TestHigherOrderParameterOfEscapingFunction:
    """
    A function-valued parameter of an escaping function is not resolved.

    `apply-fn` escapes (it is returned to the host), so the host may call it with
    a function the analysis cannot name.  Its `f` parameter may therefore denote
    a function outside the known subset, so a call through it returns a value of
    any type.  The analysis must not resolve `f` to `make` alone.
    """

    def test_field_access_stays_symbol_based(self):
        cfg = _build_cfg(HIGHER_ORDER_ESCAPING_FN_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_ESCAPING_FN_SRC) == "(1 <apply-fn (f, p, n)>)"


HIGHER_ORDER_APPLY_ESCAPE_SRC = """
(let ((point (struct (x y)))
      (make (lambda (n) (point 1 2)))
      (read-x (lambda (v) (struct-get v 'x))))
  (apply (lambda (g) (read-x (g 1))) (list make)))
"""


class TestHigherOrderParameterPassedToApply:
    """
    A function value passed to an unresolved `apply` escapes.

    `make` is passed to `apply`, whose callee the analysis cannot resolve, so
    `make` may be invoked with a value of any type.  Its parameter must not be
    proven and its field access (were it to read one) stays symbol-based.  Here
    `read-x` receives `(g 1)` where `g` is unknown, so its field read is
    symbol-based.
    """

    def test_field_access_stays_symbol_based(self):
        cfg = _build_cfg(HIGHER_ORDER_APPLY_ESCAPE_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_APPLY_ESCAPE_SRC) == "1"


HIGHER_ORDER_MUTUAL_RECURSION_SRC = """
(let ((point (struct (x y)))
      (make (lambda (n) (point 5 6)))
      (ping (lambda (f p n)
              (if (integer<=? n 0)
                  (f p)
                  (pong f p (integer- n 1)))))
      (pong (lambda (f p n)
              (if (integer<=? n 0)
                  (f p)
                  (ping f p (integer- n 1)))))
      (read-x (lambda (v) (struct-get v 'x))))
  (read-x (ping make (point 5 6) 3)))
"""


class TestHigherOrderMutualRecursion:
    """
    A function-valued parameter passed through a mutual recursion cycle resolves.

    `ping` and `pong` share a recursion component and both forward `f` to each
    other.  `f` is fed `make` from outside the component and forwarded unchanged
    inside it, so it resolves to `make`, whose return is a `point`.  The field
    read on the call result resolves.
    """

    def test_field_access_becomes_indexed(self):
        cfg = _build_cfg(HIGHER_ORDER_MUTUAL_RECURSION_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(HIGHER_ORDER_MUTUAL_RECURSION_SRC) == "5"


HIGHER_ORDER_WRONG_TYPE_SRC = """
(let ((point (struct (x y)))
      (make (lambda (n) (point 1 2)))
      (apply-fn (lambda (f n) (f n)))
      (driver (lambda (g v)
                (struct-get (apply-fn (if v make g) 1) 'x))))
  (apply driver (list 42 #f)))
"""


class TestHigherOrderUnknownCalleeRaises:
    """
    A call through a function-valued parameter that may hold a non-function
    raises a type error rather than miscompiling.

    `driver` is invoked through `apply`, so its `g` parameter is unknown.  `f`
    receives `(if v make g)`: a known function joined with an unnamed value.
    The unknown flag must propagate through the phi, so a call through `f`
    returns a value of any type and the field read stays symbol-based.  Calling
    with a non-function raises.
    """

    def test_field_access_stays_symbol_based(self):
        cfg = _build_cfg(HIGHER_ORDER_WRONG_TYPE_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_non_function_callee_raises(self, menai):
        with pytest.raises(MenaiError, match="cannot call non-function"):
            menai.evaluate_and_format(HIGHER_ORDER_WRONG_TYPE_SRC)


APPLY_RETURN_TAIL_SRC = """
(let ((point (struct (x y)))
      (make (lambda (a b) (point a b)))
      (make-via-apply (lambda (args) (apply make args)))
      (read-x (lambda (v) (struct-get v 'x))))
  (read-x (make-via-apply (list 1 2))))
"""

APPLY_RETURN_NONTAIL_SRC = """
(let ((point (struct (x y)))
      (make (lambda (a b) (point a b)))
      (x-via-apply (lambda (args) (struct-get (apply make args) 'x))))
  (x-via-apply (list 1 2)))
"""

APPLY_RETURN_UNKNOWN_SRC = """
(let ((point (struct (x y)))
      (make (lambda (a b) (point a b))))
  (apply (lambda (f) (struct-get (apply f (list 1 2)) 'x)) (list make)))
"""


class TestApplyReturnFact:
    """
    An apply's result carries the return fact of the functions it may call.

    A function whose only exit is a tail apply must not be reported as
    returning no value: the apply's result is whatever the callee returns, so
    the fact follows the callee.  The same holds for an apply in non-tail
    position.  Where the callee cannot be named, the result is of any type and a
    field read on it stays symbol-based.
    """

    def test_tail_apply_result_type_proven(self):
        """
        `make-via-apply` returns only through a tail apply of `make`, whose
        return is a `point`, so the field read on the call result resolves.
        """
        cfg = _build_cfg(APPLY_RETURN_TAIL_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_tail_apply_result_correct(self, menai):
        assert menai.evaluate_and_format(APPLY_RETURN_TAIL_SRC) == "1"

    def test_non_tail_apply_result_type_proven(self):
        """
        An apply in non-tail position also carries its callee's return type, so
        the field read on the apply result resolves.
        """
        cfg = _build_cfg(APPLY_RETURN_NONTAIL_SRC)
        assert "struct-indexed-get" in _ops(cfg)
        assert "struct-get" not in _ops(cfg)

    def test_non_tail_apply_result_correct(self, menai):
        assert menai.evaluate_and_format(APPLY_RETURN_NONTAIL_SRC) == "1"

    def test_unknown_callee_apply_result_not_proven(self):
        """
        The applied function arrives as an argument of an apply, which cannot
        ground a parameter, so the analysis cannot name it and the result may be
        of any type.  The field read stays symbol-based, and the program still
        reads the right field.
        """
        cfg = _build_cfg(APPLY_RETURN_UNKNOWN_SRC)
        assert "struct-get" in _ops(cfg)
        assert "struct-indexed-get" not in _ops(cfg)

    def test_unknown_callee_apply_result_correct(self, menai):
        assert menai.evaluate_and_format(APPLY_RETURN_UNKNOWN_SRC) == "1"


RETRY_SELF_CALL_CONTINUATION_SRC = """
(let ((retry
       (lambda (k pos end)
         (if (integer<? end pos)
             #none
             (let ((r (k end)))
               (if (none? r)
                   (retry k pos (integer- end 1))
                   r)))))

      (walk
       (lambda (pos k)
         (if (integer>=? pos 3)
             (retry k 0 3)
             (walk (integer+ pos 1)
                   (lambda (r) (if (integer>=? r 3) #none (k r)))))))

      (keep (lambda (v) (list v)))

      (start (lambda (g) (walk 0 g))))

  (start keep))
"""


class TestContinuationPassedBySelfCall:
    """
    A closure handed to a function's own parameter by a direct self tail call is
    a function that reaches that parameter.

    `walk` passes a continuation to itself and finally gives the last one to
    `retry`, which asks it for an extent and retries with a shorter one when the
    answer is #none.  The continuation the last `walk` step builds returns #none
    for the longest extent and a list for a shorter one, so the retry is what
    makes `start` succeed.

    If the self call's arguments do not reach `walk`'s parameter, the parameter
    is resolved to the closures passed from outside `walk` alone, and the only
    one there returns a list.  The call through it is then reported as returning
    a list, `(none? r)` folds to #f, and the retry branch is deleted: `start`
    returns the continuation's first answer, #none, instead of the match.
    """

    def test_retry_branch_retained(self):
        cfg = _build_cfg(RETRY_SELF_CALL_CONTINUATION_SRC)
        retry = [f for f in collect_functions(cfg) if f.binding_name == "retry"]
        assert retry, "retry was not compiled as a function"
        assert _none_predicate_count_in(retry[0]) > 0

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(RETRY_SELF_CALL_CONTINUATION_SRC) == "(2)"


RETRY_THROUGH_PARAMETER_SRC = """
(let ((retry
       (lambda (k pos end)
         (if (integer<? end pos)
             #none
             (let ((r (k end)))
               (if (none? r)
                   (retry k pos (integer- end 1))
                   r)))))

      (walk
       (lambda (pos k)
         (if (integer>=? pos 3)
             (retry k 0 3)
             (walk (integer+ pos 1) k))))

      (keep (lambda (v) (list v)))

      (box (struct (fn)))

      (cell (box (lambda (v) (if (integer>=? v 3) #none (list v)))))

      (start (lambda (g) (walk 0 g))))

  (list (start keep) (start (struct-get cell 'fn))))
"""


class TestUnknownCalleeFlowsThroughParameters:
    """
    A parameter that may receive a function the analysis cannot name keeps that
    flag when it is passed on to another function's parameter.

    `start` hands its parameter to `walk`, which hands it to `retry`; `retry`
    calls it and retries with a shorter extent when the answer is #none.  One of
    the two values `start` receives is fetched out of a struct field, which the
    analysis cannot name, and that one returns #none for the longest extent.

    The flag set on `walk`'s parameter by the unnamed argument must therefore
    reach `retry`'s parameter, two call hops away.  If it stops at the parameter
    it was set on, `retry`'s call is resolved to the only known callee -- a
    function returning a list -- so `(none? r)` folds to #f, the retry branch is
    deleted, and the second call returns #none instead of the match.
    """

    def test_retry_branch_retained(self):
        cfg = _build_cfg(RETRY_THROUGH_PARAMETER_SRC)
        retry = [f for f in collect_functions(cfg) if f.binding_name == "retry"]
        assert retry, "retry was not compiled as a function"
        assert _none_predicate_count_in(retry[0]) > 0

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(RETRY_THROUGH_PARAMETER_SRC) == "((3) (2))"


NESTED_CAPTURE_SRC = """
(let ((read-bits
       (lambda (b p n)
         (let ((start-byte (integer/ p 8))
               (start-bit (integer% p 8))
               (nbytes (integer/ (integer+ (integer+ start-bit n) 7) 8)))
           (let ((chunk
                  (lambda (k acc)
                    (if (integer>=? k nbytes)
                        acc
                        (chunk
                         (integer+ k 1)
                         (integer-bit-or
                          acc
                          (integer-bit-shift-left
                           (bytes-nth b (integer+ start-byte k))
                           (integer* 8 k))))))))
             (list
              (integer-bit-and
               (integer-bit-shift-right (chunk 0 0) start-bit)
               (integer- (integer-bit-shift-left 1 n) 1))
              (integer+ p n)))))))
  (list (read-bits (string-hex->bytes "6162") 0 8)
        (read-bits (string-hex->bytes "6162") 0 3)))
"""


class TestMemoDependsOnParentFactContents:
    """
    A nested function's facts follow the facts its parent reports, and its
    guards follow those facts.

    The analysis memoises each function's per-value facts and recomputes them
    only when the function's inputs changed.  One of those inputs is the
    parent's per-value facts, which the nested function reads for the values it
    captures.  If the memo compares the *identity* of the object holding those
    facts rather than their contents, it can see "unchanged" after the parent
    has reported something different, and the nested function keeps facts -- and
    so guards -- derived from the parent's earlier state.  Compiling a program
    twice in one process must therefore produce the same code: the second
    compilation has no relation to what the first left in the allocator.
    """

    def test_repeated_compilation_emits_identical_code(self):
        """
        A program that captures a value into a nested recursive helper compiles
        to the same bytecode on every compilation in one process.
        """
        menai = Menai()
        first = menai.compile(NESTED_CAPTURE_SRC)
        for _ in range(20):
            again = menai.compile(NESTED_CAPTURE_SRC)
            assert again.instructions == first.instructions
            assert again.constants == first.constants
            assert again.code_objects == first.code_objects

    def test_captured_bytes_guard_eliminated(self):
        """
        Every call site passes bytes for `b`, so the nested helper needs no
        guard on the value it captured.
        """
        cfg = _build_cfg(NESTED_CAPTURE_SRC)
        assert _guard_count(cfg) == 0

    def test_result_correct(self, menai):
        assert menai.evaluate_and_format(NESTED_CAPTURE_SRC) == "((97 8) (1 3))"


def _analysis_infos(cfg):
    """
    Build the analysis state for every function in a compiled CFG.

    The parent of each function is the one whose make_closure created it, which
    is what the analysis itself derives, so a nested function's info carries a
    real parent to read free-var facts from.
    """
    parent_of = _parent_map(cfg)
    info_of: dict[int, _FunctionInfo] = {}
    for func in collect_functions(cfg):
        parent_entry = parent_of.get(id(func))
        info_of[id(func)] = _FunctionInfo(
            func,
            parent=info_of.get(id(parent_entry[0])) if parent_entry is not None else None,
            parent_closure=parent_entry[1] if parent_entry is not None else None,
        )

    return info_of


class TestInputSignatureIsContentBased:
    """
    The memo's notion of "the parent's facts changed" is their contents.

    The memo for a function's per-value facts is keyed on a signature of its
    inputs, one of which is the parent's per-value facts: a nested function reads
    them for the values it captures.  The dict holding those facts is allocated
    afresh on every recomputation, so its identity is not a usable proxy for its
    contents -- the allocator hands a freed dict's address to the next one, and a
    changed dict then looks unchanged.  A function that kept facts derived from
    the parent's earlier state reports the wrong type for a captured value, which
    is a guard either inserted where none is needed or omitted where one is.
    """

    def test_signature_changes_with_a_captured_parent_fact(self):
        """
        Replacing the fact of a captured value changes the nested function's
        input signature.
        """
        info_of = _analysis_infos(_build_cfg(NESTED_CAPTURE_SRC))
        child = next(
            info for _, info in sorted(info_of.items())
            if info.parent is not None
            and any(instr.op == 'bytes-nth' for block in info.func.blocks
                    for instr in block.instrs if isinstance(instr, MenaiCFGBuiltinInstr))
        )
        assert child.parent is not None

        captured: set[int] = set()
        for block in child.func.blocks:
            for instr in block.instrs:
                if not isinstance(instr, MenaiCFGFreeVarInstr):
                    continue

                value = MenaiCFGInterprocTypeAnalysis._captured_parent_value(
                    instr, child.parent_closure, child.parent,
                )
                if value is not None:
                    captured.add(value.id)

        assert captured, "the nested function captures nothing from its parent"
        value_id = min(captured)

        before = MenaiCFGInterprocTypeAnalysis._input_signature(child, info_of)
        child.parent.value_facts[value_id] = TypeFact(kind='string')
        after = MenaiCFGInterprocTypeAnalysis._input_signature(child, info_of)
        assert before != after
