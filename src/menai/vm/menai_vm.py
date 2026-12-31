"""Thin wrapper around the C VM execution engine."""

from collections.abc import Callable
from typing import cast

from menai.bytecode.menai_bytecode import Opcode
from menai.bytecode.menai_bytecode import CodeObject
from menai.menai_value import MenaiValue
from menai.vm.menai_vm_errors import _MenaiVMRuntimeError, translate_vm_error

# pylint: disable=no-name-in-module
from menai.vm.menai_vm_c import execute as _c_vm_execute  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import set_budget as _c_vm_set_budget  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import state_alloc as _c_vm_state_alloc  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import state_free as _c_vm_state_free  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import cancel as _c_vm_cancel  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import clear_cancel as _c_vm_clear_cancel  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import enable_profiling as _c_vm_enable_profiling  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import get_profile_data as _c_vm_get_profile_data  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import get_timing_data as _c_vm_get_timing_data  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import get_trace_data as _c_vm_get_trace_data  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import decode_artifact as _c_vm_decode_artifact  # type: ignore[import-not-found]
from menai.vm.menai_vm_c import encode_artifact as _c_vm_encode_artifact  # type: ignore[import-not-found]


class MenaiVM:
    """Wrapper around the C VM, exposing execute() and cancel()."""

    def __init__(self) -> None:
        self._state = _c_vm_state_alloc()

    def __del__(self) -> None:
        if hasattr(self, '_state'):
            _c_vm_state_free(self._state)

    def execute(self, code: CodeObject) -> MenaiValue:
        """Execute a code object and return the result."""
        try:
            return cast(Callable[..., MenaiValue], _c_vm_execute)(
                code, self._state
            )

        except _MenaiVMRuntimeError as exc:
            raise translate_vm_error(
                exc.code,
                exc.opcode,
                exc.ip,
                exc.call_depth,
                exc.user_value,
                exc.backtrace,
                exc.frame_dump,
                exc.expected_type,
                exc.arity_expected,
                exc.arity_actual,
                exc.arity_callee,
            ) from None

    def cancel(self) -> None:
        """
        Request cancellation of the currently executing code.

        Thread-safe: may be called from a different thread than the one
        executing the VM.  The flag is checked at the next cancellation
        check point in the C execution loop.
        """
        _c_vm_cancel(self._state)

    def clear_cancellation(self) -> None:
        """
        Clear any pending cancellation request.

        Called at the start of an evaluation so that a cancellation requested
        while no evaluation was in flight does not affect the next one.
        """
        _c_vm_clear_cancel(self._state)

    def set_budget(self, bytes_: int) -> None:
        """
        Set the allocation budget of this VM state, in bytes.

        The allocator refuses a request that would take the state past this
        ceiling, so a state cannot grow without bound.  The default is 8 GiB.
        """
        _c_vm_set_budget(self._state, bytes_)

    def enable_profiling(self) -> None:
        """Reset profiling counters and enable per-opcode profiling."""
        _c_vm_enable_profiling(self._state)

    def get_profile_data(self) -> dict[str, int]:
        """
        Return profiling data as a dict mapping opcode name to execution count.

        The special key "__total__" maps to total instruction count.
        Returns an empty dict if profiling was never enabled or the VM
        was not built with MENAI_PROFILE=1.
        """
        raw = _c_vm_get_profile_data(self._state)
        result: dict[str, int] = {}
        for key, count in raw.items():
            if key == "__total__":
                result["__total__"] = count

            else:
                result[Opcode(int(key)).name] = count

        return result

    def get_trace_data(self) -> tuple[list[int], list[int]]:
        """
        Return instruction and call counts from the most recent execute() call.

        Returns a pair (instr_counts, call_counts):

            instr_counts[i] — executions of the instruction with global ordinal i
            call_counts[c]  — calls to the code object with code ordinal c

        Both lists are in the canonical walk order defined by
        menai_render.menai_render_walk.walk_code_objects.  Returns
        ([], []) if tracing was never enabled.
        """
        instr_counts, call_counts = _c_vm_get_trace_data(self._state)
        return (cast(list[int], instr_counts), cast(list[int], call_counts))

    def get_timing_data(self) -> dict[str, int]:
        """
        Return timing data from the most recent execute() call.

        Returns a dict with:
            "convert_ns" — nanoseconds converting the Python CodeObject to native.
            "execute_ns" — nanoseconds in VM execution.
            "result_ns" — nanoseconds converting the result to a Python value;
                a structured result pays a boxed object per element here, so
                this can dwarf execute_ns when a large value is returned.
        """
        return cast(dict[str, int], _c_vm_get_timing_data(self._state))

    def decode_artifact(self, data: bytes) -> CodeObject:
        """Decode compiled-artefact bytes into a CodeObject."""
        return cast(Callable[..., CodeObject], _c_vm_decode_artifact)(data, self._state)

    def encode_artifact(self, code: CodeObject, diagnostics: bool = True) -> bytes:
        """Encode a CodeObject into its canonical artefact bytes."""
        return cast(
            Callable[..., bytes], _c_vm_encode_artifact
        )(code, self._state, diagnostics)
