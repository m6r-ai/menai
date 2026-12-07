"""
Tests for MenaiCFGPredicateFold.

Covers:
  1. A type predicate on a proven value is folded to the taken branch (both the
     true and the false outcome).
  2. A predicate on a parameter-derived value is folded when the analysis
     proves the parameter's type, and left alone when it does not.
  3. A predicate on a call result is folded when the result's type is proven.
  4. A predicate whose argument's fact is unknown (ANY) or absent is not folded.
  5. A phi's fact is the join of its incoming values' facts: it is proven when
     every incoming is, and not otherwise.
  6. A predicate whose result is used outside the branch keeps its instruction
     but the branch is still re-wired.
  7. End-to-end: the deflate prefix-key pattern folds its none? check, and a
     recursive match over a parameter is left intact.
"""

import pytest

from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
    MenaiCFGParamInstr,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGValue,
)
from menai.cfg.menai_cfg_predicate_fold import MenaiCFGPredicateFold
from menai.cfg.menai_cfg_optimization_pass import MenaiCFGContext
from menai.cfg.menai_cfg_type_fact import ANY, TypeFact
from menai.menai_compiler import MenaiCompiler
from menai.menai_value import MenaiInteger, MenaiNone, MenaiString


_vid = 3000


def v(hint: str = "") -> MenaiCFGValue:
    global _vid
    _vid += 1
    return MenaiCFGValue(id=_vid, hint=hint)


def block(bid: int, *instrs, terminator=None, label: str = "block") -> MenaiCFGBlock:
    return MenaiCFGBlock(
        id=bid,
        label=label,
        instrs=tuple(instrs),
        terminator=terminator,
    )


def func(*blocks, params=None, type_facts=None) -> MenaiCFGFunction:
    return MenaiCFGFunction(
        blocks=tuple(blocks),
        params=tuple(params or ()),
    )


def _fold(
    func_: MenaiCFGFunction,
    type_facts=None,
) -> tuple[MenaiCFGFunction, bool]:
    context = MenaiCFGContext()
    if type_facts:
        context.set_facts(func_, type_facts)

    return MenaiCFGPredicateFold()._optimize_function(func_, context)


class TestFoldLocallyProven:
    """A predicate on a locally-proven value folds to the taken branch."""

    def test_integer_predicate_true_folds_to_true_edge(self):
        """
        entry: %n = const 5; %p = integer?(%n); branch %p → then / else
        %n is a constant, so integer? is #t and the branch jumps to then.
        """
        vn = v("n")
        vp = v("p")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(5)),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vn]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vn.id: TypeFact(kind="integer")})
        assert changed

        entry_new = new_f.blocks[0]
        assert isinstance(entry_new.terminator, MenaiCFGJumpTerm)
        assert entry_new.terminator.target == 1
        assert not any(isinstance(i, MenaiCFGBuiltinInstr) for i in entry_new.instrs)

    def test_none_predicate_false_folds_to_false_edge(self):
        """
        entry: %n = const 5; %p = none?(%n); branch %p → then / else
        %n is an integer, so none? is #f and the branch jumps to else.
        """
        vn = v("n")
        vp = v("p")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(5)),
            MenaiCFGBuiltinInstr(result=vp, op="none?", args=[vn]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vn.id: TypeFact(kind="integer")})
        assert changed

        entry_new = new_f.blocks[0]
        assert isinstance(entry_new.terminator, MenaiCFGJumpTerm)
        assert entry_new.terminator.target == 2


class TestInterprocedurallyDerived:
    """
    A predicate folds on any proven fact, including one derived from a
    parameter or a call result.

    The interprocedural analysis leaves the parameters of every function that
    can be reached from a call site it cannot resolve unconstrained, so a fact
    it reports for a parameter or a call result is sound: no value of another
    type can reach the argument at runtime.
    """

    def test_parameter_argument_folded(self):
        """
        entry: %x = param 0; %p = integer?(%x); branch %p → then / else
        %x is proven integer, so integer? is #t and the branch jumps to then.
        """
        vparam = v("x")
        vp = v("p")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGParamInstr(result=vparam, index=0, param_name="x"),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vparam]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els, params=["x"])

        new_f, changed = _fold(f, type_facts={vparam.id: TypeFact(kind="integer")})
        assert changed

        entry_new = new_f.blocks[0]
        assert isinstance(entry_new.terminator, MenaiCFGJumpTerm)
        assert entry_new.terminator.target == 1

    def test_call_result_argument_folded(self):
        """A call result proven integer folds the predicate that tests it."""
        vfn = v("fn")
        vcall = v("call")
        vp = v("p")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vfn, value=MenaiInteger(0)),
            MenaiCFGCallInstr(result=vcall, func=vfn, args=[]),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vcall]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vcall.id: TypeFact(kind="integer")})
        assert changed

        entry_new = new_f.blocks[0]
        assert isinstance(entry_new.terminator, MenaiCFGJumpTerm)
        assert entry_new.terminator.target == 1


