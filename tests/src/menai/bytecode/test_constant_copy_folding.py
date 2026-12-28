"""
Tests for folding constants that reach their use through a COPY.

The fold_constants pass rewrites a foldable operand from a register to a
constant when the register has a unique constant definition.  A constant
frequently reaches its use through a phi-elimination COPY rather than directly
from the LOAD_CONST or MAKE_CLOSURE that produced it.  The canonical case is a
loop-carried variable that is never reassigned: an inlined higher-order
function such as fold-list binds its function argument once before the loop,
and the loop back-edge is a self-copy that the VCode builder drops, so the
argument register has a unique definition that is a COPY from the constant.

The pass propagates foldability along COPY edges to a fixed point, so a chain
of copies is followed to its constant source.  A defining instruction is removed
only when every use of its register has been folded, and removal itself runs to
a fixed point so that removing a carrying COPY can make the constant's own
definition removable.

A COPY whose source is a constant register is rewritten to a LOAD_CONST of the
same constant, because a COPY has a register destination and no
constant-operand form.  The pass runs to a fixed point as a whole, so the
LOAD_CONST it creates is itself a constant definition that a later round can
fold through.

Covers:
  1. A capture-less lambda passed to an inlined higher-order function folds
     into the CALL callee operand.
  2. A chain of copies is followed to its constant source.
  3. A register with more than one definition is not folded.
  4. Correctness of results across the optimised code.
  5. A COPY of a constant becomes a LOAD_CONST rather than a register copy.
  6. A LOAD_CONST created by that rewrite is folded through in a later round.
"""

import pytest
from menai import Menai
from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler
from menai.menai_value import MenaiList


def _compile(src: str):
    return MenaiCompiler().compile(src)


def _find_inlined_loop(code):
    """
    Return the code object that an inlined fold-list loop was lowered into.

    A capture-less wrapper that calls fold-list is inlined into the module, and the
    loop body itself is inlined into that same code object.  The loop is recognised
    by the null test that opens its body, read depth-first from the root so the
    outermost code object to hold a loop is the one the caller was inlined into.
    """
    if _count_op(code, Opcode.LIST_NULL_P) > 0:
        return code

    for co in code.code_objects:
        r = _find_inlined_loop(co)
        if r is not None:
            return r

    return None


def _over_budget_step() -> str:
    """
    Return a fold callback whose body is above the inliner's size budget.

    The pass under test folds the constant that describes a call's callee into the
    call's callee operand.  A callback small enough to inline leaves no call for it
    to fold into, so this callback is deliberately too large to inline and stays a
    call through the loop parameter that carries it.
    """
    return "(lambda (acc len) " + "(integer+ len " * 25 + "0" + ")" * 25 + ")"


def _find_lambda(code, name: str):
    """Return the first nested code object whose name contains `name`."""
    for co in code.code_objects:
        if name in co.name:
            return co
        r = _find_lambda(co, name)
        if r is not None:
            return r
    return None


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


def _call_constant_operands(code) -> list[int]:
    """
    Return the src0 field of every CALL whose function operand is a constant.

    A CALL folds its callee in src0; tag bit 0 set means src0 is a
    constant-pool index rather than a register slot.
    """
    result = []
    for word in code.instructions:
        unpacked = unpack_instruction(word)
        if unpacked.opcode == Opcode.CALL and unpacked.tag & 1:
            result.append(unpacked.src0)
    return result


def _load_const_destinations(code) -> list[int]:
    """Return the destination slot of every LOAD_CONST in `code` and its children."""
    result = []
    for word in code.instructions:
        unpacked = unpack_instruction(word)
        if unpacked.opcode == Opcode.LOAD_CONST:
            result.append(unpacked.dest)
    for nested in code.code_objects:
        result.extend(_load_const_destinations(nested))
    return result


def _load_const_destinations_direct(code) -> list[int]:
    """Return the destination slot of every LOAD_CONST in `code` alone."""
    return [
        unpacked.dest
        for unpacked in (unpack_instruction(word) for word in code.instructions)
        if unpacked.opcode == Opcode.LOAD_CONST
    ]


