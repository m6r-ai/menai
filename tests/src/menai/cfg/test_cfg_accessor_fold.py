"""
Tests for MenaiCFGAccessorFold.

Covers:
  1. An element accessor whose receiver is a phi over container literals becomes
     a phi over the elements it selected, and the container phi and the
     constructions feeding it are swept once nothing reads them.
  2. An accessor whose receiver is a container literal built in the same block
     becomes the element itself, and the literal is swept when the accessor was
     its only reader.
  3. The fold covers each element-selecting accessor: first, last, nth at a
     constant index, and the vector form of nth.
  4. An arm whose literal does not have the selected element declines the fold,
     because folding it would suppress the raise the accessor performs.
  5. An accessor that computes a value from the literal's shape is not folded.
  6. A receiver that is neither a phi in the accessor's block nor a literal built
     there is not folded.
  7. End-to-end: a value read out of a merged container carries the element's
     type, so the match that dispatches on it needs neither a type test nor a
     fall-through arm.
  8. End-to-end: a folded element that a back edge carries still reaches the
     next iteration, and the loop computes the value it did before the fold.
  9. End-to-end: a tuple built on one path of an `if` and read by its builder's
     caller carries its elements' types, so the type test on a value read from it
     is folded away.
"""

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGParamInstr,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGValue,
    blocks_by_id,
)
from menai.cfg.menai_cfg_accessor_fold import MenaiCFGAccessorFold
from menai.cfg.menai_cfg_optimization_pass import MenaiCFGContext, assert_cfg_invariants
from menai.menai import Menai
from menai.menai_value import MenaiInteger


_vid = 5000


def v(hint: str = "") -> MenaiCFGValue:
    """Return a fresh SSA value."""
    global _vid
    _vid += 1
    return MenaiCFGValue(id=_vid, hint=hint)


def block(bid: int, *instrs, terminator=None, label: str = "block") -> MenaiCFGBlock:
    """Build a block."""
    return MenaiCFGBlock(
        id=bid,
        label=label,
        instrs=tuple(instrs),
        terminator=terminator,
    )


def func(*blocks, params=None) -> MenaiCFGFunction:
    """Build a function."""
    return MenaiCFGFunction(
        blocks=tuple(blocks),
        params=tuple(params or ()),
    )


def fold(func_: MenaiCFGFunction) -> tuple[MenaiCFGFunction, bool]:
    """Run the pass over one function."""
    return MenaiCFGAccessorFold()._optimize_function(func_, MenaiCFGContext())


def phis_in(func_: MenaiCFGFunction, block_id: int) -> list[MenaiCFGPhiInstr]:
    """Return the phi instructions of one block."""
    return [
        instr
        for instr in blocks_by_id(func_)[block_id].instrs
        if isinstance(instr, MenaiCFGPhiInstr)
    ]


def merge_of_literals(literals, accessor, index_value=None):
    """
    Build `entry -> two arms -> join` with a phi over the arms' literals.

    `literals` gives each arm's element values, in order.  Each arm constructs a
    list or a vector from them.  The join holds the phi and then `accessor`
    applied to it, with an integer constant index when `index_value` is given.
    Returns the function and the values that were built, so a test can name the
    elements it expects to be selected.
    """
    cond = v("cond")
    containers = [v("literal") for _ in literals]
    make = MenaiCFGMakeVectorInstr if accessor == "vector-nth" else MenaiCFGMakeListInstr
    arms = [
        block(
            position + 1,
            make(result=containers[position], args=tuple(elements)),
            terminator=MenaiCFGJumpTerm(target=3),
            label=f"arm{position}",
        )
        for position, elements in enumerate(literals)
    ]
    phi = MenaiCFGPhiInstr(
        result=v("container"),
        incoming=((containers[0], 1), (containers[1], 2)),
    )
    instrs = [phi]
    args = (phi.result,)
    if index_value is not None:
        index = MenaiCFGConstInstr(result=v("index"), value=MenaiInteger(value=index_value))
        instrs.append(index)
        args = (phi.result, index.result)

    result = v("accessor")
    instrs.append(MenaiCFGBuiltinInstr(result=result, op=accessor, args=args))
    entry = block(
        0,
        terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
        label="entry",
    )
    join = block(
        3,
        *instrs,
        terminator=MenaiCFGReturnTerm(value=result),
        label="join",
    )

    return func(entry, *arms, join), containers


