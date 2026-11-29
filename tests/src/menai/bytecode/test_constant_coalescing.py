"""
Tests for the constant coalescing VCode optimisation.

When the same constant value is loaded multiple times in a function, the
coalesce_constants pass keeps only the first LOAD_CONST and replaces all
uses of subsequent duplicate registers with the first register.  This
reduces both the number of load instructions emitted and the number of
slots needed.

Safety: a duplicate is only coalesced with an earlier load when no labels
(branch targets) appear between them, ensuring the first load dominates
the duplicate.

The fold_constants pass runs after coalescing.  Where an opcode accepts a
constant operand, the constant is encoded directly in the instruction and the
LOAD_CONST is removed if no uses of its register remain.  The integer, float,
and string opcode families all accept constant operands, so constants
feeding them no longer appear as loads.  Opcodes outside those families (dict,
list, set, struct, bytes, vector) still load their constants.

Struct type descriptors are not emitted as VCode LOAD_CONST instructions —
the bytecode builder stages them directly into the constant pool at each
MAKE_STRUCT site.  They are deduplicated by the constant pool's add_constant
keying, which identifies a descriptor by its compile-time tag rather than by
object identity.

Covers:
  1. Basic coalescing — duplicate integer constant in straight-line code
  2. Coalescing of string constants
  3. Coalescing of boolean and none constants (emitted as LOAD_TRUE/FALSE/NONE)
  4. No coalescing across labels — dominance safety
  5. Correctness — results are identical with the optimisation
  6. Distinct constants of the same type are not coalesced
  7. Nested functions coalesce independently
  8. Struct type descriptors are coalesced in the constant pool
  9. Floats are keyed by bit pattern, so 0.0 and -0.0 keep separate pool entries
"""

import math

import pytest
from menai import Menai
from menai.bytecode.menai_bytecode import Opcode, unpack_instruction
from menai.menai_compiler import MenaiCompiler


def _compile(src: str):
    return MenaiCompiler().compile(src)


def _count_op(code, opcode) -> int:
    """Count occurrences of `opcode` in `code` and all nested code objects."""
    n = sum(1 for i in code.instructions if unpack_instruction(i).opcode == opcode)
    for nested in code.code_objects:
        n += _count_op(nested, opcode)
    return n


def _find_lambda(code, name: str):
    """Return the first nested code object whose name contains `name`."""
    for co in code.code_objects:
        if name in co.name:
            return co
        r = _find_lambda(co, name)
        if r is not None:
            return r
    return None


@pytest.fixture
def menai():
    return Menai()


