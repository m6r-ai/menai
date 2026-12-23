"""
Build script for the Menai C VM extension.

The extension definition lives here (rather than in pyproject.toml) because
it requires platform-specific compile flags (-Werror / /WX) that cannot be
expressed declaratively in the [tool.setuptools.ext-modules] table.

Everything else — package metadata, discovery, scripts — is handled by
pyproject.toml.  This file only contributes the ext-modules.

Usage:
    python setup.py build_ext --inplace    # development build
"""

import sys
import os
import subprocess
import sysconfig

from setuptools import Extension, setup

_MENAI_VM_SRC = "src/menai/vm"


def _posix_optimisation_level() -> str:
    """
    Return the optimisation level to use with GCC or Clang.

    Clang is measurably fastest on this extension at -O3, while GCC is left at
    -O2.  The compiler is read from CC and then from the configuration of the
    interpreter being extended, because CPython is built with either compiler on
    several platforms and the two do not agree on which level is fastest.  A
    compiler that cannot be identified gets -O2.
    """
    compiler = str(os.environ.get("CC") or sysconfig.get_config_var("CC") or "")

    return "-O3" if "clang" in compiler.lower() else "-O2"


#
# Generate the opcode header from the Python Opcode enum before compiling.
# This ensures the C defines are always in sync regardless of how the build
# is invoked (make, setup.py, cibuildwheel, pip install from sdist).
#
subprocess.run([sys.executable, "-m", "tools.gen_opcode_defs"], check=True)

#
# The optimisation level is chosen per compiler, as described above.  It is
# applied last so that it wins over the level distutils puts on the command line
# of its own accord.
#
extensions = [
    Extension(
        name="menai.vm.menai_vm_c",
        sources=[
            f"{_MENAI_VM_SRC}/menai_vm_alloc.c",
            f"{_MENAI_VM_SRC}/menai_vm_api.c",
            f"{_MENAI_VM_SRC}/menai_vm_artifact.c",
            f"{_MENAI_VM_SRC}/menai_vm_bigint.c",
            f"{_MENAI_VM_SRC}/menai_vm_bridge.c",
            f"{_MENAI_VM_SRC}/menai_vm_bytes.c",
            f"{_MENAI_VM_SRC}/menai_vm_c.c",
            f"{_MENAI_VM_SRC}/menai_vm_code.c",
            f"{_MENAI_VM_SRC}/menai_vm_decimal.c",
            f"{_MENAI_VM_SRC}/menai_vm_dict.c",
            f"{_MENAI_VM_SRC}/menai_vm_enum.c",
            f"{_MENAI_VM_SRC}/menai_vm_enumtype.c",
            f"{_MENAI_VM_SRC}/menai_vm_float.c",
            f"{_MENAI_VM_SRC}/menai_vm_format.c",
            f"{_MENAI_VM_SRC}/menai_vm_function.c",
            f"{_MENAI_VM_SRC}/menai_vm_hashtable.c",
            f"{_MENAI_VM_SRC}/menai_vm_gc.c",
            f"{_MENAI_VM_SRC}/menai_vm_hash.c",
            f"{_MENAI_VM_SRC}/menai_vm_integer.c",
            f"{_MENAI_VM_SRC}/menai_vm_list.c",
            f"{_MENAI_VM_SRC}/menai_vm_string.c",
            f"{_MENAI_VM_SRC}/menai_vm_set.c",
            f"{_MENAI_VM_SRC}/menai_vm_state.c",
            f"{_MENAI_VM_SRC}/menai_vm_struct.c",
            f"{_MENAI_VM_SRC}/menai_vm_structtype.c",
            f"{_MENAI_VM_SRC}/menai_vm_symbol.c",
            f"{_MENAI_VM_SRC}/menai_vm_validate.c",
            f"{_MENAI_VM_SRC}/menai_vm_value.c",
            f"{_MENAI_VM_SRC}/menai_vm_vector.c",
        ],
        include_dirs=[_MENAI_VM_SRC],
        #
        # The generated header is a real input to every translation unit, but
        # distutils tracks only the .c files it compiles.  Without this a
        # header-only change (an _op(...) edit) reuses stale objects, which
        # silently produces an extension built against the previous tables.
        #
        # This does not cover a change of MENAI_DEBUG_* configuration:
        # distutils does not track -D flags, so switching configurations here
        # reuses the previous objects and produces an extension without the
        # requested checks.  Use the Makefile's build targets, which record the
        # configuration they built and clear the objects when it changes.
        #
        depends=[f"{_MENAI_VM_SRC}/menai_vm_opcodes.h"],
        #
        # -falign-functions=64: the dispatch loop is one enormous function, and
        # how the image lays it out against the cache lines moves its wall
        # clock by several percent — measured at up to 8% median across the
        # benchmark corpus, with identical instruction counts, when an unrelated
        # change elsewhere in the library moved it.  Starting every function on
        # a cache line recovers part of that and costs a little padding.  There
        # is no equivalent on MSVC, which is left alone.
        #
        extra_compile_args=(
            ["/O2", "/std:c11", "/WX"] if sys.platform == "win32"
            else [_posix_optimisation_level(), "-std=c11", "-Werror", "-falign-functions=64"]
        ),
        define_macros=(
            [("MENAI_CHECKED", "1")] if os.environ.get("MENAI_CHECKED") else []
        ) + (
            [("MENAI_DEBUG_LEAKS", "1")] if os.environ.get("MENAI_DEBUG_LEAKS") else []
        ) + (
            [("MENAI_DEBUG_MAGIC", "1")] if os.environ.get("MENAI_DEBUG_MAGIC") else []
        ) + (
            [("MENAI_DEBUG_GC", "1")] if os.environ.get("MENAI_DEBUG_GC") else []
        ) + (
            [("MENAI_DEBUG_TYPES", "1")] if os.environ.get("MENAI_DEBUG_TYPES") else []
        ),
    ),
]

setup(ext_modules=extensions)
