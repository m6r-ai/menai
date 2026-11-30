"""Tests for the COPY opcode."""

import pytest

from menai.bytecode.menai_bytecode import CodeObject, Instruction, Opcode
from menai.menai_value import MenaiInteger, MenaiList, MenaiString, MenaiBoolean, Menai_NONE
from menai.vm.menai_vm_c import execute as c_vm_execute
from menai.vm.menai_vm_c import state_alloc as c_vm_state_alloc
from menai.vm.menai_vm_c import state_free as c_vm_state_free
from menai.vm.menai_vm_c import validate as c_vm_validate
from menai.vm.menai_vm_errors import ValidationError, ValidationErrorType


def _make_code(instructions, local_count, constants=None, code_objects=None):
    """Build a minimal CodeObject for VM / validator tests."""
    return CodeObject(
        instructions=instructions,
        constants=constants or [],
        code_objects=code_objects or [],
        param_count=0,
        local_count=local_count,
        outgoing_arg_slots=0,
    )


class TestCopyOpcode:
    """Tests for the COPY opcode in the C VM."""

    def setup_method(self):
        pass  # C VM is stateless — no setup needed

    def _run(self, code):
        state = c_vm_state_alloc()
        try:
            result = c_vm_execute(code, state)
        finally:
            c_vm_state_free(state)
        return result.describe()

    def test_copy_integer(self):
        """COPY copies an integer from one register to another."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),   # r0 = 42
            Instruction(Opcode.COPY, dest=1, src0=0),          # r1 = r0
            Instruction(Opcode.RETURN, src0=1),                # return r1
        ], local_count=2, constants=[MenaiInteger(42)])
        assert self._run(code) == MenaiInteger(42).describe()

    def test_copy_string(self):
        """COPY copies a string value."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2, constants=[MenaiString("hello")])
        assert self._run(code) == MenaiString("hello").describe()

    def test_copy_boolean(self):
        """COPY copies a boolean value."""
        code = _make_code([
            Instruction(Opcode.LOAD_TRUE, dest=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2)
        assert self._run(code) == MenaiBoolean(True).describe()

    def test_copy_none(self):
        """COPY copies a none value."""
        code = _make_code([
            Instruction(Opcode.LOAD_NONE, dest=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2)
        assert self._run(code) == Menai_NONE.describe()

    def test_copy_same_register(self):
        """COPY with dest == src0 is a no-op."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=0, src0=0),
            Instruction(Opcode.RETURN, src0=0),
        ], local_count=1, constants=[MenaiInteger(7)])
        assert self._run(code) == MenaiInteger(7).describe()

    def test_copy_chain(self):
        """A chain of COPYs propagates the value correctly."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.COPY, dest=2, src0=1),
            Instruction(Opcode.COPY, dest=3, src0=2),
            Instruction(Opcode.RETURN, src0=3),
        ], local_count=4, constants=[MenaiInteger(99)])
        assert self._run(code) == MenaiInteger(99).describe()

    def test_copy_does_not_alias(self):
        """Overwriting the source register after COPY does not affect the dest."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),   # r0 = 1
            Instruction(Opcode.COPY, dest=1, src0=0),          # r1 = r0  (1)
            Instruction(Opcode.LOAD_CONST, dest=0, src0=1),   # r0 = 2  (overwrite source)
            Instruction(Opcode.RETURN, src0=1),                # return r1 → still 1
        ], local_count=2, constants=[MenaiInteger(1), MenaiInteger(2)])
        assert self._run(code) == MenaiInteger(1).describe()


class TestCopyDisassembly:
    """Tests for the COPY opcode's disassembly representation."""

    def test_repr(self):
        instr = Instruction(Opcode.COPY, dest=3, src0=7)
        assert repr(instr) == "r3 = COPY r7"

    def test_repr_same_register(self):
        instr = Instruction(Opcode.COPY, dest=0, src0=0)
        assert repr(instr) == "r0 = COPY r0"


class TestMoveOpcode:
    """MOVE transfers a value: the source slot is cleared to #none."""

    def _run(self, code):
        state = c_vm_state_alloc()
        try:
            result = c_vm_execute(code, state)
        finally:
            c_vm_state_free(state)
        return result.describe()

    def test_move_delivers_the_value(self):
        """MOVE leaves the value in the destination."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.MOVE, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2, constants=[MenaiInteger(42)])
        assert self._run(code) == MenaiInteger(42).describe()

    def test_move_clears_the_source(self):
        """The source slot holds #none once the transfer has run."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.MOVE, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=0),
        ], local_count=2, constants=[MenaiInteger(42)])
        assert self._run(code) == Menai_NONE.describe()

    def test_move_collection_clears_the_source(self):
        """A transferred collection leaves no reference behind."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.MOVE, dest=1, src0=0),
            Instruction(Opcode.NONE_P, dest=2, src0=0),
            Instruction(Opcode.RETURN, src0=2),
        ], local_count=3, constants=[MenaiList(elements=(MenaiInteger(1),))])
        assert self._run(code) == MenaiBoolean(True).describe()

    def test_move_onto_its_own_slot_is_a_no_op(self):
        """Moving a slot onto itself leaves the value in place."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.MOVE, dest=0, src0=0),
            Instruction(Opcode.RETURN, src0=0),
        ], local_count=1, constants=[MenaiInteger(7)])
        assert self._run(code) == MenaiInteger(7).describe()

    def test_move_chain(self):
        """A chain of transfers moves the value along, one slot at a time."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.MOVE, dest=1, src0=0),
            Instruction(Opcode.MOVE, dest=2, src0=1),
            Instruction(Opcode.RETURN, src0=2),
        ], local_count=3, constants=[MenaiInteger(9)])
        assert self._run(code) == MenaiInteger(9).describe()


class TestMoveDisassembly:
    """Tests for the MOVE opcode's disassembly representation."""

    def test_repr(self):
        instr = Instruction(Opcode.MOVE, dest=3, src0=7)
        assert repr(instr) == "r3 = MOVE r7"


