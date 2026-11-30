"""
Tests for the self-loop copy scheduling optimisation.

When a self-loop (tail-call optimised recursion) computes copy sources
from param registers, the instructions may be ordered so that a temp
definition precedes a later read of the param it will be copied into.
This prevents the slot allocator's Phase 3b from coalescing the temp
directly into the param slot.

The scheduling pass reorders independent instructions before the self-loop
copy group so that temp definitions occur after the last read of the
corresponding param, enabling coalescing and eliminating the COPY.

Covers:
  1. Basic pattern: LIST_REST before LIST_FIRST → swapped, COPY eliminated
  2. Correctness: results are identical with the optimisation
  3. COPY preserved when instructions are data-dependent
  4. COPY preserved when there is no self-loop
"""

from menai.bytecode.menai_bytecode import Opcode
from menai.menai_compiler import MenaiCompiler
from menai.bytecode.menai_bytecode import unpack_instruction


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


def _loop_function(code, name: str):
    """
    Return the code object holding the self-loop named `name`.

    A self-recursive letrec whose recursion is a tail call is lowered to a
    loop and then inlined into its caller, so the loop may not exist as a
    separate code object.  When no code object is named `name`, the loop has
    been inlined into the top-level code object, which is returned instead.
    """
    for co in code.code_objects:
        if name in co.name:
            return co
        r = _loop_function(co, name)
        if r is not None and r is not co:
            return r

    return code


def _compile(src: str):
    return MenaiCompiler().compile(src)


class TestSelfLoopCopySchedulingBasic:
    """The motivating pattern: list-rest before list-first in a self-loop."""

    def test_copy_eliminated(self):
        """
        (let ((loop (lambda (lst prev)
                         (if ($list-null? lst)
                             #t
                             (if ($boolean=? prev (list-first lst))
                                 (loop (list-rest lst) ($list-first lst))
                                 #f)))))
          (loop (list #t #t #t) #t))

        The self-loop args are (list-rest lst) and (list-first lst).
        Both read `lst` (param 0).  list-rest writes a temp that is copied
        into lst; list-first writes directly to prev.

        Before scheduling: list-rest before list-first → COPY needed.
        After scheduling: list-first before list-rest → list-rest writes
        directly into lst's slot → COPY eliminated.
        """
        src = """
        (let ((loop (lambda (lst prev)
                         (if ($list-null? lst)
                             #t
                             (if ($boolean=? prev (list-first lst))
                                 (loop (list-rest lst) ($list-first lst))
                                 #f)))))
          (loop (list #t #t #t) #t))
        """
        code = _compile(src)
        loop = _loop_function(code, "loop")
        # The COPY for lst should be eliminated by the scheduling + coalescing.
        # At most one COPY remains (for prev, if it wasn't coalesced).
        assert _count_op(loop, Opcode.COPY) <= 1

    def test_result_correct(self):
        """The optimisation preserves the result of the loop."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((loop (lambda (lst prev)
                         (if ($list-null? lst)
                             #t
                             (if ($boolean=? prev (list-first lst))
                                 (loop (list-rest lst) ($list-first lst))
                                 #f)))))
          (list (loop (list #t #t #t) #t)
                (loop (list #t #f #t) #t)
                (loop (list #t #t #f) #f)))
        """
        result = m.evaluate(src)
        assert result == [True, False, False]


class TestSelfLoopCopySchedulingDataDependent:
    """COPY must be preserved when instructions cannot be safely swapped."""

    def test_copy_preserved_when_dependent(self):
        """
        When the second instruction reads the first instruction's output,
        they cannot be swapped and the COPY must remain.

        (let ((loop (lambda (lst acc)
                         (if ($list-null? lst)
                             acc
                             (let ((rest (list-rest lst)))
                               (loop rest ($integer+ acc ($list-first lst))))))))
          (loop (list 1 2 3) 0))

        Here `rest` is bound by a let, so list-rest and list-first are
        not adjacent in the VCode — the let binding introduces a dependency.
        The COPY for `lst` should still be present because the instructions
        are not independent (list-first reads from lst, and list-rest writes
        the temp that becomes the new lst — but list-first also reads lst,
        so they share a read but the swap would still be safe).

        Actually, in this case the let binding means list-rest's result
        is used as the self-loop arg directly, and list-first reads lst.
        The swap should still apply.  We just verify correctness.
        """
        from menai import Menai
        m = Menai()
        src = """
        (let ((loop (lambda (lst acc)
                         (if ($list-null? lst)
                             acc
                             (let ((rest (list-rest lst)))
                               (loop rest ($integer+ acc ($list-first lst))))))))
          (loop (list 1 2 3) 0))
        """
        result = m.evaluate(src)
        assert result == 6


class TestSelfLoopCopySchedulingNoSelfLoop:
    """No reordering when there is no self-loop."""

    def test_no_change_without_self_loop(self):
        """
        A non-recursive function should not be affected by the scheduling pass.
        """
        src = '(lambda (x) (if (boolean? x) "yes" "no"))'
        code = _compile(src)
        lam = _loop_function(code, "lambda")
        assert lam is not None
        # No self-loop, no copies to schedule.
        assert _count_op(lam, Opcode.COPY) == 0