def _count_non_list_load_consts(code) -> int:
    """
    Count LOAD_CONST instructions in `code` and its children that do not load a list.

    A fold-list call site carries the list being folded as a constant.  That
    list is not part of the loop's own constant usage, so it is excluded when
    counting the constants the loop needs.
    """
    n = 0
    for word in code.instructions:
        unpacked = unpack_instruction(word)
        if unpacked.opcode != Opcode.LOAD_CONST:
            continue

        if not isinstance(code.constants[unpacked.src0], MenaiList):
            n += 1

    for nested in code.code_objects:
        n += _count_non_list_load_consts(nested)

    return n


@pytest.fixture
def menai():
    return Menai()


class TestConstantCopyFolding:
    """Constants reaching a use through a COPY are folded into the use."""

    def test_lambda_arg_to_inlined_hof_folds_into_call(self):
        """
        A capture-less lambda passed to fold-list, a prelude higher-order
        function, becomes the callee of a CALL after inlining.  The lambda
        value reaches that CALL through a phi-elimination COPY (the inlined
        function argument is a loop-carried variable initialised once before
        the loop).  The constant must be folded into the CALL's callee operand,
        so no LOAD_CONST or MAKE_CLOSURE remains for it.
        """
        src = f"""
        (let ((max-length (lambda (lst)
                            (fold-list {_over_budget_step()} 0 lst))))
          (max-length (list 3 1 4 1 5)))
        """
        code = _find_inlined_loop(_compile(src))
        assert code is not None
        # The lambda is folded into the CALL callee: the CALL has a constant
        # function operand and no MAKE_CLOSURE or function LOAD_CONST remains.
        assert len(_call_constant_operands(code)) == 1
        assert _count_op(code, Opcode.MAKE_CLOSURE) == 0
        # The accumulator seed is a loop-carried variable: it is defined once
        # before the loop and once per back-edge, so its load must be retained.
        # Removing it would drop one arm of the phi and corrupt the loop.
        #
        # The function holds two constant loads: the lambda, and the accumulator
        # seed.  The list being folded is a constant too, and is excluded here
        # because it is not part of the loop.
        assert _count_non_list_load_consts(code) == 2

    def test_lambda_arg_to_inlined_hof_correct_result(self, menai):
        """The optimised fold-list loop computes the correct maximum."""
        result = menai.evaluate("""
            (let ((max-length (lambda (lst)
                                (fold-list (lambda (acc len) (integer-max acc len)) 0 lst))))
              (list (max-length (list 3 1 4 1 5))
                    (max-length (list 7))
                    (max-length (list 2 9 4))))
        """)
        assert result == [5, 7, 9]

    def test_copy_chain_followed_to_constant_source(self):
        """
        A constant that reaches its use through more than one COPY is folded.

        The lambda is bound to a local, which is then passed to fold-list, so
        the value passes through a chain of copies before reaching the CALL
        inside the inlined loop.
        """
        src = f"""
        (let ((max-length (lambda (lst)
                            (let ((combine {_over_budget_step()}))
                              (fold-list combine 0 lst)))))
          (max-length (list 3 1 4 1 5)))
        """
        code = _find_inlined_loop(_compile(src))
        assert code is not None
        assert len(_call_constant_operands(code)) == 1
        assert _count_op(code, Opcode.MAKE_CLOSURE) == 0

    def test_copy_chain_correct_result(self, menai):
        """A constant reaching its use through a copy chain is correct."""
        result = menai.evaluate("""
            (let ((max-length (lambda (lst)
                                (let ((combine (lambda (acc len) (integer-max acc len))))
                                  (fold-list combine 0 lst)))))
              (max-length (list 3 1 4 1 5)))
        """)
        assert result == 5

    def test_function_selected_by_branch_not_folded(self):
        """
        When the function passed to an inlined higher-order function is chosen
        by a branch, the callee register has more than one definition — one
        per branch arm — so no single constant reaches the CALL and the callee
        stays a register.

        The selector is a runtime value, so the branch cannot be resolved and
        the two arms stay distinct.  A constant selector would let the branch
        fold and leave a single known callee.
        """
        src = """
        (let ((pick (lambda (b lst)
                      (let ((f (if b
                                   (lambda (acc x) (integer+ acc x))
                                   (lambda (acc x) (integer- acc x)))))
                        (fold-list f 0 lst))))
              (data (list 1 2 3)))
          (list (pick (list-member? data 1) data)
                (pick (list-member? data 9) data)))
        """
        code = _find_inlined_loop(_compile(src))
        assert code is not None
        # Neither lambda is folded: the callee register is defined once per
        # branch arm, so it has more than one definition.
        assert _call_constant_operands(code) == []

    def test_function_selected_by_branch_correct_result(self, menai):
        """A branch-selected function passed to fold-list produces correct results."""
        result = menai.evaluate("""
            (let ((pick (lambda (b lst)
                          (let ((f (if b
                                       (lambda (acc x) (integer+ acc x))
                                       (lambda (acc x) (integer- acc x)))))
                            (fold-list f 0 lst))))
                  (data (list 1 2 3)))
              (list (pick (list-member? data 1) data)
                    (pick (list-member? data 9) data)))
        """)
        assert result == [6, -6]


