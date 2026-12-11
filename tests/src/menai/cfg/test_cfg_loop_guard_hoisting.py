"""
Tests for loop-invariant guard hoisting via the LICM pass.

When a function contains a self-loop, a loop-invariant guard is hoisted into a
preamble block by the LICM pass only when the block holding it dominates the
hoist target, so that the guard executes on every path that runs the preamble
and on no path that does not.  The self-loop's jump target is set to the
loop-entry block (skipping the preamble), so a hoisted guard executes once on
function entry rather than on every iteration.

A guard in a loop-body block that does not dominate the hoist target stays
where its reader is.  The zero-trip path runs the preamble and no iteration at
all, so a guard hoisted out of the body would fire on a path that never reads
the value it checks (ADR-0083).

These tests compile Menai source and inspect the resulting bytecode to verify
that:
  - Loop-invariant guards whose block dominates the hoist target are hoisted
    (the self-loop jump skips them).
  - Non-loop-invariant guards, and guards whose block does not dominate the
    hoist target, are kept in the loop body.
  - Functions without self-loops are unaffected.
  - The compiled code produces correct results.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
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


def _find_assert(code, opcode, slot) -> int | None:
    """
    Return the instruction index of the first ASSERT_* opcode checking
    the given slot, or None if not found.
    """
    for i, instr in enumerate(code.instructions):
        op = unpack_instruction(instr)
        if op.opcode == int(opcode) and op.src0 == slot:
            return i

    return None


def _find_assert_opcode(code, opcode) -> int | None:
    """
    Return the instruction index of the first ASSERT_* opcode, or None.

    Used where the guarded slot is not fixed by the test's intent, so that the
    assertion does not depend on slot allocation.
    """
    for i, instr in enumerate(code.instructions):
        if unpack_instruction(instr).opcode == int(opcode):
            return i

    return None


def _find_all_asserts(code, opcode) -> list[int]:
    """Return the instruction indices of every occurrence of an ASSERT_* opcode."""
    return [
        i for i, instr in enumerate(code.instructions)
        if unpack_instruction(instr).opcode == int(opcode)
    ]


class TestLoopInvariantGuardHoisting:
    """Loop-invariant guards in self-loop functions should be hoisted."""

    def test_type_preserving_param_guard_hoisted(self):
        """
        (let ((apply-moves
                  (lambda (cube moves)
                    (if (list-null? moves)
                        cube
                        (apply-moves (apply-move cube (list-first moves))
                                     (list-rest moves)))))
                 (apply-move (lambda (cube move) move)))
          (apply-moves 0 (list 1 2 3)))

        'moves' is reassigned via list-rest (list -> list).  The back-edge
        type proves the guard holds from the second iteration onwards, but the
        first iteration's value is whatever the caller passed, so the guard
        cannot be dropped.  It stays in the loop entry, where it checks the
        first iteration before the loop body runs.

        'moves' is fed by 'flip', whose return type is ambiguous, so the
        parameter's type is not provable and the guard is inserted.
        """
        src = """
        (let ((apply-moves
                  (lambda (cube moves)
                    (if (list-null? moves)
                        cube
                        (apply-moves (apply-move cube (list-first moves))
                                     (list-rest moves)))))
                 (apply-move (lambda (cube move) move))
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1))))))
          (apply-moves 0 (flip 3)))
        """
        code = _compile(src)
        am = _loop_function(code, "apply-moves")
        target = _self_loop_target(am)
        assert target is not None
        guard_indices = _find_all_asserts(am, Opcode.ASSERT_LIST)
        assert guard_indices, "the ASSERT_LIST guard must be present"
        assert any(gi >= target for gi in guard_indices), (
            "a guard on a reassigned param must be re-checked inside the "
            "loop, because the back-edge says nothing about the first "
            "iteration's value"
        )

    def test_free_var_guard_hoisted(self):
        """
        (let ((search-loop
                  (lambda (bound max-depth)
                    (if (integer>? bound max-depth)
                        (list 1)
                        (search-loop (integer+ bound 1))))))
          (search-loop 0 100))

        'max-depth' is passed through unchanged by the self-loop (the
        back-edge hands it back to itself), so its ASSERT_INTEGER guard is
        loop-invariant and is hoisted into the preamble.

        'bound' is reassigned, so its guard cannot be hoisted and stays in the
        loop, where it is re-checked each iteration.

        Both params are fed by 'flip', whose return type is ambiguous, so
        their types are not provable and the guards are inserted.
        """
        src = """
        (let ((search-loop
                  (lambda (bound max-depth)
                    (if (integer>? bound max-depth)
                        (list 1)
                        (search-loop (integer+ bound 1) max-depth))))
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1))))))
          (search-loop (flip 3) (flip 4)))
        """
        code = _compile(src)
        sl = _loop_function(code, "search-loop")
        target = _self_loop_target(sl)
        assert target is not None
        guard_indices = _find_all_asserts(sl, Opcode.ASSERT_INTEGER)
        hoisted = [gi for gi in guard_indices if gi < target]
        in_loop = [gi for gi in guard_indices if gi >= target]
        assert hoisted, "the max-depth guard must be hoisted into the preamble"
        assert in_loop, (
            "the bound guard must stay inside the loop, because the "
            "back-edge says nothing about the first iteration's value"
        )

    def test_non_type_preserving_param_guard_kept_in_loop(self):
        """
        (let ((search-loop
                  (lambda (bound)
                    (if (integer>? bound 100)
                        (list 1)
                        (search-loop (struct-get (make-result bound) 'value)))))
                 (make-result (struct (value))
                   (lambda (v) (make-result v))))
          (search-loop 0))

        'bound' is reassigned via struct-get (unknown result type), so the
        ASSERT_INTEGER guard on 'bound' is NOT loop-invariant.  It should
        remain in the loop body and be re-executed on every iteration.
        """
        src = """
        (let ((result-type (struct (value)))
                 (make-result (lambda (v) (result-type v)))
                 (search-loop
                  (lambda (bound)
                    (if (integer>? bound 100)
                        (list 1)
                        (search-loop (struct-get (make-result bound) 'value))))))
          (search-loop 0))
        """
        code = _compile(src)
        sl = _loop_function(code, "search-loop")
        # The guard is not hoisted out of the loop.  The loop is rotated, so
        # the guard appears twice: once in the entry test and once in the
        # rotated test at the bottom of the loop.  Both execute inside the
        # loop, so the guard is re-checked on every iteration.
        assert _count_op(sl, Opcode.ASSERT_INTEGER) == 2
        target = _self_loop_target(sl)
        assert target is not None
        guard_indices = [
            i for i, instr in enumerate(sl.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.ASSERT_INTEGER)
        ]
        assert any(gi >= target for gi in guard_indices), (
            "the non-loop-invariant ASSERT_INTEGER guard must be re-executed "
            "inside the loop"
        )

    def test_function_without_self_loop_unaffected(self):
        """
        A function without a self-loop should not be modified by the
        hoisting pass.  Guards should remain in their original positions.

        Uses a mutually recursive letrec so that the functions cannot be
        inlined and survive to the CFG stage.  'even?' calls 'odd?' (not
        itself), so it has no self-loop.

        'n' is fed by 'flip', whose return type is ambiguous, so the guard
        is inserted.
        """
        src = """
        (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                 (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1)))))
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1))))))
          (even? (flip 10)))
        """
        code = _compile(src)
        even_fn = _loop_function(code, "even?")
        assert _count_op(even_fn, Opcode.ASSERT_INTEGER) == 1
        assert _self_loop_target(even_fn) is None

    def test_correct_results_after_hoisting(self):
        """
        End-to-end: a self-recursive function that uses list operations
        should produce correct results after guard hoisting.
        """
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

    def test_correct_results_with_free_var(self):
        """
        End-to-end: a self-recursive function with a free var that is not
        reassigned should produce correct results after guard hoisting.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((count-down
                  (lambda (n limit)
                    (if (integer<=? n limit)
                        n
                        (count-down (integer- n 1) limit)))))
          (count-down 10 0))
        """)
        assert result == 0


class TestGuardHoistingFromNonEntryBlocks:
    """
    A guard is hoisted only when its block dominates the hoist target.

    A block that dominates every back edge still leaves the zero-trip path
    uncovered: that path runs the preamble, so a guard the preamble holds fires
    there, while the read it protects does not (ADR-0083).
    """

    def test_free_var_guard_in_loop_body_peeled_to_first_iteration(self):
        """
        A self-recursive function where a free var is first used inside a
        conditional branch (not the entry block).

        The guard on that free var is loop-invariant, but its block does not
        dominate the hoist target: the exit test is tested before the branch is
        entered, so an iteration that exits immediately reaches the preamble
        without passing through the block.  Hoisting the guard would make it
        fire on that path, where the value it checks is never read (ADR-0083).

        The guard therefore waits until the loop has entered and is peeled onto
        the body edge of the entry test: it runs once, on the first iteration,
        and every later iteration reads a value the first one already checked.
        It must not run before the entry test, and must not be repeated by the
        rotated test at the back edge.

        (let ((scan
                  (lambda (i)
                    (if (integer>=? i len)
                        i
                        (if (string=? (string-nth s i) "-")
                            (scan (integer+ i 1))
                            (scan (integer+ i 1))))))
                 (len 10)
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1)))))
                 (s (flip 3)))
          (scan 0))

        's' is a free var (captured), never reassigned.  Its ASSERT_STRING
        guard is inserted in the loop body (after the branch), not in the
        entry block.

        's' is fed by 'flip', whose return type is ambiguous, so the free
        var's type is not provable and the guard is inserted.
        """
        src = """
        (let ((scan
                  (lambda (i)
                    (if (integer>=? i len)
                        i
                        (if (string=? (string-nth s i) "-")
                            (scan (integer+ i 1))
                            (scan (integer+ i 1))))))
                 (len 10)
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (list 1) (flip (integer- n 1)))))
                 (s (flip 3)))
          (scan 0))
        """
        code = _compile(src)
        scan = _loop_function(code, "scan")
        assert _count_op(scan, Opcode.ASSERT_STRING) == 1
        target = _self_loop_target(scan)
        assert target is not None
        # The guard's slot depends on slot allocation, so locate it by opcode
        # rather than by a hard-coded slot number.
        guard_idx = _find_assert_opcode(scan, Opcode.ASSERT_STRING)
        assert guard_idx is not None

        # The body starts at the back-edge target, so a guard before it runs on
        # the first iteration only.  A guard at or after it would be inside the
        # loop and re-checked on every iteration.
        assert guard_idx < target, (
            "a loop-invariant guard must be peeled past the entry test and "
            "before the loop body, so it runs once per entry rather than once "
            "per iteration"
        )

        nth_idx = next(
            i for i, instr in enumerate(scan.instructions)
            if unpack_instruction(instr).opcode == int(Opcode.STRING_NTH)
        )
        assert guard_idx < nth_idx, (
            "the guard must precede the read it protects"
        )

    def test_correct_results_with_hoisted_body_guard(self):
        """
        End-to-end: a self-recursive function with a loop-invariant guard
        in the loop body should produce correct results after hoisting.
        """
        from menai import Menai
        menai = Menai()

        result = menai.evaluate("""
        (let ((count-chars
                  (lambda (i)
                    (if (integer>=? i (string-length text))
                        i
                        (count-chars (integer+ i 1)))))
                 (text "hello world"))
          (count-chars 0))
        """)
        assert result == 11


class TestGuardOnReassignedParameterStaysInLoop:
    """
    A guard on a value a back edge rebinds is re-executed on every iteration.

    The peeled block runs on the first iteration only, so a check moved there
    would speak for the value the first iteration saw and leave every later
    iteration's value unchecked — the failure ADR-0083 forbids.  A parameter is
    the case that hides, because when the loop is not the whole function its
    parameter definition sits outside the loop region and looks invariant.
    """

    def test_reassigned_parameter_guard_not_peeled(self):
        """
        'mask' and 'table' are both parameters of a loop that is not the
        function's entry block, and the back edge rebinds both.  Their
        ASSERT_INTEGER guard must stay inside the loop.

        (let ((build (lambda (mask table)
                       (if (integer>=? mask 4)
                           table
                           (build (integer+ mask 1)
                                  (vector-with table mask (integer-bit-and mask 1))))))
              (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
              (flop (lambda (n) (if (integer<=? n 0) (vector 0) (flip (integer- n 1))))))
          (build (flip 2) (flop 2)))

        'table' is fed by 'flop', whose return type is ambiguous, so the
        guard on it cannot be deleted.
        """
        src = """
        (let ((build
                  (lambda (mask table)
                    (if (integer>=? mask 4)
                        table
                        (build
                          (integer+ mask 1)
                          (vector-with table mask (integer-bit-and mask 1))))))
                 (flip (lambda (n) (if (integer<=? n 0) 0 (flop (integer- n 1)))))
                 (flop (lambda (n) (if (integer<=? n 0) (vector 0) (flip (integer- n 1))))))
          (build (flip 2) (flop 2)))
        """
        code = _compile(src)
        build = _loop_function(code, "build")
        target = _self_loop_target(build)
        assert target is not None
        guard_indices = _find_all_asserts(build, Opcode.ASSERT_VECTOR)
        assert guard_indices, "the guard on the reassigned parameter is present"
        assert any(gi >= target for gi in guard_indices), (
            "a guard on a value the back edge rebinds must be re-executed "
            "inside the loop, because the peeled block speaks only for the "
            "first iteration's value"
        )