class TestConstantCoalescingBasic:
    """Duplicate constants in straight-line code are coalesced to one load."""

    def test_integer_constant_coalesced(self):
        """
        The integer 1 is used four times in straight-line code.
        After coalescing there is one pool entry for it, and because integer+
        accepts constant operands the folded pass emits no LOAD_CONST at all.
        """
        src = """
        (lambda (x)
          (integer+ (integer+ x 1) (integer+ 1 (integer+ x 1))))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # The integer 1 should appear exactly once in the constants.
        int1_consts = [
            c for c in code.constants
            if type(c).__name__ == "MenaiInteger" and c.value == 1
        ]
        assert len(int1_consts) == 1
        # Every use of 1 is folded into an integer+ constant operand, so no
        # LOAD_CONST remains.
        load_const_count = _count_op(code, Opcode.LOAD_CONST)
        assert load_const_count == 0

    def test_string_constant_coalesced(self):
        """
        The string "x" is used three times in straight-line code.
        After coalescing there is one pool entry for it, and because
        string-concat accepts constant operands the folded pass emits no
        LOAD_CONST at all.
        """
        src = """
        (lambda (s)
          (string-concat (string-concat s "x") (string-concat "x" s)))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        str_x_consts = [
            c for c in code.constants
            if type(c).__name__ == "MenaiString" and c.value == "x"
        ]
        assert len(str_x_consts) == 1
        # Every use of "x" is folded into a string-concat constant operand, so
        # no LOAD_CONST remains.
        assert _count_op(code, Opcode.LOAD_CONST) == 0

    def test_multiple_distinct_constants_coalesced_independently(self):
        """
        When multiple distinct constants are each used multiple times,
        each should be coalesced independently.  Both are folded into integer+
        operands, so neither is loaded.
        """
        src = """
        (lambda (x)
          (integer+ (integer+ x 1) (integer+ 2 (integer+ 1 (integer+ x 2)))))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # Two distinct integer constants: 1 and 2, both folded into operands.
        assert _count_op(code, Opcode.LOAD_CONST) == 0

    def test_boolean_constant_coalesced_in_straight_line(self):
        """
        #t used multiple times in the entry block (before any branch)
        should coalesce to a single LOAD_TRUE.  Using boolean=? with a
        parameter prevents AST constant folding while keeping all #t
        loads in straight-line code.

        (boolean=? (boolean=? x #t) #t) loads #t twice in the entry
        block before any branching occurs, so they should coalesce to
        one LOAD_TRUE.
        """
        src = """
        (lambda (x)
          (boolean=? (boolean=? x #t) #t))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # Both #t are in straight-line code — coalesce to one LOAD_TRUE.
        assert _count_op(code, Opcode.LOAD_TRUE) == 1

    def test_none_constant_coalesced_in_straight_line(self):
        """
        #none used multiple times in straight-line code (before any branch)
        should coalesce to a single LOAD_NONE.  Using none? prevents AST
        constant folding (none? is not foldable) while keeping all #none
        loads in the entry block with no labels between them.

        (none? (if x #none #none)) would have #none in both branches
        (separated by labels).  Instead, (boolean=? (none? #none) (none? #none))
        loads #none twice in the entry block with no labels between them.
        """
        src = """
        (lambda (x)
          (boolean=? (none? #none) (none? #none)))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # Both #none are in straight-line code — coalesce to one LOAD_NONE.
        assert _count_op(code, Opcode.LOAD_NONE) == 1


class TestConstantCoalescingDominanceSafety:
    """Constants in different branches must not be coalesced across labels."""

    def test_no_coalescing_across_branch_labels(self):
        """
        When the same constant appears in both arms of a conditional,
        the second occurrence is after a label (branch target) and must
        not be coalesced with the first.

        Using a boolean param as the condition avoids introducing an
        extra integer constant that would confuse the count.
        """
        src = """
        (lambda (b)
          (if b "same" "same"))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # The string "same" appears in both branches, separated by a label,
        # so the two occurrences are not coalesced.  Both are folded into
        # their RETURN operands, so no LOAD_CONST remains; the two returns
        # reference the single pool entry independently.
        assert _count_op(code, Opcode.LOAD_CONST) == 0
        # Also verify the constant pool has just one entry for "same".
        str_same = [
            c for c in code.constants
            if type(c).__name__ == "MenaiString" and c.value == "same"
        ]
        assert len(str_same) == 1

    def test_constant_in_straight_line_then_branch_coalesced(self):
        """
        A constant loaded before any branch (in the entry block) can be
        reused in both branch arms because it dominates them.

        (let ((s "x")) (if cond (string-concat s "y") (string-concat s "z")))
        — "x" is loaded once before the branch and used in both arms.
        The "y" and "z" are in different arms and cannot coalesce with
        anything.
        """
        src = """
        (lambda (b)
          (let ((s "x"))
            (if (boolean? b)
                (string-concat s "y")
                (string-concat s "z"))))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # "x" is a let-bound constant used in both arms; "y" and "z" each
        # appear in one arm.  All three fold into string-concat constant
        # operands, so no LOAD_CONST remains.
        assert _count_op(code, Opcode.LOAD_CONST) == 0


class TestConstantCoalescingCorrectness:
    """End-to-end correctness with coalesced constants."""

    def test_integer_arithmetic_correct(self, menai):
        """Multiple uses of the same integer constant produce correct results."""
        src = """
        (let ((f (lambda (x) (integer+ (integer+ x 1) (integer+ 1 (integer+ x 1))))))
          (list (f 0) (f 10) (f 100)))
        """
        assert menai.evaluate(src) == [3, 23, 203]

    def test_string_concat_correct(self, menai):
        """Multiple uses of the same string constant produce correct results."""
        src = """
        (let ((f (lambda (s) (string-concat (string-concat s "x") (string-concat "x" s)))))
          (list (f "a") (f "") (f "ab")))
        """
        assert menai.evaluate(src) == ["axxa", "xx", "abxxab"]

    def test_boolean_results_correct(self, menai):
        """Multiple uses of #t/#f in branches produce correct results."""
        src = """
        (let ((f (lambda (x)
                   (if (integer>? x 0)
                       (if (integer<? x 100) #t #f)
                       #f))))
          (list (f 50) (f 200) (f -1)))
        """
        assert menai.evaluate(src) == [True, False, False]

    def test_none_results_correct(self, menai):
        """Multiple uses of #none produce correct results."""
        src = """
        (let ((f (lambda (x)
                   (if (integer>? x 0)
                       (if (integer<? x 100) #none 1)
                       2))))
          (list (f 50) (f 200) (f -1)))
        """
        result = menai.evaluate(src)
        assert result[0] is None
        assert result[1] == 1
        assert result[2] == 2

    def test_letrec_loop_with_repeated_constants(self, menai):
        """
        A self-recursive loop that uses the same constant in multiple
        iterations must produce correct results after coalescing.
        """
        src = """
        (let ((loop (lambda (n acc)
                         (if (integer<=? n 0)
                             acc
                             (loop (integer- n 1) (integer+ acc 1))))))
          (loop 1000 0))
        """
        assert menai.evaluate(src) == 1000

    def test_match_with_repeated_string_constants(self, menai):
        """
        A match expression with repeated string constants in different
        arms must produce correct results.
        """
        src = """
        (let ((classify (lambda (ch)
                          (match ch
                            ("a" "vowel")
                            ("e" "vowel")
                            ("i" "vowel")
                            ("o" "vowel")
                            ("u" "vowel")
                            (_ "consonant")))))
          (list (classify "a") (classify "b") (classify "u")))
        """
        assert menai.evaluate(src) == ["vowel", "consonant", "vowel"]


class TestConstantCoalescingDistinctValues:
    """Distinct constant values must not be coalesced with each other."""

    def test_different_integers_not_coalesced(self):
        """
        Integers 1 and 2 are distinct and must not be coalesced.  Both are
        folded into integer+ constant operands, so neither is loaded.
        """
        src = """
        (lambda (x) (integer+ (integer+ x 1) 2))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        assert _count_op(code, Opcode.LOAD_CONST) == 0

    def test_different_strings_not_coalesced(self):
        """
        Strings "a" and "b" are distinct and must not be coalesced.  Both are
        folded into string-concat constant operands, so neither is loaded.
        """
        src = """
        (lambda (s) (string-concat (string-concat s "a") "b"))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        assert _count_op(code, Opcode.LOAD_CONST) == 0

    def test_integer_and_float_not_coalesced(self):
        """
        Integer 1 and float 1.0 are distinct types and must not be coalesced.
        Both are folded into their respective arithmetic constant operands, so
        neither is loaded.
        """
        src = """
        (lambda (x) (list (integer+ x 1) (float+ x 1.0)))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        assert _count_op(code, Opcode.LOAD_CONST) == 0


def _struct_type_constants(code, name: str) -> list:
    """Return pool entries in `code` that are struct type descriptors named `name`."""
    return [
        c for c in code.constants
        if type(c).__name__ == "MenaiStructType" and c.name == name
    ]


class TestStructTypeConstantCoalescing:
    """Repeated struct type descriptors share one constant pool entry."""

    def test_repeated_constructor_calls_share_one_pool_entry(self):
        """
        Three constructor calls of the same struct type stage the type
        descriptor into the constant pool.  Because each call site lowers the
        declaration to a fresh descriptor object, the pool must key descriptors
        by their tag so that all three share one entry.
        """
        src = """
        (let ((Point (struct (x y))))
          (let ((a (Point 1 2))
                (b (Point 3 4)))
            (Point (struct-get a 'x) (struct-get b 'y))))
        """
        code = _compile(src)
        assert len(_struct_type_constants(code, "Point")) == 1

    def test_repeated_constructor_calls_share_one_load(self):
        """
        The shared struct type descriptor is loaded by each MAKE_STRUCT site,
        but all sites reference the same pool index.
        """
        src = """
        (let ((Point (struct (x y))))
          (let ((a (Point 1 2))
                (b (Point 3 4)))
            (Point (struct-get a 'x) (struct-get b 'y))))
        """
        code = _compile(src)
        struct_consts = _struct_type_constants(code, "Point")
        assert len(struct_consts) == 1
        # Every LOAD_CONST of the descriptor uses the same pool index.
        descriptor_index = code.constants.index(struct_consts[0])
        load_indices = [
            unpack_instruction(i).src0
            for i in code.instructions
            if unpack_instruction(i).opcode == Opcode.LOAD_CONST
        ]
        assert load_indices.count(descriptor_index) == 3

    def test_distinct_struct_types_with_same_fields_not_coalesced(self):
        """
        Two struct types with identical fields are distinct nominal types and
        must keep separate pool entries.
        """
        src = """
        (let ((Point (struct (x y)))
              (Vec (struct (x y))))
          (let ((a (Point 1 2))
                (b (Vec 3 4)))
            (list a b (struct-get a 'x) (struct-get b 'y))))
        """
        code = _compile(src)
        assert len(_struct_type_constants(code, "Point")) == 1
        assert len(_struct_type_constants(code, "Vec")) == 1

    def test_repeated_struct_type_correct_result(self, menai):
        """Repeated constructor calls of one struct type produce correct results."""
        src = """
        (let ((Point (struct (x y))))
          (let ((a (Point 1 2))
                (b (Point 3 4)))
            (Point (struct-get a 'x) (struct-get b 'y))))
        """
        assert menai.evaluate_and_format(src) == "(Point 1 4)"

    def test_distinct_struct_types_correct_result(self, menai):
        """Distinct struct types with identical fields keep distinct identities."""
        src = """
        (let ((Point (struct (x y)))
              (Vec (struct (x y))))
          (let ((a (Point 1 2))
                (b (Vec 3 4)))
            (list (struct-is-instance? a Point)
                  (struct-is-instance? a Vec)
                  (struct-is-instance? b Vec))))
        """
        assert menai.evaluate(src) == [True, False, True]


class TestFloatConstantCoalescing:
    """Floats are keyed by bit pattern, so a signed zero is not coalesced away."""

    def test_negative_zero_before_positive_zero(self, menai):
        """A -0.0 literal read before a 0.0 literal keeps its sign."""
        assert menai.evaluate_and_format("(list (float->string -0.0) (float->string 0.0))") == '("-0.0" "0.0")'

    def test_positive_zero_before_negative_zero(self, menai):
        """A 0.0 literal read before a -0.0 literal keeps its sign."""
        assert menai.evaluate_and_format("(list (float->string 0.0) (float->string -0.0))") == '("0.0" "-0.0")'

    def test_signed_zeros_have_separate_pool_entries(self):
        """
        0.0 and -0.0 compare and hash equal in the host language, so value
        keying would give them one pool entry and one literal would take the
        other's sign.
        """
        code = _compile("(list (float->string -0.0) (float->string 0.0))")
        zeros = [
            c for c in code.constants
            if type(c).__name__ == "MenaiFloat" and float(c.value) == 0.0
        ]
        assert len(zeros) == 2
        assert sorted(math.copysign(1.0, c.value) for c in zeros) == [-1.0, 1.0]


def _enum_type_constants(code, name: str) -> list:
    """Return pool entries in `code` that are enum type descriptors named `name`."""
    return [
        c for c in code.constants
        if type(c).__name__ == "MenaiEnumType" and c.name == name
    ]


class TestEnumTypeConstantCoalescing:
    """Repeated enum type descriptors share one constant pool entry."""

    def test_repeated_constructor_calls_share_one_pool_entry(self):
        """
        Three constructor calls of the same enum type stage the type
        descriptor into the constant pool.  Because each call site lowers the
        declaration to a fresh descriptor object, the pool must key descriptors
        by their tag so that all three share one entry.
        """
        src = """
        (let ((State (enum (idle running stopped)))
                 (a (lambda () (State 'idle)))
                 (b (lambda () (State 'running)))
                 (c (lambda () (State 'stopped))))
          (list (a) (b) (c)))
        """
        code = _compile(src)
        assert len(_enum_type_constants(code, "State")) == 1

    def test_repeated_constructor_calls_share_one_load(self):
        """
        The enum type descriptor is folded into each MAKE_ENUM operand: the
        constant fold pass replaces the register with the descriptor's pool
        index, so no LOAD_CONST of the descriptor remains and every MAKE_ENUM
        references the same pool index.
        """
        src = """
        (let ((State (enum (idle running stopped)))
                 (a (lambda () (State 'idle)))
                 (b (lambda () (State 'running)))
                 (c (lambda () (State 'stopped))))
          (list (a) (b) (c)))
        """
        code = _compile(src)
        enum_consts = _enum_type_constants(code, "State")
        assert len(enum_consts) == 1
        descriptor_index = code.constants.index(enum_consts[0])

        def _make_enums(co) -> list:
            found = [
                unpack_instruction(i) for i in co.instructions
                if unpack_instruction(i).opcode == Opcode.MAKE_ENUM
            ]
            for nested in co.code_objects:
                found.extend(_make_enums(nested))
            return found

        make_enums = _make_enums(code)
        assert len(make_enums) == 3
        for instr in make_enums:
            # src0 is a constant operand (tag bit 0) holding the descriptor.
            assert instr.tag & 1
            assert instr.src0 == descriptor_index

        # No LOAD_CONST of the descriptor remains anywhere.
        def _descriptor_loads(co) -> int:
            n = sum(
                1 for i in co.instructions
                if unpack_instruction(i).opcode == Opcode.LOAD_CONST
                and unpack_instruction(i).src0 == descriptor_index
            )
            for nested in co.code_objects:
                n += _descriptor_loads(nested)
            return n

        assert _descriptor_loads(code) == 0

    def test_distinct_enum_types_not_coalesced(self):
        """
        Two enum types with identical variant names are distinct nominal types
        and must keep separate pool entries.
        """
        src = """
        (let ((A (enum (idle running)))
                 (B (enum (idle running)))
                 (f (lambda () (A 'idle)))
                 (g (lambda () (B 'idle))))
          (list (f) (g)))
        """
        code = _compile(src)
        assert len(_enum_type_constants(code, "A")) == 1
        assert len(_enum_type_constants(code, "B")) == 1

    def test_repeated_enum_type_correct_result(self, menai):
        """Repeated constructor calls of one enum type produce correct results."""
        src = """
        (let ((State (enum (idle running stopped)))
                 (a (lambda () (State 'idle)))
                 (b (lambda () (State 'running)))
                 (c (lambda () (State 'stopped))))
          (list (a) (b) (c)))
        """
        assert menai.evaluate_and_format(src) == "((State idle) (State running) (State stopped))"

    def test_distinct_enum_types_correct_result(self, menai):
        """Distinct enum types with identical variants keep distinct identities."""
        src = """
        (let ((A (enum (idle running)))
                 (B (enum (idle running)))
                 (f (lambda () (A 'idle)))
                 (g (lambda () (B 'idle))))
          (list (enumtype=? A B) (enumtype=? A A)))
        """
        assert menai.evaluate(src) == [False, True]


class TestConstantCoalescingNestedFunctions:
    """Each function's constants are coalesced independently."""

    def test_nested_functions_coalesce_independently(self):
        """
        Two nested lambdas that both use the same constant should each
        coalesce their own copies independently.  Both copies are folded into
        integer+ operands, so neither nested function loads a constant.
        """
        src = """
        (lambda (x)
          (list
            (lambda (y) (integer+ (integer+ y 1) 1))
            (lambda (z) (integer+ (integer+ z 1) 1))))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # Find the two nested lambdas.
        nested = [co for co in code.code_objects if "lambda" in co.name]
        assert len(nested) == 2
        for lam in nested:
            # Each nested lambda folds its uses of 1 into integer+ operands,
            # so no LOAD_CONST remains.
            assert _count_op(lam, Opcode.LOAD_CONST) == 0

    def test_nested_function_correct_result(self, menai):
        """Nested functions with coalesced constants produce correct results."""
        src = """
        (lambda (x)
          (list
            ((lambda (y) (integer+ (integer+ y 1) 1)) x)
            ((lambda (z) (integer+ (integer+ z 1) 1)) x)))
        """
        result = menai.evaluate(f"({src} 10)")
        assert result == [12, 12]


class TestConstantCoalescingNoChange:
    """No coalescing when there are no duplicates."""

    def test_no_duplicates_no_change(self):
        """
        A function with all-distinct constants coalesces nothing.  Both
        constants are folded into integer+ operands, so neither is loaded.
        """
        src = """
        (lambda (x) (integer+ (integer+ x 1) 2))
        """
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        # Two distinct constants, each used once — no coalescing, and both
        # folded into integer+ operands.
        assert _count_op(code, Opcode.LOAD_CONST) == 0

    def test_single_use_no_coalescing(self):
        """
        A constant used only once is not coalesced, and is folded into the
        integer+ operand, so no LOAD_CONST remains.
        """
        src = '(lambda (x) (integer+ x 42))'
        code = _find_lambda(_compile(src), "lambda")
        assert code is not None
        assert _count_op(code, Opcode.LOAD_CONST) == 0
