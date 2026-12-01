"""
Tests for closure register back-propagation into the outgoing zone.

The slot allocator's Phase 3 back-propagates call argument registers into the
outgoing zone so the bytecode emitter does not need MOVE instructions to stage
them.  Closure registers (results of MAKE_CLOSURE that are read by
PATCH_CLOSURE) and capture registers (values read by PATCH_CLOSURE) are eligible
for this optimisation when the barrier check ensures no call or make-* clobbers
the outgoing zone between the register's definition and the consuming
instruction.
"""

import pytest
from menai import Menai
from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler


def _compile(src: str):
    return MenaiCompiler().compile(src)


def _user_code_objects(code):
    """Return the code objects the top-level program creates itself.

    Every compilation carries the prelude, whose functions become code objects
    alongside the program's own.  The program's own closures are exactly those
    named by a MAKE_CLOSURE instruction in the top-level code object; prelude
    functions are created by the prelude's own bindings and are not reachable
    that way.
    """
    result = []
    for instruction in code.instructions:
        unpacked = unpack_instruction(instruction)
        if unpacked.opcode == Opcode.MAKE_CLOSURE:
            result.append(code.code_objects[unpacked.src0])

    return result


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and the program's own nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in _user_code_objects(code):
        n += _count_op(nested, opcode)
    return n


def _find_lambda(code):
    """Return the program's own lambda body code object."""
    user_objects = _user_code_objects(code)
    assert user_objects, "expected at least one nested code object"
    return user_objects[0]


@pytest.fixture
def menai():
    return Menai()


class TestClosureCopyElimination:
    """Closure registers that are call arguments should be back-propagated
    into the outgoing zone, eliminating the MOVE that would otherwise stage
    them.
    """

    def test_closure_as_call_arg_no_copy(self):
        """A closure created with a capture and immediately passed as a call
        argument should not require a MOVE to stage it.

        The closure register's last use is the consuming CALL, and no barrier
        exists between MAKE_CLOSURE and that CALL, so the register is assigned
        directly to its outgoing zone slot.

        The higher-order function is a parameter, so it is not inlined and the
        closure stays a call argument.  The lambda captures a let binding, so
        the program's lambda is emitted as a closure rather than a constant.
        """
        src = """
            (let ((offset 4))
              (lambda (apply-f face)
                (let ((center (list-nth face offset)))
                  (list-length
                    (apply-f (lambda (s) (integer!=? s center)) face)))))
        """
        code = _find_lambda(_compile(src))
        # The closure is arg 0 and should be back-propagated.
        # face is arg 1 and is a fixed param, so it is staged — but it is dead
        # after the call, so that staging is a transfer.  One staging, no copy.
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 1

    def test_closure_as_call_arg_correct_result(self, menai):
        """Verify the optimised code produces the correct result."""
        result = menai.evaluate("""
            (let ((count-mismatched
                    (lambda (face)
                      (let ((center (list-nth face 4)))
                        (list-length
                          (filter-list (lambda (s) (integer!=? s center)) face))))))
              (count-mismatched (list 1 1 1 1 1 2 2 3)))
        """)
        assert result == 3

    def test_capture_reg_as_call_arg_no_copy(self):
        """A capture register that is also used as a call argument should be
        back-propagated into the outgoing zone.

        The center value is captured by the lambda and also passed as a call
        argument.  When the consuming CALL is the last use and no barrier
        exists, the capture register is assigned directly to its outgoing
        zone slot.

        The higher-order function is a parameter, so it is not inlined and the
        closure stays a call argument.
        """
        src = """
            (let ((offset 4))
              (lambda (apply-f face)
                (let ((center (list-nth face offset)))
                  (list-length
                    (apply-f face (lambda (s) (integer!=? s center)))))))
        """
        code = _find_lambda(_compile(src))
        # face is arg 0 and is a fixed param, so it is staged, by a transfer
        # because the call consumes it.  The closure is arg 1 and should be
        # back-propagated.
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 1

    def test_barrier_between_def_and_call_keeps_copy(self):
        """When a CALL exists between MAKE_CLOSURE and the consuming CALL,
        the closure register cannot be placed in the outgoing zone because
        the intermediate CALL would clobber it.  A staging copy must be
        preserved for the closure register.

        The pred closure captures a dynamic threshold.  A CALL to the
        higher-order function between MAKE_CLOSURE and the consuming CALL acts
        as a barrier, preventing the closure register from being
        back-propagated into the outgoing zone.
        """
        src = """
            (let ((offset 0))
              (lambda (apply-f lst)
                (let ((threshold (list-nth lst offset)))
                  (let ((pred (lambda (x) (integer<? x threshold))))
                    (let ((mapped (apply-f (lambda (x) (integer+ x 1)) lst)))
                      (list-length (apply-f pred mapped)))))))
        """
        code = _find_lambda(_compile(src))
        # The first apply-f CALL between MAKE_CLOSURE and the consuming apply-f
        # CALL is a barrier, so the closure register stays in local_count and
        # an instruction is needed to stage it.  That instruction is a transfer,
        # because the second CALL is the closure register's last use.  The lst
        # param's staging is a transfer too: the call that reads it is its last
        # read.
        assert _count_op(code, Opcode.MAKE_CLOSURE) == 1
        assert _count_op(code, Opcode.PATCH_CLOSURE) == 1
        assert _count_op(code, Opcode.CALL) == 2
        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) == 2

    def test_letrec_closure_as_call_arg(self):
        """A letrec closure (needs_patching=True) used as a call argument,
        with a value live across the call.

        Mutual recursion forces needs_patching=True: even? and odd? capture
        each other.  even? is passed to filter-list as a call argument.

        Both incoming values reach the call through phis whose other arm is a
        load of the call's own result, so each is live across the CALL.  A
        register live across a call cannot be back-propagated into the outgoing
        zone, because the call clobbers it, so staging both needs no MOVE: they
        are each used once, at the call, and the allocator places them where the
        call reads them.
        """
        src = """
            (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                     (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
              (list-length (filter-list even? (list 0 1 2 3 4 5))))
        """
        code = _compile(src)
        assert _count_op(code, Opcode.PATCH_CLOSURE) > 0
        assert _count_op(code, Opcode.COPY) == 0

    def test_letrec_closure_correct_result(self, menai):
        """Verify the optimised letrec code produces correct results."""
        result = menai.evaluate("""
            (let ((even? (lambda (n) (if (integer=? n 0) #t (odd? (integer- n 1)))))
                     (odd? (lambda (n) (if (integer=? n 0) #f (even? (integer- n 1))))))
              (list-length (filter-list even? (list 0 1 2 3 4 5))))
        """)
        assert result == 3
