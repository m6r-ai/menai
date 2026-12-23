.DEFAULT_GOAL := build

#
# Detect the operating system.
#
UNAME := $(shell uname -s)

#
# Python interpreter — uses the venv if present, otherwise system python3.
#
PYTHON := $(shell test -f venv/bin/python && echo venv/bin/python || echo python3)

#
# Extension entry point — the single .c file that defines the Python module.
#
SO_CORE_SOURCES := src/menai/vm/menai_vm_c.c

#
# All C source and header files in the menai VM directory — any change to any
# of them triggers a rebuild.
#
C_SOURCES := $(wildcard src/menai/vm/menai_vm_*.[ch])

#
# Generated header — opcode #defines produced from the Python Opcode enum.
#
GEN_OPCODE_HEADER := src/menai/vm/menai_vm_opcodes.h

#
# Derive the expected .so name from the Python ABI tag.
#
EXT_SUFFIX := $(shell $(PYTHON) -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))")

SO_FILES := \
	$(patsubst src/menai/vm/%.c, src/menai/vm/%$(EXT_SUFFIX), $(SO_CORE_SOURCES))

#
# The compiled extension is a product of the sources *and* of the MENAI_DEBUG_*
# configuration, but distutils tracks only the sources.  Left to itself,
# `make build` after `make build-types` therefore does nothing: the debug-built
# extension still looks up to date, the release recipe never runs, and the tree
# stays in a configuration AGENTS.md forbids benchmarking, so a later
# measurement silently describes the wrong build.
#
# A build writes a stamp named for the configuration it produced and deletes
# the stamps of the others, so the stamp present says which configuration the
# extension is, and its timestamp says when that configuration was built.  A
# target therefore depends on its own stamp and is out of date exactly when a
# different configuration was built, or when the sources changed since.
#
# Comparing the configuration in the build recipe instead would need either a
# prerequisite that always runs — which makes the extension itself always out
# of date — or a comparison outside the recipe, which make cannot express
# without also always running it.
#
CONFIG_STAMP_DIR := build
CONFIG_PREFIX := $(CONFIG_STAMP_DIR)/menai-config-
CONFIG_STAMP := $(CONFIG_PREFIX)release
DEBUG_CONFIG_STAMPS := \
	$(CONFIG_PREFIX)types \
	$(CONFIG_PREFIX)checked \
	$(CONFIG_PREFIX)leaks \
	$(CONFIG_PREFIX)magic \
	$(CONFIG_PREFIX)debug \
	$(CONFIG_PREFIX)gc
ALL_CONFIG_STAMPS := $(CONFIG_STAMP) $(DEBUG_CONFIG_STAMPS)

#
# Build all extensions in-place.
#
.PHONY: build

build: $(SO_FILES)

$(GEN_OPCODE_HEADER): src/menai/bytecode/menai_bytecode.py tools/gen_opcode_defs.py
	$(PYTHON) -m tools.gen_opcode_defs

$(SO_FILES): $(C_SOURCES) $(GEN_OPCODE_HEADER) $(CONFIG_STAMP)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	$(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)

#
# Each build records the configuration it produced by stamping its own file and
# retiring the others.  `filter-out` keeps a stamp's own recipe from deleting
# the stamp it is about to write, which would make it look out of date again on
# the next invocation.
#
$(CONFIG_STAMP): $(C_SOURCES) $(GEN_OPCODE_HEADER)
	@mkdir -p $(CONFIG_STAMP_DIR)
	@rm -f $(filter-out $@,$(ALL_CONFIG_STAMPS))
	@touch $@

#
# Build with the leak detector enabled (MENAI_DEBUG_LEAKS).
#
.PHONY: build-leaks

build-leaks: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_DEBUG_LEAKS=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)leaks,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)leaks

#
# Build with use-after-free magic detection enabled (MENAI_DEBUG_MAGIC).
#
.PHONY: build-magic

build-magic: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_DEBUG_MAGIC=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)magic,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)magic

#
# Build with both leak detector and magic detection enabled.
#
.PHONY: build-debug

build-debug: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_DEBUG_LEAKS=1 MENAI_DEBUG_MAGIC=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)debug,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)debug

#
# Build with the per-instruction operand-type checks enabled
# (MENAI_DEBUG_TYPES).
#
.PHONY: build-types

build-types: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_DEBUG_TYPES=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)types,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)types

#
# Build the checked configuration (MENAI_CHECKED): the operand-type checks of
# a MENAI_DEBUG_TYPES build in a build that may ship.  A mismatch raises a
# Menai error rather than aborting, and none of the debug oracles are in it.
# See ADR-0091 D4.
#
.PHONY: build-checked