class TestFoldedAccessor:
    """A selecting accessor over a phi of container literals becomes a phi."""

    def test_list_first_becomes_a_phi_of_the_first_elements(self):
        """
        The accessor's result becomes a phi of each arm's first element, naming
        the same predecessors the container phi named.
        """
        first_a, second_a = v("a0"), v("a1")
        first_b, second_b = v("b0"), v("b1")
        f, containers = merge_of_literals(
            [(first_a, second_a), (first_b, second_b)], "list-first",
        )

        new_f, changed = fold(f)
        assert changed
        assert_cfg_invariants(new_f, "MenaiCFGAccessorFold")

        selected = [
            phi for phi in phis_in(new_f, 3)
            if all(value.id in (first_a.id, first_b.id) for value, _ in phi.incoming)
        ]
        assert len(selected) == 1
        assert selected[0].incoming == ((first_a, 1), (first_b, 2))

        returned = blocks_by_id(new_f)[3].terminator.value
        assert returned.id == selected[0].result.id

    def test_the_container_and_its_construction_are_swept(self):
        """
        The container phi's only reader was the accessor, so the phi and both
        constructions go with it.
        """
        f, containers = merge_of_literals(
            [(v("a0"), v("a1")), (v("b0"), v("b1"))], "list-first",
        )

        new_f, changed = fold(f)
        assert changed
        assert not any(
            isinstance(instr, (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr))
            or (isinstance(instr, MenaiCFGPhiInstr) and instr.result.id in {c.id for c in containers})
            for block_ in new_f.blocks
            for instr in block_.instrs
        )

    def test_list_last_selects_each_arms_last_element(self):
        """
        The last element sits at a different position in each arm, and each arm
        contributes its own.
        """
        keep_a, last_a = v("a0"), v("a1")
        last_b = v("b0")
        f, _ = merge_of_literals([(keep_a, last_a), (last_b,)], "list-last")

        new_f, changed = fold(f)
        assert changed
        assert_cfg_invariants(new_f, "MenaiCFGAccessorFold")

        selected = [
            phi for phi in phis_in(new_f, 3)
            if all(value.id in (last_a.id, last_b.id) for value, _ in phi.incoming)
        ]
        assert len(selected) == 1
        assert selected[0].incoming == ((last_a, 1), (last_b, 2))

    def test_list_nth_selects_the_constant_index(self):
        """`list-nth` folds when its index is an integer literal."""
        a0, a1 = v("a0"), v("a1")
        b0, b1 = v("b0"), v("b1")
        f, _ = merge_of_literals([(a0, a1), (b0, b1)], "list-nth", index_value=1)

        new_f, changed = fold(f)
        assert changed
        assert_cfg_invariants(new_f, "MenaiCFGAccessorFold")

        selected = [
            phi for phi in phis_in(new_f, 3)
            if all(value.id in (a1.id, b1.id) for value, _ in phi.incoming)
        ]
        assert len(selected) == 1
        assert selected[0].incoming == ((a1, 1), (b1, 2))

    def test_vector_nth_selects_the_constant_index(self):
        """`vector-nth` folds over a phi of vector literals."""
        a0, a1 = v("a0"), v("a1")
        b0, b1 = v("b0"), v("b1")
        f, _ = merge_of_literals([(a0, a1), (b0, b1)], "vector-nth", index_value=0)

        new_f, changed = fold(f)
        assert changed

        selected = [
            phi for phi in phis_in(new_f, 3)
            if all(value.id in (a0.id, b0.id) for value, _ in phi.incoming)
        ]
        assert len(selected) == 1

    def test_kept_container_stays_when_something_else_reads_it(self):
        """
        The container is also returned, so it stays; only the accessor folds.
        """
        f, containers = merge_of_literals(
            [(v("a0"), v("a1")), (v("b0"), v("b1"))], "list-first",
        )
        join = blocks_by_id(f)[3]
        f = func(
            *f.blocks[:3],
            block(
                3,
                *join.instrs,
                terminator=MenaiCFGReturnTerm(value=containers[0]),
                label="join",
            ),
        )

        new_f, changed = fold(f)
        assert changed
        kept = [
            instr
            for b in new_f.blocks
            for instr in b.instrs
            if isinstance(instr, MenaiCFGMakeListInstr)
        ]
        assert len(kept) == 1
        assert kept[0].result.id == containers[0].id


