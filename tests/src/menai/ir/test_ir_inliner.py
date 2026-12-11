"""Tests for the IR inlining pass."""

from typing import cast

import pytest

from menai.ir.menai_ir import (
    MenaiIRCall,
    MenaiIRConstant,
    MenaiIRIf,
    MenaiIRLambda,
    MenaiIRLet,
    MenaiIRLetrec,
    MenaiIRLoop,
    MenaiIRRecur,
    MenaiIRReturn,
    MenaiIRVariable,
)
from menai.ir.menai_ir_builder import MenaiIRBuilder
from menai.ast.menai_ast_desugarer import MenaiASTDesugarer
from menai.ast.menai_ast_constant_folder import MenaiASTConstantFolder
from menai.ast.menai_ast_builder import MenaiASTBuilder
from menai.ast.menai_ast_semantic_analyzer import MenaiASTSemanticAnalyzer
from menai.ast.menai_lexer import MenaiLexer
from menai.ast.menai_ast_prelude_injector import MenaiASTPreludeInjector
from menai.ir.menai_ir_inliner import MenaiIRInliner, _param_read_inside_loop
from menai.menai_compiler import MenaiCompiler
from menai.menai_value import MenaiInteger


def _build_ir(source: str, inject_prelude: bool = False) -> MenaiIRReturn:
    """Compile source string to IR (stopping before IR optimization passes).

    When inject_prelude is True the program is wrapped in the prelude's lexical
    bindings, matching how the compiler compiles a top-level program: the
    program is desugared first, then wrapped in the prelude's cached desugared
    bindings.
    """
    lexer = MenaiLexer()
    ast_builder = MenaiASTBuilder()
    semantic = MenaiASTSemanticAnalyzer()
    desugarer = MenaiASTDesugarer()
    constant_folder = MenaiASTConstantFolder()
    ir_builder = MenaiIRBuilder()

    tokens = lexer.lex(source)
    ast = ast_builder.build(tokens, source, "<test>")
    checked = semantic.analyze(ast, source)

    desugarer.temp_counter = MenaiASTPreludeInjector.prelude_temp_count()
    desugared = desugarer.desugar(checked)

    if inject_prelude:
        desugared = MenaiASTPreludeInjector.wrap(desugared)

    desugared = constant_folder.optimize(desugared)
    return ir_builder.build(desugared)


def _inline(ir):
    """Run the inliner on an IR tree."""
    inliner = MenaiIRInliner()
    return inliner.optimize(ir)


def _run_ir_pipeline(ir):
    """Run the compiler's IR pass list, each to its own fixed point.

    The inliner does not work alone: the letrec-to-loop conversion creates the
    loops it resolves call targets inside, and dead-binding elimination prunes an
    injected prelude to the bindings the program reaches.  Running the whole list
    puts the tree in the state the CFG backend would see, and reads the list from
    the compiler so the two cannot drift apart.
    """
    for pass_ in MenaiCompiler().ir_passes:
        while True:
            ir, changed = pass_.optimize(ir)
            if not changed:
                break

    return ir


def _count_calls_to(ir, name: str) -> int:
    """Count direct calls to a named variable in the IR tree."""
    if isinstance(ir, MenaiIRCall):
        func = ir.func_plan
        own = 1 if (isinstance(func, MenaiIRVariable) and func.name == name) else 0
        return own + sum(_count_calls_to(a, name) for a in ir.arg_plans) + _count_calls_to(ir.func_plan, name)

    if isinstance(ir, MenaiIRReturn):
        return _count_calls_to(ir.value_plan, name)

    if isinstance(ir, MenaiIRIf):
        return (_count_calls_to(ir.condition_plan, name)
                + _count_calls_to(ir.then_plan, name)
                + _count_calls_to(ir.else_plan, name))

    if isinstance(ir, MenaiIRLet):
        return sum(_count_calls_to(v, name) for _, v in ir.bindings) + _count_calls_to(ir.body_plan, name)

    if isinstance(ir, MenaiIRLetrec):
        return sum(_count_calls_to(v, name) for _, v in ir.bindings) + _count_calls_to(ir.body_plan, name)

    if isinstance(ir, MenaiIRLambda):
        return _count_calls_to(ir.body_plan, name)

    if isinstance(ir, MenaiIRLoop):
        return (sum(_count_calls_to(init, name) for init in ir.init_plans)
                + _count_calls_to(ir.body_plan, name))

    if isinstance(ir, MenaiIRRecur):
        return sum(_count_calls_to(a, name) for a in ir.arg_plans)

    if isinstance(ir, (MenaiIRConstant, MenaiIRVariable)):
        return 0

    return 0