build-checked: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_CHECKED=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)checked,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)checked

#
# Build with magic detection and closure-collector / teardown tracing
# (MENAI_DEBUG_GC).  Used to diagnose lifetime bugs that surface only when a
# MenaiVMState is reused across many execute() calls.
#
.PHONY: build-gc

build-gc: $(GEN_OPCODE_HEADER)
	@rm -f $(SO_FILES)
	@rm -rf build/temp.* build/lib.*
	MENAI_DEBUG_MAGIC=1 MENAI_DEBUG_GC=1 $(PYTHON) setup.py build_ext --inplace
	@mkdir -p $(CONFIG_STAMP_DIR) && touch $(SO_FILES)
	@rm -f $(filter-out $(CONFIG_PREFIX)gc,$(ALL_CONFIG_STAMPS))
	@touch $(CONFIG_PREFIX)gc

#
# Run the full test suite.
#
.PHONY: test

test:
	$(PYTHON) -m pytest tests/

#
# Run the test suite excluding the standard library module tests, which are
# slow because each parametrised case compiles and runs a full Menai suite.
# The standard library is still exercised by `make test` and by CI.
#
.PHONY: test-fast

test-fast:
	$(PYTHON) -m pytest tests/ --ignore=tests/src/menai/stdlib

#
# Run the full test suite against the operand-type checks.  ADR-0084 makes this
# configuration mandatory in CI rather than a convenience: it is the oracle that
# makes the compiler's type analysis trustworthy, and the release build omits
# every one of those checks.  A failure here is a compiler bug or a wrong
# declaration, not a failing test.
#
# `build` runs afterwards, so the tree is left in the configuration benchmarks
# are allowed to run against, and the stamps are what make that restore a real
# rebuild rather than a silent no-op.  If the suite fails the recipe stops
# before it, which leaves the debug build in place for diagnosis; `make build`
# then restores the release build.
#
# `build` is invoked as a sub-make so that it re-reads the Makefile, and so that
# the stamps it finds are the ones `build-types` left.  The environment prefix
# on the `setup.py` line is scoped to that line, so nothing leaks into it.
#
.PHONY: test-types

test-types:
	$(MAKE) build-types
	$(PYTHON) -m pytest tests/ -x -q
	$(MAKE) build

#
# Run the full test suite against the checked configuration.  A host that
# accepts bytecode it did not compile ships this configuration, so the suite
# must pass under it as well.
#
.PHONY: test-checked

test-checked:
	$(MAKE) build-checked
	$(PYTHON) -m pytest tests/ -x -q
	$(MAKE) build

#
# Remove the compiled .so files, generated opcode header, and cached
# build artifacts (object files and staged .so in build/temp.* and build/lib.*).
# Without removing the build dirs, setuptools will skip recompilation
# and just copy the stale .so from build/lib.* into src/menai/vm/.
#
.PHONY: clean

clean:
	rm -f $(SO_FILES)
	rm -f $(GEN_OPCODE_HEADER)
	rm -rf build/temp.* build/lib.*
	rm -f $(ALL_CONFIG_STAMPS)

#
# Remove all build artefacts.
#
.PHONY: realclean

realclean: clean
	find src -name "*.pyc" -delete
	find src -name "__pycache__" -type d -exec rm -rf {} +

#
# The artefact codec of ADR-0092 is checked against the compiler's own output:
# write one artefact per corpus program, build the standalone checker from the
# VM core (which is free of CPython without the bridge), and require every
# artefact to decode, validate and re-encode to the same bytes.
#
ARTIFACT_CORE_SOURCES := $(filter-out src/menai/vm/menai_vm_bridge.c,$(wildcard src/menai/vm/menai_vm_*.c))
FUZZ_ITERATIONS ?= 50

.PHONY: artifact-check

