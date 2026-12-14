"""
Tests for MenaiCFGSwitchDispatch.

Covers:
  1. Cascading integer=? if-chain becomes a single dense switch terminator
  2. The integer guard for the switch scrutinee is inserted by
     MenaiCFGGuardInsertion (not by switch dispatch), and is skipped when
     the type is already established — either by a prior integer=? guard or
     by an integer? type predicate on the branch true edge
  3. Sparse chains are left as branches (density heuristic)
  4. Chains shorter than two arms are not transformed
  5. A join point after the chain (phi result) still works end-to-end
  6. End-to-end execution: all arms dispatch correctly, default taken for
     out-of-range values, non-integer scrutinee raises a type error
  7. match with integer literals lowers through the same switch path
  8. Hand-written chains nested inside other expressions are transformed
  9. A chain whose arm block joins values arriving from two test blocks is
     left as branches: fusing it would leave the arm's phi no entry list that
     describes the graph
"""

from itertools import count

from menai.cfg.menai_cfg import (
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGBlock,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGPhiInstr,
    MenaiCFGReturnTerm,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGValue,
    blocks_by_id,
)
from menai.cfg.menai_cfg_optimization_pass import MenaiCFGContext
from menai.cfg.menai_cfg_switch_dispatch import MenaiCFGSwitchDispatch
from menai.menai_compiler import MenaiCompiler
from menai.menai import Menai
from menai.menai_value import MenaiInteger, MenaiList, MenaiSymbol


def _build_cfg(source: str):
    """Compile source through the full CFG pass pipeline and return the CFG."""
    compiler = MenaiCompiler()
    return compiler.compile_to_cfg(source)


def _runtime_int(value: int) -> str:
    """
    Return Menai source for an integer the compiler cannot decide at compile time.

    Passing a literal to an inlined function lets the comparisons in its body fold,
    which deletes the arms behind them.  These fixtures are about the shape of a
    comparison chain, so the scrutinee has to stay unknown: a dict read of a literal
    key is not folded by any pass, and the surrounding addition has an integer result,
    so the type analysis still knows the scrutinee is an integer and can tabulate the
    chain.
    """
    return f'(integer+ (let ((k (integer->string (bytes-length (string->bytes "ab"))))) (dict-get (dict-with (dict) k {value}) k)) 0)'


CHAIN_SRC = f"""
(let ((classify (lambda (x)
  (if (integer=? x 1) 'one
  (if (integer=? x 2) 'two
  (if (integer=? x 3) 'three
  (if (integer=? x 4) 'four
  'other)))))))
  (classify {_runtime_int(3)}))
"""

SPARSE_SRC = f"""
(let ((classify (lambda (x)
  (if (integer=? x 1) 'one
  (if (integer=? x 1000) 'thousand
  'other)))))
  (classify {_runtime_int(1)}))
"""

SINGLE_SRC = f"""
(let ((classify (lambda (x)
  (if (integer=? x 1) 'one 'other))))
  (classify {_runtime_int(1)}))
"""


def _count_switches(cfg) -> int:
    count = 0

    def walk(func):
        nonlocal count
        for block in func.blocks:
            if isinstance(block.terminator, MenaiCFGSwitchIntegerTerm):
                count += 1

            for instr in block.instrs:
                inner = getattr(instr, 'function', None)
                if inner is not None:
                    walk(inner)

    for top in cfg if isinstance(cfg, list) else [cfg]:
        walk(top)

    return count


class TestChainToSwitch:

    def test_cascading_chain_becomes_switch(self):
        """A four-arm integer if-chain produces exactly one switch terminator."""
        cfg = _build_cfg(CHAIN_SRC)
        assert _count_switches(cfg) == 1

    def test_switch_shape(self):
        """
        The switch tabulates a contiguous run of the chain's literals, with a default.

        The pass tests the chain's leading comparison as a branch and tabulates the
        run after it, so the table is a contiguous subset of 1..4 rather than
        necessarily all four.  Which subset depends on where the cascade is entered,
        not on the number of arms, so the property asserted is that the run is
        contiguous, inside the chain, and has a target for every literal in it.
        """
        cfg = _build_cfg(CHAIN_SRC)

        for block in cfg.blocks:
            term = block.terminator
            if isinstance(term, MenaiCFGSwitchIntegerTerm):
                assert term.min >= 1
                assert term.min + len(term.targets) - 1 <= 4
                assert len(term.targets) >= 2
                assert all(t is not None for t in term.targets)
                return

        raise AssertionError("no switch terminator found")

    def test_sparse_chain_not_transformed(self):
        """A chain spanning 1 and 1000 is too sparse to tabulate."""
        cfg = _build_cfg(SPARSE_SRC)
        assert _count_switches(cfg) == 0

    def test_single_arm_not_transformed(self):
        """A single integer=? test is not a chain and is left alone."""
        cfg = _build_cfg(SINGLE_SRC)
        assert _count_switches(cfg) == 0


