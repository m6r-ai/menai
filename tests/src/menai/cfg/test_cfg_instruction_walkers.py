"""
Tests that the CFG value walkers cover every instruction type.

Every non-terminator instruction lives in `MenaiCFGBlock.instrs`, so three functions have
to know about all of them:

  - `value_ids_in_instr` reports the values an instruction reads,
  - `result_id_in_instr` reports the value it defines, if any,
  - `substitute_value_in_instr` rewrites the values it reads.

Each of them falls back to "no operands" for an instruction type it does not recognise.
That fallback is right for a constant, which really has no operands, but it is also what a
missing case looks like: an instruction whose operands go unreported looks exactly like one
that has none.  The consequences are silent rather than loud — a value read only by an
unhandled instruction is counted as unused and can be deleted, and a substitution leaves the
operand naming a value whose definition may then be removed.

These tests therefore state the operands of every instruction type explicitly, and check all
three functions against that statement, so a new instruction type cannot join the union
without being handled by each of them.
"""

from dataclasses import dataclass
from typing import get_args

import pytest

from menai.cfg.menai_cfg import (
    MenaiCFGApplyInstr,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGConstInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGFunction,
    MenaiCFGGuardInstr,
    MenaiCFGInstr,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGParamInstr,
    MenaiCFGPatchClosureInstr,
    MenaiCFGPhiInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGValue,
    result_id_in_instr,
    value_ids_in_instr,
)
from menai.cfg.menai_cfg_optimization_pass import substitute_value_in_instr
from menai.menai_value import MenaiEnumType, MenaiInteger, MenaiStructType


_RESULT = MenaiCFGValue(id=1, hint="result")
_CHILD = MenaiCFGFunction(blocks=(), free_vars=("f",), binding_name="f")
_STRUCT_TYPE = MenaiStructType("point", 1, ("x", "y"))
_ENUM_TYPE = MenaiEnumType("state", 2, ("idle", "running"))


@dataclass(frozen=True)
class _Sample:
    """
    An instruction to check, with the operands it declares and the result it defines.

    `operands` lists the values the instruction reads, in the order the walkers report
    them; `result` is None for the instruction types that define no value.
    """

    name: str
    instr: MenaiCFGInstr
    operands: tuple[MenaiCFGValue, ...]
    result: MenaiCFGValue | None


def _samples() -> list[_Sample]:
    """Return one instance of every instruction type in the CFG union."""
    a = MenaiCFGValue(id=101, hint="a")
    b = MenaiCFGValue(id=102, hint="b")
    c = MenaiCFGValue(id=103, hint="c")

    return [
        _Sample("ConstInstr", MenaiCFGConstInstr(result=_RESULT, value=MenaiInteger(1)), (), _RESULT),
        _Sample("ParamInstr", MenaiCFGParamInstr(result=_RESULT, index=0, param_name="x"), (), _RESULT),
        _Sample("FreeVarInstr", MenaiCFGFreeVarInstr(result=_RESULT, index=0, var_name="f"), (), _RESULT),
        _Sample("BuiltinInstr", MenaiCFGBuiltinInstr(result=_RESULT, op="integer+", args=(a, b)), (a, b), _RESULT),
        _Sample("CallInstr", MenaiCFGCallInstr(result=_RESULT, func=a, args=(b, c)), (a, b, c), _RESULT),
        _Sample("ApplyInstr", MenaiCFGApplyInstr(result=_RESULT, func=a, arg_list=b), (a, b), _RESULT),
        _Sample(
            "MakeClosureInstr",
            MenaiCFGMakeClosureInstr(result=_RESULT, function=_CHILD, captures=(a, b)),
            (a, b),
            _RESULT,
        ),
        _Sample(
            "MakeStructInstr",
            MenaiCFGMakeStructInstr(result=_RESULT, struct_type=_STRUCT_TYPE, args=(a, b)),
            (a, b),
            _RESULT,
        ),
        _Sample(
            "MakeEnumInstr",
            MenaiCFGMakeEnumInstr(result=_RESULT, enum_type=_ENUM_TYPE, variant_index=1),
            (),
            _RESULT,
        ),
        _Sample("MakeListInstr", MenaiCFGMakeListInstr(result=_RESULT, args=(a, b)), (a, b), _RESULT),
        _Sample("MakeVectorInstr", MenaiCFGMakeVectorInstr(result=_RESULT, args=(a, b)), (a, b), _RESULT),
        _Sample("MakeSetInstr", MenaiCFGMakeSetInstr(result=_RESULT, args=(a, b)), (a, b), _RESULT),
        _Sample(
            "MakeDictInstr",
            MenaiCFGMakeDictInstr(result=_RESULT, pairs=((a, b), (b, c))),
            (a, b, b, c),
            _RESULT,
        ),
        _Sample(
            "StructGetIndexedInstr",
            MenaiCFGStructGetIndexedInstr(result=_RESULT, struct=a, index=1),
            (a,),
            _RESULT,
        ),
        _Sample(
            "StructWithIndexedInstr",
            MenaiCFGStructWithIndexedInstr(result=_RESULT, struct=a, index=1, value=b),
            (a, b),
            _RESULT,
        ),
        _Sample(
            "PatchClosureInstr",
            MenaiCFGPatchClosureInstr(closure=a, capture_index=0, value=b),
            (a, b),
            None,
        ),
        _Sample("GuardInstr", MenaiCFGGuardInstr(value=a, expected_type="integer"), (a,), None),
        _Sample("PhiInstr", MenaiCFGPhiInstr(result=_RESULT, incoming=((a, 0), (b, 1))), (a, b), _RESULT),
    ]


_SAMPLES = _samples()


def test_the_samples_cover_the_whole_instruction_union() -> None:
    """
    The sample table names exactly the instruction types the CFG union contains.

    The other tests can only check what this table lists, so an instruction type added to
    the union without a sample here would be checked by nothing.  Comparing the two sets
    makes that omission a failure of this test rather than a silent gap.
    """
    sampled = {type(sample.instr) for sample in _SAMPLES}
    assert sampled == set(get_args(MenaiCFGInstr))


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda sample: sample.name)
def test_value_ids_reports_every_operand(sample: _Sample) -> None:
    """`value_ids_in_instr` reports exactly the values the instruction reads."""
    assert value_ids_in_instr(sample.instr) == [value.id for value in sample.operands]


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda sample: sample.name)
def test_result_id_reports_the_defined_value(sample: _Sample) -> None:
    """`result_id_in_instr` reports the defined value, or None when there is none."""
    expected = None if sample.result is None else sample.result.id
    assert result_id_in_instr(sample.instr) == expected


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda sample: sample.name)
def test_substitution_rewrites_every_operand(sample: _Sample) -> None:
    """A substitution replaces every operand, so no position is left naming the old value."""
    replacements = {
        value.id: MenaiCFGValue(id=value.id + 1000, hint=value.hint)
        for value in sample.operands
    }
    substituted = substitute_value_in_instr(sample.instr, replacements)
    expected = [replacements[value.id].id for value in sample.operands]
    assert value_ids_in_instr(substituted) == expected
