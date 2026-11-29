"""Tests to address missing coverage in menai_math.py."""

import re
import pytest

from menai import MenaiEvalError, VMErrorCode


class TestMathMissingCoverage:
    """Test cases specifically designed to address missing coverage in menai_math.py."""

    # ========== Comparison Operations Error Handling ==========

    def test_not_equal_all_arguments_equal_edge_case(self, menai):
        """Test != operator when all arguments are actually equal (returns False)."""
        # This tests line 190 which was missing coverage
        result = menai.evaluate("(integer!=? 5 5 5 5)")
        assert result is False

        result = menai.evaluate('(string!=? "hello" "hello")')
        assert result is False

        result = menai.evaluate("(boolean!=? #t #t #t)")
        assert result is False

    # ========== Bitwise Operations Error Handling ==========

    def test_bitwise_operations_insufficient_arguments(self, menai):
        """Test bitwise operations with insufficient arguments."""
        # integer-bit-or requires at least 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-or' has wrong number of arguments"):
            menai.evaluate("(integer-bit-or 5)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-or' has wrong number of arguments"):
            menai.evaluate("(integer-bit-or)")

        # integer-bit-and requires at least 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-and' has wrong number of arguments"):
            menai.evaluate("(integer-bit-and 7)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-and' has wrong number of arguments"):
            menai.evaluate("(integer-bit-and)")

        # integer-bit-xor requires at least 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-xor' has wrong number of arguments"):
            menai.evaluate("(integer-bit-xor 3)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-xor' has wrong number of arguments"):
            menai.evaluate("(integer-bit-xor)")

    def test_bitwise_operations_wrong_argument_count(self, menai):
        """Test bitwise operations with wrong argument count."""
        # integer-bit-not requires exactly 1 argument
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-not' has wrong number of arguments"):
            menai.evaluate("(integer-bit-not 5 3)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-not' has wrong number of arguments"):
            menai.evaluate("(integer-bit-not)")

        # integer-bit-shift-left requires exactly 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-shift-left' has wrong number of arguments"):
            menai.evaluate("(integer-bit-shift-left 5)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-shift-left' has wrong number of arguments"):
            menai.evaluate("(integer-bit-shift-left 5 2 1)")

        # integer-bit-shift-right requires exactly 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-shift-right' has wrong number of arguments"):
            menai.evaluate("(integer-bit-shift-right 8)")

        with pytest.raises(MenaiEvalError, match="Function 'integer-bit-shift-right' has wrong number of arguments"):
            menai.evaluate("(integer-bit-shift-right 8 2 1)")

    # ========== Mathematical Functions Error Handling ==========

    def test_trigonometric_functions_wrong_argument_count(self, menai):
        """Test trigonometric functions with wrong argument count."""
        trig_functions = ["float-sin", "float-cos", "float-tan"]

        for func in trig_functions:
            # No arguments
            with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                menai.evaluate(f"({func})")

            # Too many arguments
            with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                menai.evaluate(f"({func} 1 2)")

    def test_logarithmic_functions_wrong_argument_count(self, menai):
        """Test logarithmic functions with wrong argument count."""
        log_functions = ["float-log", "float-log10", "float-exp"]

        for func in log_functions:
            # No arguments
            with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                menai.evaluate(f"({func})")

            # Too many arguments
            with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                menai.evaluate(f"({func} 1.0 2.0)")

    def test_other_math_functions_wrong_argument_count(self, menai):
        """Test other mathematical functions with wrong argument count."""
        single_arg_functions = ["float-sqrt", "float-abs", "float-round", "float-floor", "float-ceil"]

        for func in single_arg_functions:
            # No arguments
            with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                menai.evaluate(f"({func})")

            # Too many arguments (except abs which already has good coverage)
            if func != "float-abs":
                with pytest.raises(MenaiEvalError, match=f"Function '{func}' has wrong number of arguments"):
                    menai.evaluate(f"({func} 1.0 2.0)")

        # float-expn function requires at least 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'float-expn' has wrong number of arguments"):
            menai.evaluate("(float-expn 2.0)")

    # ========== Type Checking Helper Methods ==========

    def test_ensure_real_number_with_non_numeric_input(self, menai):
        """Test _ensure_real_number with non-numeric input."""
        # This tests line 664 in _ensure_real_number
        # We can't directly test the helper method, but we can test functions that use it
        # min/max functions use _ensure_real_number
        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate('(integer-min "hello" 2)')

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH

        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate('(integer-max #t 5)')

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH

        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate('(float-min "hello" 2.0)')

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH

        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate('(float-max #t 5.0)')

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH


    # ========== Additional Edge Cases ==========

    def test_comparison_operators_error_handling(self, menai):
        """Test typed comparison operators with insufficient arguments."""
        comparison_ops = ["integer=?", "integer!=?"]

        for op in comparison_ops:
            with pytest.raises(MenaiEvalError, match=f"Function '{re.escape(op)}' has wrong number of arguments"):
                menai.evaluate(f"({op} 5)")

            with pytest.raises(MenaiEvalError, match=f"Function '{re.escape(op)}' has wrong number of arguments"):
                menai.evaluate(f"({op})")

    def test_boolean_not_function_error_handling(self, menai):
        """Test not function with wrong argument count and type."""
        # Wrong argument count
        with pytest.raises(MenaiEvalError, match="Function 'boolean-not' has wrong number of arguments"):
            menai.evaluate("(boolean-not)")

        with pytest.raises(MenaiEvalError, match="Function 'boolean-not' has wrong number of arguments"):
            menai.evaluate("(boolean-not #t #f)")

        # Wrong argument type
        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate("(boolean-not 5)")

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH

        with pytest.raises(MenaiEvalError) as exc_info:
            menai.evaluate('(boolean-not "hello")')

        assert exc_info.value.error_code == VMErrorCode.TYPE_MISMATCH

    def test_floor_division_and_modulo_argument_validation(self, menai):
        """Test floor division and modulo argument count validation."""
        # Floor division requires exactly 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'float//' has wrong number of arguments"):
            menai.evaluate("(float// 5.0)")

        with pytest.raises(MenaiEvalError, match="Function 'float//' has wrong number of arguments"):
            menai.evaluate("(float// 10.0 3.0 2.0)")

        # Modulo requires exactly 2 arguments
        with pytest.raises(MenaiEvalError, match="Function 'integer%' has wrong number of arguments"):
            menai.evaluate("(integer% 5)")

        with pytest.raises(MenaiEvalError, match="Function 'integer%' has wrong number of arguments"):
            menai.evaluate("(integer% 10 3 2)")