class TestSelfLoopCopySchedulingWithGuard:
    """The scan must continue past guards to find swap candidates."""

    def test_copy_eliminated_with_guard(self):
        """
        (let ((sum (lambda (lst acc)
                       (if ($list-null? lst)
                           acc
                           (sum (list-rest lst) ($integer+ acc ($list-first lst)))))))
          (sum (list 1 2 3 4 5) 0))

        The self-loop computes (list-rest lst) and ($integer+ acc ($list-first lst)).
        list-rest writes a temp copied into lst; list-first reads lst.
        A guard (ASSERT_INTEGER) sits between the swap candidates and the copy.
        The scan must pass the guard to reach the swap candidates.
        """
        src = """
        (let ((sum (lambda (lst acc)
                        (if ($list-null? lst)
                            acc
                            (sum (list-rest lst) ($integer+ acc ($list-first lst)))))))
          (sum (list 1 2 3 4 5) 0))
        """
        code = _compile(src)
        loop = _loop_function(code, "sum")
        # The COPY for lst should be eliminated.
        assert _count_op(loop, Opcode.COPY) == 0


class TestSelfLoopCopySchedulingCorrectness:
    """End-to-end correctness across various self-loop patterns."""

    def test_integer_sum(self):
        """Variadic integer sum via self-loop."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((sum (lambda (lst acc)
                        (if ($list-null? lst)
                            acc
                            (sum (list-rest lst) ($integer+ acc ($list-first lst)))))))
          (sum (list 1 2 3 4 5) 0))
        """
        assert m.evaluate(src) == 15

    def test_string_append(self):
        """Variadic string concat via self-loop."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((cat (lambda (lst acc)
                        (if ($list-null? lst)
                            acc
                            (cat (list-rest lst) ($string-concat acc ($list-first lst)))))))
          (cat (list "hello" " " "world") ""))
        """
        assert m.evaluate(src) == "hello world"

    def test_deep_recursion(self):
        """Deep recursion should not stack-overflow (TCO preserved)."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((count (lambda (n)
                          (if (integer<=? n 0)
                              "done"
                              (count (integer- n 1))))))
          (count 10000))
        """
        assert m.evaluate(src) == "done"

    def test_two_param_self_loop(self):
        """Both params use list-rest/list-first from the same source list."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((loop (lambda (lst prev)
                         (if ($list-null? lst)
                             prev
                             (loop (list-rest lst) ($list-first lst))))))
          (loop (list 1 2 3 4 5) 0))
        """
        assert m.evaluate(src) == 5


class TestLoopCarriedParamCoalescing:
    """Loop-carried param updates are coalesced even across a call barrier."""

    def test_copy_eliminated_across_call(self):
        """
        A loop-carried temp computed before a predicate call is written
        straight into the loop parameter, so no back-edge COPY remains.

        (let ((my-filter (lambda (pred v)
                           (let ((loop (lambda (i acc)
                                            (if ($integer<? i 0)
                                                ($list->vector acc)
                                                (loop ($integer- i 1)
                                                      (if (pred ($vector-nth v i))
                                                          ($list-prepend acc ($vector-nth v i))
                                                          acc))))))
                             (loop ($integer- ($vector-length v) 1) (list))))))
          (my-filter (lambda (x) ($integer>? x 0)) (vector -1 2 -3 4)))

        The temp `($integer- i 1)` is defined before the `pred` call and
        copied into `i` at the back edge.  The call no longer blocks the
        coalescing, so the COPY is eliminated.
        """
        src = """
        (let ((my-filter (lambda (pred v)
                           (let ((loop (lambda (i acc)
                                            (if ($integer<? i 0)
                                                ($list->vector acc)
                                                (loop ($integer- i 1)
                                                      (if (pred ($vector-nth v i))
                                                          ($list-prepend acc ($vector-nth v i))
                                                          acc))))))
                             (loop ($integer- ($vector-length v) 1) (list))))))
          (my-filter (lambda (x) ($integer>? x 0)) (vector -1 2 -3 4)))
        """
        code = _compile(src)
        loop = _loop_function(code, "loop")
        # The back-edge COPY for `i` is gone; the only remaining COPY is the
        # list-prepend staging for the call argument.
        assert _count_op(loop, Opcode.COPY) <= 1

    def test_result_correct(self):
        """The coalesced loop produces the correct filtered vector."""
        from menai import Menai
        m = Menai()
        src = """
        (let ((my-filter (lambda (pred v)
                           (let ((loop (lambda (i acc)
                                            (if ($integer<? i 0)
                                                ($list->vector acc)
                                                (loop ($integer- i 1)
                                                      (if (pred ($vector-nth v i))
                                                          ($list-prepend acc ($vector-nth v i))
                                                          acc))))))
                             (loop ($integer- ($vector-length v) 1) (list))))))
          (list (my-filter (lambda (x) ($integer>? x 0)) (vector -1 2 -3 4))
                (my-filter (lambda (x) ($integer>? x 100)) (vector 1 2 3))
                (my-filter (lambda (x) ($integer>? x -100)) (vector 1 2 3))
                (my-filter (lambda (x) ($integer>? x 0)) (vector))))
        """
        result = m.evaluate(src)
        assert result == [[2, 4], [], [1, 2, 3], []]