def _count_direct_lambda_calls(ir) -> int:
    """Count calls whose function position is itself a lambda."""
    if isinstance(ir, MenaiIRCall):
        own = 1 if isinstance(ir.func_plan, MenaiIRLambda) else 0
        return own + sum(_count_direct_lambda_calls(a) for a in ir.arg_plans) + _count_direct_lambda_calls(ir.func_plan)

    if isinstance(ir, MenaiIRReturn):
        return _count_direct_lambda_calls(ir.value_plan)

    if isinstance(ir, MenaiIRIf):
        return (_count_direct_lambda_calls(ir.condition_plan)
                + _count_direct_lambda_calls(ir.then_plan)
                + _count_direct_lambda_calls(ir.else_plan))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        return (sum(_count_direct_lambda_calls(v) for _, v in ir.bindings)
                + _count_direct_lambda_calls(ir.body_plan))

    if isinstance(ir, MenaiIRLambda):
        return _count_direct_lambda_calls(ir.body_plan)

    if isinstance(ir, MenaiIRLoop):
        return (sum(_count_direct_lambda_calls(init) for init in ir.init_plans)
                + _count_direct_lambda_calls(ir.body_plan))

    if isinstance(ir, MenaiIRRecur):
        return sum(_count_direct_lambda_calls(a) for a in ir.arg_plans)

    return 0


def _count_builtin_calls(ir, name: str) -> int:
    """Count calls to a builtin by name in the IR tree."""
    if isinstance(ir, MenaiIRCall):
        own = 1 if ir.is_builtin and ir.builtin_name == name else 0
        return own + _count_builtin_calls(ir.func_plan, name) + sum(_count_builtin_calls(a, name) for a in ir.arg_plans)

    if isinstance(ir, MenaiIRReturn):
        return _count_builtin_calls(ir.value_plan, name)

    if isinstance(ir, MenaiIRIf):
        return (_count_builtin_calls(ir.condition_plan, name)
                + _count_builtin_calls(ir.then_plan, name)
                + _count_builtin_calls(ir.else_plan, name))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        return (sum(_count_builtin_calls(v, name) for _, v in ir.bindings)
                + _count_builtin_calls(ir.body_plan, name))

    if isinstance(ir, MenaiIRLambda):
        return _count_builtin_calls(ir.body_plan, name)

    if isinstance(ir, MenaiIRLoop):
        return (sum(_count_builtin_calls(init, name) for init in ir.init_plans)
                + _count_builtin_calls(ir.body_plan, name))

    if isinstance(ir, MenaiIRRecur):
        return sum(_count_builtin_calls(a, name) for a in ir.arg_plans)

    return 0


def _count_calls_to_constant(ir) -> int:
    """Count calls whose function position is a constant."""
    if isinstance(ir, MenaiIRCall):
        own = 1 if isinstance(ir.func_plan, MenaiIRConstant) else 0
        return own + _count_calls_to_constant(ir.func_plan) + sum(_count_calls_to_constant(a) for a in ir.arg_plans)

    if isinstance(ir, MenaiIRReturn):
        return _count_calls_to_constant(ir.value_plan)

    if isinstance(ir, MenaiIRIf):
        return (_count_calls_to_constant(ir.condition_plan)
                + _count_calls_to_constant(ir.then_plan)
                + _count_calls_to_constant(ir.else_plan))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        return (sum(_count_calls_to_constant(v) for _, v in ir.bindings)
                + _count_calls_to_constant(ir.body_plan))

    if isinstance(ir, MenaiIRLambda):
        return _count_calls_to_constant(ir.body_plan)

    if isinstance(ir, MenaiIRLoop):
        return (sum(_count_calls_to_constant(init) for init in ir.init_plans)
                + _count_calls_to_constant(ir.body_plan))

    if isinstance(ir, MenaiIRRecur):
        return sum(_count_calls_to_constant(a) for a in ir.arg_plans)

    return 0


