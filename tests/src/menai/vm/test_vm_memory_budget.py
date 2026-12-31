"""
Tests for the VM state's allocation budget and the error it reports.

`execute` converts an injected value into fast VM values before the program
runs, and that conversion allocates on the VM's heap, which refuses a request
past the state's byte budget.  A refusal must reach the caller as a MemoryError
that names what happened: a NULL with no exception set becomes a bare
SystemError from the C boundary and names neither the budget nor the stage.
"""

import pytest

from menai.menai_value import MenaiDict, MenaiInteger, MenaiList


def _big_list(count: int) -> MenaiList:
    """A list large enough that converting it exceeds a small budget."""
    return MenaiList(tuple(MenaiInteger(i) for i in range(count)))


def _big_dict(count: int) -> MenaiDict:
    """A dict large enough that converting it exceeds a small budget."""
    return MenaiDict(tuple(
        (MenaiInteger(i), MenaiInteger(i)) for i in range(count)))


class TestAllocationBudget:
    """The budget refuses an allocation and reports it as MemoryError."""

    def test_conversion_past_the_budget_raises_memory_error(self, menai):
        """Converting an injected list past the budget raises MemoryError."""
        menai.vm.set_budget(1 << 20)
        code = menai.compile("(list-length inputs)", inject=("inputs", _big_list(200000)))
        with pytest.raises(MemoryError):
            menai.vm.execute(code)

    def test_dict_conversion_past_the_budget_raises_memory_error(self, menai):
        """Converting an injected dict past the budget raises MemoryError."""
        menai.vm.set_budget(1 << 20)
        code = menai.compile("(dict-length inputs)", inject=("inputs", _big_dict(100000)))
        with pytest.raises(MemoryError):
            menai.vm.execute(code)

    def test_raising_the_budget_lets_the_same_program_run(self, menai):
        """The refusal is the budget, not the value: a raised budget runs it."""
        big = _big_list(200000)
        menai.vm.set_budget(1 << 20)
        code = menai.compile("(list-length inputs)", inject=("inputs", big))
        with pytest.raises(MemoryError):
            menai.vm.execute(code)

        menai.vm.set_budget(8 * 1024**3)
        assert menai.vm.execute(code).value == 200000