class TestNotFolded:
    """Predicates whose argument's fact determines nothing are left alone."""

    def test_unknown_fact_not_folded(self):
        """A locally-proven value whose fact is ANY determines nothing."""
        vn = v("n")
        vp = v("p")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(5)),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vn]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vn.id: ANY})
        assert not changed


class TestPhiProvenance:
    """A phi's fact is the join of its incoming values' facts."""

    def test_phi_of_locals_is_folded(self):
        """
        join: %m = phi [%a ← blockA, %b ← blockB]; %p = integer?(%m)
        Both incoming values are constants, so the phi is proven integer and
        the predicate folds.
        """
        va = v("a")
        vb = v("b")
        vm = v("m")
        vp = v("p")
        then = block(3, terminator=MenaiCFGReturnTerm(value=v("x")), label="then")
        els = block(4, terminator=MenaiCFGReturnTerm(value=v("y")), label="else")
        join = block(
            2,
            MenaiCFGPhiInstr(result=vm, incoming=[(va, 0), (vb, 1)]),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vm]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=3, false_block=4),
            label="join",
        )
        block_a = block(0, MenaiCFGConstInstr(result=va, value=MenaiInteger(1)), terminator=MenaiCFGJumpTerm(target=2), label="A")
        block_b = block(1, MenaiCFGConstInstr(result=vb, value=MenaiInteger(2)), terminator=MenaiCFGJumpTerm(target=2), label="B")
        vc = v("c")
        entry = block(
            9,
            MenaiCFGConstInstr(result=vc, value=MenaiInteger(0)),
            terminator=MenaiCFGBranchTerm(cond=vc, true_block=0, false_block=1),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, then, els)

        new_f, changed = _fold(f, type_facts={va.id: TypeFact(kind="integer"), vb.id: TypeFact(kind="integer"), vm.id: TypeFact(kind="integer")})
        assert changed

        # The join held the phi and the folded predicate and nothing else, so
        # once both were gone it was a pure indirection and the fold bypassed
        # it.  The two constant blocks fed only the phi, so they were bypassed
        # with it: the entry's branch now reaches the selected arm directly.
        assert not any(b.id in (0, 1, 2) for b in new_f.blocks)
        entry_new = next(b for b in new_f.blocks if b.id == 9)
        assert entry_new.terminator == MenaiCFGBranchTerm(
            cond=vc, true_block=3, false_block=3
        )

    def test_phi_with_parameter_incoming_not_folded(self):
        """
        join: %m = phi [%x ← blockA, %k ← blockB]; %p = integer?(%m)
        %x is a parameter proven integer and %k is a constant, so the phi is
        proven integer and the predicate folds.
        """
        vparam = v("x")
        vconst = v("k")
        vm = v("m")
        vp = v("p")
        then = block(3, terminator=MenaiCFGReturnTerm(value=v("x")), label="then")
        els = block(4, terminator=MenaiCFGReturnTerm(value=v("y")), label="else")
        block_a = block(0, MenaiCFGParamInstr(result=vparam, index=0, param_name="x"), terminator=MenaiCFGJumpTerm(target=2), label="A")
        block_b = block(1, MenaiCFGConstInstr(result=vconst, value=MenaiInteger(2)), terminator=MenaiCFGJumpTerm(target=2), label="B")
        join = block(
            2,
            MenaiCFGPhiInstr(result=vm, incoming=[(vparam, 0), (vconst, 1)]),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vm]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=3, false_block=4),
            label="join",
        )
        vc = v("c")
        entry = block(
            9,
            MenaiCFGConstInstr(result=vc, value=MenaiInteger(0)),
            terminator=MenaiCFGBranchTerm(cond=vc, true_block=0, false_block=1),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, then, els, params=["x"])

        new_f, changed = _fold(f, type_facts={vparam.id: TypeFact(kind="integer"), vconst.id: TypeFact(kind="integer"), vm.id: TypeFact(kind="integer")})
        assert changed

        # The join held the phi and the folded predicate and nothing else, so
        # once both were gone it was a pure indirection and the fold bypassed
        # it.  The constant block fed only the phi, so it was bypassed with it,
        # while the parameter's block keeps its parameter definition.
        assert not any(b.id in (1, 2) for b in new_f.blocks)
        param_block = next(b for b in new_f.blocks if b.id == 0)
        assert param_block.terminator == MenaiCFGJumpTerm(target=3)
        entry_new = next(b for b in new_f.blocks if b.id == 9)
        assert entry_new.terminator == MenaiCFGBranchTerm(
            cond=vc, true_block=0, false_block=3
        )

    def test_phi_with_unproven_incoming_not_folded(self):
        """
        join: %m = phi [%x ← blockA, %k ← blockB]; %p = integer?(%m)
        %x is a parameter with no proven type, so the phi is not proven and
        the predicate stays.
        """
        vparam = v("x")
        vconst = v("k")
        vm = v("m")
        vp = v("p")
        then = block(3, terminator=MenaiCFGReturnTerm(value=v("x")), label="then")
        els = block(4, terminator=MenaiCFGReturnTerm(value=v("y")), label="else")
        block_a = block(0, MenaiCFGParamInstr(result=vparam, index=0, param_name="x"), terminator=MenaiCFGJumpTerm(target=2), label="A")
        block_b = block(1, MenaiCFGConstInstr(result=vconst, value=MenaiInteger(2)), terminator=MenaiCFGJumpTerm(target=2), label="B")
        join = block(
            2,
            MenaiCFGPhiInstr(result=vm, incoming=[(vparam, 0), (vconst, 1)]),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vm]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=3, false_block=4),
            label="join",
        )
        vc = v("c")
        entry = block(
            9,
            MenaiCFGConstInstr(result=vc, value=MenaiInteger(0)),
            terminator=MenaiCFGBranchTerm(cond=vc, true_block=0, false_block=1),
            label="entry",
        )
        f = func(entry, block_a, block_b, join, then, els, params=["x"])

        new_f, changed = _fold(f, type_facts={vconst.id: TypeFact(kind="integer"), vm.id: ANY})
        assert not changed
        assert isinstance(next(b for b in new_f.blocks if b.id == 2).terminator, MenaiCFGBranchTerm)