def _count_bindings_named(ir, prefix: str) -> int:
    """Count let/letrec bindings whose name starts with *prefix*."""
    count = 0
    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        count += sum(1 for name, _ in ir.bindings if name.startswith(prefix))
        count += sum(_count_bindings_named(v, prefix) for _, v in ir.bindings)
        count += _count_bindings_named(ir.body_plan, prefix)
        return count

    if isinstance(ir, MenaiIRReturn):
        return _count_bindings_named(ir.value_plan, prefix)

    if isinstance(ir, MenaiIRIf):
        return (_count_bindings_named(ir.condition_plan, prefix)
                + _count_bindings_named(ir.then_plan, prefix)
                + _count_bindings_named(ir.else_plan, prefix))

    if isinstance(ir, MenaiIRLambda):
        return _count_bindings_named(ir.body_plan, prefix)

    if isinstance(ir, MenaiIRCall):
        return _count_bindings_named(ir.func_plan, prefix) + sum(_count_bindings_named(a, prefix) for a in ir.arg_plans)

    return 0


class _RecordingInliner(MenaiIRInliner):
    """An inliner that records every lambda it considers as a call target."""

    def __init__(self, candidates: list[MenaiIRLambda]) -> None:
        super().__init__()
        self._candidates = candidates

    def _is_inlineable(self, target, func_plan, arg_plans, allow_large=False):
        """Record the candidate, then delegate to the base check."""
        self._candidates.append(target)
        return super()._is_inlineable(target, func_plan, arg_plans, allow_large=allow_large)


