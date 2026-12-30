"""
Tests for loop-invariant code motion (LICM) in the CFG.

When a function contains a self-loop (tail-recursive loop), the LICM pass
hoists loop-invariant instructions into a preamble block that executes once
on function entry.  The self-loop's jump target skips the preamble on every
iteration after the first.

Two rules govern what may be hoisted:

  - An instruction is hoisted only if it is loop-invariant: all of its operands
    are invariant, where constants, free vars, and params the loop does not
    reassign are invariant.
  - An instruction that can raise is hoisted only out of a block that dominates
    the hoist target, or whose result is read by the loop's exit test.  Both
    conditions make the instruction execute only on paths that read it, so
    hoisting can neither raise where the program previously completed nor
    compute a value that no path reads (ADR-0083).

These tests verify that:
  - Loop-invariant computations (builtins, constants) used by the loop are hoisted.
  - Loop-variant computations remain in the loop body.
  - Hoisted values survive across the back-edge (correct results).
  - Functions without self-loops are unaffected.
  - Guards on params whose type is preserved across the back-edge are hoisted.
  - Guards on params whose type is not preserved are kept in the loop body.
  - Raising instructions in blocks that neither dominate the hoist target nor
    feed the exit test are NOT hoisted.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.ast.menai_ast_prelude_injector import MenaiASTPreludeInjector
from menai.cfg.menai_cfg import (
    MenaiCFGPhiInstr,
    MenaiCFGSelfLoopTerm,
    result_id_in_instr,
    successor_ids,
    value_ids_in_instr,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    collect_functions,
    compute_dominators,
)
from menai.cfg.menai_cfg_licm import MenaiCFGLICM
from menai.menai_compiler import MenaiCompiler


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)

    return n


def _compile(src: str):
    """Compile Menai source and return the top-level CodeObject."""
    return MenaiCompiler().compile(src)


def _loop_function(code, name: str):
    """
    Return the code object holding the self-loop named `name`.

    A self-recursive letrec whose recursion is a tail call is lowered to a
    loop and then inlined into its caller, so the loop may not exist as a
    separate code object.  When no code object is named `name`, the code
    object that actually contains the loop (a backward jump) is returned.
    """
    queue = [code]
    while queue:
        co = queue.pop(0)
        if name in co.name:
            return co
        queue.extend(co.code_objects)

    queue = [code]
    while queue:
        co = queue.pop(0)
        if _self_loop_target(co) is not None:
            return co
        queue.extend(co.code_objects)

    return code


def _self_loop_target(code) -> int | None:
    """
    Return the instruction index of the loop entry point (the target of the
    back-edge), or None if there is no loop in the function.

    Handles both loop shapes: an unrotated loop ends with an unconditional
    backward JUMP, while a rotated loop ends with a conditional backward
    jump (the rotated test) back into the body.
    """
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode == int(Opcode.JUMP) and op.src0 < i:
            return op.src0

        if op.opcode in (int(Opcode.JUMP_IF_FALSE), int(Opcode.JUMP_IF_TRUE)) and op.src1 < i:
            return op.src1

    return None


def _loop_spans(code) -> list[tuple[int, int]]:
    """
    Return the (entry, back-edge) instruction indices of every loop in `code`.

    Both loop shapes are covered: an unrotated loop ends with an unconditional
    backward JUMP, a rotated one with a conditional backward jump.
    """
    spans: list[tuple[int, int]] = []
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode == int(Opcode.JUMP) and op.src0 < i:
            spans.append((op.src0, i))

        elif op.opcode in (int(Opcode.JUMP_IF_FALSE), int(Opcode.JUMP_IF_TRUE)) and op.src1 < i:
            spans.append((op.src1, i))

    return spans


class TestLoopInvariantComputationHoisting:
    """Loop-invariant computations used by the loop should be hoisted."""

    def test_loop_invariant_builtin_hoisted(self):
        """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1)
                              (integer+ acc (vector-length v))))))
                 (v (vector 1 2 3)))
          (loop 0 0))

        (vector-length v) is loop-invariant — v is a free var that never
        changes.  Its result is used by (integer+ acc ...) which is a
        self-loop arg, so it passes the use-def safety check.  It should
        be hoisted to the preamble.

        The builtin must be one that is never constant-folded.  A vector has
        no literal form, so (vector-length ...) always remains an instruction;
        a foldable builtin such as (string-length "hello") is folded away and
        leaves nothing for this test to observe.
        """
        src = """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1)
                              (integer+ acc (vector-length v))))))
                 (v (vector 1 2 3)))
          (loop 0 0))
        """
        code = _compile(src)
        loop_fn = _loop_function(code, "loop")
        assert _count_op(loop_fn, Opcode.VECTOR_LENGTH) == 1
        target = _self_loop_target(loop_fn)
        assert target is not None
        sl_idx = next(
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.VECTOR_LENGTH)
        )
        assert target > sl_idx, (
            "self-loop must skip the hoisted VECTOR_LENGTH"
        )

    def test_loop_invariant_constant_hoisted(self):
        """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc factor)))))
                 (factor 42))
          (loop 0 0))

        The constant 1 used by (integer+ i 1) is loop-invariant and its
        result is used by a self-loop arg.  Its LOAD_CONST should appear
        before the self-loop jump target.
        """
        src = """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc factor)))))
                 (factor 42))
          (loop 0 0))
        """
        code = _compile(src)
        loop_fn = _loop_function(code, "loop")
        target = _self_loop_target(loop_fn)
        assert target is not None
        # The LOAD_CONST for the constant 1 should be before the self-loop target.
        load_const_idx = next(
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.LOAD_CONST)
        )
        assert target > load_const_idx, (
            "self-loop must skip the hoisted constant"
        )

    def test_loop_variant_computation_kept_in_loop(self):
        """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc i))))))
          (loop 0 0))

        (integer+ acc i) is loop-variant — both acc and i change on each
        iteration.  The INTEGER_ADD for (integer+ acc i) should remain in
        the loop body (after the self-loop target).
        """
        src = """
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc i))))))
          (loop 0 0))
        """
        code = _compile(src)
        loop_fn = _loop_function(code, "loop")
        target = _self_loop_target(loop_fn)
        assert target is not None
        add_indices = [
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.INTEGER_ADD)
        ]
        assert len(add_indices) >= 2
        body_adds = [i for i in add_indices if i >= target]
        assert len(body_adds) >= 1, (
            "loop-variant INTEGER_ADD must remain in the loop body"
        )


    def test_function_without_self_loop_unaffected(self):
        """
        A function without a self-loop should not be modified by LICM.
        """
        src = """
        (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                 (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
          (even? 10))
        """
        code = _compile(src)
        even_fn = _loop_function(code, "even?")
        assert _self_loop_target(even_fn) is None

    def test_correct_results_with_hoisted_computation(self):
        """
        End-to-end: a loop with a hoisted computation should produce
        correct results.  (string-length "hello") = 5, accumulated 10 times
        = 50.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc (string-length s))))))
                 (s "hello"))
          (loop 0 0))
        """)
        assert result == 50

    def test_correct_results_with_hoisted_constant(self):
        """
        End-to-end: a loop with a hoisted constant should produce correct
        results.  factor=42 accumulated 10 times = 420.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1) (integer+ acc factor)))))
                 (factor 42))
          (loop 0 0))
        """)
        assert result == 420

    def test_nested_loop_invariant_hoisted(self):
        """
        A loop-invariant computation that depends on another loop-invariant
        value should also be hoisted.  (integer* (string-length s) factor)
        where both s and factor are free vars.

        Result: 5 * 42 = 210, accumulated 10 times = 2100.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (loop (integer+ i 1)
                              (integer+ acc (integer* (string-length s) factor))))))
                 (s "hello")
                 (factor 42))
          (loop 0 0))
        """)
        assert result == 2100

    def test_unchanged_param_computation_hoisted(self):
        """
        A computation that depends only on an unchanged param (one not
        reassigned by the self-loop) should be hoisted.

        (let ((loop
                  (lambda (i limit acc)
                    (if (integer>=? i limit)
                        acc
                        (loop (integer+ i 1) limit (integer+ acc limit))))))
          (loop 0 10 0))

        'limit' is not reassigned by the self-loop (only i and acc are).
        (integer+ acc limit) is NOT loop-invariant because acc changes.
        But any computation depending only on limit would be hoisted.
        Result: 10+10+...+10 (10 times) = 100.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i limit acc)
                    (if (integer>=? i limit)
                        acc
                        (loop (integer+ i 1) limit (integer+ acc limit))))))
          (loop 0 10 0))
        """)
        assert result == 100


class TestGuardHoisting:
    """Guard hoisting is now part of LICM — verify it still works."""




    def test_correct_results_after_guard_hoisting(self):
        """End-to-end: guard hoisting should not break correctness."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((sum-list
                  (lambda (lst acc)
                    (if (list-null? lst)
                        acc
                        (sum-list (list-rest lst) (integer+ acc (list-first lst)))))))
          (sum-list (list 1 2 3 4 5) 0))
        """)
        assert result == 15


    def test_exit_path_constants_correct_results(self):
        """
        End-to-end: the exit-path-constant function should produce correct
        results.  (loop (list 1 2 3) 0) checks if 0 < 1, 1 < 2, 2 < 3 —
        all true, so returns #t.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (lst prev)
                    (if (list-null? lst)
                        #t
                        (if (integer<? prev (list-first lst))
                            (loop (list-rest lst) (list-first lst))
                            #f)))))
          (loop (list 1 2 3) 0))
        """)
        assert result == True

    def test_exit_path_constant_false_correct_results(self):
        """
        End-to-end: when the ordering breaks, the function should return #f.
        (loop (list 1 3 2) 0) — 0 < 1, 1 < 3, 3 < 2 is false → returns #f.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (lst prev)
                    (if (list-null? lst)
                        #t
                        (if (integer<? prev (list-first lst))
                            (loop (list-rest lst) (list-first lst))
                            #f)))))
          (loop (list 1 3 2) 0))
        """)
        assert result == False


    def test_conditional_invariant_correct_results(self):
        """
        End-to-end: the conditional-invariant function should produce
        correct results.  On even iterations, acc += string-length("hello") = 5.
        Iterations 0,2,4,6,8 add 5 (5 * 5 = 25), iterations 1,3,5,7,9 add 0.
        Result: 25.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i acc)
                    (if (integer>=? i 10)
                        acc
                        (if (integer=? (integer% i 2) 0)
                            (loop (integer+ i 1) (integer+ acc (string-length s)))
                            (loop (integer+ i 1) acc)))))
                 (s "hello"))
          (loop 0 0))
        """)
        assert result == 25

    def test_phi_back_edge_guard_correct_results(self):
        """
        End-to-end: a loop with a phi-based back-edge for acc should
        produce correct results after guard hoisting.

        Elements at even indices (0, 2, 4) are 10, 30, 50.
        The loop goes from index 4 down to 0, prepending even-index elements.
        Result: [10, 30, 50].
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((loop
                  (lambda (i acc)
                    (if (integer<? i 0)
                        (list->vector acc)
                        (let ((elem (vector-nth v i)))
                          (loop (integer- i 1)
                                (if (integer=? (integer% i 2) 0)
                                    (list-prepend acc elem)
                                    acc))))))
                 (v (vector 10 20 30 40 50)))
          (loop (integer- (vector-length v) 1) (list)))
        """)
        assert str(result) == "[10, 30, 50]"


class TestRaisingInstructionHoisting:
    """
    A raising instruction is hoisted only from a block that executes on every
    iteration.  Hoisting one from a block that does not would make it execute
    on iterations that previously skipped it, which can make a program raise
    where it previously completed (ADR-0083).
    """

    def test_raising_instruction_in_non_dominating_block_not_hoisted(self):
        """
        The division sits behind (integer>? n 100), which is never true for
        n in 0..3, so it never executes.  Its operands are loop-invariant
        (100 is a constant and d is a free var), so it is a candidate for
        hoisting, but its block does not execute on every iteration.  It must
        stay in the loop body.
        """
        src = """
        (let ((d 0))
          (let ((loop (lambda (n)
                           (if (integer=? n 0)
                               42
                               (if (integer>? n 100)
                                   (loop (integer- n (integer/ 100 d)))
                                   (loop (integer- n 1)))))))
            (loop 3)))
        """
        code = _compile(src)
        loop_fn = _loop_function(code, "loop")
        target = _self_loop_target(loop_fn)
        assert target is not None
        div_indices = [
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.INTEGER_DIV)
        ]
        assert div_indices, "the INTEGER_DIV must be present"
        hoisted = [di for di in div_indices if di < target]
        assert not hoisted, (
            "a raising instruction in a block that does not execute on every "
            "iteration must not be hoisted into the preamble"
        )

    def test_raising_instruction_not_executed_correct_results(self):
        """
        End-to-end: the guarded division never executes, so the program
        returns 42.  Before the fix, LICM hoisted the division into the
        preamble, where it executed unconditionally on entry and raised
        division by zero.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((d 0))
          (let ((loop (lambda (n)
                           (if (integer=? n 0)
                               42
                               (if (integer>? n 100)
                                   (loop (integer- n (integer/ 100 d)))
                                   (loop (integer- n 1)))))))
            (loop 3)))
        """)
        assert result == 42

    def test_raising_instruction_in_loop_body_kept_with_its_reader(self):
        """
        A raising instruction in the loop body stays in the loop body.

        (integer/ 100 d) is an operand of the self-loop argument, so its block
        is on the back-edge path and executes on every iteration.  It still does
        not dominate the hoist target: the exit test runs before the body, so a
        loop that exits immediately runs the preamble without ever evaluating the
        division.  Hoisting it would make the division a read on that path, and
        the program would raise where it previously returned (ADR-0083).
        """
        src = """
        (let ((d 1))
          (let ((loop (lambda (n acc)
                           (if (integer=? n 0)
                               acc
                               (loop (integer- n 1) (integer+ acc (integer/ 100 d)))))))
            (loop 3 0)))
        """
        code = _compile(src)
        loop_fn = _loop_function(code, "loop")
        target = _self_loop_target(loop_fn)
        assert target is not None
        div_indices = [
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.INTEGER_DIV)
        ]
        assert len(div_indices) == 1, "the INTEGER_DIV must be present exactly once"
        assert div_indices[0] >= target, (
            "a raising instruction in a block that does not dominate the hoist "
            "target must stay in the loop body"
        )

    def test_raising_instruction_on_every_iteration_correct_results(self):
        """
        End-to-end: hoisting the division is sound here because it executes on
        every iteration.  100 / 1 = 100, accumulated 3 times = 300.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((d 1))
          (let ((loop (lambda (n acc)
                           (if (integer=? n 0)
                               acc
                               (loop (integer- n 1) (integer+ acc (integer/ 100 d)))))))
            (loop 3 0)))
        """)
        assert result == 300

    def test_struct_field_read_in_non_dominating_block_not_hoisted(self):
        """
        An indexed struct field read raises when its receiver is not a struct.
        It sits behind a struct type test here, so its operands are
        loop-invariant but its block does not execute on every iteration.  It
        must stay in the loop body.
        """
        code = _compile(STRUCT_FIELD_LOOP_SRC)
        loop_fn = _loop_function(code, "loop")
        target = _self_loop_target(loop_fn)
        assert target is not None
        read_indices = [
            i for i, instr in enumerate(loop_fn.instructions)
            if unpack_instruction(instr).opcode in (
                int(Opcode.STRUCT_GET_INDEXED), int(Opcode.STRUCT_WITH_INDEXED))
        ]
        assert read_indices, "the indexed struct read must be present"
        hoisted = [ri for ri in read_indices if ri < target]
        assert not hoisted, (
            "a raising struct field read in a block that does not dominate the "
            "hoist target must not be hoisted into the preamble"
        )

    def test_struct_field_read_on_non_struct_correct_results(self):
        """
        End-to-end: for the #none receiver the struct arm never matches and the
        accumulator's initial value is returned; for the Point it adds the x
        field.
        """
        from menai import Menai

        assert Menai().evaluate(STRUCT_FIELD_LOOP_SRC) == [0, 1]


STRUCT_FIELD_LOOP_SRC = """
(let ((Point (struct (x y)))
      (items (list #none (Point 1 2)))
      (loop (lambda (n p acc)
              (if (integer=? n 0)
                  acc
                  (loop (integer- n 1)
                        p
                        (match p
                          ((: Point x y) (integer+ acc x))
                          (_ acc)))))))
  (list (loop 1 (list-nth items 0) 0)
        (loop 1 (list-nth items 1) 0)))
"""


class TestGuardPlacementDecidesWhetherAValueIsRead:
    """
    A hoisted guard must not fire on a path that never reads the value it checks.

    The smallest case is a loop that exits on its first test, whose body reads a
    value of the wrong type.  Nothing is wrong with the program: the read never
    happens, so the result is the accumulator's initial value.  A guard hoisted
    out of the body into the preamble executes before the exit test and turns
    that result into a raised error (ADR-0083).
    """

    SRC = """
    (let ((f (lambda (n s)
               (let ((loop (lambda (pos acc)
                             (if (integer>=? pos n)
                                 acc
                                 (loop (integer+ pos 1)
                                       (integer+ acc (string-length s)))))))
                 (loop 10 0)))))
      (f 0 42))
    """

    def test_zero_trip_loop_returns_its_initial_accumulator(self):
        """
        (f 0 42) passes an integer where string-length wants a string, but the
        loop's body never runs: pos starts at 10 and 10 >= 0, so the exit test
        takes the accumulator's initial value.  The result is 0.
        """
        from menai import Menai

        assert Menai().evaluate(self.SRC) == 0

class TestLoopCarriedValueGuardHoisting:
    """
    A guard on a loop-carried value is rewritten, not moved.

    A MenaiIRLoop carries its variables in phi nodes in the loop header, not in
    the function's params.  A guard on such a phi cannot be hoisted: the phi is
    assigned in the header, so any block the guard could move to precedes that
    assignment and would read the phi's register before it is written.

    The guard is redundant instead.  The phi holds its initial value on the
    first iteration and the back-edge value on every later one, so when the
    back-edge value already has the guarded type, only the first iteration
    needs checking.  Guarding the phi's initial value in the preamble does
    that once, and the guard on the phi is dropped.
    """


    def test_guard_on_loop_carried_phi_correct_results(self):
        """End-to-end: rewriting the guard must not change the result."""
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((scan
                  (lambda (s start)
                    (let ((loop
                           (lambda (pos acc)
                             (if (integer>=? pos (string-length s))
                                 acc
                                 (loop (integer+ pos 1)
                                       (integer+ acc 1))))))
                      (loop start 0))))
              (result-type (struct (value)))
              (make-result (lambda (v) (result-type v))))
          (scan "abc" (struct-get (make-result 0) 'value)))
        """)
        assert result == 3





AVAILABILITY_SRC = """
(let ((cube (struct (up down front back left right)))
      (solved (lambda () (cube (vector 0 0 0 0) (vector 1 1 1 1)
                               (vector 2 2 2 2) (vector 3 3 3 3)
                               (vector 4 4 4 4) (vector 5 5 5 5))))
      (read-face (lambda (c)
                   (let ((loop (lambda (i acc)
                                 (if (integer>=? i 4)
                                     acc
                                     (loop (integer+ i 1)
                                           (integer+ acc (vector-nth (struct-get c 'up) i)))))))
                     (loop 0 0)))))
  (read-face (solved)))
"""


def _operand_is_available(func) -> bool:
    """
    Return True if every non-phi operand is defined before it is read.

    An operand is available when its definition is earlier in the same block,
    or in a block that dominates the reading block.  A phi is skipped: its
    operands are read where control enters from each predecessor, not at the
    phi's own position.
    """
    live = _reachable_block_ids(func)
    dom = compute_dominators(func)
    def_block: dict[int, int] = {}
    def_position: dict[int, int] = {}
    for block in func.blocks:
        for position, instr in enumerate(block.instrs):
            result_id = result_id_in_instr(instr)
            if result_id is not None:
                def_block[result_id] = block.id
                def_position[result_id] = position

    for block in func.blocks:
        if block.id not in live:
            continue

        for position, instr in enumerate(block.instrs):
            if isinstance(instr, MenaiCFGPhiInstr):
                continue

            for value_id in value_ids_in_instr(instr):
                where = def_block.get(value_id)
                if where is None:
                    continue

                if where == block.id:
                    if def_position[value_id] > position:
                        return False

                elif where not in dom[block.id]:
                    return False

    return True


def _reachable_block_ids(func) -> set[int]:
    """Return the ids of blocks reachable from the entry."""
    by_id = {block.id: block for block in func.blocks}
    seen: set[int] = set()
    stack = [func.entry().id]
    while stack:
        block_id = stack.pop()
        if block_id in seen or block_id not in by_id:
            continue

        seen.add(block_id)
        stack.extend(successor_ids(by_id[block_id].terminator))

    return seen


class TestHoistedOperandAvailability:
    """
    A hoisted instruction may read only values that exist at the hoist target.

    Loop invariance says a value does not change between iterations; it does
    not say the value has been computed where the instruction would run.  An
    instruction whose operand is defined inside the loop stays where it is,
    because hoisting it would read a register nothing has written.
    """

    def test_struct_field_read_operands_available(self):
        """
        Every non-phi operand is defined before it is read, either earlier in
        its own block or in a block that dominates the read.
        """
        funcs = collect_functions(MenaiCompiler().compile_to_cfg(AVAILABILITY_SRC))
        assert all(_operand_is_available(func) for func in funcs), (
            "a hoisted instruction reads an operand that is not yet computed"
        )


INVARIANT_TEST_LOOP_SRC = """
(let ((even (lambda (n)
              (if (integer=? n 0)
                  #t
                  (if (integer=? n 1) (even n) (odd n)))))
      (odd (lambda (n)
             (if (integer=? n 0) #f (even n)))))
  (even 10))
"""


def _cfg_before_cfg_passes(compiler, src: str):
    """
    Build the CFG for `src` without running any CFG optimisation pass.

    The pass under test is then the only thing that has shaped the CFG, so a
    block it empties cannot have been emptied by an earlier pass.
    """
    desugarer = compiler._ast_desugarer
    desugarer.temp_counter = MenaiASTPreludeInjector.prelude_temp_count()
    desugared = desugarer.desugar(compiler.compile_to_resolved_ast(src))
    desugared = MenaiASTPreludeInjector.wrap(desugared)
    for ast_pass in compiler.ast_passes:
        desugared = ast_pass.optimize(desugared)
    ir = compiler._ir_builder.build(desugared)
    ir = compiler._run_optimization_passes(ir, compiler.ir_passes)
    return compiler._cfg_builder.build(ir)


def _back_edges_landing_on_empty_block(func) -> list[int]:
    """Return the ids of blocks a back edge names that hold only a terminator."""
    empty = {
        block.id for block in func.blocks
        if not block.instrs
    }
    return [
        block.terminator.target
        for block in func.blocks
        if isinstance(block.terminator, MenaiCFGSelfLoopTerm)
        and block.terminator.target in empty
    ]


class TestBackEdgeTargetStaysNonEmpty:
    """
    A block a back edge names must keep at least one instruction.

    Empty-block bypass cannot run once loops are rotated, so a pass that empties
    such a block leaves a shape nothing later can repair: the loop is entered
    through a block that exists only to jump.  Loop-invariant code motion empties
    the loop-entry block when the loop's test is itself invariant, so it must
    decline that hoist instead of leaving the block empty.
    """

    def test_invariant_test_not_hoisted_out_of_back_edge_target(self):
        """
        A function-level self-loop keeps its test in the block the back edge names.

        A self-recursive lambda that shares its binding group with a sibling is
        not converted to an inline loop, so its recursion stays a self-loop whose
        header is the function's own entry block.  That header holds parameters
        and no phi, so nothing keeps an invariant test in it: hoisting the test
        out leaves the entry with nothing but its terminator.
        """
        compiler = MenaiCompiler()
        cfg = _cfg_before_cfg_passes(compiler, INVARIANT_TEST_LOOP_SRC)
        cfg, _changed = MenaiCFGLICM().optimize(cfg, MenaiCFGContext())
        empty_targets = [
            target
            for func in collect_functions(cfg)
            for target in _back_edges_landing_on_empty_block(func)
        ]
        assert not empty_targets, (
            f"loop-invariant code motion left block(s) {empty_targets} empty that a "
            f"back edge names"
        )
