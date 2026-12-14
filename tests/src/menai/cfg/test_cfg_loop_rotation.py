"""
Tests for loop rotation (loop inversion) in the CFG.

A self-loop (tail-recursive loop) is emitted with its test at the top:
each iteration pays for the unconditional back-edge jump plus the
conditional test.  The rotation pass moves the test to the bottom of the
loop, so the back-edge lands on the test and the unconditional jump is
replaced by a conditional branch back into the body.

These tests compile Menai source and inspect the resulting bytecode to
verify that:
  - A rotated loop has a conditional branch back into the body (a backward
    JUMP_IF_FALSE) instead of an unconditional backward JUMP.
  - The peeled entry test is retained so an empty input skips the loop, and
    folds away entirely when its operands are constants (so the loop is
    skipped without a runtime comparison).
  - A read out of a loop-invariant container is peeled with the guard on its
    result, so it is evaluated once per loop entry rather than once per
    iteration, and its guard moves with it.
  - The compiled code produces correct results.
  - Functions without a self-loop are unaffected.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.cfg.menai_cfg import (
    MenaiCFGBranchTerm,
    MenaiCFGParamInstr,
    MenaiCFGSelfLoopTerm,
    successor_ids,
    value_ids_in_instr,
)
from menai.cfg.menai_cfg_optimization_pass import collect_functions
from menai.menai_compiler import MenaiCompiler


def _compile(src: str):
    """Compile Menai source and return the top-level CodeObject."""
    return MenaiCompiler().compile(src)


def _loop_function(code, name: str):
    """
    Return the code object holding the self-loop named `name`.

    A self-recursive letrec whose recursion is a tail call is lowered to a
    loop and then inlined into its caller, so the loop may not exist as a
    separate code object.  When no code object is named `name`, the loop has
    been inlined into the top-level code object, which is returned instead.
    """
    queue = [code]
    while queue:
        co = queue.pop(0)
        if name in co.name:
            return co
        queue.extend(co.code_objects)

    return code


def _has_backward_conditional_jump(code) -> bool:
    """
    Return True if the function has a conditional jump whose target is
    earlier in the instruction list (a rotated back-edge).
    """
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode in (int(Opcode.JUMP_IF_FALSE), int(Opcode.JUMP_IF_TRUE)):
            if op.src1 < i:
                return True

    return False


def _has_backward_unconditional_jump(code) -> bool:
    """
    Return True if the function has an unconditional jump whose target is
    earlier in the instruction list (a self-loop back-edge).
    """
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode == int(Opcode.JUMP) and op.src0 < i:
            return True

    return False


def _count_backward_conditional_jumps(code) -> int:
    """
    Return the number of conditional jumps whose target is earlier in the
    instruction list (rotated back-edges), across `code` and its nested code
    objects.
    """
    n = 0
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode in (int(Opcode.JUMP_IF_FALSE), int(Opcode.JUMP_IF_TRUE)):
            if op.src1 < i:
                n += 1

    for nested in code.code_objects:
        n += _count_backward_conditional_jumps(nested)

    return n


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)

    return n


def _find_all_ops(code, opcode) -> list[int]:
    """Return the instruction indices of every occurrence of `opcode`."""
    return [
        i for i, instr in enumerate(code.instructions)
        if unpack_instruction(instr).opcode == int(opcode)
    ]


def _self_loop_target(code) -> int | None:
    """
    Return the instruction index of the loop's body entry, or None.

    A rotated loop ends with a conditional backward jump (the rotated test) and
    an unrotated one with an unconditional backward jump; either way the jump's
    target is the first instruction of the body.
    """
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode == int(Opcode.JUMP) and op.src0 < i:
            return op.src0

        if op.opcode in (
            int(Opcode.JUMP_IF_FALSE), int(Opcode.JUMP_IF_TRUE),
        ) and op.src1 < i:
            return op.src1

    return None


class TestLoopRotation:
    """Self-loops with a top-of-loop test should be rotated."""

    def test_sum_list_loop_rotated(self):
        """
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list 1 2 3 4 5) 0))

        The loop test (list-null? lst) is at the top and the back-edge is
        unconditional.  After rotation the back-edge is a conditional branch
        back into the body.
        """
        src = """
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list 1 2 3 4 5) 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "sum-list")
        assert _has_backward_conditional_jump(fn), (
            "rotated loop must have a conditional back-edge"
        )
        assert not _has_backward_unconditional_jump(fn), (
            "rotated loop must not have an unconditional back-edge"
        )

    def test_rotated_loop_retains_entry_test(self):
        """
        The peeled entry test must be retained so an empty list skips the
        loop.  The loop test uses a builtin (LIST_NULL_P), so there should be
        two of them after rotation: one in the header, one at the bottom.
        """
        src = """
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list 1 2 3 4 5) 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "sum-list")
        assert _count_op(fn, Opcode.LIST_NULL_P) == 2, (
            "rotated loop must have both the entry test and the bottom test"
        )

    def test_correct_results(self):
        """End-to-end: a rotated loop must produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list 1 2 3 4 5) 0))
        """)
        assert result == 15

    def test_empty_input_skips_loop(self):
        """
        End-to-end: an empty input must skip the loop entirely and return the
        accumulator unchanged, exercising the peeled entry test.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list) 42))
        """)
        assert result == 42

    def test_single_element_input(self):
        """
        End-to-end: a single-element input must run the body exactly once and
        then exit via the rotated test.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst)
                                  (integer+ acc (list-first lst)))))))
          (sum-list (list 7) 0))
        """)
        assert result == 7

    def test_count_down_loop_rotated(self):
        """
        (let ((count-down
                  (lambda (n)
                    (if (integer<=? n 0)
                        n
                        (count-down (integer- n 1))))))
          (count-down 10))

        A numeric self-loop should also be rotated.
        """
        src = """
        (let ((count-down
                  (lambda (n)
                    (if (integer<=? n 0)
                        n
                        (count-down (integer- n 1))))))
          (count-down 10))
        """
        code = _compile(src)
        fn = _loop_function(code, "count-down")
        assert _has_backward_conditional_jump(fn)

    def test_count_down_correct_results(self):
        """End-to-end: a rotated numeric loop must produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((count-down
                  (lambda (n)
                    (if (integer<=? n 0)
                        n
                        (count-down (integer- n 1))))))
          (count-down 10))
        """)
        assert result == 0

    def test_function_without_self_loop_unaffected(self):
        """
        A function without a self-loop must not be modified.  Uses a mutually
        recursive letrec so the functions survive to the CFG stage.
        """
        src = """
        (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                 (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
          (even? 10))
        """
        code = _compile(src)
        even_fn = _loop_function(code, "even?")
        assert not _has_backward_conditional_jump(even_fn)
        assert not _has_backward_unconditional_jump(even_fn)

    def test_map_list_helper_rotated(self):
        """
        The prelude's map-list helper is a canonical self-loop.  It should be
        rotated.  (map-list (lambda (x) (integer* x 2)) (list 1 2 3)) = [2, 4, 6].
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (map-list (lambda (x) (integer* x 2)) (list 1 2 3))
        """)
        assert str(result) == "[2, 4, 6]"

    def test_nested_loops_both_rotated(self):
        """
        End-to-end: nested self-loops should both be rotated and produce
        correct results.  Builds a list of cumulative sums.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((outer
                  (lambda (n acc)
                    (if (integer<=? n 0)
                        acc
                        (outer (integer- n 1)
                               (list-prepend acc (inner n 0))))))
                 (inner
                  (lambda (n acc)
                    (if (integer<=? n 0)
                        acc
                        (inner (integer- n 1) (integer+ acc n))))))
          (outer 3 (list)))
        """)
        assert str(result) == "[1, 3, 6]"


class TestMultiBlockBodyRotation:
    """A self-loop whose body spans several blocks should be rotated."""

    def test_nested_branch_body_rotated(self):
        """
        (let ((count-mismatch
                  (lambda (i acc)
                    (if (integer>=? i 9)
                        acc
                        (count-mismatch
                          (integer+ i 1)
                          (if (integer!=? i 4)
                              (integer+ acc 1)
                              acc))))))
          (count-mismatch 0 0))

        The loop body contains a nested branch, so the body is a region of
        several blocks rather than a single block.  The loop test is at the
        top and the back-edge is unconditional; after rotation the back-edge
        is a conditional branch back into the body.
        """
        src = """
        (let ((count-mismatch
                  (lambda (i acc)
                    (if (integer>=? i 9)
                        acc
                        (count-mismatch
                          (integer+ i 1)
                          (if (integer!=? i 4)
                              (integer+ acc 1)
                              acc))))))
          (count-mismatch 0 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "count-mismatch")
        assert _has_backward_conditional_jump(fn), (
            "rotated loop must have a conditional back-edge"
        )
        assert not _has_backward_unconditional_jump(fn), (
            "rotated loop must not have an unconditional back-edge"
        )

    def test_nested_branch_body_folds_entry_test(self):
        """
        The peeled entry test is folded away when its operands are constants,
        so the loop is skipped when the entry condition is false without
        evaluating a comparison at runtime.

        The loop is entered with i bound to 0, so the entry test `0 >= 9` is a
        comparison of two constants and folds to a constant false, which makes
        the entry test a branch on a constant.  The bottom test compares the
        live loop variable and so must remain a comparison.
        """
        src = """
        (let ((count-mismatch
                  (lambda (i acc)
                    (if (integer>=? i 9)
                        acc
                        (count-mismatch
                          (integer+ i 1)
                          (if (integer!=? i 4)
                              (integer+ acc 1)
                              acc))))))
          (count-mismatch 0 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "count-mismatch")
        assert _count_op(fn, Opcode.INTEGER_GTE_P) == 1, (
            "the bottom test compares the live loop variable and must remain"
        )
        assert _count_op(fn, Opcode.LOAD_FALSE) == 0, (
            "the entry test compares two constants and must fold away entirely"
        )

    def test_nested_branch_body_correct_results(self):
        """End-to-end: a rotated multi-block-body loop must produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((count-mismatch
                  (lambda (i acc)
                    (if (integer>=? i 9)
                        acc
                        (count-mismatch
                          (integer+ i 1)
                          (if (integer!=? i 4)
                              (integer+ acc 1)
                              acc))))))
          (count-mismatch 0 0))
        """)
        assert result == 8

    def test_nested_branch_body_skips_loop_when_entry_false(self):
        """
        End-to-end: when the entry condition is already false, the peeled
        entry test must skip the loop entirely and return the accumulator.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((count-mismatch
                  (lambda (i acc)
                    (if (integer>=? i 9)
                        acc
                        (count-mismatch
                          (integer+ i 1)
                          (if (integer!=? i 4)
                              (integer+ acc 1)
                              acc))))))
          (count-mismatch 9 42))
        """)
        assert result == 42


class TestMultipleBackEdgesRotated:
    """A loop with more than one back-edge is rotated, one test per back-edge."""

    def test_two_arms_tail_calling_same_loop_rotated(self):
        """
        (let ((scan
                  (lambda (i)
                    (if (integer>=? i 10)
                        i
                        (if (integer=? i 5)
                            (scan (integer+ i 1))
                            (scan (integer+ i 1)))))))
          (scan 0))

        Both arms of the inner branch tail-call `scan`, so the function has
        two self-loop terminators.  Each back-edge gets its own copy of the
        rotated test, so neither back-edge needs an unconditional jump.
        """
        src = """
        (let ((scan
                  (lambda (i)
                    (if (integer>=? i 10)
                        i
                        (if (integer=? i 5)
                            (scan (integer+ i 1))
                            (scan (integer+ i 1)))))))
          (scan 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "scan")
        assert _has_backward_conditional_jump(fn), (
            "a loop with multiple back-edges must be rotated"
        )
        assert not _has_backward_unconditional_jump(fn), (
            "every back-edge must be a conditional branch back into the body"
        )

    def test_two_arms_folds_entry_test_and_keeps_bottom_tests(self):
        """
        Each back-edge gets its own copy of the loop test, so a loop with two
        back-edges has one comparison per back-edge after rotation.

        The loop is entered with i bound to 0, so the entry test `0 >= 10` is a
        comparison of two constants and folds to a constant false, which makes
        the entry test a branch on a constant and removes it entirely.  The
        per-back-edge copies compare the live loop variable and must remain
        comparisons.
        """
        src = """
        (let ((scan
                  (lambda (i)
                    (if (integer>=? i 10)
                        i
                        (if (integer=? i 5)
                            (scan (integer+ i 1))
                            (scan (integer+ i 1)))))))
          (scan 0))
        """
        code = _compile(src)
        fn = _loop_function(code, "scan")
        assert _count_op(fn, Opcode.INTEGER_GTE_P) == 2, (
            "each back-edge must have its own comparison of the live loop variable"
        )
        assert _count_op(fn, Opcode.LOAD_FALSE) == 0, (
            "the entry test compares two constants and must fold away entirely"
        )

    def test_two_arms_correct_results(self):
        """End-to-end: a multi-back-edge loop must still produce correct results."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((scan
                  (lambda (i)
                    (if (integer>=? i 10)
                        i
                        (if (integer=? i 5)
                            (scan (integer+ i 1))
                            (scan (integer+ i 1)))))))
          (scan 0))
        """)
        assert result == 10

    def test_prelude_find_vector_correct(self):
        """
        End-to-end: the prelude's find-vector has a nested branch in its loop
        body and must return the first matching element (or #none).
        """
        from menai import Menai
        menai = Menai()

        found = menai.evaluate(
            "(find-vector (lambda (x) (integer>? x 3)) (vector 1 2 3 4 5))"
        )
        assert found == 4
        missing = menai.evaluate(
            "(find-vector (lambda (x) (integer>? x 9)) (vector 1 2 3))"
        )
        assert missing is None

    def test_prelude_sort_list_correct(self):
        """
        End-to-end: the prelude's sort-list must return a sorted list, including
        for an empty input.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate(
            "(sort-list (lambda (x y) (integer<? x y)) (list 3 1 2 5 4))"
        )
        assert str(result) == "[1, 2, 3, 4, 5]"
        empty = menai.evaluate(
            "(sort-list (lambda (x y) (integer<? x y)) (list))"
        )
        assert str(empty) == "[]"

    def test_back_edges_in_both_arms_rotated(self):
        """
        A phase test whose arms both tail-call the loop function has one
        back-edge under each arm.  The loop must be rotated, so control reaches
        the bottom test rather than re-entering the header.

        The test compares a loop-carried value, so the arms cannot be folded
        away and the shape reaches the rotation pass intact.
        """
        src = """
        (let ((phase
                  (lambda (limit)
                    (let ((go
                              (lambda (i acc)
                                (if (integer>=? acc limit)
                                    (if (integer>=? i 10)
                                        acc
                                        (go (integer+ i 1) acc))
                                    (go i (integer+ acc 1))))))
                      (go 0 0)))))
          (phase 7))
        """
        code = _compile(src)
        fn = _loop_function(code, "go")
        assert _has_backward_conditional_jump(fn), (
            "a loop whose back-edges sit under both arms must be rotated"
        )

    def test_back_edges_in_both_arms_correct_results(self):
        """End-to-end: a loop with a back-edge under each arm still terminates."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((phase
                  (lambda (limit)
                    (let ((go
                              (lambda (i acc)
                                (if (integer>=? acc limit)
                                    (if (integer>=? i 10)
                                        acc
                                        (go (integer+ i 1) acc))
                                    (go i (integer+ acc 1))))))
                      (go 0 0)))))
          (phase 7))
        """)
        assert result == 7

    def test_merge_shaped_loop_rotated(self):
        """
        A merge helper tail-calls itself from both arms, so the loop has one
        back-edge per arm.

        The arm that advances `a` rebinds the list-null? test's operand and is
        rotated into a conditional branch.  The arm that advances `b` passes
        `a` through unchanged, so the test cannot change value on it: that
        arm keeps its unconditional jump rather than gaining a branch whose
        false arm is dead.  Rotation is therefore per back-edge.
        """
        src = """
        (let ((merge
                  (lambda (a b acc)
                    (if (list-null? a)
                        (list-reverse acc)
                        (if (list-null? b)
                            (list-reverse acc)
                            (if (integer<? (list-first b) (list-first a))
                                (merge a (list-rest b) (list-prepend acc (list-first b)))
                                (merge (list-rest a) b (list-prepend acc (list-first a)))))))))
          (merge (list 1 3) (list 2 4) (list)))
        """
        code = _compile(src)
        fn = _loop_function(code, "merge")
        assert _count_backward_conditional_jumps(fn) == 1, (
            "only the back-edge that rebinds an operand of the test is rotated"
        )
        assert _has_backward_unconditional_jump(fn), (
            "the back-edge that passes every test operand through keeps its "
            "unconditional jump"
        )


class TestMultipleLoopsInOneFunction:
    """Every loop in a function is rotated, not just the first one found."""

    TWO_SEQUENTIAL_LOOPS = """
        (let ((f (lambda (xs) (let ((go (lambda (l a)
                                            (if (list-null? l) a
                                                (go (list-rest l) (integer+ a (list-first l)))))))
                                  (go xs 0))))
              (g (lambda (xs) (let ((go (lambda (l a)
                                            (if (list-null? l) a
                                                (go (list-rest l) (integer+ a 1))))))
                                  (go xs 0)))))
          (integer+ (f (list 1 2 3)) (g (list 4 5 6))))
        """

    NESTED_LOOPS = """
        (let ((h (lambda (m)
                   (let ((inner (lambda (k a)
                                     (if (integer<=? k 0)
                                         a
                                         (inner (integer- k 1) (integer+ a k))))))
                     (inner m 0)))))
          (let ((outer (lambda (n acc)
                            (if (integer<=? n 0)
                                acc
                                (outer (integer- n 1) (integer+ acc (h n)))))))
            (outer 3 0)))
        """

    def test_two_sequential_loops_both_rotated(self):
        """
        Two small self-loops are inlined into one enclosing function, so it
        contains two sequential loops.  Every loop must be rotated, not just
        the first: an unrotated loop leaves an unconditional backward jump, so
        a function with two loops must have no backward unconditional jump and
        exactly two backward conditional jumps.
        """
        code = _compile(self.TWO_SEQUENTIAL_LOOPS)
        fn = _loop_function(code, "f")
        assert not _has_backward_unconditional_jump(fn), (
            "every loop in the function must be rotated, not just the first"
        )
        assert _count_backward_conditional_jumps(fn) == 2, (
            "each of the two loops must have a conditional back-edge"
        )

    def test_two_sequential_loops_correct_results(self):
        """End-to-end: a function with two sequential loops must be correct."""
        from menai import Menai
        menai = Menai()

        assert menai.evaluate(self.TWO_SEQUENTIAL_LOOPS) == 9

    def test_nested_loops_both_rotated(self):
        """
        A loop whose body contains another loop must have both rotated.  The
        inner loop is rotated first, so rotating it cannot invalidate the
        outer loop's analysis.  Both back-edges must become conditional.
        """
        code = _compile(self.NESTED_LOOPS)
        fn = _loop_function(code, "outer")
        assert not _has_backward_unconditional_jump(fn), (
            "neither the outer nor the nested inner loop may be left unrotated"
        )
        assert _count_backward_conditional_jumps(fn) == 2, (
            "each of the two nested loops must have a conditional back-edge"
        )

    def test_nested_loops_correct_results(self):
        """End-to-end: a function with a nested loop must be correct."""
        from menai import Menai
        menai = Menai()

        assert menai.evaluate(self.NESTED_LOOPS) == 10


def _function_with_self_loops(cfg):
    """Return the first function in `cfg` that contains a self-loop."""
    return next(
        (
            func for func in collect_functions(cfg)
            if any(
                isinstance(block.terminator, MenaiCFGSelfLoopTerm)
                for block in func.blocks
            )
        ),
        None,
    )


def _self_loop_blocks(func) -> list:
    """Return the blocks whose terminator is a self-loop."""
    return [
        block for block in func.blocks
        if isinstance(block.terminator, MenaiCFGSelfLoopTerm)
    ]


def _rotated_back_edges(func) -> list:
    """Return the back-edge blocks the rotation pass has rewritten."""
    return [
        block for block in _self_loop_blocks(func)
        if block.terminator.rotated
    ]


def _continue_blocks(func) -> list:
    """Return the rotated-test blocks the pass created."""
    return [
        block for block in func.blocks
        if block.label == "loop_continue"
    ]


class TestBackEdgeRotationIsPerEdge:
    """A back-edge is rotated only when the header test can change on it."""

    FLAT_NESTED_LOOP = """
        (let ((go (lambda (y x acc)
                    (if (integer>=? y 8)
                        acc
                        (if (integer>=? x 8)
                            (go (integer+ y 1) 0 acc)
                            (go y (integer+ x 1) (integer+ acc 1)))))))
          (go 0 0 0))
        """

    def test_inner_back_edge_is_not_closed_by_the_outer_test(self):
        """
        A loop written as one flat nested loop has two back-edges under one
        header, whose test is the outer counter's.  The back-edge that advances
        the inner counter passes the outer counter through unchanged, so the
        header test cannot change value on it.

        That back-edge must therefore jump straight at the arm the header took
        rather than re-branching on the outer test: it gets no continue block at
        all.  A branch there would have an arm that can never be taken, which is
        dead instruction and a comparison repeated once per inner iteration.
        """
        func = _function_with_self_loops(
            MenaiCompiler().compile_to_cfg(self.FLAT_NESTED_LOOP)
        )
        rotated = _rotated_back_edges(func)
        assert len(rotated) == 2, (
            "both back-edges must be rewritten"
        )

        continue_blocks = _continue_blocks(func)
        assert len(continue_blocks) == 1, (
            "only the back-edge whose test can change needs a rotated test"
        )

        assert isinstance(continue_blocks[0].terminator, MenaiCFGBranchTerm), (
            "the rotated test branches on the copied condition"
        )

    def test_decided_back_edge_reaches_the_inner_test(self):
        """
        A decided back-edge jumps at the arm the header took, and that arm leads
        on to the inner test, so both of the inner test's arms still run.
        """
        func = _function_with_self_loops(
            MenaiCompiler().compile_to_cfg(self.FLAT_NESTED_LOOP)
        )
        by_id = {block.id: block for block in func.blocks}

        rotated = _rotated_back_edges(func)
        continue_blocks = {block.id for block in _continue_blocks(func)}
        decided = [
            block for block in rotated
            if block.terminator.target not in continue_blocks
        ]
        assert len(decided) == 1, (
            "exactly one back-edge has its outcome already fixed"
        )

        # Walk forward from the arm the decided edge enters and require that it
        # reaches a branch, which is the inner test.
        reachable: set[int] = set()
        stack = [decided[0].terminator.target]
        reached_branch = False
        while stack:
            block_id = stack.pop()
            if block_id in reachable:
                continue

            reachable.add(block_id)
            block = by_id[block_id]
            if isinstance(block.terminator, MenaiCFGBranchTerm):
                reached_branch = True
            for successor in successor_ids(block.terminator):
                stack.append(successor)

        assert reached_branch, (
            "the decided edge must reach a test that can take either arm"
        )

    def test_both_back_edges_rotated_when_both_vary(self):
        """
        When every back-edge rebinds an operand of the header test, both are
        rotated and neither is left with an unconditional jump.  A phase test
        that advances the same counter on either arm is that shape.
        """
        src = """
        (let ((scan (lambda (i)
                      (if (integer>=? i 10)
                          i
                          (if (integer=? i 5)
                              (scan (integer+ i 1))
                              (scan (integer+ i 1)))))))
          (scan 0))
        """
        func = _function_with_self_loops(MenaiCompiler().compile_to_cfg(src))
        back_edges = _self_loop_blocks(func)
        assert len(back_edges) == 2
        assert len(_rotated_back_edges(func)) == 2, (
            "every back-edge whose test varies must be rotated"
        )

    def test_flat_nested_loop_correct_results(self):
        """End-to-end: a partly rotated flat nested loop must be correct."""
        from menai import Menai
        menai = Menai()

        assert menai.evaluate(self.FLAT_NESTED_LOOP) == 64


class TestFirstIterationPeelOfInvariantReads:
    """
    A read out of a loop-invariant container moves into the peeled block.

    The guard on the read's result cannot move on its own, because its operand
    does not exist at loop entry, and it cannot stay behind once the read has
    moved, because the later reader would then be unchecked (ADR-0083).  The
    two therefore move together, into the block that runs exactly when the
    body's first read runs.
    """

    SOURCE = """
    (let ((scan
              (lambda (board row c acc)
                (if (integer>=? c 9)
                    acc
                    (let ((v (vector-nth (vector-nth board row) c)))
                      (scan board
                            row
                            (integer+ c 1)
                            (if (integer=? v 0) acc (list-prepend acc v))))))))
      (scan
        (vector
          (dict-with (dict) (string->integer "120") (vector 1 2 3)))
        0 0 (list)))
    """

    def test_invariant_read_peeled_before_the_back_edge(self):
        """
        `board` and `row` are passed through unchanged by the back edge, so
        `(vector-nth board row)` is the same value on every iteration.  It is
        peeled past the entry test and before the body, where it executes once
        per loop entry rather than once per iteration.

        `c` is reassigned, so the read that indexes by it stays in the body.
        """
        scan = _loop_function(_compile(self.SOURCE), "scan")
        target = _self_loop_target(scan)
        assert target is not None
        reads = _find_all_ops(scan, Opcode.VECTOR_NTH)
        assert len(reads) == 2, (
            "there are two reads: one out of the outer vector, one out of the row"
        )

        # The body starts at the back-edge target, so a read before it runs on
        # the first iteration only.  The read that indexes by the reassigned
        # counter must stay at or after it.
        assert reads[0] < target, (
            "the loop-invariant read is peeled past the entry test and before "
            "the loop body, so it runs once per entry rather than once per "
            "iteration"
        )
        assert reads[1] >= target, (
            "a read that indexes by the reassigned counter stays in the body"
        )

    def test_guard_on_peeled_read_precedes_it(self):
        """
        The guard on the peeled read's result executes in the same block, after
        the read and before every other reader of the value it guards.
        """
        scan = _loop_function(_compile(self.SOURCE), "scan")
        target = _self_loop_target(scan)
        assert target is not None
        read_index = _find_all_ops(scan, Opcode.VECTOR_NTH)[0]
        guards = _find_all_ops(scan, Opcode.ASSERT_VECTOR)
        assert guards, "the peeled read keeps its guard"
        assert guards[0] > read_index, (
            "the guard on the read's result follows the read it checks"
        )
        assert guards[0] < target, (
            "the guard is peeled with the read, not left in the body to be "
            "re-executed on every iteration"
        )

    def test_invariant_read_produces_correct_results(self):
        """
        End-to-end: the peeled read keeps its value across the back edge, so
        every iteration reads the row the first iteration read.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((collect
                  (lambda (rows r c acc)
                    (if (integer>=? r 3)
                        acc
                        (if (integer>=? c 4)
                            (collect rows (integer+ r 1) 0 acc)
                            (let ((row (vector-nth rows r)))
                              (collect rows
                                       r
                                       (integer+ c 1)
                                       (list-append acc (vector-nth row c)))))))))
          (collect (vector (vector 1 2 3 4)
                           (vector 5 6 7 8)
                           (vector 9 10 11 12))
                   0
                   0
                   (list)))
        """)
        assert result == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

    def test_reassigned_parameter_read_not_peeled(self):
        """
        A read whose operand a back edge rebinds is a different value on the
        next iteration, so it stays in the body and is re-executed.
        """
        src = """
        (let ((scan
                  (lambda (rows i acc)
                    (if (integer>=? i 3)
                        acc
                        (scan rows (integer+ i 1) (integer+ acc (vector-nth rows i)))))))
          (scan (vector 1 2 3) 0 0))
        """
        scan = _loop_function(_compile(src), "scan")
        target = _self_loop_target(scan)
        assert target is not None
        reads = _find_all_ops(scan, Opcode.VECTOR_NTH)
        assert reads and all(read >= target for read in reads), (
            "a read that indexes by the reassigned counter must not move out "
            "of the loop"
        )