_ids = count(7000)


def _v(hint: str = "") -> MenaiCFGValue:
    """Return a fresh SSA value."""
    return MenaiCFGValue(id=next(_ids), hint=hint)


def _block(bid: int, *instrs, terminator=None, label: str = "block") -> MenaiCFGBlock:
    """Build a CFG block."""
    return MenaiCFGBlock(
        id=bid,
        label=label,
        instrs=tuple(instrs),
        terminator=terminator,
    )


def _shared_arm_chain() -> MenaiCFGFunction:
    """
    Build an integer chain whose two arms are the same phi-bearing block.

    entry: branch on a scratch value, then the chain
    test1: integer=? scrutinee 1, branch -> arm / test2
    test2: integer=? scrutinee 2, branch -> arm / default
    arm:   %joined = phi [%a <- test1, %b <- test2]; return %joined
    """
    scrutinee = _v("x")
    scratch = _v("scratch")
    var_a = _v("a")
    var_b = _v("b")
    joined = _v("joined")
    key1 = _v("k1")
    key2 = _v("k2")
    eq1 = _v("eq1")
    eq2 = _v("eq2")

    test1 = _block(
        1,
        MenaiCFGConstInstr(result=key1, value=MenaiInteger(1)),
        MenaiCFGBuiltinInstr(result=eq1, op="integer=?", args=[scrutinee, key1]),
        terminator=MenaiCFGBranchTerm(cond=eq1, true_block=3, false_block=2),
        label="test1",
    )
    test2 = _block(
        2,
        MenaiCFGConstInstr(result=key2, value=MenaiInteger(2)),
        MenaiCFGBuiltinInstr(result=eq2, op="integer=?", args=[scrutinee, key2]),
        terminator=MenaiCFGBranchTerm(cond=eq2, true_block=3, false_block=4),
        label="test2",
    )
    arm = _block(
        3,
        MenaiCFGPhiInstr(result=joined, incoming=((var_a, 1), (var_b, 2))),
        terminator=MenaiCFGReturnTerm(value=joined),
        label="arm",
    )
    default = _block(4, terminator=MenaiCFGReturnTerm(value=_v("d")), label="default")
    entry = _block(
        0,
        terminator=MenaiCFGBranchTerm(cond=scratch, true_block=1, false_block=4),
        label="entry",
    )
    return MenaiCFGFunction(blocks=(entry, test1, test2, arm, default), params=())


class TestChainWhoseArmHoldsAJoin:
    """
    A chain whose arm merges values from two test blocks is left as branches.

    The arm's phi records the value that arrived from each test block.  Fusing
    the chain replaces both of those edges with one edge from the switch entry,
    so the phi has no single value to carry for the arm and no entry list that
    describes the graph.  The chain is therefore not rewritten, and the function
    is returned unchanged.
    """

    def test_shared_arm_chain_is_left_alone(self):
        """A chain whose arm joins two test blocks is not fused into a switch."""
        func = _shared_arm_chain()
        new_func, changed = MenaiCFGSwitchDispatch()._optimize_function(
            func, MenaiCFGContext(),
        )
        assert not changed
        assert blocks_by_id(new_func).keys() == blocks_by_id(func).keys()

        for block in new_func.blocks:
            assert not isinstance(block.terminator, MenaiCFGSwitchIntegerTerm)

    def test_phi_entries_still_name_existing_blocks(self):
        """Every phi entry in the returned function names a block it contains."""
        func = _shared_arm_chain()
        new_func, _ = MenaiCFGSwitchDispatch()._optimize_function(
            func, MenaiCFGContext(),
        )

        block_ids = set(blocks_by_id(new_func))
        for block in new_func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGPhiInstr):
                    for _value, pred in instr.incoming:
                        assert pred in block_ids