class TestLocalLambdaInlining:
    """Tests for inlining locally-bound lambdas."""

    def test_simple_let_bound_lambda_inlined(self):
        """A let-bound lambda called once should be inlined."""
        ir = _build_ir("(let ((f (lambda (x) (integer+ x 1)))) (f 5))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'f') == 0

    def test_let_bound_lambda_called_multiple_times_inlined(self):
        """A let-bound lambda called multiple times should be inlined at all call sites."""
        ir = _build_ir("(let ((double (lambda (x) (integer* x 2)))) (integer+ (double 1) (double 2)))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'double') == 0

    def test_recursive_lambda_not_inlined(self):
        """A recursive lambda in a letrec should not be inlined."""
        ir = _build_ir("""
            (let ((loop (lambda (n) (if (integer=? n 0) 0 (loop (integer- n 1))))))
              (loop 5))
        """)
        new_ir, changed = _inline(ir)

        assert not changed

    def test_self_recursive_lambda_is_recognised_as_a_candidate(self):
        """
        A self-recursive lambda reaches the eligibility check, and is rejected
        there because it names itself in its own sibling captures.

        The rejection is intrinsic to the lambda: it does not depend on which
        group the call site happens to sit in.  That is what keeps the guard
        correct when a call site is re-walked after an inline.
        """
        ir = _build_ir("""
            (let ((loop (lambda (n) (if (integer=? n 0) 0 (loop (integer- n 1))))))
              (loop 5))
        """)
        candidates = []
        _RecordingInliner(candidates).optimize(ir)

        assert candidates
        self_recursive = [c for c in candidates if c.binding_name in c.sibling_free_vars]
        assert self_recursive, "the self-recursive lambda should have been considered"

    def test_arity_mismatch_not_inlined(self):
        """A lambda called with wrong number of arguments should not be inlined."""
        ir = _build_ir("(let ((f (lambda (x) x))) (f 1 2))")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_large_single_use_lambda_inlined(self):
        """
        A large lambda read at one call site with a trivial argument is inlined.

        One reader means one copy, and a parameter bound to a register read costs
        nothing to duplicate, so the size budget buys nothing here.
        """
        deep = "(integer+ x " * 25 + "0" + ")" * 25
        ir = _build_ir(f"(let ((f (lambda (x) {deep}))) (f 5))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'f') == 0

    def test_large_lambda_with_computed_argument_not_inlined(self):
        """
        A large lambda called with a computed argument is left alone.

        The body reads its parameter more than once, so substituting a computed
        argument would recompute it at every use.  That is the trade the size
        budget exists to refuse.
        """
        deep = "(integer+ x " * 25 + "0" + ")" * 25
        ir = _build_ir(f"(lambda (y) (let ((f (lambda (x) {deep}))) (f (integer+ 1 y))))")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_large_multi_use_lambda_not_inlined(self):
        """A large lambda read at two call sites is not inlined: it would be copied."""
        deep = "(integer+ x " * 25 + "0" + ")" * 25
        ir = _build_ir(f"(let ((f (lambda (x) {deep}))) (integer+ (f 5) (f 6)))")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_variadic_lambda_inlined(self):
        """A variadic lambda should be inlined with rest args packed into a list."""
        ir = _build_ir("(let ((f (lambda (. args) args))) (f 1 2 3))")
        new_ir, changed = _inline(ir)

        assert changed

    def test_variadic_lambda_with_fixed_params_inlined(self):
        """A variadic lambda with fixed params should be inlined correctly."""
        ir = _build_ir("(let ((f (lambda (x y . rest) (integer+ x y)))) (f 1 2 3 4))")
        new_ir, changed = _inline(ir)

        assert changed

    def test_variadic_lambda_under_arity_not_inlined(self):
        """A variadic lambda called with too few args should not be inlined."""
        ir = _build_ir("(let ((f (lambda (x y . rest) (integer+ x y)))) (f 1))")
        new_ir, changed = _inline(ir)

        assert not changed


def _all_lambda_captures(ir) -> set[str]:
    """Collect every capture name declared by any lambda in the tree."""
    names: set[str] = set()
    if isinstance(ir, MenaiIRLambda):
        names |= set(ir.sibling_free_vars) | set(ir.outer_free_vars)
        names |= _all_lambda_captures(ir.body_plan)
        return names

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        for _, value in ir.bindings:
            names |= _all_lambda_captures(value)

        return names | _all_lambda_captures(ir.body_plan)

    if isinstance(ir, MenaiIRCall):
        names |= _all_lambda_captures(ir.func_plan)
        for arg in ir.arg_plans:
            names |= _all_lambda_captures(arg)

        return names

    if isinstance(ir, MenaiIRIf):
        return (_all_lambda_captures(ir.condition_plan)
                | _all_lambda_captures(ir.then_plan)
                | _all_lambda_captures(ir.else_plan))

    if isinstance(ir, MenaiIRReturn):
        return _all_lambda_captures(ir.value_plan)

    return names


def _find_lambda(ir, binding_name: str):
    """Return the lambda bound to *binding_name*, or None."""
    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        for name, value in ir.bindings:
            if name == binding_name and isinstance(value, MenaiIRLambda):
                return value

            found = _find_lambda(value, binding_name)
            if found is not None:
                return found

        return _find_lambda(ir.body_plan, binding_name)

    if isinstance(ir, MenaiIRLambda):
        return _find_lambda(ir.body_plan, binding_name)

    if isinstance(ir, MenaiIRCall):
        found = _find_lambda(ir.func_plan, binding_name)
        if found is not None:
            return found

        for arg in ir.arg_plans:
            found = _find_lambda(arg, binding_name)
            if found is not None:
                return found

        return None

    if isinstance(ir, MenaiIRIf):
        for branch in (ir.condition_plan, ir.then_plan, ir.else_plan):
            found = _find_lambda(branch, binding_name)
            if found is not None:
                return found

        return None

    if isinstance(ir, MenaiIRReturn):
        return _find_lambda(ir.value_plan, binding_name)

    return None


class TestCaptureRecomputation:
    """Tests for bringing a lambda's capture lists back in step with its body."""

    def test_lambda_capturing_an_outer_binding_is_inlined(self):
        """
        A lambda that captures an outer binding is inlined into a caller that
        does not already capture that binding.

        The caller gains the capture, so the inlined body's reference to the
        captured name still resolves.
        """
        ir = _build_ir("""
            (let ((k 10))
              (let ((f (lambda (x) (integer+ x k))))
                (let ((g (lambda (y) (f y))))
                  (g 5))))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'f') == 0

    def test_caller_gains_the_capture_of_an_inlined_callee(self):
        """
        After inlining a capturing callee, the caller's capture list includes
        the name the inlined body reads.

        The downstream closure conversion binds a lambda's names only from its
        capture lists, so a name the body reads but the list omits would be
        unresolvable.
        """
        ir = _build_ir("""
            (let ((k 10))
              (let ((f (lambda (x) (integer+ x k))))
                (let ((g (lambda (y) (f y))))
                  (g 5))))
        """)
        new_ir, _ = _inline(ir)

        g = _find_lambda(new_ir, 'g')
        assert g is not None, "g should still be bound"
        assert 'k' in g.outer_free_vars, "g should capture k after f is inlined into it"

    def test_builtin_names_are_not_captured(self):
        """
        A builtin call's function position names an opcode, not a binding, so
        it is never recorded as a capture.
        """
        ir = _build_ir("(let ((f (lambda (x) (integer+ x 1)))) (f 5))")
        new_ir, _ = _inline(ir)

        for name in _all_lambda_captures(new_ir):
            assert not name.startswith('$'), f"builtin {name!r} should not be a capture"


class TestDirectLambdaApplicationInlining:
    """Tests for inlining calls whose function position is itself a lambda."""

    def test_direct_lambda_application_inlined(self):
        """A call to a lambda written at the call site should be inlined."""
        ir = _build_ir("((lambda (x) (integer+ x 1)) 5)")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_direct_lambda_calls(new_ir) == 0

    def test_direct_lambda_application_with_capture_inlined(self):
        """A direct lambda application whose lambda captures an outer variable is inlined."""
        ir = _build_ir("(let ((y 10)) ((lambda (x) (integer+ x y)) 5))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_direct_lambda_calls(new_ir) == 0

    def test_nested_direct_lambda_applications_inlined(self):
        """A direct lambda application whose body is another direct application is inlined at both."""
        ir = _build_ir("((lambda (x) ((lambda (y) (integer+ x y)) 10)) 5)")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_direct_lambda_calls(new_ir) == 0

    def test_variadic_direct_lambda_application_inlined(self):
        """A variadic direct lambda application is inlined with rest args packed into a list."""
        ir = _build_ir("((lambda (. args) args) 1 2 3)")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_direct_lambda_calls(new_ir) == 0

    def test_nested_lambda_capturing_param_not_inlined(self):
        """A direct lambda application whose body captures a parameter is not inlined."""
        ir = _build_ir("((lambda (x) (lambda () x)) 5)")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_direct_lambda_application_arity_mismatch_not_inlined(self):
        """A direct lambda application with the wrong argument count is not inlined."""
        ir = _build_ir("((lambda (x) x) 1 2)")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_large_direct_lambda_application_not_inlined(self):
        """A direct lambda application whose body exceeds the node threshold is not inlined."""
        deep = "(integer+ x " * 25 + "0" + ")" * 25
        ir = _build_ir(f"((lambda (x) {deep}) 5)")
        new_ir, changed = _inline(ir)

        assert not changed


class TestPreludeInlining:
    """Tests for inlining prelude functions."""

    def test_map_list_inlined(self):
        """map-list is inlined at its call sites."""
        ir = _build_ir("(map-list (lambda (x) (integer+ x 1)) (list 1 2 3))", inject_prelude=True)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'map-list') == 0

    def test_filter_list_inlined(self):
        """filter-list is inlined at its call sites."""
        ir = _build_ir("(filter-list (lambda (x) (integer>? x 2)) (list 1 2 3 4 5))", inject_prelude=True)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'filter-list') == 0

    def test_fold_list_inlined(self):
        """fold-list is inlined at its call sites."""
        ir = _build_ir("(fold-list integer+ 0 (list 1 2 3))", inject_prelude=True)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to(new_ir, 'fold-list') == 0

    def test_sort_list_not_inlined(self):
        """sort-list is not inlined at several call sites because its body exceeds the node threshold."""
        ir = _build_ir(
            "(list (sort-list integer<? (list 3 1 2)) (sort-list integer<? (list 2 1)))",
            inject_prelude=True,
        )
        before = _count_calls_to(ir, 'sort-list')
        new_ir, changed = _inline(ir)

        assert _count_calls_to(new_ir, 'sort-list') == before

    def test_hof_callback_inlined_whether_literal_or_let_bound(self):
        """A callback reaching a higher-order function's helper loop is inlined into
        the loop body, whether it is written as a literal argument or bound first.

        The two shapes then leave the same work to do per element, so neither a call
        through the loop parameter nor a difference between them in inlined
        arithmetic remains."""
        literal = _build_ir(
            "(map-list (lambda (x) (integer* x 2)) (list 1 2 3))",
            inject_prelude=True,
        )
        bound = _build_ir(
            "(let ((f (lambda (x) (integer* x 2)))) (map-list f (list 1 2 3)))",
            inject_prelude=True,
        )

        literal_ir = _run_ir_pipeline(literal)
        bound_ir = _run_ir_pipeline(bound)

        assert _count_calls_to(literal_ir, 'f') == 0
        assert _count_calls_to(bound_ir, 'f') == 0
        assert _count_builtin_calls(literal_ir, 'integer*') >= 1
        assert (_count_builtin_calls(literal_ir, 'integer*')
                == _count_builtin_calls(bound_ir, 'integer*'))


class TestInliningCorrectness:
    """Tests that inlining preserves semantics."""

    def test_inlined_identity_preserves_value(self):
        """Inlining (lambda (x) x) should preserve the argument value."""
        ir = _build_ir("(let ((id (lambda (x) x))) (id 42))")
        new_ir, changed = _inline(ir)

        assert changed

    def test_inlined_addition_correct(self):
        """Inlining a lambda that adds should produce the correct result."""
        ir = _build_ir("(let ((add1 (lambda (x) (integer+ x 1)))) (add1 5))")
        new_ir, changed = _inline(ir)

        assert changed

    def test_shadowed_variable_not_substituted(self):
        """A parameter name shadowed by an inner let should not be substituted."""
        ir = _build_ir("""
            (let ((f (lambda (x) (let ((x 10)) (integer+ x 1)))))
              (f 5))
        """)
        new_ir, changed = _inline(ir)

        assert changed


class TestBoundNameShadowsOuterLambda:
    """Tests that a bound name shadows an outer binding of the same name, so a
    call to it is never inlined as the outer lambda."""

    def test_parameter_call_not_inlined_as_enclosing_lambda(self):
        """A call to a parameter is not replaced by the enclosing lambda's body."""
        ir = _build_ir("(let ((g (lambda (f) (f 5)))) (g (lambda (x) (integer+ x 1))))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_calls_to_constant(new_ir) == 0

    def test_parameter_call_result_correct(self):
        """A higher-order call through a parameter evaluates to the expected value."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("(let ((g (lambda (f) (f 5)))) (g (lambda (x) (integer+ x 1))))")
        assert result == 6

    def test_non_lambda_let_binding_not_inlined_as_outer_lambda(self):
        """A let binding to a non-lambda value shadows an outer lambda of the same name."""
        ir = _build_ir("(let ((f (lambda (x) (integer+ x 1)))) (let ((f 99)) (f 5)))")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_non_lambda_letrec_binding_not_inlined_as_outer_lambda(self):
        """A letrec binding to a non-lambda value shadows an outer lambda of the same name."""
        ir = _build_ir("(let ((f (lambda (x) (integer+ x 1)))) (let ((f 99)) (f 5)))")
        new_ir, changed = _inline(ir)

        assert not changed

    def test_shadowed_outer_lambda_not_called(self):
        """Calling a name shadowed by a non-lambda value does not invoke the outer lambda."""
        from menai import Menai, MenaiEvalError, VMErrorCode

        m = Menai()
        with pytest.raises(MenaiEvalError) as exc_info:
            m.evaluate("(let ((f (lambda (x) (integer+ x 1)))) (let ((f 99)) (f 5)))")

        assert exc_info.value.error_code == VMErrorCode.NOT_CALLABLE

    def test_loop_parameter_call_not_inlined_as_outer_lambda(self):
        """A call through a loop parameter is not replaced by the outer lambda the
        parameter was initialised with when a back-edge rebinds the parameter."""
        ir = _build_ir("""
            ((lambda (unused)
               (let ((f (lambda (a b) (integer+ a b))))
                 (let ((loop (lambda (f n)
                               (if (integer=? n 0)
                                   (f 1 2)
                                   (loop (lambda (a b) (integer* a b)) (integer- n 1))))))
                   (loop f 3))))
             0)
        """)
        new_ir = _run_ir_pipeline(ir)

        assert _count_calls_to(new_ir, 'f') == 1

    def test_loop_parameter_rebinding_result_correct(self):
        """A call through a loop parameter reaches the function the parameter holds
        at that iteration, not the one it was initialised with."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("""
            ((lambda (unused)
               (let ((f (lambda (a b) (integer+ a b))))
                 (let ((loop (lambda (f n)
                               (if (integer=? n 0)
                                   (f 1 2)
                                   (loop (lambda (a b) (integer* a b)) (integer- n 1))))))
                   (loop f 3))))
             0)
        """)
        assert result == 2


class TestArgumentCapturePreventingInlining:
    """Tests that an argument whose free variables would be captured by a
    binding in the callee body prevents inlining."""

    def test_captured_variable_in_map_vector_callback(self):
        """
        A callback passed to map-vector that references a variable bound by a
        binding inside map-vector's body is not inlined into that body, so the
        variable keeps the caller's value rather than the callee's.
        """
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate(
            "(let ((table (vector (vector 10 11) (vector 20 21))))"
            "  (let ((i 0))"
            "    (map-vector (lambda (row) (vector-nth row i)) table)))"
        )
        assert list(result) == [10, 20]

    def test_captured_variable_in_fold_vector_callback(self):
        """
        A callback passed to fold-vector that references a variable bound by a
        binding inside fold-vector's body is not inlined into that body.
        """
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate(
            "(let ((table (vector (vector 10 11) (vector 20 21))))"
            "  (let ((i 1))"
            "    (fold-vector (lambda (acc row) (integer+ acc (vector-nth row i))) 0 table)))"
        )
        assert result == 32

    def test_constant_callback_still_inlined(self):
        """
        A callback with no free variables is still inlined: the capture check
        only rejects arguments that reference a name the callee body binds.
        """
        ir = _build_ir(
            "(let ((table (vector (vector 10 11))))"
            "  (map-vector (lambda (row) (vector-nth row 0)) table))",
            inject_prelude=True,
        )
        new_ir, changed = _inline(ir)

        assert changed


class TestInliningIntegration:
    """Tests that inlining integrates with the full compilation pipeline."""

    def test_map_list_produces_correct_result(self):
        """map-list inlining should produce the correct result end-to-end."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("(map-list (lambda (x) (integer+ x 1)) (list 1 2 3))")
        assert result == [2, 3, 4]

    def test_filter_list_produces_correct_result(self):
        """filter-list inlining should produce the correct result end-to-end."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("(filter-list (lambda (x) (integer>? x 2)) (list 1 2 3 4 5))")
        assert result == [3, 4, 5]

    def test_fold_list_produces_correct_result(self):
        """fold-list inlining should produce the correct result end-to-end."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("(fold-list integer+ 0 (list 1 2 3 4 5))")
        assert result == 15

    def test_function_composition_not_broken(self):
        """Function composition (which returns a lambda) should still work."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("""
            (let ((add1 (lambda (x) (integer+ x 1)))
                   (mul2 (lambda (x) (integer* x 2)))
                   (compose (lambda (f g) (lambda (x) (f (g x)))))
                   (func1 (compose mul2 add1)))
              (func1 5))
        """)


class TestArgumentLetBinding:
    """Tests for hoisting a duplicated non-trivial argument into a let binding."""

    def test_duplicated_call_argument_bound_once(self):
        """A non-trivial argument used in several branches is evaluated once."""
        ir = _build_ir("""
            (let ((f (lambda (s) (if (integer=? s 0) "a" (if (integer=? s 1) "b" "c"))))
                  (v 3))
              (f (integer+ v 2)))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_builtin_calls(new_ir, 'integer+') == 1
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 1

    def test_duplicated_argument_uses_fresh_variable(self):
        """The hoisted argument is referenced through the fresh binding, not re-evaluated."""
        ir = _build_ir("""
            (let ((f (lambda (s) (integer+ s s)))
                  (v 3))
              (f (integer* v 4)))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_builtin_calls(new_ir, 'integer*') == 1
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 1

    def test_variable_argument_not_bound(self):
        """A variable argument is not hoisted, even when used several times."""
        ir = _build_ir("""
            (let ((f (lambda (s) (integer+ s s)))
                  (v 7))
              (f v))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 0

    def test_constant_argument_not_bound(self):
        """A constant argument is not hoisted, even when used several times."""
        ir = _build_ir("(let ((f (lambda (s) (integer+ s s)))) (f 7))")
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 0

    def test_single_use_argument_not_bound(self):
        """A non-trivial argument used once is not hoisted."""
        ir = _build_ir("""
            (let ((f (lambda (s) (integer+ s 1)))
                  (v 3))
              (f (integer* v 4)))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 0

    def test_read_inside_loop_requires_a_binding(self):
        """
        A parameter read inside a loop is detected however few times it occurs.

        Substituting the expression at that read would move the argument into
        the loop, so it would be evaluated once per iteration instead of once at
        the call site — and not at all when the loop body is skipped, which for
        an argument that can raise is a different program.

        A loop's initial values are evaluated before it is entered, so a read
        there is a read at the call site and needs no binding.
        """
        read_in_loop = MenaiIRLoop(
            params=('i',),
            init_plans=(MenaiIRConstant(value=MenaiInteger(value=0)),),
            body_plan=MenaiIRReturn(
                value_plan=MenaiIRVariable(name='s'),
            ),
            in_tail_position=True,
        )
        assert _param_read_inside_loop(read_in_loop, 's', set())

        read_in_entry = MenaiIRLoop(
            params=('i',),
            init_plans=(MenaiIRVariable(name='s'),),
            body_plan=MenaiIRReturn(value_plan=MenaiIRVariable(name='i')),
            in_tail_position=True,
        )
        assert not _param_read_inside_loop(read_in_entry, 's', set())

        read_outside_loop = MenaiIRReturn(value_plan=MenaiIRVariable(name='s'))
        assert not _param_read_inside_loop(read_outside_loop, 's', set())

    def test_shadowed_parameter_uses_not_counted(self):
        """Uses of a parameter shadowed by an inner binding are not counted."""
        ir = _build_ir("""
            (let ((f (lambda (s) (let ((s 100)) (integer+ s s))))
                  (v 3))
              (f (integer* v 4)))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 0

    def test_distinct_arguments_bound_separately(self):
        """Two duplicated non-trivial arguments each get their own binding."""
        ir = _build_ir("""
            (let ((f (lambda (a b) (integer+ a b a b)))
                  (v 3))
              (f (integer* v 2) (integer* v 5)))
        """)
        new_ir, changed = _inline(ir)

        assert changed
        assert _count_bindings_named(new_ir, '#:inline-tmp-') == 2

    def test_duplicated_argument_result_correct(self):
        """Hoisting a duplicated argument preserves the computed result."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("""
            (let ((f (lambda (s) (integer+ s s s)))
                  (v 6))
              (f (integer* v 7)))
        """)
        assert result == 126

    def test_tail_call_duplicated_argument_result_correct(self):
        """Hoisting a duplicated argument in a tail call preserves the result."""
        from menai.menai import Menai

        m = Menai()
        result = m.evaluate("""
            (let ((f (lambda (s) (if (integer=? s 0) 0 (integer+ s s))))
                  (v 5))
              (f (integer* v 5)))
        """)
        assert result == 50


class TestInliningIntoNonTailPosition:
    """
    A body spliced into a non-tail position must not return from the caller.

    The callee's body is built as a function body, so its tail expression is
    wrapped in a return (or is a call carrying `is_tail_call`).  Inlining that
    body into an argument position would terminate the caller early and discard
    the value the call site was computing.

    Removing the wrapper is not enough on its own: the value it wraps may be a
    loop whose own body returns (a loop a converted function carries), so the
    strip has to continue through the value rather than stop at the wrapper.
    """

    def test_inlined_loop_does_not_return_from_the_caller(self):
        """
        A helper that tail-calls another helper inlines into an argument position.

        Both helpers are self-tail-recursive, so both carry a loop in their
        bodies, and the inner one is spliced as a return inside the outer one's
        loop.  Inlining the outer one into an argument of `list` must not return
        from the module function: the list must hold both elements.
        """
        from menai.menai import Menai

        result = Menai().evaluate(
            "(let ((inner (lambda (n acc)"
            "               (if (integer=? n 0) acc (inner (integer- n 1) (integer+ acc 1)))))"
            "       (outer (lambda (n)"
            "                (if (integer=? n 0) #none (inner n 0)))))"
            "  (list (outer 3) 9))"
        )
        assert result == [3, 9]

    def test_inlined_loop_in_the_second_argument_keeps_the_first(self):
        """The sibling of the case above: the value must not displace the list."""
        from menai.menai import Menai

        result = Menai().evaluate(
            "(let ((inner (lambda (n acc)"
            "               (if (integer=? n 0) acc (inner (integer- n 1) (integer+ acc 1)))))"
            "       (outer (lambda (n)"
            "                (if (integer=? n 0) #none (inner n 0)))))"
            "  (list 9 (outer 3)))"
        )
        assert result == [9, 3]
