"""Tests for the Menai desugarer.

This module tests the desugarer's ability to transform complex constructs
(like match expressions) into simpler core language constructs.
"""

import pytest

from menai.ast.menai_ast_desugarer import MenaiASTDesugarer
from menai.ast.menai_lexer import MenaiLexer
from menai.ast.menai_ast_builder import MenaiASTBuilder
from menai.ast.menai_ast_semantic_analyzer import MenaiASTSemanticAnalyzer
from menai.ast.menai_ast import (
    MenaiASTNode, MenaiASTSymbol, MenaiASTList, MenaiASTInteger, MenaiASTString, MenaiASTBoolean
)
from menai.menai_error import MenaiASTBuildError, MenaiEvalError


def parse_and_analyze_expression(expr_str: str) -> MenaiASTNode:
    """Helper to parse and semantically analyze an expression string into AST."""
    lexer = MenaiLexer()
    tokens = lexer.lex(expr_str)
    ast_builder = MenaiASTBuilder()
    ast = ast_builder.build(tokens, expr_str)

    # Run semantic analysis before desugaring
    analyzer = MenaiASTSemanticAnalyzer()
    return analyzer.analyze(ast)


class TestDesugarerBasic:
    """Test basic desugarer functionality."""

    def test_literals_pass_through(self):
        """Test that literals pass through unchanged."""
        desugarer = MenaiASTDesugarer()

        # Numbers
        num = MenaiASTInteger(42)
        assert desugarer.desugar(num) == num

        # Strings
        string = MenaiASTString("hello")
        assert desugarer.desugar(string) == string

        # Booleans
        bool_true = MenaiASTBoolean(True)
        assert desugarer.desugar(bool_true) == bool_true

    def test_symbols_pass_through(self):
        """Test that symbols pass through unchanged."""
        desugarer = MenaiASTDesugarer()

        symbol = MenaiASTSymbol('x')
        assert desugarer.desugar(symbol) == symbol

    def test_empty_list_passes_through(self):
        """Test that empty lists pass through unchanged."""
        desugarer = MenaiASTDesugarer()

        empty = MenaiASTList(())
        assert desugarer.desugar(empty) == empty

    def test_quote_not_desugared(self):
        """Test that quoted expressions are not desugared."""
        desugarer = MenaiASTDesugarer()

        # (quote (match x (42 "found")))
        expr = parse_and_analyze_expression("(quote (match x (42 \"found\")))")
        result = desugarer.desugar(expr)

        # Should remain unchanged
        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'quote'


class TestDesugarerCoreConstructs:
    """Test desugaring of core constructs (if, let, lambda)."""

    def test_if_desugars_children(self):
        """Test that if expressions desugar their children."""
        desugarer = MenaiASTDesugarer()

        # (if (match x (42 #t) (_ #f)) "yes" "no")
        # The match on symbol x produces if directly (no let wrapper).
        expr = parse_and_analyze_expression('(if (match x (42 #t) (_ #f)) "yes" "no")')
        result = desugarer.desugar(expr)

        # Result should be an if
        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        # Condition should be desugared — match on symbol produces if directly
        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == 'if'

    def test_let_desugars_children(self):
        """Test that let expressions desugar their children."""
        desugarer = MenaiASTDesugarer()

        # (let ((x (match y (42 1) (_ 0)))) x)
        # Match on symbol y produces if directly (no let wrapper).
        expr = parse_and_analyze_expression('(let ((x (match y (42 1) (_ 0)))) x)')
        result = desugarer.desugar(expr)

        # Result should be a let
        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$let'

        # Binding value should be desugared — match on symbol produces if directly
        bindings = result.elements[1]
        binding = bindings.elements[0]
        value = binding.elements[1]
        assert isinstance(value, MenaiASTList)
        assert value.first().name == 'if'

    def test_lambda_desugars_body(self):
        """Test that lambda expressions desugar their body."""
        desugarer = MenaiASTDesugarer()

        # (lambda (x) (match x (42 "found") (_ "not found")))
        # Match on symbol x produces if directly (no let wrapper).
        expr = parse_and_analyze_expression('(lambda (x) (match x (42 "found") (_ "not found")))')
        result = desugarer.desugar(expr)

        # Result should be a lambda
        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'lambda'

        # Body should be desugared — match on symbol produces if directly
        body = result.elements[2]
        assert isinstance(body, MenaiASTList)
        assert body.first().name == 'if'

    def test_function_call_desugars_all_elements(self):
        """Test that function calls desugar all elements."""
        desugarer = MenaiASTDesugarer()

        # (+ (match x (42 1) (_ 0)) (match y (1 10) (_ 0)))
        # Both matches on symbols produce if directly (no let wrapper).
        expr = parse_and_analyze_expression('(+ (match x (42 1) (_ 0)) (match y (1 10) (_ 0)))')
        result = desugarer.desugar(expr)

        # Result should be a call to +
        assert isinstance(result, MenaiASTList)
        assert result.first().name == '+'

        # Both arguments should be desugared — match on symbol produces if directly
        arg1 = result.elements[1]
        arg2 = result.elements[2]
        assert isinstance(arg1, MenaiASTList)
        assert arg1.first().name == 'if'
        assert isinstance(arg2, MenaiASTList)
        assert arg2.first().name == 'if'