class TestConstantCopyBecomesLoadConst:
    """
    A COPY of a constant register is rewritten to a LOAD_CONST.

    A COPY has a register destination and no constant-operand form, so the
    constant cannot be folded into the instruction.  The copy is replaced by a
    load of the same constant instead, which stops the constant routing through
    a scratch register.
    """

    def test_seed_of_loop_carried_variable_is_a_load_const(self):
        """
        The seed of a loop-carried variable is a LOAD_CONST, not a COPY.

        The accumulator of an inlined fold-list is a loop-carried variable: it
        is defined twice, once by its seed and once by the back-edge, so no
        constant describes it at its uses inside the loop.  Its seed, however,
        need not copy from a scratch register, so it becomes a LOAD_CONST.
        """
        src = """
        (let ((total (lambda (lst)
                       (fold-list (lambda (acc x) (integer+ acc x)) 0 lst))))
          (total (list 1 2 3)))
        """
        code = _find_inlined_loop(_compile(src))
        assert code is not None
        # The function holds one constant load: the accumulator seed.  It is a
        # loop-carried variable, so its load is retained rather than folded into
        # the loop body.  The list being folded is a second constant and is not
        # part of the loop.
        assert _count_non_list_load_consts(code) == 1
        # The function opens by loading the constant straight into the
        # accumulator slot.  Before the rewrite this was a LOAD_CONST into a
        # scratch register followed by a COPY into the accumulator.
        first = unpack_instruction(code.instructions[0])
        assert first.opcode == Opcode.LOAD_CONST
        # The scratch register is gone, so the function needs one slot fewer
        # than a load-then-copy would.
        assert code.local_count == 4

    def test_seed_of_loop_carried_variable_correct_result(self, menai):
        """A loop-carried accumulator seeded by a LOAD_CONST sums correctly."""
        result = menai.evaluate("""
            (let ((total (lambda (lst)
                           (fold-list (lambda (acc x) (integer+ acc x)) 0 lst))))
              (list (total (list 1 2 3))
                    (total (list))
                    (total (list 5 5 5 5))))
        """)
        assert result == [6, 0, 20]

    def test_created_load_const_is_folded_in_a_later_round(self):
        """
        A LOAD_CONST created by converting a COPY is itself folded through.

        A constant that reaches a use through a chain of copies is converted one
        link per round.  The rounds continue until the constant reaches the
        use, so a duplicate load of the same value does not survive.
        """
        src = f"""
        (let ((total (lambda (lst)
                       (let ((step {_over_budget_step()}))
                         (fold-list step 0 lst)))))
          (total (list 1 2 3)))
        """
        code = _find_inlined_loop(_compile(src))
        assert code is not None
        # The constant reaches the CALL callee through the copy chain, so the
        # callee is a constant operand and no closure is materialised.
        assert len(_call_constant_operands(code)) == 1
        assert _count_op(code, Opcode.MAKE_CLOSURE) == 0

    def test_created_load_const_correct_result(self, menai):
        """A constant folded through a copy chain computes a correct result."""
        result = menai.evaluate("""
            (let ((total (lambda (lst)
                           (let ((step (lambda (acc x) (integer+ acc x))))
                             (fold-list step 0 lst)))))
              (total (list 1 2 3)))
        """)
        assert result == 6


