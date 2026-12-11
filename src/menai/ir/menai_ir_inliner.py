"""
Menai IR Inliner - function inlining at the IR level.

Walks the IR tree and substitutes lambda bodies at call sites where the
call target can be resolved to a known lambda.  Inlining is always safe in
Menai because the language is pure — there are no side effects to reorder.

The pass resolves three kinds of call target:

- A lambda bound in an enclosing binding form whose value is a MenaiIRLambda.
  The scope stack maps binding names to lambda nodes as the tree is walked.
  A lambda parameter is entered into the scope with a None value: it shadows
  any outer binding of the same name but resolves to no target, because a
  parameter is a runtime value rather than a statically-known lambda.
  Prelude functions are ordinary bindings in that scope stack: the prelude is
  spliced into every program as a $letrec, so its functions are resolved the
  same way as any other local lambda.

- A direct lambda application, where the function position is itself a lambda
  (e.g. ((lambda (x) ...) arg)).  The lambda is written at the call site, so
  inlining it there removes a closure allocation and an indirect call without
  changing any scope.

- A loop parameter that is invariant and whose initial plan resolves to a known
  lambda.  A higher-order prelude function binds its function argument to the
  parameter of its own helper loop, so `(fold-list integer+ 0 lst)` offers
  `integer+` only as a loop parameter's initial value.  The parameter is entered
  into the scope with that lambda when every back-edge of the loop passes the
  parameter's own name in its position, which is what makes the parameter hold
  the initial value on every iteration.  A parameter that a back-edge rebinds is
  entered with None, like any other loop parameter.

A lambda is only inlined when:

- Its body node count is at or below MAX_INLINE_NODES, unless the binding is read
  exactly once in the program and every argument is a variable or a constant.  One
  reader means one copy, so the budget buys nothing; and a parameter bound to a
  register read or constant costs nothing to duplicate, so the substitution cannot
  recompute work.  Where either condition fails the budget applies, because a
  large body copied into several call sites is a size regression and an expression
  substituted for a parameter used repeatedly is recomputed at every use.
- It is not self-recursive, which the sibling-capture rule below already
  establishes: a self-recursive lambda captures its own binding name.  Inlining
  it would reintroduce the call the substitution just removed, and the pass
  would not terminate.  The test is intrinsic to the lambda, not to the walk
  position, so it stays correct when a call site is re-walked after an inline.
  A lambda whose body is a loop carries no self-call, so it is inlined like any
  other.
- Its body does not contain a lambda that captures the inlined function's
  parameters via outer_free_vars.  Captures of sibling names or other
  internal bindings are safe because those bindings travel with the inlined
  body.
- Substituting an argument expression for its parameter cannot capture a variable
  the argument references.  The check is positional: it follows the same binder
  rules as the substitution, so it asks the question only where the argument is
  actually placed, and a name bound elsewhere in the callee body is not a
  conflict.  A body that binds a name the argument references *between its top and
  the substitution point* would rebind that reference to the callee's local
  instead of the caller's, and that is what is rejected.
- The call supplies an acceptable number of arguments: exactly the parameter
  count for a fixed-arity lambda, and at least one fewer than the parameter
  count for a variadic one.  A variadic lambda's trailing parameter receives the
  surplus arguments as a list, so a call at exactly the minimum arity binds it to
  the literal empty list and a call above it binds it to a MenaiIRBuildList of
  the surplus arguments, a construction the passes downstream may fold.
- A lambda bound elsewhere has no sibling captures.  A sibling capture names a
  binding in the lambda's own $letrec group, which does not exist at the call
  site, so it cannot be reproduced there.  Outer captures are permitted: the
  caller's capture lists are recomputed from its rewritten body, so a name the
  inlined body reads is added to them.  A direct lambda application is exempt
  from both concerns: it is inlined at its own definition site, so its captures
  remain in scope after substitution.

The pass iterates to a fixed point: after each round of inlining, the
tree is walked again.  Inlining can expose new inlineable call sites (e.g.
inlining a wrapper reveals a call to another small function), so the pass
keeps going until no more inlining occurs.

When substituting, a non-trivial argument is first bound to a fresh let variable
and the parameter references are substituted with that variable whenever
substituting the expression itself would change how often it is evaluated.
There are two ways that happens.  A parameter that occurs more than once in the
callee body would duplicate the argument's computation once per occurrence (e.g.
a callee that tests its parameter in several branches would recompute an
expensive argument in every branch).  A parameter read between a loop's entry
and its back edge would move the argument into the loop, so it would be computed
once per iteration instead of once at the call site — and not at all when the
loop body is skipped, which for an argument that can raise is a different
program.  Binding the argument once and reusing the variable keeps the
computation to a single evaluation, at the call site.  A parameter bound to a
variable or a constant is left alone: such an argument is already a single
register read or constant load, so duplicating or moving it costs nothing.
"""

import sys

from menai.ir.menai_ir import (
    MenaiIRExpr,
    MenaiIRCall,
    MenaiIRConstant,
    MenaiIRBuildStruct,
    MenaiIRBuildEnum,
    MenaiIRBuildList,
    MenaiIRBuildDict,
    MenaiIRBuildSet,
    MenaiIRBuildVector,
    MenaiIREmptyList,
    MenaiIRError,
    MenaiIRIf,
    MenaiIRLambda,
    MenaiIRLet,
    MenaiIRLetrec,
    MenaiIRLoop,
    MenaiIRRecur,
    MenaiIRQuote,
    MenaiIRReturn,
    MenaiIRVariable,
)
from menai.ir.menai_ir_optimization_pass import MenaiIROptimizationPass


MAX_INLINE_NODES = 60

# The recursive tree walks in this pass can go deep on large IR trees.
# Ensure the recursion limit is high enough to handle them.
if sys.getrecursionlimit() < 5000:
    sys.setrecursionlimit(5000)