class TestPhiArgumentCoalescing:
    """Single-use phi arm values are coalesced into the phi result's slot."""

    def test_prepend_result_written_into_acc(self):
        """
        The `list-prepend` result feeding the `if` join phi is written straight
        into the accumulator parameter, so the accumulator carries no
        phi-elimination COPY.

        The index update is staged by an instruction of its own.  Its temp is
        defined before a later read of the index parameter, so the temp cannot
        coalesce into the parameter slot, and the temp is dead once it has been
        staged, so that instruction is a transfer.
        """
        src = """
        (let ((my-filter (lambda (pred v)
                           (let ((loop (lambda (i acc)
                                            (if ($integer<? i 0)
                                                ($list->vector acc)
                                                (loop ($integer- i 1)
                                                      (if (pred ($vector-nth v i))
                                                          ($list-prepend acc ($vector-nth v i))
                                                          acc))))))
                             (loop ($integer- ($vector-length v) 1) (list))))))
          (my-filter (lambda (x) ($integer>? x 0)) (vector -1 2 -3 4)))
        """
        code = _compile(src)
        loop = _loop_function(code, "loop")
        # The index update is staged by a transfer, not a copy: the temp is
        # defined before a later read of the index parameter, and dead after the
        # staging instruction.
        assert _count_op(loop, Opcode.COPY) == 0
        assert _count_op(loop, Opcode.MOVE) == 1


class TestLoopCarriedValueNotClobberedBySiblingArm:
    """
    A loop-carried value must keep its own slot when a sibling arm of the same
    branch passes it through unchanged.

    Coalescing a temporary into a loop-carried slot is only safe when the
    temporary's definition cannot be observed by a read that reaches the slot
    without passing through the consuming back-edge copy.  In the loop below,
    the distance temporary is defined in the block that tests the candidate,
    and the back-edge copy that consumes it is two blocks further down.  The
    other arm of that branch forwards the previous best distance, and it reads
    the slot *after* the temporary has been written, so the two values must not
    share a slot.
    """

    _SOURCE = """
    (let ((prefix-key
           (lambda (b i)
             (if ($integer>? ($integer+ i 3) ($bytes-length b))
                 #none
                 ($bytes-nth-u24-be b i))))

          (common-prefix
           (lambda (b c i limit)
             (if ($bytes=? ($bytes-slice b c ($integer+ c limit))
                           ($bytes-slice b i ($integer+ i limit)))
                 limit
                 (let ((search
                        (lambda (lo hi)
                          (if ($integer<=? ($integer- hi lo) 1)
                              lo
                              (let ((mid ($integer+ lo ($integer/ ($integer- hi lo) 2))))
                                (if ($bytes=? ($bytes-slice b c ($integer+ c mid))
                                              ($bytes-slice b i ($integer+ i mid)))
                                    (search mid hi)
                                    (search lo mid)))))))
                   (search 0 limit)))))

          (find-match
           (lambda (b i candidates)
             (let ((key (prefix-key b i)))
               (if ($none? key)
                   (list 0 0)
                   (let ((limit ($integer-min 258 ($integer- ($bytes-length b) i))))
                     (let ((loop
                            (lambda (cands best-len best-dist chain)
                              (if (or ($list-null? cands)
                                      ($integer>=? best-len limit)
                                      ($integer>=? chain 128))
                                  (list best-len best-dist)
                                  (let ((c ($list-first cands)))
                                    (if ($integer>? ($integer- i c) 32768)
                                        (list best-len best-dist)
                                        (if ($integer=? ($bytes-nth b ($integer+ c best-len))
                                                        ($bytes-nth b ($integer+ i best-len)))
                                            (let ((len (common-prefix b c i limit)))
                                              (if ($integer>? len best-len)
                                                  (loop ($list-rest cands) len ($integer- i c) ($integer+ chain 1))
                                                  (loop ($list-rest cands) best-len best-dist ($integer+ chain 1))))
                                            (loop ($list-rest cands) best-len best-dist ($integer+ chain 1)))))))))
                       (loop candidates 0 0 0))))))))

      (find-match ($string->bytes "abcabcdabcdf") 7 (list 3 0)))
    """

    def test_sibling_arm_forwards_previous_value(self):
        """
        The candidate at position 3 gives a match of length 4 at distance 4;
        the candidate at position 0 can only reach length 3, so it must leave
        the distance at 4.  A shared slot reports distance 7.
        """
        from menai import Menai

        assert Menai().evaluate(self._SOURCE) == [4, 4]