class TestNotFolded:
    """Shapes the fold must decline."""

    def test_an_arm_without_the_element_declines_the_fold(self):
        """
        The second arm's literal has no element 1, so folding would replace an
        accessor that raises with a value.  Nothing folds.
        """
        f, _ = merge_of_literals(
            [(v("a0"),), (v("b0"), v("b1"))], "list-nth", index_value=1,
        )

        new_f, changed = fold(f)
        assert not changed
        assert any(
            isinstance(instr, MenaiCFGBuiltinInstr) and instr.op == "list-nth"
            for b in new_f.blocks
            for instr in b.instrs
        )

    def test_a_computing_accessor_is_not_folded(self):
        """`list-length` computes a value rather than selecting one, so it stays."""
        f, _ = merge_of_literals(
            [(v("a0"), v("a1")), (v("b0"), v("b1"))], "list-length",
        )

        new_f, changed = fold(f)
        assert not changed

    def test_a_non_constant_index_is_not_folded(self):
        """A `list-nth` index that is not an integer literal cannot be decided."""
        cond = v("cond")
        index = v("i")
        a0, a1 = v("a0"), v("a1")
        b0, b1 = v("b0"), v("b1")
        list_a, list_b = v("la"), v("lb")
        entry = block(
            0,
            MenaiCFGParamInstr(result=index, index=1, param_name="i"),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        arm1 = block(
            1,
            MenaiCFGMakeListInstr(result=list_a, args=(a0, a1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="then",
        )
        arm2 = block(
            2,
            MenaiCFGMakeListInstr(result=list_b, args=(b0, b1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="else",
        )
        phi = MenaiCFGPhiInstr(result=v("c"), incoming=((list_a, 1), (list_b, 2)))
        result = v("x")
        join = block(
            3,
            phi,
            MenaiCFGBuiltinInstr(result=result, op="list-nth", args=(phi.result, index)),
            terminator=MenaiCFGReturnTerm(value=result),
            label="join",
        )

        new_f, changed = fold(func(entry, arm1, arm2, join, params=["a", "i"]))
        assert not changed

    def test_an_arm_that_is_not_a_literal_declines_the_fold(self):
        """An incoming value that is not a container literal has no known shape."""
        cond = v("cond")
        unknown = v("u")
        a0, a1 = v("a0"), v("a1")
        list_a = v("la")
        entry = block(
            0,
            MenaiCFGParamInstr(result=unknown, index=0, param_name="u"),
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        arm1 = block(
            1,
            MenaiCFGMakeListInstr(result=list_a, args=(a0, a1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="then",
        )
        arm2 = block(2, terminator=MenaiCFGJumpTerm(target=3), label="else")
        phi = MenaiCFGPhiInstr(result=v("c"), incoming=((list_a, 1), (unknown, 2)))
        result = v("x")
        join = block(
            3,
            phi,
            MenaiCFGBuiltinInstr(result=result, op="list-first", args=(phi.result,)),
            terminator=MenaiCFGReturnTerm(value=result),
            label="join",
        )

        new_f, changed = fold(func(entry, arm1, arm2, join, params=["u"]))
        assert not changed

    def test_an_accessor_in_a_later_block_is_not_folded(self):
        """
        The receiver's phi is in block 3 and the accessor in block 4, so the
        accessor's block has a different predecessor set and no phi can be added
        there from the container's entries.
        """
        cond = v("cond")
        a0, a1 = v("a0"), v("a1")
        b0, b1 = v("b0"), v("b1")
        list_a, list_b = v("la"), v("lb")
        entry = block(
            0,
            terminator=MenaiCFGBranchTerm(cond=cond, true_block=1, false_block=2),
            label="entry",
        )
        arm1 = block(
            1,
            MenaiCFGMakeListInstr(result=list_a, args=(a0, a1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="then",
        )
        arm2 = block(
            2,
            MenaiCFGMakeListInstr(result=list_b, args=(b0, b1)),
            terminator=MenaiCFGJumpTerm(target=3),
            label="else",
        )
        phi = MenaiCFGPhiInstr(result=v("c"), incoming=((list_a, 1), (list_b, 2)))
        join = block(3, phi, terminator=MenaiCFGJumpTerm(target=4), label="join")
        result = v("x")
        tail = block(
            4,
            MenaiCFGBuiltinInstr(result=result, op="list-first", args=(phi.result,)),
            terminator=MenaiCFGReturnTerm(value=result),
            label="tail",
        )

        new_f, changed = fold(func(entry, arm1, arm2, join, tail))
        assert not changed


def _count_op(code, opcode) -> int:
    """Count an opcode in a code object and everything nested in it."""
    total = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        total += _count_op(nested, opcode)

    return total


class TestEndToEnd:
    """Whole-pipeline behaviour."""

    def test_a_read_element_carries_its_type_out_of_the_merge(self):
        """
        A function returns an enum tag inside a two-element list and the caller
        reads element 0 out of the merge and matches on it.  The folded phi is a
        proven enum, so the match needs no `enum?` test and no fall-through arm.
        """
        src = """
        (let ((Tag (enum (first second)))
              (pair (lambda (n)
                      (if (integer=? n 0)
                          (list (Tag 'first) 1)
                          (list (Tag 'second) 2)))))
          (lambda (n)
            (match (list-first (pair n))
              ((: Tag 'first) 10)
              ((: Tag 'second) 20))))
        """
        menai = Menai()
        code = menai.compile(src)

        assert _count_op(code, Opcode.ENUM_P) == 0
        assert _count_op(code, Opcode.ENUM_IS_INSTANCE_P) == 0

        program = f"""
        (let ((classify {src}))
          (list (classify 0) (classify 1)))
        """
        assert menai.evaluate_and_format(program) == "(10 20)"

    def test_a_folded_element_crosses_a_back_edge(self):
        """
        The value the fold leaves in place of the accessor is a loop-carried
        variable.  The loop must still accumulate the sum of the first elements
        of the lists the arms build on each iteration.
        """
        src = """
        (let ((sum-first
               (lambda (n limit)
                 (let ((loop (lambda (i acc)
                               (if (integer>=? i n)
                                   acc
                                   (let ((p (if (integer<? i limit)
                                                (list i (integer* i 10))
                                                (list (integer+ i 100) i))))
                                     (loop (integer+ i 1)
                                           (integer+ acc (list-first p))))))))
                   (loop 0 0)))))
          (sum-first 5 2))
        """
        menai = Menai()
        assert menai.evaluate_and_format(src) == "310"


class TestFoldedLiteral:
    """An accessor on a container literal built in its own block names the element."""

    def test_list_first_becomes_the_first_element(self):
        """
        entry: %l = make_list [%a, %b]
               %x = list-first %l
               return %x

        %x becomes %a, and the literal and the accessor are swept with it.
        """
        first, second = v("a"), v("b")
        literal = v("l")
        accessor = v("x")
        f = func(
            block(
                0,
                MenaiCFGMakeListInstr(result=literal, args=(first, second)),
                MenaiCFGBuiltinInstr(result=accessor, op="list-first", args=(literal,)),
                terminator=MenaiCFGReturnTerm(value=accessor),
                label="entry",
            ),
        )

        new_f, changed = fold(f)
        assert changed

        entry = new_f.blocks[0]
        assert not entry.instrs
        assert entry.terminator.value.id == first.id

    def test_list_nth_becomes_the_indexed_element(self):
        """`list-nth` on a local literal names the element at its constant index."""
        a, b, c = v("a"), v("b"), v("c")
        literal, accessor, index = v("l"), v("x"), v("i")
        f = func(
            block(
                0,
                MenaiCFGMakeListInstr(result=literal, args=(a, b, c)),
                MenaiCFGConstInstr(result=index, value=MenaiInteger(value=2)),
                MenaiCFGBuiltinInstr(result=accessor, op="list-nth", args=(literal, index)),
                terminator=MenaiCFGReturnTerm(value=accessor),
                label="entry",
            ),
        )

        new_f, changed = fold(f)
        assert changed
        assert new_f.blocks[0].terminator.value.id == c.id

    def test_vector_nth_becomes_the_indexed_element(self):
        """`vector-nth` on a local vector literal names the element it selects."""
        a, b = v("a"), v("b")
        literal, accessor, index = v("v"), v("x"), v("i")
        f = func(
            block(
                0,
                MenaiCFGMakeVectorInstr(result=literal, args=(a, b)),
                MenaiCFGConstInstr(result=index, value=MenaiInteger(value=1)),
                MenaiCFGBuiltinInstr(result=accessor, op="vector-nth", args=(literal, index)),
                terminator=MenaiCFGReturnTerm(value=accessor),
                label="entry",
            ),
        )

        new_f, changed = fold(f)
        assert changed
        assert new_f.blocks[0].terminator.value.id == b.id

    def test_a_literal_read_elsewhere_is_kept(self):
        """
        The literal is also returned, so it stays; only the accessor folds.  That
        is what separates this case from ADR-0070's binding form, which needs
        every use of the literal to be an accessor before it can fold one.
        """
        a, b = v("a"), v("b")
        literal, accessor = v("l"), v("x")
        f = func(
            block(
                0,
                MenaiCFGMakeListInstr(result=literal, args=(a, b)),
                MenaiCFGBuiltinInstr(result=accessor, op="list-first", args=(literal,)),
                terminator=MenaiCFGReturnTerm(value=literal),
                label="entry",
            ),
        )

        new_f, changed = fold(f)
        assert changed
        assert any(
            isinstance(instr, MenaiCFGMakeListInstr) and instr.result.id == literal.id
            for instr in new_f.blocks[0].instrs
        )
        assert not any(
            isinstance(instr, MenaiCFGBuiltinInstr) and instr.op == "list-first"
            for instr in new_f.blocks[0].instrs
        )

    def test_an_out_of_range_index_is_not_folded(self):
        """
        The literal has no element 2, so the accessor would raise for the only
        shape that reaches it and folding it would suppress the raise.
        """
        a, b = v("a"), v("b")
        literal, accessor, index = v("l"), v("x"), v("i")
        f = func(
            block(
                0,
                MenaiCFGMakeListInstr(result=literal, args=(a, b)),
                MenaiCFGConstInstr(result=index, value=MenaiInteger(value=2)),
                MenaiCFGBuiltinInstr(result=accessor, op="list-nth", args=(literal, index)),
                terminator=MenaiCFGReturnTerm(value=accessor),
                label="entry",
            ),
        )

        new_f, changed = fold(f)
        assert not changed
        assert any(
            isinstance(instr, MenaiCFGBuiltinInstr) and instr.op == "list-nth"
            for instr in new_f.blocks[0].instrs
        )

    def test_a_literal_two_edges_away_is_not_folded(self):
        """
        The literal is built in block 0 and read in block 2, so the element would
        have to stay live across two edges in place of the reader the fold
        replaces.  Nothing folds.
        """
        a, b = v("a"), v("b")
        literal, accessor = v("l"), v("x")
        f = func(
            block(
                0,
                MenaiCFGMakeListInstr(result=literal, args=(a, b)),
                terminator=MenaiCFGJumpTerm(target=1),
                label="entry",
            ),
            block(1, terminator=MenaiCFGJumpTerm(target=2), label="middle"),
            block(
                2,
                MenaiCFGBuiltinInstr(result=accessor, op="list-first", args=(literal,)),
                terminator=MenaiCFGReturnTerm(value=accessor),
                label="tail",
            ),
        )

        new_f, changed = fold(f)
        assert not changed
        assert any(
            isinstance(instr, MenaiCFGBuiltinInstr) and instr.op == "list-first"
            for instr in new_f.blocks[2].instrs
        )


class TestEndToEndLiteral:
    """A tuple built on one path of an `if` and unpacked by the caller."""

    def test_a_read_element_carries_its_type_without_a_merge(self):
        """
        The shape `png-decode` has: a helper builds a two-element list where it
        succeeds and raises where it does not, so the caller's read lands in the
        arm that built the list with no merge between them.  The element's type
        reaches the test on it, which then folds away.
        """
        src = """
        (let ((pair (lambda (n)
                      (if (integer=? n 0)
                          (list (integer->string n) 1)
                          (error "pair: no pair")))))
          (lambda (n)
            (if (string? (list-first (pair n))) 10 20)))
        """
        menai = Menai()
        code = menai.compile(src)

        assert _count_op(code, Opcode.STRING_P) == 0
        assert menai.evaluate_and_format(f"({src} 0)") == "10"