class TestMoveOpcodeArgCount:
    """MOVE must declare 1 instruction-stream argument."""

    def test_arg_count(self):
        assert Opcode.MOVE.arg_count() == 1


class TestCopyOpcodeArgCount:
    """COPY must declare 1 instruction-stream argument."""

    def test_arg_count(self):
        assert Opcode.COPY.arg_count() == 1


class TestCopyValidation:
    """Tests for COPY validation in the bytecode validator."""

    def _validate(self, code):
        """Validate via the C validator."""
        state = c_vm_state_alloc()
        try:
            c_vm_validate(state, code)
        finally:
            c_vm_state_free(state)

    def test_valid_copy(self):
        """A well-formed COPY passes validation."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2, constants=[MenaiInteger(1)])
        self._validate(code)  # must not raise

    def test_copy_src_out_of_bounds(self):
        """COPY with src0 >= local_count must fail index validation."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=1, src0=99),   # 99 is out of bounds
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2, constants=[MenaiInteger(1)])
        with pytest.raises(ValidationError) as exc_info:
            self._validate(code)
        assert exc_info.value.error_type == ValidationErrorType.INVALID_VARIABLE_ACCESS

    def test_copy_dest_out_of_bounds(self):
        """COPY with dest >= local_count must fail index validation."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=99, src0=0),   # 99 is out of bounds
            Instruction(Opcode.RETURN, src0=0),
        ], local_count=2, constants=[MenaiInteger(1)])
        with pytest.raises(ValidationError) as exc_info:
            self._validate(code)
        assert exc_info.value.error_type == ValidationErrorType.INVALID_VARIABLE_ACCESS

    def test_copy_uninitialized_src(self):
        """COPY from an uninitialised register must fail initialization validation."""
        code = _make_code([
            Instruction(Opcode.COPY, dest=1, src0=0),   # r0 never written
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2)
        with pytest.raises(ValidationError) as exc_info:
            self._validate(code)
        assert exc_info.value.error_type == ValidationErrorType.UNINITIALIZED_VARIABLE

    def test_copy_initializes_dest(self):
        """COPY must mark dest as initialized so a subsequent RETURN is valid."""
        code = _make_code([
            Instruction(Opcode.LOAD_CONST, dest=0, src0=0),
            Instruction(Opcode.COPY, dest=1, src0=0),
            Instruction(Opcode.RETURN, src0=1),
        ], local_count=2, constants=[MenaiInteger(0)])
        self._validate(code)  # must not raise
