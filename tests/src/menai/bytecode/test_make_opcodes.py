"""
Tests for the opcodes that build a container from dynamic elements: MAKE_LIST,
MAKE_SET, MAKE_DICT, MAKE_VECTOR and MAKE_STRUCT.

These opcodes are emitted when building a container whose elements are not all
compile-time constants, so the constant folder cannot fold the entire expression
into a single literal.  The tests cover both the compiled form — which opcode is
present and what operand it encodes — and the value the VM produces.
"""

import pytest
from menai import Menai
from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler


def _opcodes_in(source: str) -> set:
    """Return the set of Opcode values present in the compiled bytecode for source."""
    compiler = MenaiCompiler()
    code = compiler.compile(source)

    def collect(co):
        result = set()
        for word in co.instructions:
            result.add(Opcode(unpack_instruction(word).opcode))
        for child in co.code_objects:
            result |= collect(child)
        return result

    return collect(code)


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


def _find_lambda(code):
    """Return the first nested code object (the compiled lambda body)."""
    assert code.code_objects, "expected at least one nested code object"
    return code.code_objects[0]


def _find_instruction(code, opcode):
    """Return the first Instruction with `opcode` in `code` or a nested code object."""
    for word in code.instructions:
        instr = unpack_instruction(word)
        if instr.opcode == opcode:
            return instr
    for nested in code.code_objects:
        found = _find_instruction(nested, opcode)
        if found is not None:
            return found
    return None


def _compile(src: str):
    return MenaiCompiler().compile(src)


@pytest.fixture
def menai():
    return Menai()


class TestMakeList:
    """MAKE_LIST is emitted for (list ...) with at least one dynamic element."""

    def test_make_list_opcode_emitted(self):
        """Verify MAKE_LIST appears in the bytecode for a dynamic list."""
        opcodes = _opcodes_in("(lambda (a b c) (list a b c))")
        assert Opcode.MAKE_LIST in opcodes

    def test_make_list_not_emitted_for_constants(self):
        """Constant-only (list ...) is folded — MAKE_LIST must NOT appear."""
        opcodes = _opcodes_in("(list 1 2 3)")
        assert Opcode.MAKE_LIST not in opcodes

    def test_dynamic_list_correct_result(self, menai):
        assert menai.evaluate("(let ((f (lambda (a b c) (list a b c)))) (f 1 2 3))") == [1, 2, 3]

    def test_dynamic_list_single_element(self, menai):
        assert menai.evaluate("(let ((x 42)) (list x))") == [42]

    def test_dynamic_list_mixed_constant_and_dynamic(self, menai):
        assert menai.evaluate("(let ((x 2)) (list 1 x 3))") == [1, 2, 3]

    def test_dynamic_list_nine_elements(self, menai):
        """Exercise the case that motivated the optimisation."""
        result = menai.evaluate("""
            (let ((f (lambda (face)
                       (list
                         (integer* face 1)
                         (integer* face 2)
                         (integer* face 3)
                         (integer* face 4)
                         (integer* face 5)
                         (integer* face 6)
                         (integer* face 7)
                         (integer* face 8)
                         (integer* face 9)))))
              (f 1))
        """)
        assert result == [1, 2, 3, 4, 5, 6, 7, 8, 9]


class TestMakeListCopyElimination:
    """The slot allocator back-propagates MAKE_LIST element registers into the
    outgoing zone so the bytecode emitter does not need MOVE instructions to
    stage them.
    """

    def test_list_elements_no_copy(self):
        """A list of builtin results whose last use is the MAKE_LIST should
        not require any MOVE instructions to stage elements.

        Each integer* result is used only by the MAKE_LIST, so each result
        register is assigned directly to its outgoing zone slot.
        """
        src = """
            (lambda (face)
              (list
                (integer* face 1)
                (integer* face 2)
                (integer* face 3)))
        """
        code = _find_lambda(_compile(src))
        assert _count_op(code, Opcode.COPY) == 0

    def test_list_nine_elements_no_copy(self):
        """The nine-element case from the rubiks cube benchmark should produce
        no MOVE instructions for element staging.
        """
        src = """
            (lambda (face)
              (list
                (integer* face 1) (integer* face 2) (integer* face 3)
                (integer* face 4) (integer* face 5) (integer* face 6)
                (integer* face 7) (integer* face 8) (integer* face 9)))
        """
        code = _find_lambda(_compile(src))
        assert _count_op(code, Opcode.COPY) == 0

    def test_list_element_used_elsewhere_keeps_copy(self):
        """When a list element value is used after the MAKE_LIST, its register
        cannot be placed in the outgoing zone (which is clobbered by the
        MAKE_LIST).  A MOVE must be preserved for that element.
        """
        src = """
            (lambda (a b)
              (let ((x (integer* a b)))
                (list x x)))
        """
        code = _find_lambda(_compile(src))
        # x is used twice by the MAKE_LIST and is not a last-use at the
        # MAKE_LIST, so at least one MOVE is needed to stage the second copy.
        assert _count_op(code, Opcode.COPY) >= 1

    def test_list_correct_result_after_optimisation(self, menai):
        result = menai.evaluate("""
            (let ((f (lambda (face)
                       (list
                         (integer* face 1)
                         (integer* face 2)
                         (integer* face 3)
                         (integer* face 4)
                         (integer* face 5)
                         (integer* face 6)
                         (integer* face 7)
                         (integer* face 8)
                         (integer* face 9)))))
              (f 1))
        """)
        assert result == [1, 2, 3, 4, 5, 6, 7, 8, 9]