class TestStagedOperandFolding:
    """
    A constant staged into the outgoing zone is loaded, not copied.

    A call's arguments and the elements of a collection literal are staged into
    the outgoing zone by the bytecode emitter.  Those positions are operands, so
    a constant in one is folded into the operand, loaded straight into the slot,
    and the register that held it stops existing along with its definition.
    """

    def test_collection_literal_elements_are_loaded_into_the_zone(self):
        """
        (vector x 0 0) loads its constant elements directly into the zone.

        Without the fold each element is a LOAD_CONST into a scratch register
        followed by a COPY into the zone, so the function needs a slot for the
        constant.  With it, both constants are LOAD_CONSTs into the zone itself
        and the only remaining staging instruction moves the non-constant
        element.
        """
        code = _find_lambda(_compile("(lambda (x) (vector x 0 0))"), "<lambda")
        assert code is not None
        # The one staging instruction transfers the non-constant element: it is
        # a parameter, which has no definition, but the MAKE_VECTOR that reads
        # it is its last read.
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 1
        # Every constant load writes an outgoing-zone slot, never a local.
        destinations = _load_const_destinations_direct(code)
        assert len(destinations) == 2
        assert all(dest >= code.local_count for dest in destinations)

    def test_collection_literal_correct_result(self, menai):
        """A vector of constants is built with the right elements."""
        assert menai.evaluate("((lambda (x) (vector x 0 0)) 7)") == [7, 0, 0]

    def test_call_argument_constant_is_loaded_into_the_zone(self):
        """
        A constant passed to a function is loaded straight into the zone.

        The callee is mutually recursive, so the call is not inlined and stays
        a CALL with one constant argument.  The load that defined the argument
        is removed once the fold has taken its only reader.
        """
        src = """
        (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
              (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
          (even? 4))
        """
        code = _compile(src)
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 0
        destinations = _load_const_destinations_direct(code)
        assert len(destinations) == 1
        assert destinations[0] >= code.local_count

    def test_call_argument_correct_result(self, menai):
        """A constant argument reaches the callee unchanged."""
        result = menai.evaluate("""
            (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                  (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
              (list (even? 4) (even? 5) (odd? 7)))
        """)
        assert result == [True, False, True]


class TestConstantCopyFoldingCorrectness:
    """End-to-end correctness across a range of fold-list uses."""

    def test_sum_via_fold_list(self, menai):
        """A lambda folded into an inlined fold-list computes a correct sum."""
        result = menai.evaluate("""
            (let ((total (lambda (lst)
                           (fold-list (lambda (acc x) (integer+ acc x)) 0 lst))))
              (list (total (list 1 2 3 4))
                    (total (list))
                    (total (list 10))))
        """)
        assert result == [10, 0, 10]

    def test_string_fold_list(self, menai):
        """A lambda folded into an inlined fold-list works for strings."""
        result = menai.evaluate("""
            (let ((join (lambda (lst)
                          (fold-list (lambda (acc s) (string-concat acc s)) "" lst))))
              (join (list "a" "b" "c")))
        """)
        assert result == "abc"

    def test_filter_list_constant_predicate(self, menai):
        """A constant predicate folded into an inlined filter-list is correct."""
        result = menai.evaluate("""
            (let ((evens (lambda (lst)
                           (filter-list (lambda (x) (integer=? (integer% x 2) 0)) lst))))
              (evens (list 1 2 3 4 5 6)))
        """)
        assert result == [2, 4, 6]


class TestLoopCarriedConstantNotFolded:
    """
    A loop-carried variable the loop reassigns is never folded to a constant.

    The variable has two constant definitions — the seed before the loop and
    the value the back edge writes — so no single constant describes it at a
    use inside the loop: the first iteration reads the seed, later ones read
    the back-edge value.  Folding either into such a use replaces the variable
    with one constant on every iteration.
    """

    _LOOP = """
        (let ((loop (lambda (n changed)
                      (if (integer=? n 0)
                          (list changed)
                          (loop (integer- n 1) #t)))))
          (list (loop 0 #f) (loop 3 #f)))
    """

    def test_seed_is_read_on_the_first_iteration(self, menai):
        """The first pass through the loop returns the seed, not the back-edge value."""
        assert menai.evaluate(self._LOOP) == [[False], [True]]

    def test_accumulator_seeded_with_a_constant(self, menai):
        """A loop-carried accumulator keeps its seed and its updates."""
        result = menai.evaluate("""
            (let ((loop (lambda (n total)
                          (if (integer=? n 0)
                              total
                              (loop (integer- n 1) (integer+ total 1))))))
              (list (loop 0 10) (loop 3 10)))
        """)
        assert result == [10, 13]