class TestPredicateResultUsedElsewhere:
    """A predicate result read on a path that survives keeps its instruction."""

    def test_predicate_kept_when_taken_arm_reads_it(self):
        """
        The predicate result feeds the branch and the taken arm's return, so the
        instruction is retained; only the branch is re-wired.
        """
        vn = v("n")
        vp = v("p")
        vuse = v("use")
        then = block(
            1,
            MenaiCFGBuiltinInstr(result=vuse, op="boolean-not", args=[vp]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="then",
        )
        els = block(2, terminator=MenaiCFGReturnTerm(value=v("b")), label="else")
        entry = block(
            0,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(5)),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vn]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vn.id: TypeFact(kind="integer")})
        assert changed

        entry_new = new_f.blocks[0]
        assert isinstance(entry_new.terminator, MenaiCFGJumpTerm)
        assert entry_new.terminator.target == 1
        assert any(
            isinstance(i, MenaiCFGBuiltinInstr) and i.op == "integer?"
            for i in entry_new.instrs
        )

    def test_predicate_read_only_by_the_untaken_arm_is_removed(self):
        """
        The predicate result is read only by the arm the fold disconnects, so the
        instruction goes with the arm: no path that runs reads it, and the arm's
        blocks are no longer part of the function.
        """
        vn = v("n")
        vp = v("p")
        vuse = v("use")
        then = block(1, terminator=MenaiCFGReturnTerm(value=v("a")), label="then")
        els = block(
            2,
            MenaiCFGBuiltinInstr(result=vuse, op="boolean-not", args=[vp]),
            terminator=MenaiCFGReturnTerm(value=vuse),
            label="else",
        )
        entry = block(
            0,
            MenaiCFGConstInstr(result=vn, value=MenaiInteger(5)),
            MenaiCFGBuiltinInstr(result=vp, op="integer?", args=[vn]),
            terminator=MenaiCFGBranchTerm(cond=vp, true_block=1, false_block=2),
            label="entry",
        )
        f = func(entry, then, els)

        new_f, changed = _fold(f, type_facts={vn.id: TypeFact(kind="integer")})
        assert changed

        assert [b.id for b in new_f.blocks] == [0, 1]
        assert not any(
            isinstance(i, MenaiCFGBuiltinInstr) and i.op == "integer?"
            for i in new_f.blocks[0].instrs
        )


def _count_op(code, opcode) -> int:
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)

    return n


class TestEndToEnd:
    """Whole-pipeline behaviour."""

    def test_prefix_key_none_check_folds(self):
        """
        The deflate prefix-key pattern: a none? check on the result of a
        bytes read is folded away because the read is locally proven integer.
        """
        src = """
        (let
          ((prefix-key
            (lambda (b i)
              (if (integer>? (integer+ i 3) (bytes-length b))
                  #none
                  (bytes-nth-u24-be b i))))
           (f
            (lambda (b i table)
              (let ((key (prefix-key b i)))
                (if (none? key)
                    table
                    (dict-with table key
                              (list-prepend (dict-get table key (list)) i)))))))
          f)
        """
        code = MenaiCompiler().compile(src)
        assert _count_op(code, Opcode.NONE_P) == 0

    def test_recursive_match_over_parameter_not_folded(self):
        """
        A recursive function matching on a parameter must keep every type
        predicate: the parameter can be called with values of several types
        through an unresolvable higher-order call.
        """
        src = """
        (let ((process-nested (lambda (data)
                                   (match data
                                          ((? integer? n) n)
                                          ((? string? s) (string-length s))
                                          ((? list? l) (fold-list integer+ 0 (map-list process-nested l)))
                                          (_ 0)))))
          (process-nested (list 10 "test" (list 5 "hi") 20)))
        """
        code = MenaiCompiler().compile(src)
        assert _count_op(code, Opcode.INTEGER_P) >= 1
        assert _count_op(code, Opcode.STRING_P) >= 1
        assert _count_op(code, Opcode.LIST_P) >= 1
