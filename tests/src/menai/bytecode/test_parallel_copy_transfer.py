"""
The cycle breaker emits transfers, not copies, wherever a value is consumed.

A group of parallel copies whose slots form a cycle cannot be emitted in order,
so the emitter saves one source into a scratch slot and unrolls the cycle.  Each
step of that walk moves a value on to the slot that reads it, and the close moves
the saved value back out of the scratch slot, so both are transfers: the source
has no other reader.  Only the save is a copy when something else still reads the
slot it leaves behind.

These tests drive the emitter with synthetic copy groups so that cycles of
different lengths, and the cases where the save must stay a copy, are all
covered, and then check compiled programs that swap values across a loop's back
edge.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.bytecode.menai_bytecode_builder import _EmitContext, _emit_parallel_copies
from menai.menai_compiler import MenaiCompiler
from menai.vcode.menai_vcode_allocator import SlotMap


def _emit(copies: list[tuple[int, int, bool]], slot_count: int = 4):
    """Emit a parallel-copy group and return its (opcode, dest, src) triples."""
    ctx = _EmitContext(slot_map=SlotMap(slots={}, slot_count=slot_count))
    _emit_parallel_copies(list(copies), ctx)

    ops = []
    for word in ctx.instructions:
        instr = unpack_instruction(word)
        ops.append((Opcode(instr.opcode), instr.dest, instr.src0))

    return ops, ctx.slot_map.slot_count


def _replay(ops, values: dict[int, str]) -> dict[int, str | None]:
    """
    Apply emitted copies to a slot->value map.

    A MOVE takes the value out of its source slot, so a slot it has read holds
    nothing afterwards; a COPY leaves the source in place.  Replaying both is
    what shows that a transfer left every value reachable exactly once.
    """
    state: dict[int, str | None] = dict(values)
    for op, dest, src in ops:
        state[dest] = state.get(src)
        if op is Opcode.MOVE:
            state[src] = None

    return state


def _compile(src: str):
    return MenaiCompiler().compile(src)


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


class TestCycleWalkIsATransfer:
    """The walk and the close of a broken cycle are transfers."""

    def test_two_cycle_moves_each_value_once(self):
        """
        Two slots swapping values: the save copies, and the two steps that
        follow move each value on to the slot that reads it.
        """
        ops, _ = _emit([(0, 1, False), (1, 0, False)])

        assert [op for op, _, _ in ops] == [Opcode.COPY, Opcode.MOVE, Opcode.MOVE]
        state = _replay(ops, {0: "a", 1: "b"})
        assert state[0] == "b"
        assert state[1] == "a"

    def test_two_cycle_save_transfers_when_the_slot_is_dead(self):
        """A save whose slot is dead afterwards is a transfer too."""
        ops, _ = _emit([(0, 1, True), (1, 0, True)])

        assert [op for op, _, _ in ops] == [Opcode.MOVE, Opcode.MOVE, Opcode.MOVE]
        state = _replay(ops, {0: "a", 1: "b"})
        assert state[0] == "b"
        assert state[1] == "a"

    def test_three_cycle_rotates_values(self):
        """
        A three-slot cycle rotates its values: each slot receives the value
        that was in it when the group started.
        """
        ops, _ = _emit([(0, 1, False), (1, 2, False), (2, 0, False)])

        assert [op for op, _, _ in ops] == [Opcode.COPY, Opcode.MOVE, Opcode.MOVE, Opcode.MOVE]
        state = _replay(ops, {0: "a", 1: "b", 2: "c"})
        assert [state[0], state[1], state[2]] == ["b", "c", "a"]

    def test_scratch_slot_is_extended_once(self):
        """The scratch slot the cycle is broken with is allocated past the group."""
        ops, slot_count = _emit([(0, 1, False), (1, 0, False)], slot_count=4)

        assert slot_count == 5
        assert {src for _, _, src in ops} == {0, 1, 4}


class TestReadyPathIsUnchanged:
    """A group with no cycle is still decided by `consumes` alone."""

    def test_dead_source_is_a_transfer(self):
        """A single copy whose source is dead afterwards is a transfer."""
        ops, slot_count = _emit([(0, 1, True)])

        assert ops == [(Opcode.MOVE, 0, 1)]
        assert slot_count == 4

    def test_live_source_is_copied(self):
        """A single copy whose source is still needed stays a copy."""
        ops, _ = _emit([(0, 1, False)])

        assert ops == [(Opcode.COPY, 0, 1)]

    def test_same_slot_is_skipped(self):
        """A copy of a slot onto itself emits nothing."""
        ops, _ = _emit([(0, 0, True)])

        assert ops == []


class TestCompiledSwapIsCorrect:
    """A loop that swaps loop-carried values keeps both values intact."""

    def test_swapping_integers(self):
        """
        Seven swaps of two integers put them back in the opposite order, and
        neither is lost on the way.
        """
        from menai import Menai

        result = Menai().evaluate("""
        (let ((loop (lambda (n a b)
                          (if (integer=? n 0)
                              (list a b)
                              (loop (integer- n 1) b a)))))
          (loop 7 1 2))
        """)
        assert str(result) == "[2, 1]"

    def test_swapping_vectors(self):
        """
        Two vectors swap places five times, so the first is the one that
        started second, and both still hold their own elements.
        """
        from menai import Menai

        result = Menai().evaluate("""
        (let ((loop (lambda (n a b)
                          (if (integer=? n 0)
                              (list (vector-length a) (vector-length b) a b)
                              (loop (integer- n 1) b a)))))
          (loop 5 (vector 1 2 3) (vector 4 5)))
        """)
        assert str(result) == "[2, 3, [4, 5], [1, 2, 3]]"

    def test_swapping_lists_built_on_the_way(self):
        """
        Each iteration prepends to one of the two lists and then swaps them, so
        the prefixes alternate between the two slots: 4 and 2 land in the first
        and 3 and 1 in the second, each in reverse iteration order.
        """
        from menai import Menai

        result = Menai().evaluate("""
        (let ((loop (lambda (n acc other)
                          (if (integer=? n 0)
                              (list acc other)
                              (loop (integer- n 1)
                                    other
                                    (list-prepend acc n))))))
          (loop 4 (list) (list)))
        """)
        assert str(result) == "[[2, 4], [1, 3]]"


class TestSwapLoopHasNoCopies:
    """A back-edge swap of two loop-carried values compiles without a copy."""

    def test_no_copy_in_swap_loop(self):
        """
        The loop that swaps two values has nothing to copy: every value it
        carries is consumed by the slot that reads it.
        """
        code = _compile("""
        (let ((loop (lambda (n a b)
                          (if (integer=? n 0)
                              (list a b)
                              (loop (integer- n 1) b a)))))
          (loop 7 1 2))
        """)

        assert _count_op(code, Opcode.COPY) == 0
        assert _count_op(code, Opcode.MOVE) >= 2