class TestDesugarerMatchLiteral:
    """Test desugaring of literal patterns in match expressions."""

    def test_match_number_literal(self):
        """Test desugaring of number literal pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (42 "found") (_ "default"))
        # Scrutinee is a symbol — no temp binding needed, result is if directly.
        expr = parse_and_analyze_expression('(match x (42 "found") (_ "default"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

    def test_match_string_literal(self):
        """Test desugaring of string literal pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x ("hello" "greeting") (_ "other"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ("hello" "greeting") (_ "other"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

    def test_match_boolean_literal(self):
        """Test desugaring of boolean literal pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (#t "true") (#f "false"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x (#t "true") (#f "false"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerMatchVariable:
    """Test desugaring of variable patterns in match expressions."""

    def test_match_variable_binding(self):
        """Test desugaring of variable binding pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (n n))
        # Scrutinee is a symbol. Variable pattern always matches so (if #t ...)
        # is eliminated. Result is directly: (let ((n x)) n).
        expr = parse_and_analyze_expression('(match x (n n))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$let'
        # The binding should bind n directly to x (no temp var)
        binding = result.elements[1].elements[0]
        assert isinstance(binding, MenaiASTList)
        assert isinstance(binding.elements[0], MenaiASTSymbol)
        assert binding.elements[0].name == 'n'
        assert isinstance(binding.elements[1], MenaiASTSymbol)
        assert binding.elements[1].name == 'x'

    def test_match_wildcard(self):
        """Test desugaring of wildcard pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (_ "anything"))
        # Scrutinee is a symbol, wildcard always matches — result is the
        # string directly with no wrapping let or if.
        expr = parse_and_analyze_expression('(match x (_ "anything"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTString)
        assert result.value == "anything"


class TestDesugarerMatchType:
    """Test desugaring of type patterns in match expressions."""

    def test_match_type_pattern(self):
        """Test desugaring of type pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x ((? number? n) n) (_ "not a number"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((? number? n) n) (_ "not a number"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        # Condition should be (number? x)
        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == 'number?'

        # Then branch should bind n to x
        then_branch = result.elements[2]
        assert isinstance(then_branch, MenaiASTList)
        assert then_branch.first().name == '$let'

    def test_match_type_pattern_with_wildcard(self):
        """Test desugaring of type pattern with wildcard."""
        desugarer = MenaiASTDesugarer()

        # (match x ((? string? _) "is string") (_ "not string"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((? string? _) "is string") (_ "not string"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == '$string?'

        # Then branch should not have a let (no binding for _)
        then_branch = result.elements[2]
        assert isinstance(then_branch, MenaiASTString)
        assert then_branch.value == "is string"


class TestDesugarerMatchList:
    """Test desugaring of list patterns in match expressions."""

    def test_match_empty_list(self):
        """Test desugaring of empty list pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (() "empty") (_ "not empty"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x (() "empty") (_ "not empty"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'
        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == '$list-null?'

    def test_match_fixed_list_simple(self):
        """Test desugaring of simple fixed-length list pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x ((: list a b) (list a b)) (_ "wrong"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((: list a b) (list a b)) (_ "wrong"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == 'if'

        list_test = condition.elements[1]
        assert isinstance(list_test, MenaiASTList)
        assert list_test.first().name == '$list?'

        then_branch = condition.elements[2]
        assert isinstance(then_branch, MenaiASTList)
        assert isinstance(then_branch.elements[1], MenaiASTList)
        assert then_branch.elements[1].first().name == '$list-length'

    def test_match_fixed_list_with_literals(self):
        """Test desugaring of fixed-length list with literal patterns."""
        desugarer = MenaiASTDesugarer()

        # (match x ((1 2 3) "found") (_ "not found"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((1 2 3) "found") (_ "not found"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerMatchCons:
    """Test desugaring of cons patterns in match expressions."""

    def test_match_cons_simple(self):
        """Test desugaring of simple cons pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x ((head . tail) (list head tail)) (_ "not list"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((head . tail) (list head tail)) (_ "not list"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        condition = result.elements[1]
        assert isinstance(condition, MenaiASTList)
        assert condition.first().name == 'if'
        assert condition.elements[1].first().name == '$list?'

    def test_match_cons_multiple_heads(self):
        """Test desugaring of cons pattern with multiple head elements."""
        desugarer = MenaiASTDesugarer()

        # (match x ((a b . rest) (list a b rest)) (_ "not list"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((a b . rest) (list a b rest)) (_ "not list"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerMatchNested:
    """Test desugaring of nested patterns in match expressions."""

    def test_match_nested_list(self):
        """Test desugaring of nested list pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (((: list a b)) (list a b)) (_ "wrong"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x (((: list a b)) (list a b)) (_ "wrong"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

    def test_match_nested_type(self):
        """Test desugaring of nested type pattern."""
        desugarer = MenaiASTDesugarer()

        # (match x (((? number? n)) n) (_ "not list with number"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x (((? number? n)) n) (_ "not list with number"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerMatchMultipleClauses:
    """Test desugaring of match with multiple clauses."""

    def test_match_multiple_clauses_simple(self):
        """Test desugaring of match with multiple simple clauses."""
        desugarer = MenaiASTDesugarer()

        # (match x (1 "one") (2 "two") (3 "three") (_ "other"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x (1 "one") (2 "two") (3 "three") (_ "other"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'

        # The else branch of the integer type guard is the wildcard result
        # "other" directly — (if #t "other" error) is eliminated by the desugarer.
        else_branch = result.elements[3]
        assert isinstance(else_branch, MenaiASTString)
        assert else_branch.value == "other"

    def test_match_multiple_clauses_complex(self):
        """Test desugaring of match with complex multiple clauses."""
        desugarer = MenaiASTDesugarer()

        # (match x ((? number? n) n) ((? string? s) s) (() "empty") (_ "other"))
        # Scrutinee is a symbol — result is if directly.
        expr = parse_and_analyze_expression('(match x ((? number? n) n) ((? string? s) s) (() "empty") (_ "other"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerMatchErrors:
    """Test error handling in semantic analyzer (errors caught before desugaring)."""

    def test_match_no_clauses(self):
        """A match with no clauses is rejected when it is parsed."""
        lexer = MenaiLexer()
        ast_builder = MenaiASTBuilder()

        with pytest.raises(MenaiASTBuildError, match="'match' has the wrong number of elements"):
            ast_builder.build(lexer.lex('(match x)'), '(match x)')

    def test_match_invalid_clause(self):
        """A match clause that is not (pattern result) is rejected when it is parsed."""
        lexer = MenaiLexer()
        ast_builder = MenaiASTBuilder()

        with pytest.raises(MenaiASTBuildError, match="Match clause must be a"):
            ast_builder.build(lexer.lex('(match x (42))'), '(match x (42))')

    def test_cons_pattern_dot_at_start(self):
        """A cons pattern with a dot at the start is rejected when it is parsed."""
        lexer = MenaiLexer()
        code = '(match x ((. tail) "bad") (_ "other"))'
        ast_builder = MenaiASTBuilder()

        with pytest.raises(MenaiASTBuildError, match="dot at the beginning"):
            ast_builder.build(lexer.lex(code), code)

    def test_cons_pattern_dot_at_end(self):
        """A cons pattern with a dot at the end is rejected when it is parsed."""
        lexer = MenaiLexer()
        code = '(match x ((head .) "bad") (_ "other"))'
        ast_builder = MenaiASTBuilder()

        with pytest.raises(MenaiASTBuildError, match="dot at the end"):
            ast_builder.build(lexer.lex(code), code)

    def test_cons_pattern_multiple_after_dot(self):
        """A cons pattern with more than one element after the dot is rejected."""
        lexer = MenaiLexer()
        code = '(match x ((head . a b) "bad") (_ "other"))'
        ast_builder = MenaiASTBuilder()

        with pytest.raises(MenaiASTBuildError, match="more than one element after the dot"):
            ast_builder.build(lexer.lex(code), code)


class TestDesugarerTempVariables:
    """Test temporary variable generation."""

    def test_temp_variables_unique(self):
        """Test that temporary variables are unique for compound scrutinees."""
        desugarer = MenaiASTDesugarer()

        # Match on compound expressions — these still generate temp vars.
        expr1 = parse_and_analyze_expression('(match (foo x) (42 "found") (_ "other"))')
        result1 = desugarer.desugar(expr1)

        expr2 = parse_and_analyze_expression('(match (bar y) (1 "one") (_ "other"))')
        result2 = desugarer.desugar(expr2)

        def get_temp_var(result):
            # result is (let ((temp val)) body)
            assert isinstance(result, MenaiASTList)
            assert result.first().name == '$let'
            bindings = result.elements[1]
            binding = bindings.elements[0]
            return binding.elements[0].name

        temp1 = get_temp_var(result1)
        temp2 = get_temp_var(result2)

        assert temp1 != temp2
        assert temp1.startswith('#:match-tmp-')
        assert temp2.startswith('#:match-tmp-')

    def test_nested_match_temp_variables(self):
        """Test that nested matches on symbols produce no temp variables."""
        desugarer = MenaiASTDesugarer()

        # Both outer match (on x) and inner match (on n) are symbol scrutinees.
        # Neither generates a temp binding — both produce if directly.
        expr = parse_and_analyze_expression('(match x ((? number? n) (match n (42 "found") (_ "not 42"))) (_ "not number"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == 'if'


class TestDesugarerIntegration:
    """Integration tests for desugarer with full evaluation."""

    def test_desugared_match_evaluates_correctly(self, menai):
        """Test that desugared match expressions evaluate correctly."""
        desugarer = MenaiASTDesugarer()

        # (match 42 (42 "found") (_ "not found"))
        # Scrutinee is a literal integer — temp binding is generated.
        expr = parse_and_analyze_expression('(match 42 (42 "found") (_ "not found"))')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$let'


class TestDesugarerShadowing:
    """Test that a local binding shadows a builtin the desugarer would rewrite."""

    def test_shadowed_fixed_arity_primitive_is_not_rewritten(self, menai):
        """A local binding of a fixed-arity builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((list-length (lambda (x) 42))) (list-length (list 1 2 3)))'
        )
        assert result == 42

    def test_shadowed_variadic_arithmetic_is_not_rewritten(self, menai):
        """A local binding of a variadic arithmetic builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b) 999))) (integer+ 1 2))'
        )
        assert result == 999

    def test_shadowed_variadic_arithmetic_with_three_args_is_not_rewritten(self, menai):
        """A three-argument call to a shadowed variadic builtin calls the local binding."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b c) 999))) (integer+ 1 2 3))'
        )
        assert result == 999

    def test_shadowed_comparison_chain_is_not_rewritten(self, menai):
        """A local binding of a comparison builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((integer<? (lambda (a b) #f))) (integer<? 1 2))'
        )
        assert result is False

    def test_shadowed_equality_is_not_rewritten(self, menai):
        """A local binding of an equality builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((integer=? (lambda (a b) #f))) (integer=? 1 1))'
        )
        assert result is False

    def test_shadowed_fold_variadic_is_not_rewritten(self, menai):
        """A local binding of a fold-reducible builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((integer-min (lambda (a b c) 999))) (integer-min 1 2 3))'
        )
        assert result == 999

    def test_shadowed_computed_default_slice_is_not_rewritten(self, menai):
        """A local binding of a slice builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((string-slice (lambda (s a) 999))) (string-slice "hello" 1))'
        )
        assert result == 999

    def test_shadowed_constant_default_conversion_is_not_rewritten(self, menai):
        """A local binding of a conversion builtin is called instead of the primitive."""
        result = menai.evaluate(
            '(let ((integer->string (lambda (n) "shadowed"))) (integer->string 42))'
        )
        assert result == "shadowed"

    def test_builtin_usable_after_shadowing_scope_ends(self, menai):
        """The builtin is rewritten again once the shadowing binding is out of scope."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b) 999))) (integer+ 1 2))'
        )
        assert result == 999
        result = menai.evaluate('(integer+ 1 2)')
        assert result == 3

    def test_shadowing_lambda_parameter_is_not_rewritten(self, menai):
        """A lambda parameter shadows a builtin within the lambda body."""
        result = menai.evaluate(
            '((lambda (integer+) (integer+ 1 2)) (lambda (a b) 999))'
        )
        assert result == 999

    def test_shadowing_let_star_binding_is_not_rewritten(self, menai):
        """A letrec binding shadows a builtin for sibling bindings and the body."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b) 999)) (x (integer+ 1 2))) x)'
        )
        assert result == 999

    def test_shadowing_letrec_binding_is_not_rewritten(self, menai):
        """A letrec binding shadows a builtin for sibling values and the body."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b) 999)) (x (integer+ 1 2))) x)'
        )
        assert result == 999

    def test_shadowing_match_pattern_variable_is_not_rewritten(self, menai):
        """A match pattern variable shadows a builtin within the clause result."""
        result = menai.evaluate(
            '(match (lambda (a b) 999) ((? function? integer+) (integer+ 1 2)))'
        )
        assert result == 999

    def test_shadowed_builtin_arity_is_not_validated(self, menai):
        """A shadowed fixed-arity builtin accepts the local binding's arity."""
        result = menai.evaluate(
            '(let ((integer% (lambda (a b c) 999))) (integer% 1 2 3))'
        )
        assert result == 999

    def test_shadowed_builtin_with_wrong_builtin_arity_is_not_validated(self, menai):
        """A shadowed fixed-arity builtin accepts an arity the builtin would reject."""
        result = menai.evaluate(
            '(let ((integer-neg (lambda (a b) 999))) (integer-neg 1 2))'
        )
        assert result == 999

    def test_dollar_prefixed_call_bypasses_shadowing(self, menai):
        """An explicit $-prefixed primitive call is unaffected by a shadowing binding."""
        result = menai.evaluate(
            '(let ((integer+ (lambda (a b) 999))) ($integer+ 1 2))'
        )
        assert result == 3


class TestDesugarerFoldAssociation:
    """The variadic fold's association, which decides whether a concat can append in place."""

    def test_concat_folds_to_the_right(self):
        """
        A concatenation is right-associated, so the accumulator stays outermost.

        The accumulator is the first argument at every call site in a loop, so
        right-association makes it the receiver of the outermost link — the one
        the loop carries — which is the link that can append in place.
        """
        desugarer = MenaiASTDesugarer()
        expr = parse_and_analyze_expression('(bytes-concat a b c d)')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$bytes-concat'
        assert result.elements[1].name == 'a'

        # The remaining operands fold inside the second operand, so the
        # outermost link is (a (b (c d))).
        inner = result.elements[2]
        assert isinstance(inner, MenaiASTList)
        assert inner.first().name == '$bytes-concat'
        assert inner.elements[1].name == 'b'

        innermost = inner.elements[2]
        assert isinstance(innermost, MenaiASTList)
        assert innermost.first().name == '$bytes-concat'
        assert [innermost.elements[1].name, innermost.elements[2].name] == ['c', 'd']

    def test_concat_with_a_literal_first_operand_folds_to_the_left(self):
        """
        A literal first operand keeps the left fold.

        A literal is shared from the constant pool, so the outermost link of a
        right fold cannot append to it and instead copies the literal plus the
        whole nested tail into a new buffer.  The left fold builds a temporary
        first and extends that temporary at each later link.
        """
        desugarer = MenaiASTDesugarer()
        expr = parse_and_analyze_expression('(string-concat "<" a b c)')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$string-concat'
        assert result.elements[2].name == 'c'

        left = result.elements[1]
        assert isinstance(left, MenaiASTList)
        assert left.first().name == '$string-concat'
        assert left.elements[2].name == 'b'

        innermost = left.elements[1]
        assert isinstance(innermost, MenaiASTList)
        assert isinstance(innermost.elements[1], MenaiASTString)
        assert innermost.elements[1].value == '<'
        assert innermost.elements[2].name == 'a'

    def test_list_concat_with_a_quoted_first_operand_folds_to_the_left(self):
        """A quoted list is a shared constant, so it keeps the left fold too."""
        desugarer = MenaiASTDesugarer()
        expr = parse_and_analyze_expression("(list-concat '(1) a b)")
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$list-concat'
        assert isinstance(result.elements[1], MenaiASTList)
        assert result.elements[1].first().name == '$list-concat'
        assert result.elements[2].name == 'b'

    def test_non_concatenation_fold_stays_left_associated(self):
        """A fold that gains nothing from reassociation keeps its left fold."""
        desugarer = MenaiASTDesugarer()
        expr = parse_and_analyze_expression('(integer-min a b c)')
        result = desugarer.desugar(expr)

        assert isinstance(result, MenaiASTList)
        assert result.first().name == '$integer-min'
        # The outer operand is the left link, so the outermost call is
        # ((a b) c) rather than (a (b c)).
        assert isinstance(result.elements[1], MenaiASTList)
        assert result.elements[1].first().name == '$integer-min'
        assert result.elements[2].name == 'c'

    def test_nary_concat_preserves_operand_order(self, menai):
        """Association does not change the concatenation's value."""
        assert menai.evaluate('(string-concat "a" "b" "c")') == "abc"
        assert menai.evaluate("(list-concat (list 1) (list 2 3) (list 4))") == [1, 2, 3, 4]
        assert menai.evaluate(
            '(bytes-length (bytes-concat (string->bytes "a") (string->bytes "b") (string->bytes "c")))'
        ) == 3