class TestMakeSet:
    """MAKE_SET is emitted for (set ...) with at least one dynamic element."""

    def test_make_set_opcode_emitted(self):
        """Verify MAKE_SET appears in the bytecode for a dynamic set."""
        opcodes = _opcodes_in("(lambda (a b c) (set a b c))")
        assert Opcode.MAKE_SET in opcodes

    def test_make_set_not_emitted_for_constants(self):
        """Constant-only (set ...) is folded — MAKE_SET must NOT appear."""
        opcodes = _opcodes_in("(set 1 2 3)")
        assert Opcode.MAKE_SET not in opcodes

    def test_dynamic_set_correct_result(self, menai):
        result = menai.evaluate("(let ((f (lambda (a b c) (set a b c)))) (f 10 20 30))")
        assert result == {10, 20, 30}

    def test_dynamic_set_single_element(self, menai):
        result = menai.evaluate("(let ((x 42)) (set x))")
        assert result == {42}

    def test_dynamic_set_deduplicates(self, menai):
        result = menai.evaluate("(let ((x 1)) (set x x 2))")
        assert result == {1, 2}

    def test_dynamic_set_mixed_constant_and_dynamic(self, menai):
        result = menai.evaluate("(let ((x 2)) (set 1 x 3))")
        assert result == {1, 2, 3}


class TestMakeDict:
    """MAKE_DICT is emitted for (dict ...) with at least one dynamic element."""

    def test_make_dict_opcode_emitted(self):
        """Verify MAKE_DICT appears in the bytecode for a dynamic dict."""
        opcodes = _opcodes_in('(lambda (a b) (dict "x" a "y" b))')
        assert Opcode.MAKE_DICT in opcodes

    def test_make_dict_not_emitted_for_constants(self):
        """Constant-only (dict ...) is folded — MAKE_DICT must NOT appear."""
        opcodes = _opcodes_in('(dict "a" 1 "b" 2)')
        assert Opcode.MAKE_DICT not in opcodes

    def test_dynamic_dict_correct_result(self, menai):
        result = menai.evaluate('(let ((f (lambda (a b) (dict "x" a "y" b)))) (f 1 2))')
        assert result == {"x": 1, "y": 2}

    def test_dynamic_dict_single_pair(self, menai):
        result = menai.evaluate('(let ((v 99)) (dict "k" v))')
        assert result == {"k": 99}

    def test_dynamic_dict_mixed_constant_and_dynamic(self, menai):
        result = menai.evaluate('(let ((v 42)) (dict "a" 1 "b" v))')
        assert result == {"a": 1, "b": 42}

    def test_dynamic_dict_dynamic_key(self, menai):
        result = menai.evaluate('(let ((k "name")) (dict k "Alice"))')
        assert result == {"name": "Alice"}


class TestMakeOperandEncoding:
    """The make opcodes take their item count as their only source operand."""

    @pytest.mark.parametrize("source,opcode,count", [
        ("(lambda (a b c) (list a b c))", Opcode.MAKE_LIST, 3),
        ("(lambda (a b) (vector a b))", Opcode.MAKE_VECTOR, 2),
        ("(lambda (a b) (set a b))", Opcode.MAKE_SET, 2),
        ('(lambda (a b) (dict "x" a "y" b))', Opcode.MAKE_DICT, 2),
        ("(let ((point (struct (x y)))) (point (integer+ 1 1) (integer+ 2 2)))", Opcode.MAKE_STRUCT, 2),
    ])
    def test_src0_is_the_item_count(self, source, opcode, count):
        """The items to construct are counted by src0; src1 is unused.

        Elements, pairs and fields are staged in the outgoing zone, which every
        frame places immediately after its locals, so no base operand is needed.
        """
        instr = _find_instruction(_compile(source), opcode)
        assert instr is not None, f"no {opcode.name} emitted for {source}"
        assert instr.arg_count() == 1
        assert instr.src0 == count
        assert instr.src1 == 0

    def test_disassembly_shows_only_the_count(self):
        """A make instruction disassembles as its count, with no staging base."""
        code = _find_lambda(_compile("(lambda (a b c) (list a b c))"))
        instr = _find_instruction(code, Opcode.MAKE_LIST)
        assert instr is not None, "no MAKE_LIST emitted"
        assert instr.format(code).endswith("= MAKE_LIST 3")