artifact-check: $(GEN_OPCODE_HEADER)
	@rm -rf build/artifacts
	@mkdir -p build/artifacts
	$(PYTHON) -m tools.corpus_walk --artefacts build/artifacts > /dev/null
	$(CC) -std=c11 -O2 -ffp-contract=off -I src/menai/vm -o build/artifact_check $(ARTIFACT_CORE_SOURCES) tools/artifact_check.c
	build/artifact_check build/artifacts/*.mnar

.PHONY: artifact-fuzz

artifact-fuzz: $(GEN_OPCODE_HEADER)
	@rm -rf build/artifacts
	@mkdir -p build/artifacts
	$(PYTHON) -m tools.corpus_walk --artefacts build/artifacts > /dev/null
	$(CC) -std=c11 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -ffp-contract=off -I src/menai/vm -o build/artifact_fuzz $(ARTIFACT_CORE_SOURCES) tools/artifact_fuzz.c
	ASAN_OPTIONS=detect_leaks=0 build/artifact_fuzz $(FUZZ_ITERATIONS) build/artifacts/*.mnar

#
# libmenai — the VM core as a static library, with no CPython in it — and
# menai-run, a host that includes only menai_vm.h and links only this.  That
# is the embedding interface of ADR-0091 D1: the extension is one binding
# among several, not the only way in.
#
LIBMENAI := build/libmenai.a
MENAI_RUN := build/menai-run

.PHONY: libmenai

libmenai: $(LIBMENAI)

$(LIBMENAI): $(ARTIFACT_CORE_SOURCES) $(GEN_OPCODE_HEADER)
	@rm -rf build/libmenai
	@mkdir -p build/libmenai
	@for src in $(ARTIFACT_CORE_SOURCES); do \
		$(CC) -std=c11 -O2 -DNDEBUG -falign-functions=64 -ffp-contract=off -I src/menai/vm -c $$src -o build/libmenai/`basename $$src .c`.o || exit 1; \
	done
	$(AR) rcs $(LIBMENAI) build/libmenai/*.o

.PHONY: menai-run

menai-run: $(MENAI_RUN)

$(MENAI_RUN): tools/menai_run.c $(LIBMENAI)
	$(CC) -std=c11 -O2 -ffp-contract=off -I src/menai/vm -o $(MENAI_RUN) tools/menai_run.c $(LIBMENAI)

#
# api-check — the public interface exercised the way an embedder exercises it.
# tools/api_check.c includes only menai_vm.h and links only libmenai, so
# decoding an artefact, validating it, executing it, taking an export out of
# the result and calling it with arguments are all reachable through what that
# header declares.  The module it calls is tools/api_check.menai, compiled and
# written by the corpus walker like any other program.
#
API_CHECK := build/api_check
API_CHECK_ARTEFACT := build/api-artifacts/api_check.menai.mnar

.PHONY: api-check

api-check: $(API_CHECK) $(API_CHECK_ARTEFACT)
	$(API_CHECK) $(API_CHECK_ARTEFACT)

$(API_CHECK): tools/api_check.c $(LIBMENAI)
	$(CC) -std=c11 -O2 -ffp-contract=off -I src/menai/vm -o $(API_CHECK) tools/api_check.c $(LIBMENAI)

$(API_CHECK_ARTEFACT): tools/api_check.menai $(GEN_OPCODE_HEADER)
	@rm -rf build/api-artifacts
	$(PYTHON) -m tools.corpus_walk --artefacts build/api-artifacts tools/api_check.menai > /dev/null

# The freestanding build of the core — ADR-0091 D6's "no libc dependency beyond
# the freestanding subset".  The core is compiled with -ffreestanding and the
# archive is then checked for the symbols outside that subset: allocation,
# stdio, string-to-number conversion and the str* family.  What may remain
# undefined is the mem* family the compiler lowers a struct copy or a block
# move into, which the freestanding environment supplies.  Nothing else: the
# transcendentals are the language's own (ADR-0093) and the IEEE-pinned float
# operations are implemented in the core too (menai_vm_exact.c), so the archive
# names no math library either.
#
LIBMENAI_FREESTANDING := build/libmenai-freestanding.a
FREESTANDING_FORBIDDEN := malloc|calloc|realloc|free|strdup|strndup|printf|fprintf|sprintf|snprintf|vsnprintf|vprintf|strtod|strtol|strtoul|strtoll|strtoull|atof|atoi|atol|strlen|strcmp|strncmp|strchr|strrchr|strcpy|strncpy|strcat

.PHONY: libmenai-freestanding

libmenai-freestanding: $(GEN_OPCODE_HEADER)
	@rm -rf build/libmenai-freestanding
	@mkdir -p build/libmenai-freestanding
	@for src in $(ARTIFACT_CORE_SOURCES); do \
		$(CC) -std=c11 -O2 -DNDEBUG -ffreestanding -ffp-contract=off -I src/menai/vm -c $$src -o build/libmenai-freestanding/`basename $$src .c`.o || exit 1; \
	done
	$(AR) rcs $(LIBMENAI_FREESTANDING) build/libmenai-freestanding/*.o
	@bad=`nm -u $(LIBMENAI_FREESTANDING) | awk '{print $$NF}' | grep -E '^($(FREESTANDING_FORBIDDEN))$$' | sort -u`; \
	if [ -n "$$bad" ]; then \
		echo "libmenai-freestanding: forbidden libc symbols:"; echo "$$bad"; exit 1; \
	fi
	@echo "libmenai-freestanding: no forbidden libc symbols"
