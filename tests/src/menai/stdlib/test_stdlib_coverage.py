"""
Function coverage of each standard library module, measured by its own suite.

A module is measured only by the suite that exists to test it, never by another
module's suite, so a gap reported here is a gap in that module's own tests.

Two properties are asserted: every module compiles at least one function from
its own source, and no module contains bytecode that no execution can reach.
The second is a regression guard rather than a target: dead bytecode is a
compiler fault, not a missing test, and it is currently absent everywhere.
"""

import functools
from pathlib import Path

import pytest

from menai import Menai
from menai_test.test_run import run_file
from menai_trace.menai_trace_coverage import CoverageAccumulator
from menai_trace.menai_trace_source_coverage import SourceFileCoverage, coverage_for_source

_STDLIB_DIR = Menai.stdlib_path()
assert _STDLIB_DIR is not None

_SUFFIX = ".test.menai"
_MODULE_SUFFIX = ".menai"

# Modules whose own suite exercises every function in full.  A module leaves
# this set only when a test is removed or a path stops being taken.
#
# Seven modules are absent, each for an instruction no input can execute rather
# than for a missing test.  The suite that owns each case states it in its own
# header; in summary:
#
#   csv-decode        the fallthrough after a match over an enum whose arms name
#                     every variant; the tag it dispatches on cannot be anything
#                     else, and the jump table itself is already default-free
#   deflate-compress  arms of `align-writer` and `writer->bytes` at call sites
#                     whose writer is byte-aligned by construction, and the
#                     floor of four in `code-length-count`
#   gif-encode        a duplicated loop exit the compiler emits for a loop
#                     written as a self-recursive call
#   jpeg-decode       the default of an integer switch, which has no type to be
#                     exhaustive over, and the zero-size arm of `extend` as
#                     inlined into `decode-ac-value`, which rejects a zero-size
#                     symbol before it can get there
#   png-decode        a type test on a value the compiler cannot see is already
#                     of that type, and the arm of `normalise-pixel`'s match for
#                     a `colour-type` that is not an integer
#   pptx-decode       `decode-part`'s arm for a part with no byte content, as
#                     inlined into `decode-parts-under`, whose parts the filter
#                     ahead of it has already restricted to bytes
#   regexp            `scan`'s guard on its back edge, and `regexp-m`'s `_` arm
#                     for a node that is not a `regexp-op`
#
# Each follows from what the compiler can see, so none can be closed by a test.
_FULLY_COVERED = frozenset({
    "base64-decode", "base64-encode", "bmp-decode", "bmp-encode", "complex",
    "csv-encode", "deflate-decompress", "docx-decode", "docx-encode", "gif-decode",
    "gzip-compress", "gzip-decompress", "html-decode", "html-encode", "jpeg-encode",
    "json-decode", "json-encode", "png-encode", "pptx-encode", "stats",
    "tar-create", "tar-entries", "tar-extract", "xlsx-decode", "xlsx-encode",
    "xml-decode", "xml-encode", "zip-create", "zip-entries", "zip-extract",
    "zlib-compress", "zlib-decompress",
})


def _subject(test_file: Path) -> str | None:
    """Return the module a suite tests, or None when it has no single subject."""
    subject = test_file.name[:-len(_SUFFIX)]
    if not (test_file.parent / f"{subject}{_MODULE_SUFFIX}").is_file():
        return None

    return f"{subject}{_MODULE_SUFFIX}"


def _module_name(test_file: Path) -> str:
    """Return the module name of a suite, without either file extension."""
    return test_file.name[:-len(_SUFFIX)]


_SUBJECT_TEST_FILES = [
    test_file
    for test_file in sorted(_STDLIB_DIR.glob(f"*{_SUFFIX}"))
    if _subject(test_file) is not None
]

_FULLY_COVERED_TEST_FILES = [
    test_file for test_file in _SUBJECT_TEST_FILES if _module_name(test_file) in _FULLY_COVERED
]


@functools.lru_cache(maxsize=None)
def _report(test_file: Path) -> SourceFileCoverage:
    """Run a suite and return the coverage of the module it tests."""
    accumulator = CoverageAccumulator()
    run_file(test_file, None, coverage=accumulator)

    subject = _subject(test_file)
    assert subject is not None
    return coverage_for_source(accumulator.result(), subject)


@pytest.mark.parametrize("test_file", _SUBJECT_TEST_FILES, ids=_module_name)
def test_module_compiles_functions_from_its_own_source(test_file: Path) -> None:
    """Every standard library module contributes at least one function to its own suite."""
    report = _report(test_file)

    assert report.function_count() > 0, f"{report.source_file} compiled no functions"


@pytest.mark.parametrize("test_file", _SUBJECT_TEST_FILES, ids=_module_name)
def test_module_has_no_dead_bytecode(test_file: Path) -> None:
    """No function in a standard library module contains an instruction nothing can reach."""
    report = _report(test_file)

    dead = [
        f"  {outcome.function.code.name} line {outcome.function.code.source_line}: "
        f"{[instruction.index for instruction in outcome.unreachable_instructions()]}"
        for outcome in report.outcomes
        if outcome.unreachable_instructions()
    ]
    assert not dead, f"{report.source_file} contains unreachable bytecode:\n" + "\n".join(dead)


@pytest.mark.parametrize("test_file", _FULLY_COVERED_TEST_FILES, ids=_module_name)
def test_fully_covered_module_stays_fully_covered(test_file: Path) -> None:
    """A module whose suite exercises every function in full continues to do so."""
    report = _report(test_file)

    incomplete = [
        f"  {outcome.function.code.name} line {outcome.function.code.source_line} "
        f"({outcome.status()})"
        for outcome in report.outcomes
        if not outcome.fully_covered()
    ]
    assert not incomplete, f"{report.source_file} is no longer fully covered:\n" + "\n".join(incomplete)