class MenaiIRInliner(MenaiIROptimizationPass):
    """
    IR-level function inlining pass.

    Usage::

        inliner = MenaiIRInliner()
        new_ir, changed = inliner.optimize(ir)
    """

    def __init__(self) -> None:
        self._inlined = 0
        self._pruned = 0
        self._temp_counter = 0
        self._single_use_names: frozenset[str] = frozenset()

    def _gen_temp(self) -> str:
        """
        Generate a unique temporary variable name for an inlined argument.

        Uses the compiler-generated `#:` prefix so the name cannot collide
        with a user identifier.  The counter is per-instance and monotonically
        increasing, so repeated inlining never reuses a name.
        """
        self._temp_counter += 1
        return f"#:inline-tmp-{self._temp_counter}"

    def optimize(self, ir: MenaiIRExpr) -> tuple[MenaiIRExpr, bool]:
        """Return an inlined IR tree and a boolean indicating whether any changes were made."""
        self._inlined = 0
        self._pruned = 0
        self._temp_counter = 0
        new_ir = ir
        while True:
            prev = (self._inlined, self._pruned)
            # Recomputed each round: inlining removes the reference it replaced, so
            # a binding that was single-use can disappear, and a binding inside a
            # newly inlined body has to be counted before it is considered.
            self._single_use_names = frozenset(
                name for name, count in _variable_use_counts(new_ir).items() if count == 1
            )

            new_ir = self._opt(new_ir, scope_stack=[{}])
            if (self._inlined, self._pruned) == prev:
                break

        return new_ir, self._inlined > 0 or self._pruned > 0

    def _opt(
        self,
        ir: MenaiIRExpr,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str] = frozenset(),
    ) -> MenaiIRExpr:
        """Recursively walk the IR tree and inline eligible call sites."""
        if isinstance(ir, MenaiIRLet):
            return self._opt_let(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRLetrec):
            return self._opt_letrec(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRIf):
            return self._opt_if(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRLambda):
            return self._opt_lambda(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRCall):
            return self._opt_call(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRLoop):
            return self._opt_loop(ir, scope_stack, enclosing_group_names)

        if isinstance(ir, MenaiIRRecur):
            return MenaiIRRecur(
                arg_plans=tuple(self._opt(a, scope_stack, enclosing_group_names) for a in ir.arg_plans),
                is_tail_call=ir.is_tail_call,
            )

        if isinstance(ir, MenaiIRReturn):
            return MenaiIRReturn(
                value_plan=self._opt(ir.value_plan, scope_stack, enclosing_group_names),
            )

        if isinstance(ir, MenaiIRBuildList):
            return MenaiIRBuildList(
                element_plans=tuple(self._opt(e, scope_stack, enclosing_group_names) for e in ir.element_plans),
            )

        if isinstance(ir, MenaiIRBuildDict):
            return MenaiIRBuildDict(
                pair_plans=tuple((self._opt(k, scope_stack, enclosing_group_names),
                                  self._opt(v, scope_stack, enclosing_group_names))
                                 for k, v in ir.pair_plans),
            )

        if isinstance(ir, MenaiIRBuildSet):
            return MenaiIRBuildSet(
                element_plans=tuple(self._opt(e, scope_stack, enclosing_group_names) for e in ir.element_plans),
            )

        if isinstance(ir, MenaiIRBuildVector):
            return MenaiIRBuildVector(
                element_plans=tuple(self._opt(e, scope_stack, enclosing_group_names) for e in ir.element_plans),
            )

        if isinstance(ir, MenaiIRBuildStruct):
            return MenaiIRBuildStruct(
                struct_type=ir.struct_type,
                field_plans=tuple(self._opt(f, scope_stack, enclosing_group_names) for f in ir.field_plans),
            )

        if isinstance(ir, MenaiIRBuildEnum):
            return ir

        if isinstance(ir, (MenaiIRConstant, MenaiIRVariable, MenaiIRQuote, MenaiIREmptyList, MenaiIRError)):
            return ir

        raise TypeError(f"MenaiIRInliner: unhandled IR node type {type(ir).__name__}")

    def _opt_let(
        self,
        ir: MenaiIRLet,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRExpr:
        """
        Walk a let, adding its bindings to the scope for the body.

        Every binding name is entered into the scope so that it shadows any
        outer binding of the same name.  A binding whose value is a lambda maps
        to that lambda; any other value maps to None, meaning the name is bound
        but is not a statically-known lambda and so resolves to no target.
        """
        opt_bindings: list[tuple[str, MenaiIRExpr]] = []
        new_scope: dict[str, MenaiIRLambda | None] = {}

        for name, value_plan in ir.bindings:
            opt_value = self._opt(value_plan, scope_stack, enclosing_group_names)
            new_scope[name] = opt_value if isinstance(opt_value, MenaiIRLambda) else None

            opt_bindings.append((name, opt_value))

        child_stack = scope_stack + [new_scope]
        opt_body = self._opt(ir.body_plan, child_stack, enclosing_group_names)

        return MenaiIRLet(
            bindings=tuple(opt_bindings),
            body_plan=opt_body,
            in_tail_position=ir.in_tail_position,
        )

    def _opt_letrec(
        self,
        ir: MenaiIRLetrec,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRExpr:
        """
        Walk a $letrec, adding its bindings to the scope for the body.

        Every binding name is entered into the scope so that it shadows any
        outer binding of the same name.  A binding whose value is a lambda maps
        to that lambda; any other value maps to None, meaning the name is bound
        but is not a statically-known lambda and so resolves to no target.

        A binding value's enclosing group is this group, so its own names are
        passed down as the group names.  The body is walked with the enclosing
        group names restored, since the body is not inside this group.
        """
        group_names = frozenset(name for name, _ in ir.bindings)
        opt_bindings: list[tuple[str, MenaiIRExpr]] = []
        new_scope: dict[str, MenaiIRLambda | None] = {}

        for name, value_plan in ir.bindings:
            opt_value = self._opt(value_plan, scope_stack, group_names)
            new_scope[name] = opt_value if isinstance(opt_value, MenaiIRLambda) else None

            opt_bindings.append((name, opt_value))

        child_stack = scope_stack + [new_scope]
        opt_body = self._opt(ir.body_plan, child_stack, enclosing_group_names)

        return MenaiIRLetrec(
            bindings=tuple(opt_bindings),
            body_plan=opt_body,
            in_tail_position=ir.in_tail_position,
        )

    def _opt_if(
        self,
        ir: MenaiIRIf,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRExpr:
        """Optimize the branches of an if-expression."""
        return MenaiIRIf(
            condition_plan=self._opt(ir.condition_plan, scope_stack, enclosing_group_names),
            then_plan=self._opt(ir.then_plan, scope_stack, enclosing_group_names),
            else_plan=self._opt(ir.else_plan, scope_stack, enclosing_group_names),
            in_tail_position=ir.in_tail_position,
        )

    def _opt_lambda(
        self,
        ir: MenaiIRLambda,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRLambda:
        """
        Walk a lambda body in a fresh scope (params shadow outer bindings).

        Each parameter is entered into the scope as a non-resolvable binding.
        A parameter is a runtime value, not a statically-known lambda, so a call
        whose function position is a parameter must not resolve to anything.
        Entering the name with a None value makes it shadow any outer binding of
        the same name while resolving to no target.

        The capture lists are recomputed from the optimised body.  Inlining a
        body that reads a captured name into this lambda makes that name free
        here, and the downstream closure conversion binds a lambda's names only
        from the capture lists.  A name the body reads but the lists omit would
        be unresolvable, so the lists are brought back in step with the body.

        enclosing_group_names holds the binding names of the $letrec group this
        lambda is a member of, if any.  A free name in that set is a sibling
        capture; any other free name is an outer capture.
        """
        param_scope: dict[str, MenaiIRLambda | None] = {name: None for name in ir.params}
        child_stack = scope_stack + [param_scope]
        body_plan = self._opt(ir.body_plan, child_stack, frozenset())
        sibling_free_vars, outer_free_vars = _recompute_captures(
            body_plan, ir.params, enclosing_group_names
        )

        return MenaiIRLambda(
            params=ir.params,
            body_plan=body_plan,
            sibling_free_vars=sibling_free_vars,
            sibling_free_var_plans=tuple(MenaiIRVariable(name=fv) for fv in sibling_free_vars),
            outer_free_vars=outer_free_vars,
            outer_free_var_plans=tuple(MenaiIRVariable(name=fv) for fv in outer_free_vars),
            param_count=ir.param_count,
            is_variadic=ir.is_variadic,
            binding_name=ir.binding_name,
            source_line=ir.source_line,
            source_file=ir.source_file,
        )

    def _opt_call(
        self,
        ir: MenaiIRCall,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRExpr:
        """Try to inline a call site; fall back to optimizing arguments."""
        target = None if ir.is_builtin else self._resolve_target(ir.func_plan, scope_stack)

        single_use = (
            isinstance(ir.func_plan, MenaiIRVariable)
            and ir.func_plan.name in self._single_use_names
            # Only waive the size budget when substituting the arguments cannot
            # duplicate work.  A parameter used more than once in the body becomes
            # one copy of its argument per use, so an argument that is not a plain
            # register read or constant would be recomputed at every use.  That is
            # the trade the size budget exists to refuse: bmp-decode and
            # zlib-decompress each paid roughly twenty thousand extra arithmetic
            # instructions per call site for it.
            and all(
                isinstance(arg, (MenaiIRVariable, MenaiIRConstant))
                for arg in ir.arg_plans
            )
        )

        if target is not None and self._is_inlineable(
            target, ir.func_plan, ir.arg_plans, allow_large=single_use
        ):
            inlined = self._inline(target, ir.arg_plans, ir.is_tail_call)
            self._inlined += 1
            return self._opt(inlined, scope_stack, enclosing_group_names)

        return MenaiIRCall(
            func_plan=self._opt(ir.func_plan, scope_stack, enclosing_group_names),
            arg_plans=tuple(self._opt(a, scope_stack, enclosing_group_names) for a in ir.arg_plans),
            is_tail_call=ir.is_tail_call,
            is_builtin=ir.is_builtin,
            builtin_name=ir.builtin_name,
        )

    def _opt_loop(
        self,
        ir: MenaiIRLoop,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
        enclosing_group_names: frozenset[str],
    ) -> MenaiIRExpr:
        """
        Walk a loop, optimising its init plans and body.

        The init plans are walked in the enclosing scope, because a loop param is
        not in scope in its own initial value.

        Every loop param is entered into the scope for the body, so that a call
        whose function position is a loop param never resolves to an outer
        binding of the same name: the param shadows it just as a lambda parameter
        does.  A param is a statically-known lambda only when it cannot change
        across iterations, which is what `_invariant_loop_params` decides; its
        entry is then the lambda its initial plan resolves to, and otherwise
        None.  A call to a lambda bound outside the loop still resolves normally.
        """
        opt_init = tuple(self._opt(init, scope_stack, enclosing_group_names) for init in ir.init_plans)
        invariant = _invariant_loop_params(ir)
        loop_scope: dict[str, MenaiIRLambda | None] = {
            name: _resolve_loop_param_target(
                self._resolve_target(init, scope_stack), ir.params
            ) if name in invariant else None
            for name, init in zip(ir.params, opt_init)
        }
        opt_body = self._opt(ir.body_plan, scope_stack + [loop_scope], enclosing_group_names)

        new_loop = MenaiIRLoop(
            params=ir.params,
            init_plans=opt_init,
            body_plan=opt_body,
            in_tail_position=ir.in_tail_position,
        )
        pruned, pruned_any = _prune_dead_loop_params(new_loop)
        if pruned_any:
            self._pruned += 1

        return pruned

    def _resolve_target(
        self,
        func_plan: MenaiIRExpr,
        scope_stack: list[dict[str, MenaiIRLambda | None]],
    ) -> MenaiIRLambda | None:
        """
        Resolve a call target to a MenaiIRLambda, or None if not resolvable.

        A direct lambda application — a call whose function position is itself a
        lambda, as in ((lambda (x) ...) arg) — resolves to that lambda.  The
        lambda is written at the call site, so inlining it there changes no
        scoping: its captures are resolved against the enclosing scope at that
        exact position and remain in scope after substitution.

        A variable resolves to the lambda bound to that name in the innermost
        scope that binds it.  A scope entry may be None, meaning the name is
        bound there but is not a statically-known lambda (a lambda parameter).
        Such a name shadows any outer binding of the same name and resolves to
        no target, so the search stops at the innermost binding.
        """
        if isinstance(func_plan, MenaiIRLambda):
            return func_plan

        if not isinstance(func_plan, MenaiIRVariable):
            return None

        for scope in reversed(scope_stack):
            if func_plan.name in scope:
                return scope[func_plan.name]

        return None

    def _is_inlineable(
        self,
        target: MenaiIRLambda,
        func_plan: MenaiIRExpr,
        arg_plans: tuple[MenaiIRExpr, ...],
        allow_large: bool = False,
    ) -> bool:
        """
        Check whether a lambda is eligible for inlining.

        `allow_large` waives the body-size budget.  The caller sets it only for a
        binding read once whose arguments are all register reads or constants, where
        inlining duplicates neither code nor work.
        """
        arg_count = len(arg_plans)

        # Cheap field checks first, so a candidate that fails one of them is
        # rejected without any tree walk.  Most candidates fail here.
        if target.is_variadic:
            min_arity = target.param_count - 1
            if arg_count < min_arity:
                return False

        else:
            if arg_count != target.param_count:
                return False

        # A lambda bound elsewhere is inlined at a call site that may be in a
        # different scope from where it was defined.  Its outer captures are
        # names the inlined body will still reference, so the enclosing function
        # must declare them as captures too; _recompute_captures adds any that are
        # missing.  A sibling capture cannot be repaired that way, because it
        # names a binding in the lambda's own $letrec group, which does not
        # exist at the call site; reject those.  A direct lambda application is
        # inlined at its own definition site, where every capture is already in
        # scope, so neither concern applies.
        #
        # This is also what refuses a self-recursive lambda, and the only thing
        # that does: such a lambda captures its own binding name as a sibling, so
        # inlining it would reintroduce the call the substitution just removed.
        # A separate recursion test would be dead — it would test exactly the
        # condition above.
        #
        # A lambda whose body is a MenaiIRLoop carries no self-call, so it is not
        # recursive by this test and is inlined like any other.  That is sound
        # (there is no call left to reintroduce) but it copies the loop into every
        # call site, so a pass that turns a function's recursion into a loop also
        # removes this guard's protection from it.
        if not isinstance(func_plan, MenaiIRLambda):
            if target.sibling_free_vars:
                return False

        # Expensive tree walks last, only for candidates that survived the
        # field checks above.
        try:
            node_count = _count_nodes(target.body_plan)

        except RecursionError:
            return False

        if node_count > MAX_INLINE_NODES and not allow_large:
            return False

        if _has_captures_of_params(target.body_plan, set(target.params)):
            return False

        # Substituting an argument into the body must not let a binding in the body
        # capture a variable that is free in the argument.  The check is positional:
        # it follows the same binder rules as the substitution, so a name bound
        # somewhere the argument is never placed is not a conflict.  See
        # _argument_is_captured.
        for param, arg_plan in zip(target.params, arg_plans):
            if _argument_is_captured(target.body_plan, param, _free_vars(arg_plan), set()):
                return False

        return True

    @staticmethod
    def _rest_plan(rest_args: tuple[MenaiIRExpr, ...]) -> MenaiIRExpr:
        """
        Return the plan binding a variadic rest parameter, or a literal empty list.

        A call that supplies no extra arguments packs an empty list, and the empty
        list literal is what lets a test on the rest parameter fold: `list-null?`
        applied to it is decided at compile time, so a body that branches on "were
        there extra arguments" loses the branch it cannot take.
        """
        if not rest_args:
            return MenaiIREmptyList()

        return MenaiIRBuildList(element_plans=rest_args)

    def _inline(
        self,
        target: MenaiIRLambda,
        arg_plans: tuple[MenaiIRExpr, ...],
        is_tail_call: bool,
    ) -> MenaiIRExpr:
        """
        Substitute the lambda body at the call site.

        Parameters are replaced with the corresponding argument expressions.
        MenaiIRReturn wrappers are handled: if the body is wrapped in Return
        and the call is a tail call, the wrapper is preserved; otherwise the
        inner value is used directly.

        A parameter that occurs more than once in the callee body and is bound
        to a non-trivial argument is bound to a fresh let variable first, and
        the parameter references are substituted with that variable.  This
        avoids duplicating the argument's computation once per occurrence.
        """
        param_map: dict[str, MenaiIRExpr] = {}
        captured_bindings: list[tuple[str, MenaiIRExpr]] = []

        if target.is_variadic:
            min_arity = target.param_count - 1
            for i in range(min_arity):
                param_map[target.params[i]] = self._bind_argument(
                    target.params[i], arg_plans[i], target.body_plan, captured_bindings
                )

            rest_args = arg_plans[min_arity:]
            param_map[target.params[min_arity]] = self._bind_argument(
                target.params[min_arity],
                self._rest_plan(rest_args),
                target.body_plan,
                captured_bindings,
            )

        else:
            for i, param in enumerate(target.params):
                if i < len(arg_plans):
                    param_map[param] = self._bind_argument(
                        param, arg_plans[i], target.body_plan, captured_bindings
                    )

        body = _substitute(target.body_plan, param_map, set())

        result: MenaiIRExpr
        if is_tail_call:
            # The call site is in tail position, so the body's own tail return
            # is exactly what the call site needs.  A body that does not end in
            # a return is wrapped so it returns.
            result = body if _ends_in_return(body) else MenaiIRReturn(value_plan=body)

        else:
            # The call site is not in tail position, so a return anywhere on the
            # body's expression spine would terminate the enclosing function
            # early.  Strip it and let the value flow on.
            result = _strip_tail_return(body)

        if captured_bindings:
            return MenaiIRLet(
                bindings=tuple(captured_bindings),
                body_plan=result,
                in_tail_position=is_tail_call,
            )

        return result

    def _bind_argument(
        self,
        param: str,
        arg_plan: MenaiIRExpr,
        body_plan: MenaiIRExpr,
        captured_bindings: list[tuple[str, MenaiIRExpr]],
    ) -> MenaiIRExpr:
        """
        Return the plan to substitute for *param*.

        A non-trivial argument is hoisted into a fresh let binding, and the
        returned plan is a reference to that binding, whenever substituting the
        expression itself would evaluate it a different number of times than the
        call site did: when the parameter occurs more than once in the callee
        body, and when it is read between a loop's entry and its back edge.
        Any other argument is returned unchanged.

        A lambda is returned unchanged too, whatever the position: it is a
        closure literal, so it cannot raise and costs a single allocation to
        re-create.  Binding it would also move it out of the position the
        inliner resolves a known lambda from.
        """
        if isinstance(arg_plan, (MenaiIRVariable, MenaiIRConstant, MenaiIREmptyList, MenaiIRLambda)):
            return arg_plan

        if (
            _count_param_uses(body_plan, param, set()) <= 1
            and not _param_read_inside_loop(body_plan, param, set())
        ):
            return arg_plan

        temp_name = self._gen_temp()
        captured_bindings.append((temp_name, arg_plan))
        return MenaiIRVariable(name=temp_name)


def _ends_in_return(ir: MenaiIRExpr) -> bool:
    """
    Return True when *ir* ends in a return along its expression spine.

    The spine is the chain of forms whose result is the result of a trailing
    sub-expression: a $let or $letrec ends wherever its body ends, a loop ends
    wherever its body ends, and an if ends in a return only when both arms do.
    The IR builder puts a return at the end of a lambda body, but it sits inside
    the forms that body is made of rather than at the top, so a check on the top
    node alone misses it.

    A tail call counts as a return: it terminates the enclosing function in the
    same way, and the CFG builder emits it as a tail-call terminator.
    """
    if isinstance(ir, MenaiIRReturn):
        return True

    if isinstance(ir, MenaiIRCall):
        return ir.is_tail_call

    if isinstance(ir, MenaiIRIf):
        return _ends_in_return(ir.then_plan) and _ends_in_return(ir.else_plan)

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        return _ends_in_return(ir.body_plan)

    if isinstance(ir, MenaiIRLoop):
        return _ends_in_return(ir.body_plan)

    return False


def _strip_tail_return(ir: MenaiIRExpr) -> MenaiIRExpr:
    """
    Make *ir* usable in a position that is not a tail position.

    A callee body is built as the body of a function, so its last expression is
    in tail position: the IR builder wraps it in a MenaiIRReturn, and a call
    there carries is_tail_call.  Both mean "return from the enclosing function".
    Substituting such a body into a call site that is not in tail position would
    therefore return from the *caller* early and discard the value the call site
    was computing.

    So the return is removed and the tail-call flag is cleared along the same
    spine.  The value then flows on as an ordinary expression result.  Unwrapping
    a return does not end the walk: the spine continues through the value, which
    may itself be a loop, a binding form, or an if whose arms return.

    The spine is rebuilt as it is walked, so a return nested inside binding
    forms, an if arm, or a loop body is handled in place.
    """
    if isinstance(ir, MenaiIRReturn):
        return _strip_tail_return(ir.value_plan)

    if isinstance(ir, MenaiIRCall):
        if not ir.is_tail_call:
            return ir

        return MenaiIRCall(
            func_plan=ir.func_plan,
            arg_plans=ir.arg_plans,
            is_tail_call=False,
            is_builtin=ir.is_builtin,
            builtin_name=ir.builtin_name,
        )

    if isinstance(ir, MenaiIRIf):
        return MenaiIRIf(
            condition_plan=ir.condition_plan,
            then_plan=_strip_tail_return(ir.then_plan),
            else_plan=_strip_tail_return(ir.else_plan),
            in_tail_position=False,
        )

    if isinstance(ir, MenaiIRLoop):
        return MenaiIRLoop(
            params=ir.params,
            init_plans=ir.init_plans,
            body_plan=_strip_tail_return(ir.body_plan),
            in_tail_position=False,
        )

    if isinstance(ir, MenaiIRLet):
        return MenaiIRLet(
            bindings=ir.bindings,
            body_plan=_strip_tail_return(ir.body_plan),
            in_tail_position=False,
        )

    if isinstance(ir, MenaiIRLetrec):
        return MenaiIRLetrec(
            bindings=ir.bindings,
            body_plan=_strip_tail_return(ir.body_plan),
            in_tail_position=False,
        )

    return ir


def _recompute_captures(
    body_plan: MenaiIRExpr,
    params: tuple[str, ...],
    enclosing_group_names: frozenset[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """
    Derive a lambda's capture lists from its body.

    Returns (sibling_free_vars, outer_free_vars).  A free name that is a binding
    of the lambda's own $letrec group is a sibling capture; every other free
    name is an outer capture.

    This is the same split the IR builder makes when it first builds the lambda.
    Recomputing it after the body has been rewritten is what keeps the capture
    lists in step with the body: inlining a body that reads a captured name
    makes that name free here, and the downstream closure conversion binds a
    lambda's names only from these lists.

    The result is sorted, so a lambda whose body is unchanged produces the same
    lists on every fixed-point iteration and the pass converges.
    """
    free = _free_vars(body_plan) - set(params)
    sibling_free_vars = tuple(sorted(free & enclosing_group_names))
    outer_free_vars = tuple(sorted(free - enclosing_group_names))
    return sibling_free_vars, outer_free_vars


def _passes_param(args: tuple[MenaiIRExpr, ...], index: int, param: str) -> bool:
    """Return True when *args* passes *param*'s own name in *param*'s position."""
    if index >= len(args):
        return False

    arg = args[index]

    return isinstance(arg, MenaiIRVariable) and arg.name == param


def _loop_back_edges(ir: MenaiIRExpr) -> list[tuple[MenaiIRExpr, ...]]:
    """
    Collect the argument plans of every back-edge belonging to the enclosing loop.

    A nested MenaiIRLoop owns its own back-edges, so the walk stops at its body and
    looks only at its init plans, which are evaluated in this loop's scope.  A nested
    lambda is a new function whose back-edges belong to a loop inside it, so the walk
    stops there entirely.  A Recur reached from outside those boundaries is this
    loop's.
    """
    if isinstance(ir, MenaiIRRecur):
        edges = [ir.arg_plans]
        for arg in ir.arg_plans:
            edges.extend(_loop_back_edges(arg))

        return edges

    if isinstance(ir, MenaiIRLoop):
        edges = []
        for init in ir.init_plans:
            edges.extend(_loop_back_edges(init))

        return edges

    if isinstance(ir, MenaiIRLambda):
        return []

    if isinstance(ir, (MenaiIRConstant, MenaiIRVariable, MenaiIRQuote, MenaiIREmptyList, MenaiIRBuildEnum)):
        return []

    if isinstance(ir, MenaiIRError):
        return _loop_back_edges(ir.message)

    if isinstance(ir, MenaiIRIf):
        return (_loop_back_edges(ir.condition_plan)
                + _loop_back_edges(ir.then_plan)
                + _loop_back_edges(ir.else_plan))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        edges = []
        for _, value in ir.bindings:
            edges.extend(_loop_back_edges(value))

        return edges + _loop_back_edges(ir.body_plan)

    if isinstance(ir, MenaiIRCall):
        edges = _loop_back_edges(ir.func_plan)
        for arg in ir.arg_plans:
            edges.extend(_loop_back_edges(arg))

        return edges

    if isinstance(ir, MenaiIRReturn):
        return _loop_back_edges(ir.value_plan)

    if isinstance(ir, (MenaiIRBuildList, MenaiIRBuildSet, MenaiIRBuildVector)):
        edges = []
        for element in ir.element_plans:
            edges.extend(_loop_back_edges(element))

        return edges

    if isinstance(ir, MenaiIRBuildDict):
        edges = []
        for key, value in ir.pair_plans:
            edges.extend(_loop_back_edges(key))
            edges.extend(_loop_back_edges(value))

        return edges

    if isinstance(ir, MenaiIRBuildStruct):
        edges = []
        for field in ir.field_plans:
            edges.extend(_loop_back_edges(field))

        return edges

    raise TypeError(f"_loop_back_edges: unhandled IR node type {type(ir).__name__}")


def _invariant_loop_params(ir: MenaiIRLoop) -> frozenset[str]:
    """
    Return the loop params that can be relied on to hold their initial value.

    A param is invariant when no back-edge of the loop rebinds it, so the value its
    init plan produces is the value it holds on every iteration.  That is what makes
    it safe to resolve a call through the param to the lambda the init plan names: a
    rebinding back-edge would let the call reach a different function from the one
    the init plan suggested.
    """
    back_edges = _loop_back_edges(ir.body_plan)
    return frozenset(
        param
        for index, param in enumerate(ir.params)
        if all(_passes_param(args, index, param) for args in back_edges)
    )


def _resolve_loop_param_target(
    target: MenaiIRLambda | None,
    loop_params: tuple[str, ...],
) -> MenaiIRLambda | None:
    """
    Return *target* when it can be inlined inside this loop, or None when it cannot.

    A lambda reached through a loop param is inlined at a call site in the loop
    body, which is a scope the lambda was not written in.  A name the lambda
    captures from outside the loop can be shadowed by a loop param of that name, and
    the inlined body would then resolve it to the loop's value instead of the
    caller's.  Nothing in the substitution can repair that, so such a lambda is not
    resolved here and the call is left alone.

    The lambda's own params are not captures, so they are not a collision however
    the loop happens to name its params.
    """
    if target is not None and not (_free_vars(target.body_plan) - set(target.params)) & set(loop_params):
        return target

    return None


def _init_cannot_raise(init: MenaiIRExpr) -> bool:
    """
    Return True when evaluating *init* cannot raise.

    Only the forms that carry no computation qualify.  A raise is observable and there
    are no handlers, so an init plan that can raise must be evaluated even when the
    param it seeds is never read; see ADR-0083.
    """
    return isinstance(init, (MenaiIRConstant, MenaiIRVariable, MenaiIRQuote, MenaiIREmptyList, MenaiIRLambda))


def _dead_loop_param_indices(ir: MenaiIRLoop) -> frozenset[int]:
    """
    Return the positions of the loop params whose value nothing can read.

    A param is dead when every mention of it in the body is a back-edge passing the
    param to itself, which leaves the value it was seeded with unread forever.  Such a
    param is what inlining a higher-order function leaves behind: the callback is
    substituted into the loop's init plan and every call through the param is then
    inlined, so the closure the init plan builds is never called.

    The init plan must also be a form that cannot raise, because dropping it would
    suppress a raise.

    The use count must be an upper bound, so it counts every variable node naming
    the param and resolves no shadowing.  A nested lambda that captures the param
    uses it through its capture list rather than by naming it in the enclosing
    scope, so a shadow-aware count such as _count_param_uses would miss the use and
    drop a param that is still read.
    """
    back_edges = _loop_back_edges(ir.body_plan)
    use_counts = _variable_use_counts(ir.body_plan)
    dead: set[int] = set()

    for index, (param, init) in enumerate(zip(ir.params, ir.init_plans)):
        if not _init_cannot_raise(init):
            continue

        self_passes = sum(1 for args in back_edges if _passes_param(args, index, param))
        if use_counts.get(param, 0) == self_passes:
            dead.add(index)

    return frozenset(dead)


def _drop_loop_param_args(ir: MenaiIRExpr, drop: frozenset[int]) -> MenaiIRExpr:
    """
    Remove the argument plans at *drop* from every back-edge of the enclosing loop.

    The walk has the same boundaries as _loop_back_edges: a nested MenaiIRLoop's body
    and a nested lambda's body are left alone, because the back-edges inside them
    belong to a different loop.
    """
    if isinstance(ir, MenaiIRRecur):
        arg_plans = tuple(
            _drop_loop_param_args(arg, drop)
            for index, arg in enumerate(ir.arg_plans)
            if index not in drop
        )
        return MenaiIRRecur(arg_plans=arg_plans, is_tail_call=ir.is_tail_call)

    if isinstance(ir, MenaiIRLambda):
        return ir

    if isinstance(ir, MenaiIRLoop):
        return MenaiIRLoop(
            params=ir.params,
            init_plans=tuple(_drop_loop_param_args(init, drop) for init in ir.init_plans),
            body_plan=ir.body_plan,
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, (MenaiIRConstant, MenaiIRVariable, MenaiIRQuote, MenaiIREmptyList, MenaiIRBuildEnum)):
        return ir

    if isinstance(ir, MenaiIRError):
        return MenaiIRError(message=_drop_loop_param_args(ir.message, drop))

    if isinstance(ir, MenaiIRIf):
        return MenaiIRIf(
            condition_plan=_drop_loop_param_args(ir.condition_plan, drop),
            then_plan=_drop_loop_param_args(ir.then_plan, drop),
            else_plan=_drop_loop_param_args(ir.else_plan, drop),
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, MenaiIRLet):
        return MenaiIRLet(
            bindings=tuple((name, _drop_loop_param_args(value, drop)) for name, value in ir.bindings),
            body_plan=_drop_loop_param_args(ir.body_plan, drop),
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, MenaiIRLetrec):
        return MenaiIRLetrec(
            bindings=tuple((name, _drop_loop_param_args(value, drop)) for name, value in ir.bindings),
            body_plan=_drop_loop_param_args(ir.body_plan, drop),
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, MenaiIRCall):
        return MenaiIRCall(
            func_plan=_drop_loop_param_args(ir.func_plan, drop),
            arg_plans=tuple(_drop_loop_param_args(arg, drop) for arg in ir.arg_plans),
            is_tail_call=ir.is_tail_call,
            is_builtin=ir.is_builtin,
            builtin_name=ir.builtin_name,
        )

    if isinstance(ir, MenaiIRReturn):
        return MenaiIRReturn(value_plan=_drop_loop_param_args(ir.value_plan, drop))

    if isinstance(ir, MenaiIRBuildList):
        return MenaiIRBuildList(element_plans=tuple(_drop_loop_param_args(e, drop) for e in ir.element_plans))

    if isinstance(ir, MenaiIRBuildSet):
        return MenaiIRBuildSet(element_plans=tuple(_drop_loop_param_args(e, drop) for e in ir.element_plans))

    if isinstance(ir, MenaiIRBuildVector):
        return MenaiIRBuildVector(element_plans=tuple(_drop_loop_param_args(e, drop) for e in ir.element_plans))

    if isinstance(ir, MenaiIRBuildDict):
        return MenaiIRBuildDict(
            pair_plans=tuple((_drop_loop_param_args(k, drop), _drop_loop_param_args(v, drop))
                             for k, v in ir.pair_plans),
        )

    if isinstance(ir, MenaiIRBuildStruct):
        return MenaiIRBuildStruct(
            struct_type=ir.struct_type,
            field_plans=tuple(_drop_loop_param_args(f, drop) for f in ir.field_plans),
        )

    raise TypeError(f"_drop_loop_param_args: unhandled IR node type {type(ir).__name__}")


def _prune_dead_loop_params(ir: MenaiIRLoop) -> tuple[MenaiIRLoop, bool]:
    """
    Remove the loop params that nothing can read, and report whether any went.

    A dropped param takes its init plan with it, and every back-edge loses the
    argument in that position, so the loop's arity shrinks consistently.
    """
    drop = _dead_loop_param_indices(ir)
    if not drop:
        return ir, False

    return MenaiIRLoop(
        params=tuple(param for index, param in enumerate(ir.params) if index not in drop),
        init_plans=tuple(init for index, init in enumerate(ir.init_plans) if index not in drop),
        body_plan=_drop_loop_param_args(ir.body_plan, drop),
        in_tail_position=ir.in_tail_position,
    ), True


def _argument_is_captured(
    ir: MenaiIRExpr,
    param: str,
    free_vars: set[str],
    shadowed: set[str],
) -> bool:
    """
    Return True if substituting into *param* would capture one of *free_vars*.

    A substitution replaces every reference to *param* in the body with the argument
    expression, and the argument must mean the same thing there as it does at the
    call site.  It stops doing so if a name it references is bound between the top
    of the body and the point of substitution, because that binder rebinds the
    reference to itself.

    The walk therefore mirrors _substitute's binder rules exactly and asks the
    question only where a substitution happens.  A name bound elsewhere in the body
    is irrelevant: the argument is never placed there.  Testing every binder in the
    body instead — a set union with no notion of position — rejects a callee whose
    own inner loop happens to name its accumulators the same as the caller's
    variables, which is a false positive on the most idiomatic shape there is.

    *shadowed* is the set of names bound by the binders on the path down to this
    node, mirroring _substitute.  A binding form's value plans are walked in the
    binder context _substitute uses for them: a $letrec value sees the group's own
    names, a $let value does not.
    """
    if isinstance(ir, MenaiIRVariable):
        # A reference to the parameter under a binder of the same name refers to
        # that binder, so the substitution leaves it alone and the argument is never
        # placed here.
        if ir.name != param or ir.name in shadowed:
            return False

        return bool(free_vars & shadowed)

    if isinstance(ir, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList, MenaiIRBuildEnum)):
        return False

    if isinstance(ir, MenaiIRError):
        return _argument_is_captured(ir.message, param, free_vars, shadowed)

    if isinstance(ir, MenaiIRIf):
        return (_argument_is_captured(ir.condition_plan, param, free_vars, shadowed)
                or _argument_is_captured(ir.then_plan, param, free_vars, shadowed)
                or _argument_is_captured(ir.else_plan, param, free_vars, shadowed))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        binding_names = {name for name, _ in ir.bindings}
        value_shadowed = shadowed | binding_names if isinstance(ir, MenaiIRLetrec) else shadowed

        if any(_argument_is_captured(value, param, free_vars, value_shadowed)
               for _, value in ir.bindings):
            return True

        return _argument_is_captured(ir.body_plan, param, free_vars, shadowed | binding_names)

    if isinstance(ir, MenaiIRLambda):
        inner = shadowed | set(ir.params) | set(ir.sibling_free_vars) | set(ir.outer_free_vars)
        return _argument_is_captured(ir.body_plan, param, free_vars, inner)

    if isinstance(ir, MenaiIRCall):
        return any(_argument_is_captured(plan, param, free_vars, shadowed)
                   for plan in (ir.func_plan, *ir.arg_plans))

    if isinstance(ir, MenaiIRReturn):
        return _argument_is_captured(ir.value_plan, param, free_vars, shadowed)

    if isinstance(ir, (MenaiIRBuildList, MenaiIRBuildSet, MenaiIRBuildVector)):
        return any(_argument_is_captured(element, param, free_vars, shadowed)
                   for element in ir.element_plans)

    if isinstance(ir, MenaiIRBuildDict):
        return any(_argument_is_captured(key, param, free_vars, shadowed)
                   or _argument_is_captured(value, param, free_vars, shadowed)
                   for key, value in ir.pair_plans)

    if isinstance(ir, MenaiIRBuildStruct):
        return any(_argument_is_captured(field, param, free_vars, shadowed)
                   for field in ir.field_plans)

    if isinstance(ir, MenaiIRLoop):
        if any(_argument_is_captured(init, param, free_vars, shadowed) for init in ir.init_plans):
            return True

        return _argument_is_captured(ir.body_plan, param, free_vars, shadowed | set(ir.params))

    if isinstance(ir, MenaiIRRecur):
        return any(_argument_is_captured(arg, param, free_vars, shadowed) for arg in ir.arg_plans)

    raise TypeError(f"_argument_is_captured: unhandled IR node type {type(ir).__name__}")


def _free_vars(ir: MenaiIRExpr) -> set[str]:
    """
    Collect the names an expression references that it does not itself bind.

    A nested lambda contributes its outer_free_vars: those names must be in
    scope wherever the lambda is built.  Names in its sibling_free_vars refer
    to its own $letrec group, which travels with the lambda, so they are not
    free here.
    """
    if isinstance(ir, MenaiIRVariable):
        return {ir.name}

    if isinstance(ir, MenaiIRLambda):
        # A lambda's captures are exactly its outer_free_vars.  Names in
        # sibling_free_vars refer to its own $letrec group, which travels with
        # the lambda when it is substituted, so they are not free here.
        return set(ir.outer_free_vars)

    if isinstance(ir, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList, MenaiIRBuildEnum)):
        return set()

    if isinstance(ir, MenaiIRError):
        return _free_vars(ir.message)

    if isinstance(ir, MenaiIRIf):
        return _free_vars(ir.condition_plan) | _free_vars(ir.then_plan) | _free_vars(ir.else_plan)

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        bound = {name for name, _ in ir.bindings}
        free: set[str] = set()

        for _, value in ir.bindings:
            free |= _free_vars(value)

        return (free | _free_vars(ir.body_plan)) - bound

    if isinstance(ir, MenaiIRCall):
        # A builtin call's function position is a MenaiIRVariable naming an
        # opcode (e.g. '$integer+'), not a binding.  It is not a free variable
        # and must not be recorded as a capture.
        if ir.is_builtin:
            free = set()

        else:
            free = _free_vars(ir.func_plan)

        for arg in ir.arg_plans:
            free |= _free_vars(arg)

        return free

    if isinstance(ir, MenaiIRReturn):
        return _free_vars(ir.value_plan)

    if isinstance(ir, MenaiIRBuildList):
        free = set()

        for element in ir.element_plans:
            free |= _free_vars(element)

        return free

    if isinstance(ir, MenaiIRBuildDict):
        free = set()

        for key, value in ir.pair_plans:
            free |= _free_vars(key)
            free |= _free_vars(value)

        return free

    if isinstance(ir, MenaiIRBuildSet):
        free = set()

        for element in ir.element_plans:
            free |= _free_vars(element)

        return free

    if isinstance(ir, MenaiIRBuildVector):
        free = set()

        for element in ir.element_plans:
            free |= _free_vars(element)

        return free

    if isinstance(ir, MenaiIRBuildStruct):
        free = set()

        for field in ir.field_plans:
            free |= _free_vars(field)

        return free

    if isinstance(ir, MenaiIRLoop):
        free = set()

        for init in ir.init_plans:
            free |= _free_vars(init)

        return (free | _free_vars(ir.body_plan)) - set(ir.params)

    if isinstance(ir, MenaiIRRecur):
        free = set()

        for arg in ir.arg_plans:
            free |= _free_vars(arg)

        return free

    return set()


def _has_captures_of_params(ir: MenaiIRExpr, params: set[str]) -> bool:
    """
    Check whether the IR tree contains a lambda whose outer_free_vars
    overlap with the inlined function's parameter names.

    When a function is inlined, its parameters are substituted with argument
    expressions.  If a nested lambda captures one of those parameters via
    outer_free_vars, the capture becomes stale after substitution — the lambda
    still lists the parameter name as a capture, but the variable no longer
    exists in the enclosing scope.

    A lambda that captures only sibling names (from its own $letrec group) or
    other non-parameter bindings is safe — those bindings travel with the
    inlined body unchanged.
    """
    if isinstance(ir, MenaiIRLambda):
        if set(ir.outer_free_vars) & params:
            return True

        return _has_captures_of_params(ir.body_plan, params)

    if isinstance(ir, (MenaiIRConstant, MenaiIRVariable, MenaiIRQuote, MenaiIREmptyList)):
        return False

    if isinstance(ir, MenaiIRError):
        return _has_captures_of_params(ir.message, params)

    if isinstance(ir, MenaiIRIf):
        return (_has_captures_of_params(ir.condition_plan, params)
                or _has_captures_of_params(ir.then_plan, params)
                or _has_captures_of_params(ir.else_plan, params))

    if isinstance(ir, (MenaiIRLet, MenaiIRLetrec)):
        return (any(_has_captures_of_params(v, params) for _, v in ir.bindings)
                or _has_captures_of_params(ir.body_plan, params))

    if isinstance(ir, MenaiIRCall):
        return _has_captures_of_params(ir.func_plan, params) or any(_has_captures_of_params(a, params) for a in ir.arg_plans)

    if isinstance(ir, MenaiIRReturn):
        return _has_captures_of_params(ir.value_plan, params)

    if isinstance(ir, MenaiIRBuildList):
        return any(_has_captures_of_params(e, params) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildDict):
        return any(_has_captures_of_params(k, params) or _has_captures_of_params(v, params) for k, v in ir.pair_plans)

    if isinstance(ir, MenaiIRBuildSet):
        return any(_has_captures_of_params(e, params) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildVector):
        return any(_has_captures_of_params(e, params) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildStruct):
        return any(_has_captures_of_params(f, params) for f in ir.field_plans)

    if isinstance(ir, MenaiIRBuildEnum):
        return False

    if isinstance(ir, MenaiIRLoop):
        return (any(_has_captures_of_params(init, params) for init in ir.init_plans)
                or _has_captures_of_params(ir.body_plan, params))

    if isinstance(ir, MenaiIRRecur):
        return any(_has_captures_of_params(a, params) for a in ir.arg_plans)

    return False


def _count_param_uses(ir: MenaiIRExpr, param: str, shadowed: set[str]) -> int:
    """
    Count how many times *param* is referenced in *ir*.

    Mirrors the shadowing rules of _substitute exactly, so the count matches
    the number of occurrences that substitution would replace.  A reference is
    counted only when it is not shadowed by an inner binding-form/lambda binder.

    Nested lambda capture plans (sibling_free_var_plans / outer_free_var_plans)
    are evaluated in the enclosing scope but are not substituted into, so they
    are not counted here either.
    """
    if isinstance(ir, MenaiIRVariable):
        return 1 if ir.name == param and ir.name not in shadowed else 0

    if isinstance(ir, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList)):
        return 0

    if isinstance(ir, MenaiIRError):
        return _count_param_uses(ir.message, param, shadowed)

    if isinstance(ir, MenaiIRIf):
        return (_count_param_uses(ir.condition_plan, param, shadowed)
                + _count_param_uses(ir.then_plan, param, shadowed)
                + _count_param_uses(ir.else_plan, param, shadowed))

    if isinstance(ir, MenaiIRLet):
        binding_names = {name for name, _ in ir.bindings}
        return (sum(_count_param_uses(v, param, shadowed) for _, v in ir.bindings)
                + _count_param_uses(ir.body_plan, param, shadowed | binding_names))

    if isinstance(ir, MenaiIRLetrec):
        binding_names = {name for name, _ in ir.bindings}
        inner = shadowed | binding_names
        return (sum(_count_param_uses(v, param, inner) for _, v in ir.bindings)
                + _count_param_uses(ir.body_plan, param, inner))

    if isinstance(ir, MenaiIRLambda):
        inner = shadowed | set(ir.params) | set(ir.sibling_free_vars) | set(ir.outer_free_vars)
        return _count_param_uses(ir.body_plan, param, inner)

    if isinstance(ir, MenaiIRCall):
        return (_count_param_uses(ir.func_plan, param, shadowed)
                + sum(_count_param_uses(a, param, shadowed) for a in ir.arg_plans))

    if isinstance(ir, MenaiIRReturn):
        return _count_param_uses(ir.value_plan, param, shadowed)

    if isinstance(ir, MenaiIRBuildList):
        return sum(_count_param_uses(e, param, shadowed) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildDict):
        return sum(_count_param_uses(k, param, shadowed) + _count_param_uses(v, param, shadowed)
                   for k, v in ir.pair_plans)

    if isinstance(ir, MenaiIRBuildSet):
        return sum(_count_param_uses(e, param, shadowed) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildVector):
        return sum(_count_param_uses(e, param, shadowed) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildStruct):
        return sum(_count_param_uses(f, param, shadowed) for f in ir.field_plans)

    if isinstance(ir, MenaiIRBuildEnum):
        return 0

    if isinstance(ir, MenaiIRLoop):
        inner = shadowed | set(ir.params)
        return (sum(_count_param_uses(init, param, shadowed) for init in ir.init_plans)
                + _count_param_uses(ir.body_plan, param, inner))

    if isinstance(ir, MenaiIRRecur):
        return sum(_count_param_uses(a, param, shadowed) for a in ir.arg_plans)

    raise TypeError(f"_count_param_uses: unhandled IR node type {type(ir).__name__}")


def _param_read_inside_loop(
    ir: MenaiIRExpr,
    param: str,
    shadowed: set[str],
    inside_loop: bool = False,
) -> bool:
    """
    Return True when *param* is read between a loop's entry and its back edge.

    Such a read decides where an argument substituted for *param* is evaluated.
    A loop's init plans are evaluated once, before the loop is entered, so a
    read there is equivalent to a read at the call site.  Its body plan is
    evaluated once per iteration, and its recur arguments on the way back to the
    entry, so an argument placed in either is computed a different number of
    times than the call site computed it — and not at all when the loop body is
    skipped, which matters for an argument that can raise.

    Shadowing follows _count_param_uses exactly, so this test agrees with the
    occurrence count about which references substitution would replace.  A
    nested lambda keeps the enclosing loop in effect: a closure built inside a
    loop captures its argument there, so the capture is evaluated once per
    iteration.
    """
    if isinstance(ir, MenaiIRVariable):
        return inside_loop and ir.name == param and ir.name not in shadowed

    if isinstance(ir, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList)):
        return False

    if isinstance(ir, MenaiIRError):
        return _param_read_inside_loop(ir.message, param, shadowed, inside_loop)

    if isinstance(ir, MenaiIRIf):
        return (
            _param_read_inside_loop(ir.condition_plan, param, shadowed, inside_loop)
            or _param_read_inside_loop(ir.then_plan, param, shadowed, inside_loop)
            or _param_read_inside_loop(ir.else_plan, param, shadowed, inside_loop)
        )

    if isinstance(ir, MenaiIRLet):
        binding_names = {name for name, _ in ir.bindings}
        return (
            any(
                _param_read_inside_loop(v, param, shadowed, inside_loop)
                for _, v in ir.bindings
            )
            or _param_read_inside_loop(
                ir.body_plan, param, shadowed | binding_names, inside_loop,
            )
        )

    if isinstance(ir, MenaiIRLetrec):
        binding_names = {name for name, _ in ir.bindings}
        inner = shadowed | binding_names
        return (
            any(_param_read_inside_loop(v, param, inner, inside_loop) for _, v in ir.bindings)
            or _param_read_inside_loop(ir.body_plan, param, inner, inside_loop)
        )

    if isinstance(ir, MenaiIRLambda):
        inner = shadowed | set(ir.params) | set(ir.sibling_free_vars) | set(ir.outer_free_vars)
        return _param_read_inside_loop(ir.body_plan, param, inner, inside_loop)

    if isinstance(ir, MenaiIRCall):
        return (
            _param_read_inside_loop(ir.func_plan, param, shadowed, inside_loop)
            or any(
                _param_read_inside_loop(a, param, shadowed, inside_loop)
                for a in ir.arg_plans
            )
        )

    if isinstance(ir, MenaiIRReturn):
        return _param_read_inside_loop(ir.value_plan, param, shadowed, inside_loop)

    if isinstance(ir, (MenaiIRBuildList, MenaiIRBuildSet, MenaiIRBuildVector)):
        return any(
            _param_read_inside_loop(e, param, shadowed, inside_loop)
            for e in ir.element_plans
        )

    if isinstance(ir, MenaiIRBuildDict):
        return any(
            _param_read_inside_loop(k, param, shadowed, inside_loop)
            or _param_read_inside_loop(v, param, shadowed, inside_loop)
            for k, v in ir.pair_plans
        )

    if isinstance(ir, MenaiIRBuildStruct):
        return any(
            _param_read_inside_loop(f, param, shadowed, inside_loop)
            for f in ir.field_plans
        )

    if isinstance(ir, MenaiIRBuildEnum):
        return False

    if isinstance(ir, MenaiIRLoop):
        inner = shadowed | set(ir.params)
        return (
            any(_param_read_inside_loop(init, param, shadowed) for init in ir.init_plans)
            or _param_read_inside_loop(ir.body_plan, param, inner, True)
        )

    if isinstance(ir, MenaiIRRecur):
        return any(
            _param_read_inside_loop(a, param, shadowed, inside_loop)
            for a in ir.arg_plans
        )

    raise TypeError(
        f"_param_read_inside_loop: unhandled IR node type {type(ir).__name__}"
    )


def _count_nodes(ir: MenaiIRExpr) -> int:
    """Count the number of IR nodes in a tree."""
    if isinstance(ir, MenaiIRConstant):
        return 1

    if isinstance(ir, MenaiIRVariable):
        return 1

    if isinstance(ir, MenaiIRQuote):
        return 1

    if isinstance(ir, MenaiIREmptyList):
        return 1

    if isinstance(ir, MenaiIRError):
        return 1 + _count_nodes(ir.message)

    if isinstance(ir, MenaiIRIf):
        return 1 + _count_nodes(ir.condition_plan) + _count_nodes(ir.then_plan) + _count_nodes(ir.else_plan)

    if isinstance(ir, MenaiIRLet):
        return 1 + sum(_count_nodes(v) for _, v in ir.bindings) + _count_nodes(ir.body_plan)

    if isinstance(ir, MenaiIRLetrec):
        return 1 + sum(_count_nodes(v) for _, v in ir.bindings) + _count_nodes(ir.body_plan)

    if isinstance(ir, MenaiIRLambda):
        return 1 + _count_nodes(ir.body_plan)

    if isinstance(ir, MenaiIRCall):
        return 1 + _count_nodes(ir.func_plan) + sum(_count_nodes(a) for a in ir.arg_plans)

    if isinstance(ir, MenaiIRReturn):
        return 1 + _count_nodes(ir.value_plan)

    if isinstance(ir, MenaiIRBuildList):
        return 1 + sum(_count_nodes(e) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildDict):
        return 1 + sum(_count_nodes(k) + _count_nodes(v) for k, v in ir.pair_plans)

    if isinstance(ir, MenaiIRBuildSet):
        return 1 + sum(_count_nodes(e) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildVector):
        return 1 + sum(_count_nodes(e) for e in ir.element_plans)

    if isinstance(ir, MenaiIRBuildStruct):
        return 1 + sum(_count_nodes(f) for f in ir.field_plans)

    if isinstance(ir, MenaiIRBuildEnum):
        return 1

    if isinstance(ir, MenaiIRLoop):
        return (1 + sum(_count_nodes(init) for init in ir.init_plans)
                + _count_nodes(ir.body_plan))

    if isinstance(ir, MenaiIRRecur):
        return 1 + sum(_count_nodes(a) for a in ir.arg_plans)

    raise TypeError(f"_count_nodes: unhandled IR node type {type(ir).__name__}")


def _substitute(
    ir: MenaiIRExpr,
    param_map: dict[str, MenaiIRExpr],
    shadowed: set[str],
) -> MenaiIRExpr:
    """
    Substitute parameter references with argument expressions.

    shadowed tracks names that are bound by an inner binding form or lambda and
    should not be substituted.
    """
    if isinstance(ir, MenaiIRVariable):
        if ir.name in param_map and ir.name not in shadowed:
            return param_map[ir.name]

        return ir

    if isinstance(ir, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList)):
        return ir

    if isinstance(ir, MenaiIRError):
        return MenaiIRError(message=_substitute(ir.message, param_map, shadowed))

    if isinstance(ir, MenaiIRIf):
        return MenaiIRIf(
            condition_plan=_substitute(ir.condition_plan, param_map, shadowed),
            then_plan=_substitute(ir.then_plan, param_map, shadowed),
            else_plan=_substitute(ir.else_plan, param_map, shadowed),
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, MenaiIRLet):
        return _substitute_let(ir, param_map, shadowed, is_letrec=False)

    if isinstance(ir, MenaiIRLetrec):
        return _substitute_let(ir, param_map, shadowed, is_letrec=True)

    if isinstance(ir, MenaiIRLambda):
        new_shadowed = shadowed | set(ir.params) | set(ir.sibling_free_vars) | set(ir.outer_free_vars)
        return MenaiIRLambda(
            params=ir.params,
            body_plan=_substitute(ir.body_plan, param_map, new_shadowed),
            sibling_free_vars=ir.sibling_free_vars,
            sibling_free_var_plans=ir.sibling_free_var_plans,
            outer_free_vars=ir.outer_free_vars,
            outer_free_var_plans=ir.outer_free_var_plans,
            param_count=ir.param_count,
            is_variadic=ir.is_variadic,
            binding_name=ir.binding_name,
            source_line=ir.source_line,
            source_file=ir.source_file,
        )

    if isinstance(ir, MenaiIRCall):
        return MenaiIRCall(
            func_plan=_substitute(ir.func_plan, param_map, shadowed),
            arg_plans=tuple(_substitute(a, param_map, shadowed) for a in ir.arg_plans),
            is_tail_call=ir.is_tail_call,
            is_builtin=ir.is_builtin,
            builtin_name=ir.builtin_name,
        )

    if isinstance(ir, MenaiIRReturn):
        return MenaiIRReturn(
            value_plan=_substitute(ir.value_plan, param_map, shadowed),
        )

    if isinstance(ir, MenaiIRBuildList):
        return MenaiIRBuildList(
            element_plans=tuple(_substitute(e, param_map, shadowed) for e in ir.element_plans),
        )

    if isinstance(ir, MenaiIRBuildDict):
        return MenaiIRBuildDict(
            pair_plans=tuple((_substitute(k, param_map, shadowed), _substitute(v, param_map, shadowed))
                             for k, v in ir.pair_plans),
        )

    if isinstance(ir, MenaiIRBuildSet):
        return MenaiIRBuildSet(
            element_plans=tuple(_substitute(e, param_map, shadowed) for e in ir.element_plans),
        )

    if isinstance(ir, MenaiIRBuildVector):
        return MenaiIRBuildVector(
            element_plans=tuple(_substitute(e, param_map, shadowed) for e in ir.element_plans),
        )

    if isinstance(ir, MenaiIRBuildStruct):
        return MenaiIRBuildStruct(
            struct_type=ir.struct_type,
            field_plans=tuple(_substitute(f, param_map, shadowed) for f in ir.field_plans),
        )

    if isinstance(ir, MenaiIRBuildEnum):
        return ir

    if isinstance(ir, MenaiIRLoop):
        return MenaiIRLoop(
            params=ir.params,
            init_plans=tuple(_substitute(init, param_map, shadowed) for init in ir.init_plans),
            body_plan=_substitute(ir.body_plan, param_map, shadowed | set(ir.params)),
            in_tail_position=ir.in_tail_position,
        )

    if isinstance(ir, MenaiIRRecur):
        return MenaiIRRecur(
            arg_plans=tuple(_substitute(a, param_map, shadowed) for a in ir.arg_plans),
            is_tail_call=ir.is_tail_call,
        )

    raise TypeError(f"_substitute: unhandled IR node type {type(ir).__name__}")


def _substitute_let(
    ir: MenaiIRLet | MenaiIRLetrec,
    param_map: dict[str, MenaiIRExpr],
    shadowed: set[str],
    is_letrec: bool,
) -> MenaiIRExpr:
    """Substitute inside a binding form, adding binding names to the shadowed set for the body."""
    binding_names = {name for name, _ in ir.bindings}

    values_shadowed = shadowed | binding_names if is_letrec else shadowed
    opt_bindings = tuple(
        (name, _substitute(value, param_map, values_shadowed))
        for name, value in ir.bindings
    )

    if is_letrec:
        opt_body = _substitute(ir.body_plan, param_map, shadowed | binding_names)
        return MenaiIRLetrec(
            bindings=opt_bindings,
            body_plan=opt_body,
            in_tail_position=ir.in_tail_position,
        )

    opt_body = _substitute(ir.body_plan, param_map, shadowed | binding_names)
    return MenaiIRLet(
        bindings=opt_bindings,
        body_plan=opt_body,
        in_tail_position=ir.in_tail_position,
    )


def _variable_use_counts(ir: MenaiIRExpr) -> dict[str, int]:
    """
    Count how many times each name is referenced by a variable node in `ir`.

    Every variable node counts, including those inside nested lambdas and body
    bindings, and no shadowing is resolved, so the count is an upper bound on how
    often a binding is read.  Overcounting only makes the caller more
    conservative: a name whose count is one is genuinely referenced once.

    The leaf cases below are a claim about each node's fields, not about its
    name: `MenaiIRQuote` and `MenaiIRBuildEnum` carry no sub-plans (an enum is a
    bare tag), which is what makes them leaves.  Adding a payload to an enum, or
    a plan to a quote, means walking it here — and in `_count_nodes`, which has
    the same leaf set.  A leaf that silently hides a variable undercounts, and
    this count decides whether a large body may be inlined.
    """
    counts: dict[str, int] = {}

    def walk(node: MenaiIRExpr) -> None:
        if isinstance(node, MenaiIRVariable):
            counts[node.name] = counts.get(node.name, 0) + 1
            return

        if isinstance(node, (MenaiIRConstant, MenaiIRQuote, MenaiIREmptyList, MenaiIRBuildEnum)):
            return

        if isinstance(node, MenaiIRError):
            walk(node.message)
            return

        if isinstance(node, MenaiIRIf):
            walk(node.condition_plan)
            walk(node.then_plan)
            walk(node.else_plan)
            return

        if isinstance(node, (MenaiIRLet, MenaiIRLetrec)):
            for _, value in node.bindings:
                walk(value)

            walk(node.body_plan)
            return

        if isinstance(node, MenaiIRLambda):
            walk(node.body_plan)
            return

        if isinstance(node, MenaiIRCall):
            walk(node.func_plan)
            for arg in node.arg_plans:
                walk(arg)

            return

        if isinstance(node, MenaiIRReturn):
            walk(node.value_plan)
            return

        if isinstance(node, (MenaiIRBuildList, MenaiIRBuildVector, MenaiIRBuildSet)):
            for element in node.element_plans:
                walk(element)

            return

        if isinstance(node, MenaiIRBuildDict):
            for key, value in node.pair_plans:
                walk(key)
                walk(value)

            return

        if isinstance(node, MenaiIRBuildStruct):
            for field in node.field_plans:
                walk(field)

            return

        if isinstance(node, MenaiIRLoop):
            for init in node.init_plans:
                walk(init)

            walk(node.body_plan)
            return

        if isinstance(node, MenaiIRRecur):
            for arg in node.arg_plans:
                walk(arg)

            return

        raise TypeError(f"MenaiIRInliner: unhandled IR node type {type(node).__name__}")

    walk(ir)
    return counts