class TestEndToEnd:

    def test_all_arms_dispatch(self):
        """Every arm value, plus the default, produce the right result."""
        m = Menai()
        src = """
        (let ((classify (lambda (x)
          (if (integer=? x 1) 'one
          (if (integer=? x 2) 'two
          (if (integer=? x 3) 'three
          (if (integer=? x 4) 'four
          'other)))))))
          (list (classify 1) (classify 2) (classify 3) (classify 4)
                (classify 5) (classify 0) (classify -1)))
        """
        result = m.evaluate_raw(src)
        assert isinstance(result, MenaiList)
        assert [e.name for e in result.elements] == [
            'one', 'two', 'three', 'four', 'other', 'other', 'other',
        ]

    def test_non_integer_scrutinee_raises(self):
        """A non-integer scrutinee still raises a type error via the guard."""
        import pytest
        from menai.menai_error import MenaiError

        m = Menai()
        src = """
        (let ((classify (lambda (x)
          (if (integer=? x 1) 'one
          (if (integer=? x 2) 'two
          'other)))))
          (classify "oops"))
        """
        with pytest.raises(MenaiError):
            m.evaluate_raw(src)

    def test_match_integer_literals(self):
        """match on integer literals lowers through the same switch path."""
        m = Menai()
        src = """
        (let ((f (lambda (x)
          (match x (1 'a) (2 'b) (3 'c) (4 'd) (_ 'z)))))
          (list (f 1) (f 2) (f 3) (f 4) (f 9)))
        """
        result = m.evaluate_raw(src)
        assert isinstance(result, MenaiList)
        assert [e.name for e in result.elements] == ['a', 'b', 'c', 'd', 'z']

    def test_switch_inside_nested_expression(self):
        """A chain used as an operand of an outer expression still works."""
        m = Menai()
        src = """
        (let ((classify (lambda (x)
          (if (integer=? x 1) 10
          (if (integer=? x 2) 20
          (if (integer=? x 3) 30
          0))))))
          (integer+ (classify 2) (classify 3)))
        """
        result = m.evaluate_raw(src)
        assert result.value == 50

    def test_bignum_scrutinee_takes_default(self):
        """A bignum scrutinee is out of table range and takes the default."""
        m = Menai()
        src = """
        (let ((classify (lambda (x)
          (if (integer=? x 1) 'one
          (if (integer=? x 2) 'two
          'other)))))
          (classify (integer-expn 2 100)))
        """
        result = m.evaluate_raw(src)
        assert isinstance(result, MenaiSymbol)
        assert result.name == 'other'


class TestTypeRefinement:
    """Tests for type refinement through integer? branch conditions."""

    def test_match_no_redundant_assert(self):
        """match on integer literals skips ASSERT_INTEGER via integer? type refinement.

        The match desugaring emits (if (integer? x) (integer=? x 1) ...),
        and the self-recursive call prevents inlining.  Type propagation
        tracks that the true edge of the integer? branch
        establishes x as integer, so the switch scrutinee guard is skipped.
        """
        from menai.bytecode.menai_bytecode import Opcode
        from menai.menai_compiler import MenaiCompiler

        src = """
        (let ((day-name (lambda (day-num)
          (if (integer=? day-num 0) (day-name 0)
          (match day-num
            (0 "sun") (1 "mon") (2 "tue") (3 "wed")
            (4 "thu") (5 "fri") (6 "sat") (_ "unknown"))))))
          (day-name 3))
        """
        compiler = MenaiCompiler()
        code = compiler.compile(src, "<test>")

        def find_switch(code_obj):
            for i in range(len(code_obj.instructions)):
                word = code_obj.instructions[i]
                op = (word >> 48) & 0xFFFF
                if op == Opcode.SWITCH_INTEGER:
                    prev = code_obj.instructions[i - 1]
                    prev_op = (prev >> 48) & 0xFFFF
                    return prev_op != Opcode.ASSERT_INTEGER

            for child in code_obj.code_objects:
                result = find_switch(child)
                if result is not None:
                    return result

            return None

        result = find_switch(code)
        assert result is not None, "no SWITCH_INTEGER found"
        assert result, "SWITCH_INTEGER preceded by redundant ASSERT_INTEGER"
