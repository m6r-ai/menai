"""
CFG pass: interprocedural flow-based type analysis.

This pass proves types across function boundaries and uses the proven struct
type identities to resolve symbol-based struct field access into constant-index
access.  It is a whole-program pass: it needs the call graph, not a single
function.

Analysis
--------
The pass computes a TypeFact (see menai_cfg_type_fact) for every SSA value in
every function reachable from the root.  Within a function the facts are
derived from constants, builtin result signatures, struct constructors, phi
joins, struct-is-instance? branch refinement, and the values captured by free
variables.  Parameters start from an assumption about their type; a free
variable's fact is the fact of the parent value that fills its capture slot,
so a proven type flows into a nested function through a capture.

Across functions the pass propagates the fact of each call argument into the
corresponding parameter of the callee.  Because a caller's argument facts
depend on the caller's parameter facts, which depend on the callers of the
caller, this is iterated to a fixed point.  The fact lattice is finite and the
join is monotone, bounds included, so the fixed point is reached.  A step budget
keeps a fact that is nonetheless not settling from consuming the compilation: it
widens the functions that are still changing, and those they recurse with, and
leaves every other function at the facts it proved (see
`_MAX_ANALYSIS_STEPS_PER_FUNCTION`).

Call sites within a recursion cycle are handled specially.  A call inside a
cycle has its arguments computed from the very parameters the call would be
used to infer, so its argument facts describe a later iteration, not the first
invocation.  The pass therefore tracks, per parameter, the join over call sites
outside the function's recursion component (the external facts), the join over
call sites inside it (the internal facts), and whether any external call site
exists for the parameter at all.

A parameter with an external call site takes the join of its external and
internal facts.  A parameter whose only external call site passes an unknown
value is unconstrained and takes ANY, so that it degrades any parameter it is
passed to rather than being dropped by the join.  A parameter with no external
call site takes its internal facts when the recursion component is externally
grounded (it contains a function with an external call site, through which every
function in it is reachable); otherwise it stays at BOTTOM and its runtime guards
are retained.  A direct self-recursive tail call is a MenaiCFGSelfLoopTerm; a
call between mutually-recursive functions is an ordinary call.  Both are internal
when caller and callee share a strongly-connected component of the call graph.
Return facts are still propagated through cycles: a function's return value
genuinely is the join over every return path, recursive ones included.

Callee resolution
-----------------
A call's callee is an SSA value, not a function reference.  The pass resolves
it by tracking which function each SSA value denotes: the result of a
MenaiCFGMakeClosureInstr denotes that instruction's function, and a phi whose
incoming values all denote the same function denotes that function.  Every
free variable denotes whatever its capture denotes in the enclosing function,
and a value fetched from a container denotes every function the container
denotes.

A parameter denotes the union of the functions passed into that parameter
position at any call site.  This is a may-set, iterated to a fixed point
together with the rest of the resolution, so a call through a function-valued
parameter resolves to the functions that actually reach it.  A parameter that
may also receive a function the analysis cannot name (an argument whose
callee-set is empty, or a parameter of a function that escapes) is flagged
unknown, and a call through it returns ANY rather than only the known subset.
This is what lets a higher-order function's call result carry a proven type
when every function that reaches it returns that type.

A direct self-recursive tail call is a call site for this purpose too: it hands
its arguments to the same function's parameters, so a closure passed only that
way still reaches them.  Omitting it would leave the parameter's known set a
strict subset of the functions that really arrive, with no unknown flag to say
so, and a call through it would be reported with a type it does not have.

The unknown flag follows an argument into the callee's parameter, and so on
through every function that parameter is passed to; within a function it
propagates through phis, containers, free variables and call results exactly as
the known set does.  A parameter flag and the value-level flag of the argument
that sets it are mutually dependent, so the two are iterated to a joint fixed
point before any fact is computed.

Determinism
-----------
The facts are a pure function of the program.  That is a requirement, not a
nicety: a fact decides whether a guard is emitted, so a result that depended on
anything but the source would make the emitted bytecode depend on the run
(ADR-0080).

The worklist therefore runs in an order the program itself defines.  Functions
are identified internally by `id()`, which is what makes a set of them an
unordered collection whose iteration order is a property of the allocator, so
every place that turns a set of function ids into a schedule orders it by the
function's position in `collect_functions` instead (`_in_program_order`).  This
matters most when the step budget runs out: which functions are still changing
at that moment — and so which ones the valve widens — is a property of the
order they were visited in, so an order derived from addresses would make the
truncated analysis settle on a different set of facts in every process.

Rewriting
---------
After the fixed point, for every function the pass rewrites struct field access
where the receiver's struct type identity is proven and the field argument is a
constant symbol:

    (struct-get p 'x)   ->  struct_get_indexed p, <index>
    (struct-with p 'x v) ->  struct_with_indexed p, <index>, v

The index is resolved from the MenaiStructType's field order.  A struct-get
whose receiver's type is not proven, or whose field argument is not a constant
symbol, is left unchanged and continues to use the runtime hash lookup.  The
rewrite is a pure optimisation: it never changes observable behaviour.

The receiver's type is read from the block-local facts, which include the
refinement applied on a struct-is-instance? true edge, merged over the global
per-value facts.  A receiver whose type is proven only by such a refinement has
no definition-site fact, so reading the global facts alone would miss it.

The pass mutates the CFG in place and returns the same root function.
"""

from collections import deque
from collections.abc import Iterable
from dataclasses import replace

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGApplyInstr,
    MenaiCFGBranchTerm,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGConstInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGFunction,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGParamInstr,
    MenaiCFGPatchClosureInstr,
    MenaiCFGPhiInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGRaiseTerm,
    MenaiCFGReturnTerm,
    MenaiCFGSelfLoopTerm,
    MenaiCFGSwitchIntegerTerm,
    MenaiCFGSwitchEnumTerm,
    MenaiCFGTailApplyTerm,
    MenaiCFGTailCallTerm,
    MenaiCFGValue,
    predecessors_by_block,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGWholeProgramPass,
    collect_functions,
)
from menai.cfg.menai_cfg_type_fact import (
    ANY,
    BOTTOM,
    ContainerFact,
    TypeFact,
    fact_for_value,
    fact_key,
    join,
    join_container,
    limit_fact_depth,
)
from menai.cfg.menai_cfg_struct_field_fact import (
    ANY_FIELDS,
    StructFieldFacts,
    join_fields,
)
from menai.bytecode.menai_type_signatures import BUILTIN_TYPE_SIGNATURES
from menai.menai_value import (
    MenaiBoolean,
    MenaiEnumType,
    MenaiInteger,
    MenaiStructType,
    MenaiSymbol,
    MenaiValue,
)

# Builtins whose result is a struct of the same type as their first argument.
_STRUCT_PRESERVING_OPS = {'struct-with'}

# A safety valve for a fact that keeps growing instead of settling.  The
# worklist normally converges; a fact that is not monotone in some quantity can
# still change on every visit.  On exhaustion the functions that are still
# changing, and the functions they recurse with, are saturated to ANY, which is
# conservative: the analysis reports nothing as proven for those and guard
# insertion emits every check there.  Saturation is absorbing, so the rest of
# the program settles as it would have without the valve and keeps the facts it
# proved: one non-convergent function costs itself and no more.
#
# The budget is a number of visits per function rather than a flat count,
# because what the valve is looking for is a function that will not settle, and
# how many visits a program legitimately needs grows with how many functions it
# has: each one is revisited when an input it depends on moves.  Every module of
# the standard library's own suite settles within four visits per function, so
# this leaves a wide margin and the valve stays a genuine last resort instead of
# firing on ordinary programs.
_MAX_ANALYSIS_STEPS_PER_FUNCTION = 16

# Builtins that read or write a struct field by symbol name.
_FIELD_BY_SYMBOL_OPS = {'struct-get', 'struct-with'}

# Builtins whose result is an element of their first argument.  The result fact
# is that container's element fact, not the signature's result kind.
_ELEMENT_READ_OPS = {
    'list-first', 'list-last', 'list-nth', 'vector-nth',
}

# Builtins that preserve their first argument's element fact.
_ELEMENT_PRESERVING_OPS = {
    'list-rest', 'list-slice', 'list-without', 'list-reverse', 'list->vector',
    'list->set', 'vector->list', 'vector-slice', 'set->list', 'sort-list',
    'sort-vector', 'dict-values',
}

# Builtins whose result is a container with a known element kind.
_ELEMENT_KIND_OPS = {
    'range': 'integer',
    'string->list': 'string',
    'bytes->list': 'integer',
}

# Builtins that join one value into a container's element fact.
_ELEMENT_ADD_OPS = {
    'list-prepend', 'list-append', 'vector-with', 'set-with',
}

# Builtins whose result is a container, and the kind of container it is.  The
# result fact carries the container component the transfer computes.
_CONTAINER_RESULT_KIND = {
    'list': 'list',
    'vector': 'vector',
    'set': 'set',
    'dict': 'dict',
    'list-prepend': 'list',
    'list-append': 'list',
    'list-rest': 'list',
    'list-slice': 'list',
    'list-without': 'list',
    'list-reverse': 'list',
    'list-concat': 'list',
    'sort-list': 'list',
    'list->vector': 'vector',
    'vector->list': 'list',
    'vector-slice': 'vector',
    'vector-with': 'vector',
    'vector-concat': 'vector',
    'vector-fill': 'vector',
    'sort-vector': 'vector',
    'set-with': 'set',
    'set->list': 'list',
    'list->set': 'set',
    'set-union': 'set',
    'set-intersection': 'set',
    'set-difference': 'set',
    'dict-with': 'dict',
    'dict-without': 'dict',
    'dict-merge': 'dict',
    'dict-values': 'list',
    'range': 'list',
    'string->list': 'list',
    'bytes->list': 'list',
}

# Builtins through which a function can enter or leave a container.  Maps the
# builtin name to the argument positions whose contents may reach the result:
# a function value at one of these positions (or inside a container at one of
# these positions) may later be fetched back out of the result and called, so
# it is part of the result's provenance.
#
# Three shapes are covered, and all three matter:
#   - a value stored into a container (list-prepend, dict-with, vector-with, ...);
#   - an element fetched out of a container (list-first, dict-get, vector-nth,
#     ...);
#   - a container built from other containers, where the result's contents are
#     drawn from an operand (list-concat, set-union, list->set, list-slice, ...).
#
# A builtin that only compares against or removes a value (list-member?,
# set-without, ...) still contributes its container argument: a function in the
# input container may be in the result container.
#
# This table must list every builtin that can move a value into or out of a
# container.  A missing entry is not a missed optimisation: it lets a function
# that does escape appear not to, so its parameter facts stay over-precise and
# a field access on them can be rewritten unsoundly.
_CONTAINER_FLOW_OPS = {
    'list-prepend': (1,),
    'list-append': (1,),
    'list-first': (0,),
    'list-last': (0,),
    'list-rest': (0,),
    'list-nth': (0,),
    'list-index': (0,),
    'list-slice': (0,),
    'list-without': (0,),
    'list-concat': (0, 1),
    'list->set': (0,),
    'list->vector': (0,),
    'dict-with': (1, 2),
    'dict-get': (0,),
    'dict-keys': (0,),
    'dict-values': (0,),
    'dict-without': (0,),
    'dict-merge': (0, 1),
    'set-with': (1,),
    'set-without': (0,),
    'set-union': (0, 1),
    'set-intersection': (0, 1),
    'set-difference': (0, 1),
    'set->list': (0,),
    'vector-with': (2,),
    'vector-nth': (0,),
    'vector-slice': (0,),
    'vector-concat': (0, 1),
    'vector->list': (0,),
    'struct-with': (1, 2),
}

# Instruction types that define a result SSA value.  Guard and patch
# instructions are excluded: they have no result.
_VALUE_INSTR_TYPES = (
    MenaiCFGConstInstr,
    MenaiCFGParamInstr,
    MenaiCFGFreeVarInstr,
    MenaiCFGBuiltinInstr,
    MenaiCFGCallInstr,
    MenaiCFGApplyInstr,
    MenaiCFGMakeClosureInstr,
    MenaiCFGMakeStructInstr,
    MenaiCFGMakeEnumInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGMakeSetInstr,
    MenaiCFGMakeDictInstr,
    MenaiCFGStructGetIndexedInstr,
    MenaiCFGStructWithIndexedInstr,
    MenaiCFGPhiInstr,
)


class _FunctionInfo:
    """
    Per-function analysis state: the possible callees of each call, the
    functions each SSA value may denote, the current parameter facts, and the
    current return fact.

    `callee_of_value` maps an SSA value id to the set of ids of the functions
    that value may denote.  It is a *may* relation, not an exact one: a value
    can denote more than one function when it is a phi of two closures, or when
    it is fetched from a container holding more than one function.  A value
    that denotes no known function is absent from the map.  Functions are
    identified by `id(func)`, because `MenaiCFGFunction` is not hashable.

    A parameter's value denotes the union of every function passed into that
    parameter position at any call site, tracked in `param_callees`.  When a
    call site passes a value whose callee-set is empty (a value the analysis
    cannot name), the parameter is additionally flagged in
    `param_callee_unknown`: it may denote a function the analysis cannot see, so
    a call through it must be treated as returning ANY rather than as denoting
    only the known subset.

    `unknown_of_value` records the SSA values that may denote a function the
    analysis cannot name, in addition to whatever known functions
    `callee_of_value` records for them.  A phi that joins a known closure with
    an unnamed value denotes the known closure *and possibly something else*, so
    the known set alone is not enough: the unknown flag must propagate through
    phis and containers just as the known set does.  A call through such a value
    returns ANY.

    Parameter facts are tracked from three sources.  `external_param_facts` is
    the join over call sites outside the function's recursion component;
    `internal_param_facts` is the join over call sites inside it;
    `external_param_present` records, per parameter, whether any call site
    outside the component exists at all.  The presence flag is distinct from a
    non-BOTTOM external fact: a call site whose argument's type is unknown
    leaves the external fact at BOTTOM, which is not the same as having no call
    site there.  `param_facts` is the effective fact derived from all three.

    `parent` and `parent_closure` locate the enclosing function and the
    make_closure instruction that created this one, so a free variable's fact
    can be read from the parent value it captures.  `value_facts` caches the
    most recent per-value facts computed for this function, so that a child's
    free-var facts can be derived from its parent's facts.  `captured_parent_ids`
    memoises which of the parent's values this function's free variables read,
    which is fixed by the program's shape rather than by the analysis.

    `field_facts` is the constant-field domain that runs beside the type facts:
    see `MenaiCFGStructFieldFact` for its lattice.  It is tracked separately
    because it answers a different question ("which constant is this field")
    over a different lattice, and because its polarity is inverted — an absent
    field is unknown, so it only ever narrows.  `external_param_fields` and
    `internal_param_fields` hold `None` until a call site of that kind
    contributes, which is what distinguishes "no call site here" from "a call
    site that proves nothing"; `param_fields` is the effective intersection.
    """

    def __init__(
        self,
        func: MenaiCFGFunction,
        parent: '_FunctionInfo | None' = None,
        parent_closure: MenaiCFGMakeClosureInstr | None = None,
    ) -> None:
        self.func = func
        self.parent = parent
        self.parent_closure = parent_closure
        self.callee_of_value: dict[int, set[int]] = {}
        self.unknown_of_value: set[int] = set()
        self.external_param_facts: list[TypeFact] = [BOTTOM] * func.param_count()
        self.internal_param_facts: list[TypeFact] = [BOTTOM] * func.param_count()
        self.external_param_present: list[bool] = [False] * func.param_count()
        self.param_facts: list[TypeFact] = [BOTTOM] * func.param_count()
        self.param_callees: list[set[int]] = [set() for _ in range(func.param_count())]
        self.param_callee_unknown: list[bool] = [False] * func.param_count()
        self.return_fact: TypeFact = BOTTOM
        self.value_facts: dict[int, TypeFact] = {}
        self.field_facts: dict[int, StructFieldFacts] = {}
        self.external_param_fields: list[StructFieldFacts | None] = [
            None
        ] * func.param_count()
        self.internal_param_fields: list[StructFieldFacts | None] = [
            None
        ] * func.param_count()
        self.param_fields: list[StructFieldFacts] = [ANY_FIELDS] * func.param_count()
        self.return_fields: StructFieldFacts = ANY_FIELDS
        self.captured_parent_ids: tuple[int, ...] | None = None
        self.callee_ids: set[int] = set()
        self.input_signature: object = None


class MenaiCFGInterprocTypeAnalysis(MenaiCFGWholeProgramPass):
    """
    Whole-program type analysis that resolves struct field access to indices.

    See the module docstring for the algorithm.
    """

    def __init__(self) -> None:
        """Initialise the per-compilation strongly-connected-component map."""
        self._scc_of: dict[int, int] = {}
        self._order: dict[int, int] = {}
        self._grounded_sccs: set[int] = set()
        self._context: MenaiCFGContext | None = None
        self._constant_facts: dict[int, tuple[MenaiValue, TypeFact]] = {}

    def _in_program_order(self, func_ids: Iterable[int]) -> list[int]:
        """
        Return function ids in the order the program declares their functions.

        A worklist built from a set of ids would otherwise run in the order the
        allocator handed out addresses, and the facts it settles on are only a
        function of the program if the order it visits functions in is one too.
        The position in `collect_functions` is structural: it is the same for
        every compilation of the same program.
        """
        return sorted(func_ids, key=self._order.__getitem__)

    def _constant_fact(self, value: MenaiValue) -> TypeFact:
        """
        Return the type fact of a constant value, computing it at most once.

        Inlining copies a constant instruction into every function that reads it,
        and the analysis revisits a function as its inputs change, so the same
        constant value would otherwise be walked once per copy per visit.  The
        walk is the expensive part of the analysis on a program whose literals
        are large tables, so it is memoised by the value's identity.

        The value is stored with its fact so that its address cannot be reused
        while it is cached (ADR-0080).  The cache is emptied per module, so it
        holds a module's literals for one compilation and no longer.
        """
        entry = self._constant_facts.get(id(value))
        if entry is not None and entry[0] is value:
            return entry[1]

        fact = limit_fact_depth(fact_for_value(value))
        self._constant_facts[id(value)] = (value, fact)
        return fact

    def _optimize_module(
        self,
        root: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """Run the interprocedural analysis and rewrite struct field access."""
        if self._context is not context:
            # A new context means a new module, so the constants described for the
            # previous one can go.  Within a module the cache survives the pass
            # being re-run to its own fixed point, which is what pays for it.
            self._constant_facts = {}

        self._context = context
        functions = collect_functions(root)
        parent_of = _parent_map(root)
        info_of: dict[int, _FunctionInfo] = {}
        for func in functions:
            parent_entry = parent_of.get(id(func))
            parent_info = info_of.get(id(parent_entry[0])) if parent_entry is not None else None
            info_of[id(func)] = _FunctionInfo(
                func,
                parent=parent_info,
                parent_closure=parent_entry[1] if parent_entry is not None else None,
            )

        infos = list(info_of.values())
        self._order = {id(info.func): position for position, info in enumerate(infos)}

        self._resolve_all_callees(root, functions, info_of)
        self._propagate_unknown_flags(infos, info_of)

        for info in infos:
            info.callee_ids = _all_callee_ids(info)

        self._scc_of = _call_graph_sccs(infos)
        self._grounded_sccs = self._externally_grounded_sccs(infos)

        self._propagate_to_fixed_point(infos, info_of)
        while True:
            changed_flags = self._saturate_unknown_externals(infos, info_of)
            changed_flags = self._saturate_escaped(infos, info_of) or changed_flags
            changed_flags = self._propagate_unknown_flags(infos, info_of) or changed_flags
            if not changed_flags:
                break

            # A new parameter flag turns a call through that parameter from the
            # join of its known callees' return facts into ANY, which can only
            # degrade facts.  Degrade them before the next round reads them.
            self._propagate_to_fixed_point(infos, info_of)

        # The constant-field domain runs once the type facts have settled: it
        # reads the callee sets, the call sites and the recursion components
        # that analysis established, and nothing in the type domain depends on
        # it, so it cannot disturb the fixed point above.
        self._propagate_field_facts(infos, info_of)

        changed = False
        rewritten: dict[int, MenaiCFGFunction] = {}
        for info in infos:
            facts = self._intra_propagate_memoised(info, info_of)
            original_id = id(info.func)
            new_func, func_changed = self._rewrite_field_access(info, facts)
            if func_changed:
                rewritten[original_id] = new_func
                info.func = new_func
                changed = True

            # Record the facts against the function that will be in the tree
            # after the rewrite, so consumers keyed by function identity find
            # them.
            context.set_facts(info.func, facts)

        if not changed:
            return root, False

        # Rebuild the function tree with the rewritten functions.  The root is
        # the first entry in `functions`; nested functions are reached through
        # the MakeClosure instructions of their parents, so the tree is rebuilt
        # bottom-up by replacing each function's nested closures.
        return _rebuild_function_tree(root, rewritten), True

    def _saturate_unknown_externals(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Make parameters reached by an unknown external argument unconstrained.

        Once the fixed point has converged an external call site whose argument
        is still BOTTOM passes a value of genuinely unknown type, so the
        parameter it feeds can be anything and must degrade any parameter it is
        in turn passed to.  The external fact is set to ANY and the fixed point
        is re-run, because the parameter's fact may already have grounded other
        parameters.

        This is done after convergence rather than during it because a
        not-yet-computed argument is also BOTTOM while the fixed point is
        running; treating that as unknown would latch ANY onto a parameter whose
        argument later resolves to a concrete type.

        Returns True if any parameter was degraded or newly flagged.
        """
        changed_overall = False
        while True:
            saturated = False
            for info in infos:
                for index in range(info.func.param_count()):
                    if info.external_param_present[index] and info.external_param_facts[index].is_bottom():
                        info.external_param_facts[index] = ANY
                        info.param_facts = self._effective_param_facts(info)
                        saturated = True

                    if (
                        info.external_param_present[index]
                        and not info.param_callee_unknown[index]
                        and not info.param_callees[index]
                    ):
                        # An external call site whose argument's callee-set is
                        # empty means the parameter may receive a function the
                        # analysis cannot name, so a call through it must be
                        # treated as returning ANY.
                        info.param_callee_unknown[index] = True
                        saturated = True

            if not saturated:
                return changed_overall

            self._propagate_to_fixed_point(infos, info_of)
            changed_overall = True

    def _saturate_escaped(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Make the parameters of every escaping function unconstrained.

        A function escapes when a value that may denote it is used as the
        callee of a call the analysis cannot resolve, is passed as an argument
        to such a call, is returned, or is captured by a closure that itself
        escapes.  Such a function may be invoked from a call site the analysis
        cannot see, with arguments of any type, so none of its parameters can
        be assumed to have a type.

        The parameters are forced to ANY and the fixed point is re-run, so the
        unconstrained fact propagates forward through every call the escaped
        function makes.  That forward propagation is what makes the analysis
        transitive: a function called by an escaped function is reached with
        ANY arguments and is degraded in turn, without escape having to be
        propagated backwards through the call graph explicitly.

        The parameters are also flagged callee-unknown: an escaped function may
        be called from a site the analysis cannot see, which may pass a function
        the analysis cannot name into any parameter.  A call through such a
        parameter must therefore return ANY rather than only the known subset.

        Returns True if any parameter was degraded or newly flagged.
        """
        escaping = self._escaping_functions(infos)
        if not escaping:
            return False

        changed = False
        for info in infos:
            if id(info.func) not in escaping:
                continue

            func_changed = False
            for index in range(info.func.param_count()):
                if not info.external_param_facts[index].is_any():
                    info.external_param_facts[index] = ANY
                    info.external_param_present[index] = True
                    func_changed = True

                if not info.param_callee_unknown[index]:
                    info.param_callee_unknown[index] = True
                    func_changed = True

            if func_changed:
                changed = True
                info.param_facts = self._effective_param_facts(info)

        if changed:
            self._propagate_to_fixed_point(infos, info_of)

        return changed

    def _escaping_functions(self, infos: list[_FunctionInfo]) -> set[int]:
        """
        Return the ids of the functions that may be called from a call site the
        analysis cannot resolve.

        A value escapes when it occupies a position from which it can be
        invoked by code the analysis cannot see: the callee of an unresolved
        call, an argument to one, or a returned value.  A function escapes when
        a value that may denote it is in an escaping position.

        Escape is transitive through closures: a closure that escapes makes
        everything it captures escape, because the closure's body may pass a
        captured value to anything.  A value installed into a capture slot by
        PATCH_CLOSURE is treated the same way.  The computation is therefore a
        fixed point over the escaping values and the functions they may denote.

        SSA value ids are unique only within a function, so escaping values are
        keyed by (function id, value id) rather than by value id alone.
        """
        escaping_values: set[tuple[int, int]] = set()
        for info in infos:
            for value_id in _escaping_value_ids(info.func, info.callee_of_value):
                escaping_values.add((id(info.func), value_id))

        escaping: set[int] = set()
        changed = True
        while changed:
            changed = False
            for info in infos:
                callee_of_value = info.callee_of_value
                func_id = id(info.func)

                for owner_id, value_id in escaping_values:
                    if owner_id != func_id:
                        continue

                    for callee_id in callee_of_value.get(value_id, set()):
                        if callee_id not in escaping:
                            escaping.add(callee_id)
                            changed = True

                for block in info.func.blocks:
                    for instr in block.instrs:
                        if isinstance(instr, MenaiCFGMakeClosureInstr):
                            if (func_id, instr.result.id) not in escaping_values:
                                continue

                            for capture in instr.captures:
                                if (func_id, capture.id) not in escaping_values:
                                    escaping_values.add((func_id, capture.id))
                                    changed = True

                        elif isinstance(instr, MenaiCFGPatchClosureInstr):
                            # A patched value is reachable from the closure, so
                            # it escapes when the closure does.
                            if (func_id, instr.closure.id) not in escaping_values:
                                continue

                            if (func_id, instr.value.id) not in escaping_values:
                                escaping_values.add((func_id, instr.value.id))
                                changed = True

        return escaping

    def _externally_grounded_sccs(self, infos: list[_FunctionInfo]) -> set[int]:
        """
        Return the ids of the recursion components that have an external entry.

        A component is externally grounded when at least one of its functions
        has a call site from outside the component.  Every function in such a
        component is reachable from that entry through calls within the
        component, so the facts that flow around it are grounded by it.
        """
        grounded: set[int] = set()
        for info in infos:
            for callee_id, _, internal in self._call_sites(info):
                if not internal:
                    grounded.add(self._scc_of[callee_id])

        return grounded

    def _effective_param_facts(self, info: _FunctionInfo) -> list[TypeFact]:
        """
        Derive a function's effective parameter facts from the external and
        internal joins and the presence of external call sites.

        A parameter with an external call site is the join of its external and
        internal facts.  A parameter with no external call site uses its
        internal facts when the recursion component is externally grounded;
        otherwise it stays BOTTOM and its runtime guards are retained.

        An external call site whose argument's type is unknown contributes
        BOTTOM, which the join ignores.  Such a parameter is made unconstrained
        by `_saturate_unknown_externals` once the fixed point has converged,
        not here: while the fixed point is running an argument's fact may be
        BOTTOM only because it has not been computed yet.
        """
        grounded = self._scc_of[id(info.func)] in self._grounded_sccs
        result: list[TypeFact] = []
        for index in range(info.func.param_count()):
            external = info.external_param_facts[index]
            internal = info.internal_param_facts[index]
            if info.external_param_present[index]:
                result.append(limit_fact_depth(join(external, internal)))

            elif grounded:
                result.append(limit_fact_depth(internal))

            else:
                result.append(BOTTOM)

        return result

    def _resolve_all_callees(
        self,
        root: MenaiCFGFunction,
        functions: list[MenaiCFGFunction],
        info_of: dict[int, _FunctionInfo],
    ) -> None:
        """
        Resolve the callee of every value in every function to a fixed point.

        This is a single global fixed point rather than a per-function one
        because parameter-callee flow crosses function boundaries: a call in a
        caller flows argument callee-sets into the callee's parameters, and the
        callee's parameters feed the results of calls made on them.  A callee
        processed before its caller must still see the caller's flow, so every
        function is re-processed until no value or parameter set grows.

        Functions are seeded parents-first (collect_functions returns the root
        first), so a child's creating make_closure instruction has already been
        seen in its parent when the child is first processed.  This matters
        because a function that references a $letrec sibling does so through a
        free variable, and the free variable's callee is the value captured by
        the make_closure instruction in the parent.
        """
        parent_of = _parent_map(root)
        name_of = {id(func): func.binding_name for func in functions}

        # Seed each function's local value resolution from its closure and free
        # variables.  These sources never depend on cross-function flow, so
        # seeding them once is enough.
        for func in functions:
            parent_entry = parent_of.get(id(func))
            parent_callees = (
                info_of[id(parent_entry[0])].callee_of_value
                if parent_entry is not None
                else {}
            )
            self._seed_callees(
                info_of[id(func)],
                parent_entry[1] if parent_entry is not None else None,
                parent_callees,
                name_of,
            )

        changed = True
        while changed:
            changed = False
            for func in functions:
                info = info_of[id(func)]
                if self._resolve_callees(info):
                    changed = True

                if self._flow_arg_callees(info, info_of):
                    changed = True

    def _seed_callees(
        self,
        info: _FunctionInfo,
        parent_closure: MenaiCFGMakeClosureInstr | None,
        parent_callees: dict[int, set[int]],
        name_of: dict[int, str | None],
    ) -> None:
        """
        Seed a function's value resolution from its closures and free variables.

        A make_closure result denotes its function.  A free variable denotes
        whatever function the corresponding capture denotes in the parent
        function, which is how a function reaches a $letrec sibling.
        """
        func = info.func
        callee_of_value = info.callee_of_value

        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    callee_of_value.setdefault(instr.result.id, set()).add(id(instr.function))

        if parent_closure is not None:
            for block in func.blocks:
                for instr in block.instrs:
                    if isinstance(instr, MenaiCFGFreeVarInstr):
                        resolved = _free_var_callee(instr, parent_closure, parent_callees, name_of)
                        if resolved:
                            callee_of_value.setdefault(instr.result.id, set()).update(resolved)

    def _resolve_callees(self, info: _FunctionInfo) -> bool:
        """
        Propagate callee-sets through one function's instructions.

        Sources followed:
          - a phi denotes the union of the functions its incoming values denote;
          - a container value denotes every function its elements denote, and a
            value fetched from a container denotes every function the container
            denotes.  This is what connects a function stored in a list or dict
            to a call made through the value fetched back out of it;
          - a parameter denotes the union of the functions passed into that
            parameter position at any call site (tracked in `param_callees`).
            This is what lets a call through a function-valued parameter resolve
            to the functions that actually reach it.

        Returns True if any value's set grew.
        """
        func = info.func
        callee_of_value = info.callee_of_value
        unknown_of_value = info.unknown_of_value
        changed = False

        for block in func.blocks:
            for instr in block.instrs:
                if not isinstance(instr, _VALUE_INSTR_TYPES):
                    continue

                if isinstance(instr, MenaiCFGParamInstr):
                    # A parameter denotes the functions passed into its position
                    # at any call site.  This is read here rather than in
                    # `_instr_callees` because it reads the function's own
                    # parameter-callee state, not the instruction's operands.
                    if instr.index < len(info.param_callees):
                        resolved = info.param_callees[instr.index]
                        if resolved - callee_of_value.get(instr.result.id, set()):
                            callee_of_value.setdefault(instr.result.id, set()).update(resolved)
                            changed = True

                        if (
                            instr.index < len(info.param_callee_unknown)
                            and info.param_callee_unknown[instr.index]
                            and instr.result.id not in unknown_of_value
                        ):
                            unknown_of_value.add(instr.result.id)
                            changed = True

                    continue

                resolved = self._instr_callees(instr, callee_of_value)
                if resolved - callee_of_value.get(instr.result.id, set()):
                    callee_of_value.setdefault(instr.result.id, set()).update(resolved)
                    changed = True

                if (
                    self._instr_callees_unknown(instr, unknown_of_value, info)
                    and instr.result.id not in unknown_of_value
                ):
                    unknown_of_value.add(instr.result.id)
                    changed = True

        return changed

    def _flow_arg_callees(
        self,
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Flow each call site's argument callee-sets into the callee's parameters.

        For every resolved call site, each argument's callee-set is unioned into
        the callee's parameter-callee set for that position.  An argument whose
        callee-set is empty is a value the analysis cannot name; it contributes
        nothing here, and the parameter it feeds is flagged unknown by
        `_saturate_unknown_callees` once the fixed point has converged.

        A direct self tail call is a call site too: it hands its arguments to the
        same function's parameters on the next iteration, so a closure passed
        only that way still reaches the parameter.  Omitting it leaves the
        parameter's known set an under-approximation of the functions that
        really arrive, with no unknown flag to say so.

        This uses the current (possibly partial) `callee_of_value`, so it is
        called inside the global fixed point rather than once.  Returns True if
        any parameter set changed.
        """
        changed = False
        callee_of_value = info.callee_of_value
        for block in info.func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGCallInstr):
                    callees = callee_of_value.get(instr.func.id, set())
                    if callees and self._join_arg_callees(
                        info_of, callees, instr.args, callee_of_value,
                    ):
                        changed = True

            term = block.terminator
            if isinstance(term, MenaiCFGTailCallTerm):
                callees = callee_of_value.get(term.func.id, set())
                if callees and self._join_arg_callees(
                    info_of, callees, term.args, callee_of_value,
                ):
                    changed = True

            elif isinstance(term, MenaiCFGSelfLoopTerm) and term.param_vals is None:
                if self._join_arg_callees(
                    info_of, {id(info.func)}, term.args, callee_of_value,
                ):
                    changed = True

        return changed

    @staticmethod
    def _join_arg_callees(
        info_of: dict[int, _FunctionInfo],
        callee_ids: set[int],
        args: tuple[MenaiCFGValue, ...],
        callee_of_value: dict[int, set[int]],
    ) -> bool:
        """
        Join a call's argument callee-sets into each callee's parameter sets.

        A call whose callee may denote more than one function contributes its
        arguments to every one of them.  An argument with an empty callee-set
        is a value the analysis cannot name; it is not joined here.  A variadic
        callee's rest parameter is packed into a list, so it receives no
        callee-set here (a function in the rest list is reached through the
        container-flow rules, not this one).

        This does not flag a parameter unknown: during the fixed point an
        argument's callee-set may be empty only because it has not been resolved
        yet.  Unknown parameters are flagged by `_saturate_unknown_callees` once
        the fixed point has converged.
        """
        changed = False
        for callee_id in callee_ids:
            callee = info_of[callee_id]
            param_count = callee.func.param_count()
            if param_count == 0:
                continue

            fixed = param_count - 1 if callee.func.is_variadic else param_count
            for index in range(min(fixed, len(args))):
                resolved = callee_of_value.get(args[index].id, set())
                if resolved - callee.param_callees[index]:
                    callee.param_callees[index].update(resolved)
                    changed = True

        return changed

    def _propagate_unknown_values(self, infos: list[_FunctionInfo]) -> None:
        """
        Propagate the value-level unknown flag to a fixed point.

        The callee-resolution fixed point seeds `unknown_of_value` from the
        parameter flags known at that time, but `_saturate_unknown_callees`,
        `_saturate_unknown_externals` and `_saturate_escaped` set further
        parameter flags afterwards.  Every value that reads such a parameter —
        the parameter instruction itself, a phi, a container holding it, a free
        variable capturing it, a call made through it — must itself be flagged
        unknown, so a call through it is treated as returning ANY.

        This re-runs only the unknown propagation, which is monotone and
        independent of the known sets, so it terminates and cannot change any
        known callee-set.  It is not a complete answer on its own: a newly
        flagged value can flag a parameter in turn, which is why
        `_propagate_unknown_flags` alternates it with `_saturate_unknown_callees`.
        """
        changed = True
        while changed:
            changed = False
            for info in infos:
                unknown_of_value = info.unknown_of_value
                for block in info.func.blocks:
                    for instr in block.instrs:
                        if not isinstance(instr, _VALUE_INSTR_TYPES):
                            continue

                        if instr.result.id in unknown_of_value:
                            continue

                        if isinstance(instr, MenaiCFGParamInstr):
                            is_unknown = (
                                instr.index < len(info.param_callee_unknown)
                                and info.param_callee_unknown[instr.index]
                            )

                        else:
                            is_unknown = self._instr_callees_unknown(instr, unknown_of_value, info)

                        if is_unknown:
                            unknown_of_value.add(instr.result.id)
                            changed = True

    def _saturate_unknown_callees(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Flag parameters that may receive a function the analysis cannot name.

        Once the callee-resolution fixed point has converged, an argument whose
        callee-set is still empty is a value the analysis cannot name.  If it is
        passed into a parameter position, that parameter may denote a function
        outside the known subset, so a call through it must be treated as
        returning ANY.  This is done after convergence rather than during it
        because an unresolved argument is also empty while the fixed point is
        running; flagging it then would latch unknown onto a parameter whose
        argument later resolves to a concrete function.

        Flagging unknown does not change any value's known callee-set, so the
        known subset stays valid and the flag only widens the result of a call
        through the parameter to ANY.  A flag set here is not visible to the
        value-level unknown set until `_propagate_unknown_values` re-derives it,
        so this and that must be alternated to a joint fixed point; see
        `_propagate_unknown_flags`.

        Returns True if any parameter was newly flagged.
        """
        changed = False
        for info in infos:
            callee_of_value = info.callee_of_value
            unknown_of_value = info.unknown_of_value
            for block in info.func.blocks:
                for instr in block.instrs:
                    if isinstance(instr, MenaiCFGCallInstr):
                        if self._flag_unknown_args(
                            info_of, callee_of_value, unknown_of_value,
                            instr.func.id, instr.args,
                        ):
                            changed = True

                term = block.terminator
                if isinstance(term, MenaiCFGTailCallTerm):
                    if self._flag_unknown_args(
                        info_of, callee_of_value, unknown_of_value,
                        term.func.id, term.args,
                    ):
                        changed = True

                elif isinstance(term, MenaiCFGSelfLoopTerm) and term.param_vals is None:
                    if _flag_unknown_params(
                        info, term.args, callee_of_value, unknown_of_value,
                    ):
                        changed = True

        return changed

    def _propagate_unknown_flags(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Carry the callee-unknown flag across function boundaries to a fixed point.

        A parameter flag and the value-level flag of the argument that set it
        are mutually dependent: a call argument that may denote an unnamed
        function flags the callee's parameter, and a parameter flagged by *any*
        route makes every value that reads it — including the parameter
        instruction of a function that receives it — unknown in turn.  A
        parameter passed on to another function is both: the argument at the
        inner call site is unknown only because the outer parameter was flagged,
        so flagging and value propagation must be alternated until neither
        changes.

        Running each once, in either order, leaves a function-valued parameter
        two call hops from the unnamed value unflagged, and a call through it is
        then resolved to its known subset alone.  That misreports the call's
        result type: a continuation parameter whose only known callee returns a
        list would be held to return a list, and a `none?` test on the result
        would be folded away, deleting the caller's retry branch.

        Both directions are monotone — a flag is never cleared — and there are
        finitely many (function, parameter index) pairs, so the loop terminates.

        Returns True if any parameter was newly flagged.
        """
        changed_overall = False
        while True:
            changed = self._saturate_unknown_callees(infos, info_of)
            self._propagate_unknown_values(infos)
            if not changed:
                return changed_overall

            changed_overall = True

    @staticmethod
    def _flag_unknown_args(
        info_of: dict[int, _FunctionInfo],
        callee_of_value: dict[int, set[int]],
        unknown_of_value: set[int],
        callee_value_id: int,
        args: tuple[MenaiCFGValue, ...],
    ) -> bool:
        """
        Flag each callee parameter that receives an unnamed argument.

        An argument is unnamed when its known callee-set is empty, or when it is
        flagged unknown (a phi or container that may hold a function the
        analysis cannot name, in addition to any known functions).  In both
        cases the parameter may denote a function outside the known subset.

        Returns True if any parameter was newly flagged.
        """
        changed = False
        for callee_id in callee_of_value.get(callee_value_id, set()):
            if _flag_unknown_params(
                info_of[callee_id], args, callee_of_value, unknown_of_value,
            ):
                changed = True

        return changed

    def _instr_callees(
        self,
        instr: object,
        callee_of_value: dict[int, set[int]],
    ) -> set[int]:
        """Resolve the functions an instruction's result may denote."""
        if isinstance(instr, MenaiCFGPhiInstr):
            result: set[int] = set()
            for incoming_val, _ in instr.incoming:
                result |= callee_of_value.get(incoming_val.id, set())

            return result

        if isinstance(instr, MenaiCFGMakeListInstr):
            return _union_of_args(instr.args, callee_of_value)

        if isinstance(instr, MenaiCFGMakeVectorInstr):
            return _union_of_args(instr.args, callee_of_value)

        if isinstance(instr, MenaiCFGMakeSetInstr):
            return _union_of_args(instr.args, callee_of_value)

        if isinstance(instr, MenaiCFGMakeStructInstr):
            return _union_of_args(instr.args, callee_of_value)

        if isinstance(instr, MenaiCFGMakeDictInstr):
            result = set()
            for key, val in instr.pairs:
                result |= callee_of_value.get(key.id, set())
                result |= callee_of_value.get(val.id, set())

            return result

        if isinstance(instr, MenaiCFGBuiltinInstr):
            flow_indices = _CONTAINER_FLOW_OPS.get(instr.op)
            if flow_indices is not None:
                result = set()
                for index in flow_indices:
                    if index < len(instr.args):
                        result |= callee_of_value.get(instr.args[index].id, set())

                return result

        return set()

    @staticmethod
    def _instr_callees_unknown(
        instr: object,
        unknown_of_value: set[int],
        info: _FunctionInfo,
    ) -> bool:
        """
        Return True if an instruction's result may denote an unnamed function.

        The unknown flag propagates exactly as the known callee-set does: a phi
        may be unknown if any incoming value is; a container may hold an unknown
        function if any contributing operand does; a value fetched from a
        container is unknown if the container is; a free variable captured from
        an enclosing function is unknown if the value it captures is.  A
        make_closure result is always a known function, so it is never unknown,
        and neither is a free variable that denotes a $letrec sibling: it names
        exactly one closure, whatever the analysis could not name elsewhere.

        A call result is unknown when the callee is unknown: a call the analysis
        cannot resolve may return a function the analysis cannot name.
        """
        if isinstance(instr, MenaiCFGFreeVarInstr):
            return _free_var_unknown(instr, info)

        if isinstance(instr, MenaiCFGPhiInstr):
            return any(val.id in unknown_of_value for val, _ in instr.incoming)

        if isinstance(instr, (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr,
                              MenaiCFGMakeSetInstr, MenaiCFGMakeStructInstr)):
            return any(arg.id in unknown_of_value for arg in instr.args)

        if isinstance(instr, MenaiCFGMakeDictInstr):
            return any(
                key.id in unknown_of_value or val.id in unknown_of_value
                for key, val in instr.pairs
            )

        if isinstance(instr, MenaiCFGBuiltinInstr):
            flow_indices = _CONTAINER_FLOW_OPS.get(instr.op)
            if flow_indices is not None:
                return any(
                    index < len(instr.args) and instr.args[index].id in unknown_of_value
                    for index in flow_indices
                )

        if isinstance(instr, MenaiCFGCallInstr):
            return instr.func.id in unknown_of_value

        return False

    def _propagate_to_fixed_point(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> None:
        """
        Iterate the interprocedural parameter-fact and return-fact
        propagation until neither changes.

        Return facts matter because a struct type often enters a call chain
        through a function's return value rather than a constructor at the
        call site: a recursive search passes its cube parameter through
        functions that each return a cube.  Without return facts the struct
        type never reaches the parameters that read its fields.

        Each function's per-value facts are cached on its _FunctionInfo after
        it is processed, so a child's free-var facts can be derived from its
        parent's facts.  The initial worklist is in parents-first order, so a
        parent's cache is normally up to date when its child is first processed.

        The propagation is a worklist rather than a round-robin sweep: a
        function is re-processed only when something it depends on changed.
        The dependencies are a caller's argument facts flowing into a callee's
        parameters, a callee's return fact flowing back to its callers, and a
        parent's per-value facts flowing into its children's free variables.
        """
        callers_of, children_of = self._dependency_edges(infos)

        worklist = deque(id(info.func) for info in infos)
        queued = set(worklist)
        moving: set[int] = set()
        given_up: set[int] = set()
        budget = _MAX_ANALYSIS_STEPS_PER_FUNCTION * len(infos)
        steps = 0
        while worklist:
            steps += 1
            if steps > budget:
                candidates = self._in_program_order(moving - given_up)
                if not candidates:
                    self._saturate_all(infos)
                    return

                # Each firing gives up on at least one function it had not given
                # up on before, so the valve fires at most once per function.  The
                # rest of the program gets a fresh budget and is re-processed once,
                # because a saturated function's own values still derive from its
                # constants.
                given_up |= self._saturate_moving(infos, info_of, candidates)
                queued.clear()
                worklist = deque(id(info.func) for info in infos)
                queued.update(worklist)
                moving = set()
                steps = 0

            func_id = worklist.popleft()
            queued.discard(func_id)
            info = info_of[func_id]

            previous_facts = info.value_facts
            facts = self._intra_propagate_memoised(info, info_of)
            callees = self._propagate_call_args(info, facts, info_of)
            return_changed = self._propagate_return_fact(info, facts, info_of)

            # A parameter fact moves while a caller is processed, so a function is
            # still moving if this visit changed its values or its return fact.
            moving.discard(func_id)
            if facts != previous_facts or return_changed:
                moving.add(func_id)

            for callee_id in self._in_program_order(callees):
                if callee_id not in queued:
                    worklist.append(callee_id)
                    queued.add(callee_id)

            if return_changed:
                for caller_id in self._in_program_order(callers_of[func_id]):
                    if caller_id not in queued:
                        worklist.append(caller_id)
                        queued.add(caller_id)

            if facts != previous_facts:
                for child_id in self._in_program_order(children_of[func_id]):
                    if child_id not in queued:
                        worklist.append(child_id)
                        queued.add(child_id)

    @staticmethod
    def _saturate_all(infos: list['_FunctionInfo']) -> None:
        """
        Replace every function's facts with ANY.

        Used when the worklist does not settle.  ANY is the top of the
        lattice, so guard insertion emits a check at every typed use and no
        consumer can rely on a fact that the analysis did not finish proving.
        """
        for info in infos:
            _saturate(info)

    def _saturate_moving(
        self,
        infos: list['_FunctionInfo'],
        info_of: dict[int, '_FunctionInfo'],
        moving: Iterable[int],
    ) -> set[int]:
        """
        Saturate the functions that are still changing, and their recursion
        components; return the functions it widened.

        `moving` holds the functions whose facts changed on their most recent
        visit.  Those are the ones the worklist cannot settle, so they and the
        functions they recurse with are widened to ANY.  Saturation is
        absorbing: a caller joins its callee's return fact into its own, and a
        join with ANY is ANY, so no caller can restore what was given up here.
        Nothing else is widened, which is what keeps the cost of one
        non-convergent function to that function rather than to the program.

        A saturated function's own values still derive from its constants, so
        it can look like it is moving again on the next round; returning the set
        lets the caller count it as given up rather than widen it twice.
        """
        members: dict[int, set[int]] = {}
        for info in infos:
            members.setdefault(self._scc_of[id(info.func)], set()).add(id(info.func))

        pending = list(moving)
        saturated: set[int] = set()
        while pending:
            func_id = pending.pop()
            if func_id in saturated:
                continue

            saturated.add(func_id)
            pending.extend(members[self._scc_of[func_id]])

        for func_id in saturated:
            _saturate(info_of[func_id])

        return saturated

    def _dependency_edges(
        self,
        infos: list[_FunctionInfo],
    ) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
        """
        Build the reverse edges that drive the worklist fixed point.

        Two cross-function dependencies are not captured by pushing into a
        callee when a caller is processed:

          - a caller reads its callees' return facts, so a change to a callee's
            return fact must re-process the caller;
          - a child reads its parent's per-value facts for its free variables,
            so a change to a parent's facts must re-process the child.

        Returns (callers_of, children_of), keyed by id(func).  `callers_of`
        maps a function to the functions with a call site to it; `children_of`
        maps a function to the functions nested within it.
        """
        callers_of: dict[int, set[int]] = {id(info.func): set() for info in infos}
        children_of: dict[int, set[int]] = {id(info.func): set() for info in infos}
        for info in infos:
            for callee_id, _, _ in self._call_sites(info):
                callers_of[callee_id].add(id(info.func))

            # An apply contributes no argument flow, but its result is the
            # callee's return fact, so the caller depends on it just as a direct
            # call's caller does.
            for callee_id in self._applied_callees(info):
                callers_of[callee_id].add(id(info.func))

            if info.parent is not None:
                children_of[id(info.parent.func)].add(id(info.func))

        return callers_of, children_of

    def _propagate_return_fact(
        self,
        info: _FunctionInfo,
        facts: dict[int, TypeFact],
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Join the facts of all of a function's return points into its return
        fact.

        A return terminator returns a value; a tail call returns the callee's
        return fact; a self-loop returns the function's own return fact.  All
        are joined together (and with the existing return fact, so the fact
        only ever moves up the lattice).

        Returns True if the return fact changed.
        """
        result = info.return_fact
        for block in info.func.blocks:
            term = block.terminator
            if term is None:
                continue

            if isinstance(term, MenaiCFGReturnTerm):
                result = join(result, facts.get(term.value.id, BOTTOM))

            elif isinstance(term, MenaiCFGTailApplyTerm):
                result = join(result, self._apply_result_fact(term.func, info, info_of))

            elif isinstance(term, MenaiCFGTailCallTerm):
                callees = info.callee_of_value.get(term.func.id, set())
                if not callees or self._callee_may_be_unknown(info, term.func.id):
                    # An unresolved tail-call callee may return a value of any
                    # type, so it contributes ANY.  Contributing BOTTOM would
                    # drop this return path from the join and let a known return
                    # type from another path survive as if it were the only one.
                    result = join(result, ANY)

                else:
                    for callee_id in callees:
                        result = join(result, info_of[callee_id].return_fact)

            elif isinstance(term, MenaiCFGSelfLoopTerm):
                result = join(result, info.return_fact)

        result = limit_fact_depth(result)

        if result != info.return_fact:
            info.return_fact = result
            return True

        return False

    def _propagate_call_args(
        self,
        info: _FunctionInfo,
        facts: dict[int, TypeFact],
        info_of: dict[int, _FunctionInfo],
    ) -> set[int]:
        """
        Join the fact of each call argument into the callee's parameter facts.

        External call sites (outside the callee's recursion component) update
        the callee's external facts; intra-component call sites update its
        internal facts.  The callee's effective parameter facts are then
        recomputed from the two and the presence of external call sites.

        Returns the ids of the callees whose parameter facts changed.
        """
        changed: set[int] = set()
        for callee_id, args, internal in self._call_sites(info):
            callee = info_of[callee_id]
            if self._join_arg_facts(callee, args, facts, internal):
                callee.param_facts = self._effective_param_facts(callee)
                changed.add(callee_id)

        return changed

    @staticmethod
    def _join_arg_facts(
        callee: _FunctionInfo,
        args: tuple[MenaiCFGValue, ...],
        facts: dict[int, TypeFact],
        internal: bool,
    ) -> bool:
        """
        Join a call's argument facts into the callee's external or internal
        parameter facts.

        An external call site also records that the parameter has one, so that
        a parameter reached by an unknown external argument is distinguished
        from one with no external call site at all.

        For a variadic callee the fixed parameters receive the corresponding
        argument facts and the rest parameter receives a list fact, since the
        VM packs the remaining arguments into a list.
        """
        changed = False
        target = callee.internal_param_facts if internal else callee.external_param_facts
        param_count = len(target)
        if param_count == 0:
            return False

        fixed = param_count - 1 if callee.func.is_variadic else param_count
        for i in range(min(fixed, len(args))):
            if not internal:
                if not callee.external_param_present[i]:
                    callee.external_param_present[i] = True
                    changed = True

            if _join_param(target, i, facts.get(args[i].id, BOTTOM)):
                changed = True

        if callee.func.is_variadic:
            if _join_param(target, param_count - 1, TypeFact(kind='list')):
                changed = True

        return changed

    def _call_sites(
        self,
        info: _FunctionInfo,
    ) -> list[tuple[int, tuple[MenaiCFGValue, ...], bool]]:
        """
        Enumerate the call sites that contribute to a callee's parameter facts,
        as (callee_id, argument_values, internal) triples.

        A call whose callee may denote more than one function contributes one
        call site per possible callee: the call really can reach any of them,
        so each must receive the argument facts.

        A direct self-recursive tail call (a MenaiCFGSelfLoopTerm with no
        param_vals) targets the enclosing function itself.  A MenaiIRLoop
        back-edge (a SelfLoopTerm with param_vals set) is *not* a call: its
        args feed the loop's own phi nodes, not the enclosing function's
        parameters, so it contributes no call site.

        `internal` is True for a call site within the caller's own
        strongly-connected component of the call graph, i.e. inside a recursion
        cycle.  Such a call's arguments are computed from the very parameters
        the call would be used to infer, so its argument facts describe a later
        iteration, not the first invocation.  The caller routes them to the
        callee's internal facts, which ground a parameter only when the
        recursion component is externally grounded.
        Return-fact propagation is unaffected: a function's return value
        genuinely is the join over every path, recursive ones included.
        """
        result: list[tuple[int, tuple[MenaiCFGValue, ...], bool]] = []
        caller_scc = self._scc_of[id(info.func)]
        for block in info.func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGCallInstr):
                    for callee_id in info.callee_of_value.get(instr.func.id, set()):
                        result.append((callee_id, instr.args, self._scc_of[callee_id] == caller_scc))

            term = block.terminator
            if isinstance(term, MenaiCFGTailCallTerm):
                for callee_id in info.callee_of_value.get(term.func.id, set()):
                    result.append((callee_id, term.args, self._scc_of[callee_id] == caller_scc))

            elif isinstance(term, MenaiCFGSelfLoopTerm) and term.param_vals is None:
                result.append((id(info.func), term.args, True))

        return result

    def _applied_callees(self, info: _FunctionInfo) -> set[int]:
        """
        Return the functions an apply or tail apply in `info` may call.

        An apply passes its arguments as a list, so it cannot ground a callee's
        parameters and is not a call site in the argument-flow sense.  Its
        *result*, though, is the callee's return fact, so a caller still depends
        on the callee and must be re-processed when that fact moves.
        """
        result: set[int] = set()
        for block in info.func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGApplyInstr):
                    result |= info.callee_of_value.get(instr.func.id, set())

            term = block.terminator
            if isinstance(term, MenaiCFGTailApplyTerm):
                result |= info.callee_of_value.get(term.func.id, set())

        return result

    def _propagate_field_facts(
        self,
        infos: list[_FunctionInfo],
        info_of: dict[int, _FunctionInfo],
    ) -> None:
        """
        Compute each function's per-value and return constant-field facts.

        A second worklist over the same call graph the type analysis built: the
        callee sets, the call sites and the recursion components are all read
        from `_FunctionInfo` and `_call_sites`, so no part of the call-graph
        construction is repeated here.

        The iteration converges downwards.  Every map starts at ANY and joining
        only removes fields, so a value's map shrinks monotonically and the
        fixed point is reached when a round changes nothing.  That is the
        opposite direction from the type facts, and it is why this runs as a
        second pass rather than as another component of the first: mixing a
        lattice that grows with one that shrinks in a single worklist would make
        "did anything change" mean two different things.
        """
        callers_of: dict[int, set[int]] = {id(info.func): set() for info in infos}
        for info in infos:
            for callee_id, _, _ in self._call_sites(info):
                callers_of[callee_id].add(id(info.func))

        worklist = deque(id(info.func) for info in infos)
        queued = set(worklist)
        while worklist:
            func_id = worklist.popleft()
            queued.discard(func_id)
            info = info_of[func_id]

            self._refresh_param_fields(info)
            facts_changed = self._compute_field_facts(info, info_of)
            args_changed = self._propagate_field_args(info, info_of)

            for target_id in self._in_program_order(args_changed):
                if target_id not in queued:
                    worklist.append(target_id)
                    queued.add(target_id)

            if facts_changed:
                for caller_id in self._in_program_order(callers_of[func_id]):
                    if caller_id not in queued:
                        worklist.append(caller_id)
                        queued.add(caller_id)

    @staticmethod
    def _refresh_param_fields(info: _FunctionInfo) -> None:
        """
        Recompute the effective parameter field facts from both call-site kinds.

        A parameter with contributions of one kind only takes that kind, because
        a parameter reached only from inside its own recursion cycle is
        constrained only by what that cycle passes it.  Where both kinds
        contribute, the effective fact is their intersection.  A parameter with
        no contribution of either kind stays ANY: nothing is proven about it.
        """
        info.param_fields = [
            _effective_param_fields(external, internal)
            for external, internal in zip(
                info.external_param_fields, info.internal_param_fields, strict=True
            )
        ]

    def _compute_field_facts(
        self,
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> bool:
        """
        Recompute one function's per-value and return constant-field facts.

        Returns True if either changed, so the function's callers are
        re-processed: a caller reads the callee's return fields.

        The per-value maps are computed to a local fixed point because a phi may
        join values defined later in the block order, and a loop's phi joins
        itself.  Every recomputation is a join, so the local iteration shrinks
        and terminates.
        """
        previous_values = info.field_facts
        previous_return = info.return_fields

        value_defs = _value_defs(info.func)
        info.field_facts = self._local_field_facts(info, value_defs, info_of)
        info.return_fields = self._return_fields(info, info.field_facts, info_of)

        return info.field_facts != previous_values or info.return_fields != previous_return

    def _local_field_facts(
        self,
        info: _FunctionInfo,
        value_defs: dict[int, object],
        info_of: dict[int, _FunctionInfo],
    ) -> dict[int, StructFieldFacts]:
        """
        Compute the per-value constant-field maps of one function.

        A value's map is read from the instruction that defines it: a struct
        constructor contributes the fields whose operands are constants, a phi
        joins its incoming values, a parameter reads the parameter's effective
        fact, and a call reads the callee's return fields when exactly one
        function can be reached and that function is not flagged as possibly
        unknown.  Every other definition contributes ANY, which is the sound
        direction: an unproven map forbids no rewrite.

        A loop-carried phi is self-referential, so the maps are iterated to a
        local fixed point rather than read in one pass.
        """
        result: dict[int, StructFieldFacts] = {}
        for value_id in value_defs:
            result[value_id] = ANY_FIELDS

        while True:
            changed = False
            for value_id, definition in value_defs.items():
                facts = self._field_facts_of_definition(
                    info, definition, value_defs, result, info_of
                )
                if facts != result[value_id]:
                    result[value_id] = facts
                    changed = True

            if not changed:
                return result

    def _field_facts_of_definition(
        self,
        info: _FunctionInfo,
        definition: object,
        value_defs: dict[int, object],
        current: dict[int, StructFieldFacts],
        info_of: dict[int, _FunctionInfo],
    ) -> StructFieldFacts:
        """Return the constant-field facts for one defining instruction."""
        if isinstance(definition, MenaiCFGMakeStructInstr):
            return _constant_fields(definition.args, value_defs)

        if isinstance(definition, MenaiCFGPhiInstr):
            joined = ANY_FIELDS
            for incoming, _ in definition.incoming:
                joined = join_fields(joined, current.get(incoming.id, ANY_FIELDS))

            return joined

        if isinstance(definition, MenaiCFGParamInstr):
            if 0 <= definition.index < len(info.param_fields):
                return info.param_fields[definition.index]

            return ANY_FIELDS

        if isinstance(definition, MenaiCFGCallInstr):
            return self._call_result_fields(info, definition.func, info_of)

        return ANY_FIELDS

    @staticmethod
    def _call_result_fields(
        info: _FunctionInfo,
        callee_value: MenaiCFGValue,
        info_of: dict[int, _FunctionInfo],
    ) -> StructFieldFacts:
        """
        Return the constant-field facts of a call's result.

        Only a call with exactly one possible callee, and no chance of reaching
        a function the analysis cannot name, contributes: with more than one
        callee the result is the intersection of their summaries, and the
        unknown flag makes even that unsound.
        """
        callees = info.callee_of_value.get(callee_value.id, set())
        if len(callees) != 1:
            return ANY_FIELDS

        if MenaiCFGInterprocTypeAnalysis._callee_may_be_unknown(info, callee_value.id):
            return ANY_FIELDS

        callee_id = next(iter(callees))
        callee_info = info_of.get(callee_id)
        if callee_info is None:
            return ANY_FIELDS

        return callee_info.return_fields

    def _return_fields(
        self,
        info: _FunctionInfo,
        value_fields: dict[int, StructFieldFacts],
        info_of: dict[int, _FunctionInfo],
    ) -> StructFieldFacts:
        """
        Intersect the constant-field facts of every return path.

        A return terminator returns its value's fields, a tail call returns the
        callee's return fields, and a self loop returns this function's own.  A
        path whose fields are unknown contributes ANY, which clears the result:
        a field is reported only when every path proves it.
        """
        result: StructFieldFacts | None = None
        for block in info.func.blocks:
            term = block.terminator
            if isinstance(term, MenaiCFGReturnTerm):
                path: StructFieldFacts = value_fields.get(term.value.id, ANY_FIELDS)

            elif isinstance(term, MenaiCFGTailCallTerm):
                path = self._call_result_fields(info, term.func, info_of)

            elif isinstance(term, MenaiCFGTailApplyTerm):
                path = ANY_FIELDS

            elif isinstance(term, MenaiCFGSelfLoopTerm):
                path = info.return_fields

            else:
                continue

            result = path if result is None else join_fields(result, path)

        return ANY_FIELDS if result is None else result

    def _propagate_field_args(
        self,
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> set[int]:
        """
        Join each call argument's field facts into the callee's parameters.

        Returns the callees whose parameter facts changed, so the caller can
        re-process them.  `None` records "no call site of this kind yet" and is
        replaced by the first contribution rather than intersected with it.
        """
        changed: set[int] = set()
        for callee_id, args, internal in self._call_sites(info):
            callee_info = info_of.get(callee_id)
            if callee_info is None:
                continue

            contributions = (
                callee_info.internal_param_fields
                if internal
                else callee_info.external_param_fields
            )
            for index, arg in enumerate(args):
                if index >= len(contributions):
                    break

                arg_fields = info.field_facts.get(arg.id, ANY_FIELDS)
                existing = contributions[index]
                combined = arg_fields if existing is None else join_fields(existing, arg_fields)
                if combined != existing:
                    contributions[index] = combined
                    changed.add(callee_id)

        return changed

    def _intra_propagate_memoised(
        self,
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> dict[int, TypeFact]:
        """
        Return the function's per-value facts, recomputing only if its inputs
        changed since the last computation.

        A function's facts are a pure function of three inputs: its parameter
        facts, the return facts of the functions it may call, and its parent's
        per-value facts (read for free variables).  The worklist re-processes a
        function whenever a dependency changed, but a dependency change does not
        always change this function's facts — a caller re-enqueued because a
        callee's return fact moved may still join to the same result.  Skipping
        the recomputation when the inputs are unchanged therefore avoids
        re-deriving facts that cannot have moved.

        This is the only place `value_facts` is written, so the cached facts are
        always the ones the last recomputation produced.
        """
        signature = self._input_signature(info, info_of)
        if signature == info.input_signature:
            return info.value_facts

        facts = self._intra_propagate(info, info.param_facts, info_of)
        info.input_signature = signature
        info.value_facts = facts
        return facts

    @staticmethod
    def _input_signature(
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> object:
        """
        Return a hashable signature of the inputs that determine a function's
        per-value facts.

        The parent's facts enter by their *contents*, for the values this
        function actually captures, and never by the identity of the dict that
        holds them.  The dict is allocated afresh on every recomputation, so a
        replaced-then-freed dict's address is handed to the next one; identity
        would therefore report a changed dict as unchanged as soon as the
        allocator reused an address, leaving this function's facts stale and its
        guards in whatever state the stale facts imply.
        The parent's value-level unknown set is part of the child's inputs too —
        a free variable that captures an unknown-flagged value is itself
        unknown — so it is included directly.
        """
        parent_facts = MenaiCFGInterprocTypeAnalysis._captured_parent_facts(info)
        parent_unknown = (
            frozenset(info.parent.unknown_of_value) if info.parent is not None else frozenset()
        )
        callee_returns = frozenset(
            (callee_id,) + _fact_key(info_of[callee_id].return_fact)
            for callee_id in info.callee_ids
        )
        params = tuple(_fact_key(fact) for fact in info.param_facts)
        unknown_params = tuple(info.param_callee_unknown)
        unknown_values = frozenset(info.unknown_of_value)
        return (params, callee_returns, parent_facts, parent_unknown, unknown_params, unknown_values)

    def _intra_propagate(
        self,
        info: _FunctionInfo,
        param_facts: list[TypeFact],
        info_of: dict[int, _FunctionInfo],
    ) -> dict[int, TypeFact]:
        """
        Compute the type fact of every SSA value in a function, given the
        assumed parameter facts.

        Iterates to a fixed point so that phi nodes with back-edge inputs
        converge.  Struct-is-instance? branch refinement is applied by
        treating the true-edge successor's incoming facts as refined.
        """
        func = info.func
        facts: dict[int, TypeFact] = {}
        value_defs = _value_defs(func)
        preds_by_block = predecessors_by_block(func)

        while True:
            changed = False
            for block in func.blocks:
                # Merge the global per-value facts with this block's incoming
                # facts, block-local winning.  A phi's incoming value may be
                # defined in a block that dominates a predecessor rather than
                # in the predecessor itself, so it is absent from the
                # predecessor's outgoing facts; without the global facts the
                # phi would join it as BOTTOM and lose a proven type.  A value
                # refined by a struct-is-instance? branch exists only in the
                # block-local facts, which therefore take precedence.
                block_facts = dict(facts)
                block_facts.update(self._block_incoming(
                    block, preds_by_block, facts, param_facts, value_defs, info,
                ))
                for instr in block.instrs:
                    if not isinstance(instr, _VALUE_INSTR_TYPES):
                        continue

                    new_fact = self._instr_fact(
                        instr, block_facts, param_facts, info, info_of, value_defs,
                    )
                    new_fact = limit_fact_depth(new_fact)
                    block_facts[instr.result.id] = new_fact
                    if facts.get(instr.result.id) != new_fact:
                        facts[instr.result.id] = new_fact
                        changed = True

            if not changed:
                break

        return facts

    def _block_incoming(
        self,
        block: MenaiCFGBlock,
        preds_by_block: dict[int, list[MenaiCFGBlock]],
        facts: dict[int, TypeFact],
        param_facts: list[TypeFact],
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> dict[int, TypeFact]:
        """
        Compute the incoming facts for a block: parameter facts for the entry
        block, and the join of predecessor outgoing facts otherwise.

        A value defined in any predecessor is included with its fact from
        that predecessor, joined with its fact from any other predecessor that
        also defines it.  A value defined in only one predecessor is therefore
        still visible, which a phi node needs to join its incoming values
        correctly; dropping it would make the phi's fact too precise.

        A block reached from a struct-is-instance? true edge inherits the
        refined struct type of the predicate's argument.
        """
        preds = preds_by_block[block.id]
        if not preds:
            return self._entry_facts(block, param_facts)

        result: dict[int, TypeFact] = {}
        for pred in preds:
            pred_facts = self._outgoing_facts(pred, facts)
            refinement = self._true_edge_refinement(pred, block, value_defs, info)
            if refinement is not None:
                val_id, refined = refinement
                pred_facts = dict(pred_facts)
                pred_facts[val_id] = refined

            for val_id, fact in pred_facts.items():
                if val_id in result:
                    result[val_id] = join(result[val_id], fact)

                else:
                    result[val_id] = fact

        return result

    @staticmethod
    def _entry_facts(
        block: MenaiCFGBlock,
        param_facts: list[TypeFact],
    ) -> dict[int, TypeFact]:
        """Map each parameter instruction in the entry block to its assumed fact."""
        result: dict[int, TypeFact] = {}
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGParamInstr) and instr.index < len(param_facts):
                result[instr.result.id] = param_facts[instr.index]

        return result

    @staticmethod
    def _outgoing_facts(
        block: MenaiCFGBlock,
        facts: dict[int, TypeFact],
    ) -> dict[int, TypeFact]:
        """Return the facts established by a block's instructions."""
        result: dict[int, TypeFact] = {}
        for instr in block.instrs:
            if not isinstance(instr, _VALUE_INSTR_TYPES):
                continue

            fact = facts.get(instr.result.id)
            if fact is not None:
                result[instr.result.id] = fact

        return result

    def _true_edge_refinement(
        self,
        pred: MenaiCFGBlock,
        succ: MenaiCFGBlock,
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> tuple[int, TypeFact] | None:
        """
        If pred branches to succ on the true edge and the condition is
        (struct-is-instance? v TypeName) or (enum-is-instance? v TypeName),
        return (v.id, Known(kind, type)).

        The type is resolved from the test's type argument, which may be a
        constant (a type declared in this function) or a free variable (a type
        declared in an enclosing function or imported).

        The condition may also be a phi that joins an instance-test result with
        constant #f values, which is the shape an (and ...) guard lowers to.  On
        the true edge only the instance-test branch can have been taken, so the
        refinement holds there too.
        """
        term = pred.terminator
        if not isinstance(term, MenaiCFGBranchTerm) or term.true_block != succ.id:
            return None

        cond_instr = value_defs.get(term.cond.id)
        if isinstance(cond_instr, MenaiCFGPhiInstr):
            return self._phi_true_edge_refinement(cond_instr, value_defs, info)

        return self._instance_test_refinement(cond_instr, value_defs, info)

    def _instance_test_refinement(
        self,
        instr: object,
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> tuple[int, TypeFact] | None:
        """
        If instr is an instance test whose type argument resolves to a type,
        return (v.id, Known(kind, type)), else None.

        Two instance tests are recognised, and they are exact mirrors of one
        another:

          (struct-is-instance? v TypeName) -> Known('struct', struct_type)
          (enum-is-instance? v TypeName)   -> Known('enum', enum_type)

        The type argument is resolved through the enclosing lexical scope in
        both cases, and the resolution is recorded on the context so that the
        corresponding fold pass reads the same type the analysis used rather
        than re-deriving it and drifting.
        """
        if not isinstance(instr, MenaiCFGBuiltinInstr) or len(instr.args) != 2:
            return None

        if instr.op == 'struct-is-instance?':
            struct_type = self._struct_type_of_value(instr.args[1].id, value_defs, info)
            if struct_type is not None:
                if self._context is not None:
                    self._context.record_struct_type_of_test(
                        info.func, instr.args[1].id, struct_type,
                    )

                return instr.args[0].id, TypeFact(kind='struct', struct_type=struct_type)

        elif instr.op == 'enum-is-instance?':
            enum_type = self._enum_type_of_value(instr.args[1].id, value_defs, info)
            if enum_type is not None:
                if self._context is not None:
                    self._context.record_enum_type_of_test(
                        info.func, instr.args[1].id, enum_type,
                    )

                return instr.args[0].id, TypeFact(kind='enum', enum_type=enum_type)

        return None

    def _phi_true_edge_refinement(
        self,
        phi: MenaiCFGPhiInstr,
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> tuple[int, TypeFact] | None:
        """
        Refine through a phi that joins an instance-test result with #f.

        This is the shape an (and (kind? v) (X-is-instance? v T)) guard lowers
        to: the kind test guards the instance test, and the two are joined by a
        phi.  The true edge can only have been reached through the instance-test
        branch, because the other incoming values are constant #f, so the
        refinement is sound.  Both the struct and enum guards have this shape.

        Requires exactly one incoming value to be an instance-test result and
        every other incoming value to be a constant false.
        """
        refinement: tuple[int, TypeFact] | None = None
        for incoming_val, _ in phi.incoming:
            candidate = self._instance_test_refinement(
                value_defs.get(incoming_val.id), value_defs, info,
            )
            if candidate is not None:
                if refinement is not None:
                    return None

                refinement = candidate
                continue

            if not self._is_constant_false(value_defs.get(incoming_val.id)):
                return None

        return refinement

    @staticmethod
    def _is_constant_false(instr: object) -> bool:
        """Return True if instr defines the constant #f."""
        return (
            isinstance(instr, MenaiCFGConstInstr)
            and isinstance(instr.value, MenaiBoolean)
            and not instr.value.value
        )

    def _instr_fact(
        self,
        instr: object,
        facts: dict[int, TypeFact],
        param_facts: list[TypeFact],
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """Determine the result fact of a single instruction."""
        if isinstance(instr, MenaiCFGConstInstr):
            return self._constant_fact(instr.value)

        if isinstance(instr, MenaiCFGMakeStructInstr):
            return TypeFact(kind='struct', struct_type=instr.struct_type)

        if isinstance(instr, MenaiCFGMakeEnumInstr):
            return TypeFact(kind='enum', enum_type=instr.enum_type)

        if isinstance(instr, MenaiCFGMakeClosureInstr):
            # A make-closure result is always a function.  Leaving it at BOTTOM
            # is not just imprecise: BOTTOM is the join identity, so a container
            # holding a closure loses the entry's fact, and a dict-get whose key
            # is unknown then joins out to the default alone — which reports a
            # proven #none and lets predicate folding delete the arm that reads
            # the closure.
            return TypeFact(kind='function')

        if isinstance(instr, MenaiCFGStructGetIndexedInstr):
            return ANY

        if isinstance(instr, MenaiCFGStructWithIndexedInstr):
            receiver = facts.get(instr.struct.id, BOTTOM)
            if receiver.kind == 'struct':
                return receiver

            return ANY

        if isinstance(instr, MenaiCFGMakeListInstr):
            return TypeFact(kind='list', container=ContainerFact(
                element=self._element_join(instr.args, facts),
            ))

        if isinstance(instr, MenaiCFGMakeVectorInstr):
            return TypeFact(kind='vector', container=ContainerFact(
                element=self._element_join(instr.args, facts),
            ))

        if isinstance(instr, MenaiCFGMakeSetInstr):
            return TypeFact(kind='set', container=ContainerFact(
                element=self._element_join(instr.args, facts),
            ))

        if isinstance(instr, MenaiCFGMakeDictInstr):
            return TypeFact(kind='dict', container=self._dict_container(
                instr.pairs, facts, value_defs,
            ))

        if isinstance(instr, MenaiCFGPhiInstr):
            return self._phi_fact(instr, facts)

        if isinstance(instr, MenaiCFGParamInstr):
            if instr.index < len(param_facts):
                fact = param_facts[instr.index]
                if (
                    info.func.is_variadic
                    and instr.index == info.func.param_count() - 1
                    and fact.container is not None
                ):
                    # A rest parameter's element fact is not propagated
                    # reliably across every call site, so it is treated as
                    # unknown.  A read out of it keeps its guard.
                    return TypeFact(kind=fact.kind)

                return fact

            return BOTTOM

        if isinstance(instr, MenaiCFGFreeVarInstr):
            return self._free_var_fact(instr, info)

        if isinstance(instr, MenaiCFGCallInstr):
            callees = info.callee_of_value.get(instr.func.id, set())
            if not callees or self._callee_may_be_unknown(info, instr.func.id):
                # The callee could not be resolved, or it is a parameter that
                # may also denote a function the analysis cannot see.  Either
                # way the call may reach any function and return a value of any
                # type.  This is ANY, not BOTTOM: BOTTOM is the join identity,
                # so returning it would let a known return type from another
                # path survive the join and be reported as proven.
                return ANY

            result = BOTTOM
            for callee_id in callees:
                result = join(result, info_of[callee_id].return_fact)

            return result

        if isinstance(instr, MenaiCFGApplyInstr):
            return self._apply_result_fact(instr.func, info, info_of)

        if isinstance(instr, MenaiCFGBuiltinInstr):
            return self._builtin_fact(instr, facts, value_defs)

        return BOTTOM

    def _apply_result_fact(
        self,
        func_value: MenaiCFGValue,
        info: _FunctionInfo,
        info_of: dict[int, _FunctionInfo],
    ) -> TypeFact:
        """
        Return the fact of the value an apply produces.

        An apply calls `func_value` with a list of arguments, so its result is
        whatever that callee returns: the same fact a direct call contributes,
        read from the callee's return fact.  An apply is not a call site for
        argument propagation — a list of arguments cannot be mapped onto
        parameters — but it is one for the result, which is why the callee's
        return fact is read here rather than through _call_sites.

        An unresolved callee, or one that may also denote a function the
        analysis cannot see, contributes ANY rather than BOTTOM.  BOTTOM is the
        join identity, so returning it would let a proven return type from
        another path survive the join and be reported as proven.
        """
        callees = info.callee_of_value.get(func_value.id, set())
        if not callees or self._callee_may_be_unknown(info, func_value.id):
            return ANY

        result = BOTTOM
        for callee_id in callees:
            result = join(result, info_of[callee_id].return_fact)

        return result

    @staticmethod
    def _callee_may_be_unknown(info: _FunctionInfo, callee_value_id: int) -> bool:
        """
        Return True if a call's callee value may denote an unnamed function.

        A value is unknown when it is flagged in `unknown_of_value` (a phi or
        container that may hold a function the analysis cannot name, or a
        parameter so flagged), or when it is a parameter whose unknown flag was
        set after the callee fixed point ran (by `_saturate_unknown_callees` or
        `_saturate_escaped`).  A call through such a value must be treated as
        returning ANY even though the known subset is non-empty.
        """
        if callee_value_id in info.unknown_of_value:
            return True

        for block in info.func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGParamInstr) and instr.result.id == callee_value_id:
                    return (
                        instr.index < len(info.param_callee_unknown)
                        and info.param_callee_unknown[instr.index]
                    )

        return False

    def _free_var_fact(self, instr: MenaiCFGFreeVarInstr, info: _FunctionInfo) -> TypeFact:
        """
        Derive a free variable's fact from the parent value it captures.

        A free variable is a value captured from the enclosing function.  Its
        type is exactly the type of the parent value that fills its capture
        slot, so the fact is read from the parent's cached per-value facts.

        A free variable's index is a position in the child function's free_vars
        list, which is ordered sibling free vars first, then outer free vars.
        The make_closure instruction's captures hold only the outer captures,
        so captures[i] corresponds to free_vars[len(free_vars) - len(captures)
        + i].  A sibling free var is not in the captures list; it is installed
        by the PATCH_CLOSURE whose capture_index equals the free var's index.

        Returns BOTTOM when the parent is unknown, the capture cannot be
        located, or the parent's fact for the captured value is not yet known.
        """
        parent = info.parent
        parent_closure = info.parent_closure
        if parent is None or parent_closure is None:
            return BOTTOM

        captured = self._captured_parent_value(instr, parent_closure, parent)
        if captured is None:
            return BOTTOM

        return parent.value_facts.get(captured.id, BOTTOM)

    @staticmethod
    def _captured_parent_facts(info: _FunctionInfo) -> frozenset[tuple[object, ...]]:
        """
        Return the parent facts this function's free variables read.

        This is the captured value id and fact key for every free variable,
        which is exactly the part of the parent's per-value facts this function
        derives its own facts from.  It is a pure function of the program's
        shape and the parent's current facts, so a change to either is visible
        in a comparison, and no object identity is involved.

        The captured value ids are the same on every call, so they are memoised
        on the function's info; only the facts are re-read.
        """
        parent = info.parent
        parent_closure = info.parent_closure
        if parent is None or parent_closure is None:
            return frozenset()

        if info.captured_parent_ids is None:
            captured_ids: list[int] = []
            for block in info.func.blocks:
                for instr in block.instrs:
                    if not isinstance(instr, MenaiCFGFreeVarInstr):
                        continue

                    captured = MenaiCFGInterprocTypeAnalysis._captured_parent_value(
                        instr, parent_closure, parent,
                    )
                    if captured is not None:
                        captured_ids.append(captured.id)

            info.captured_parent_ids = tuple(captured_ids)

        return frozenset(
            (value_id,) + _fact_key(parent.value_facts.get(value_id, BOTTOM))
            for value_id in info.captured_parent_ids
        )

    @staticmethod
    def _captured_parent_value(
        instr: MenaiCFGFreeVarInstr,
        parent_closure: MenaiCFGMakeClosureInstr,
        parent: _FunctionInfo,
    ) -> MenaiCFGValue | None:
        """
        Return the parent SSA value that fills a free variable's capture slot.

        Outer free vars are read from the make_closure's captures list.  A
        sibling free var is read from the PATCH_CLOSURE that installs it, which
        is identified by the closure value and the free var's index.
        """
        free_vars = parent_closure.function.free_vars
        captures = parent_closure.captures
        outer_start = len(free_vars) - len(captures)

        if instr.index >= outer_start:
            return captures[instr.index - outer_start]

        for block in parent.func.blocks:
            for patch_instr in block.instrs:
                if (
                    isinstance(patch_instr, MenaiCFGPatchClosureInstr)
                    and patch_instr.closure.id == parent_closure.result.id
                    and patch_instr.capture_index == instr.index
                ):
                    return patch_instr.value

        return None

    def _struct_type_of_value(
        self,
        value_id: int,
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> MenaiStructType | None:
        """
        Resolve an SSA value to the MenaiStructType it names, where it can be
        resolved.

        The structtype argument of a struct-is-instance? test is a name
        reference, so it is either a constant (a struct declared in the same
        function) or a free variable (a struct declared in an enclosing
        function or imported).  A free variable is resolved through the parent
        value it captures, mirroring `_free_var_fact`; a phi whose incoming
        values all name the same struct type is resolved to that type.

        Returns None when the value does not name a single struct type.
        """
        instr = value_defs.get(value_id)
        if isinstance(instr, MenaiCFGConstInstr) and isinstance(instr.value, MenaiStructType):
            return instr.value

        if isinstance(instr, MenaiCFGFreeVarInstr):
            parent = info.parent
            parent_closure = info.parent_closure
            if parent is None or parent_closure is None:
                return None

            captured = self._captured_parent_value(instr, parent_closure, parent)
            if captured is None:
                return None

            return self._struct_type_of_value(captured.id, _value_defs(parent.func), parent)

        if isinstance(instr, MenaiCFGPhiInstr):
            result: MenaiStructType | None = None
            for incoming_val, _ in instr.incoming:
                resolved = self._struct_type_of_value(incoming_val.id, value_defs, info)
                if resolved is None:
                    return None

                if result is None:
                    result = resolved

                elif result is not resolved:
                    return None

            return result

        return None

    def _enum_type_of_value(
        self,
        value_id: int,
        value_defs: dict[int, object],
        info: _FunctionInfo,
    ) -> MenaiEnumType | None:
        """
        Resolve an SSA value to the MenaiEnumType it names, where it can be
        resolved.

        The enumtype argument of an enum-is-instance? test is a name reference,
        exactly as the structtype argument of a struct-is-instance? test is, so
        it is either a constant (an enum declared in the same function) or a
        free variable (an enum declared in an enclosing function or imported).
        A free variable is resolved through the parent value it captures,
        mirroring `_free_var_fact`; a phi whose incoming values all name the
        same enum type is resolved to that type.

        Returns None when the value does not name a single enum type.
        """
        instr = value_defs.get(value_id)
        if isinstance(instr, MenaiCFGConstInstr) and isinstance(instr.value, MenaiEnumType):
            return instr.value

        if isinstance(instr, MenaiCFGFreeVarInstr):
            parent = info.parent
            parent_closure = info.parent_closure
            if parent is None or parent_closure is None:
                return None

            captured = self._captured_parent_value(instr, parent_closure, parent)
            if captured is None:
                return None

            return self._enum_type_of_value(captured.id, _value_defs(parent.func), parent)

        if isinstance(instr, MenaiCFGPhiInstr):
            result: MenaiEnumType | None = None
            for incoming_val, _ in instr.incoming:
                resolved = self._enum_type_of_value(incoming_val.id, value_defs, info)
                if resolved is None:
                    return None

                if result is None:
                    result = resolved

                elif result is not resolved:
                    return None

            return result

        return None

    @staticmethod
    def _phi_fact(instr: MenaiCFGPhiInstr, facts: dict[int, TypeFact]) -> TypeFact:
        """Join the facts of a phi node's incoming values."""
        result = BOTTOM
        for incoming_val, _ in instr.incoming:
            result = join(result, facts.get(incoming_val.id, BOTTOM))

        return result

    @staticmethod
    def _element_join(args: tuple[MenaiCFGValue, ...], facts: dict[int, TypeFact]) -> TypeFact:
        """Join the facts of a container constructor's operand values."""
        element = BOTTOM
        for arg in args:
            element = join(element, facts.get(arg.id, BOTTOM))

        return element

    @staticmethod
    def _constant_value(value: MenaiCFGValue, value_defs: dict[int, object]) -> MenaiValue | None:
        """Return the constant a value is defined by, or None when it is not a constant."""
        definition = value_defs.get(value.id)
        if isinstance(definition, MenaiCFGConstInstr):
            return definition.value

        return None

    def _dict_container(
        self,
        pairs: tuple[tuple[MenaiCFGValue, MenaiCFGValue], ...],
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> ContainerFact:
        """Return the container component of a dict constructor."""
        element = BOTTOM
        entries: dict[str, tuple[MenaiValue, TypeFact]] = {}
        complete = True
        for key_value, item_value in pairs:
            item_fact = facts.get(item_value.id, BOTTOM)
            element = join(element, item_fact)
            key = self._constant_value(key_value, value_defs)
            if key is None:
                complete = False
                continue

            entries[repr(key)] = (key, item_fact)

        return ContainerFact(
            element=element,
            entries=tuple(sorted(entries.values(), key=lambda item: repr(item[0]))),
            complete=complete,
        )

    def _builtin_fact(
        self,
        instr: MenaiCFGBuiltinInstr,
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """
        Determine a builtin's result fact from its type signature and transfers.

        For struct-preserving operations the result carries the receiver's
        struct type, which the signature alone cannot express.  A container
        read returns the receiver's element or entry fact, and a constructor or
        update records what it stores, so a value read out of a container is
        typed where the container's contents are known.
        """
        if instr.op in _ELEMENT_READ_OPS and instr.args:
            receiver = facts.get(instr.args[0].id, BOTTOM)
            if instr.op == 'dict-get':
                return self._dict_get_fact(instr, receiver, facts, value_defs)

            return receiver.element_fact()

        if instr.op == 'dict-get' and len(instr.args) >= 3:
            receiver = facts.get(instr.args[0].id, BOTTOM)
            return self._dict_get_fact(instr, receiver, facts, value_defs)

        if instr.op in _STRUCT_PRESERVING_OPS and instr.args:
            receiver = facts.get(instr.args[0].id, BOTTOM)
            if receiver.kind == 'struct':
                return receiver

        result_kind = _CONTAINER_RESULT_KIND.get(instr.op)
        if result_kind is not None:
            return self._container_result_fact(instr, result_kind, facts, value_defs)

        sig = BUILTIN_TYPE_SIGNATURES.get(instr.op)
        if sig is not None and sig[1] is not None:
            return TypeFact(kind=sig[1])

        # The result type is genuinely unknown (e.g. dict-get,
        # list-first return a value whose type depends on the input), so the
        # result could be anything: ANY, not BOTTOM.
        return ANY

    def _dict_get_fact(
        self,
        instr: MenaiCFGBuiltinInstr,
        receiver: TypeFact,
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """Return a dict-get result: the entry or element fact joined with the default."""
        default = facts.get(instr.args[2].id, BOTTOM) if len(instr.args) >= 3 else BOTTOM
        key = self._constant_value(instr.args[1], value_defs)
        if key is not None:
            exact = receiver.exact_entry_fact(key, default)
            if exact is not None:
                return exact

        entry = receiver.element_fact() if key is None else receiver.entry_fact(key)
        return join(default, entry)

    def _container_result_fact(
        self,
        instr: MenaiCFGBuiltinInstr,
        result_kind: str,
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """Return the result fact of a container constructor, update or conversion."""
        op = instr.op
        args = instr.args

        if op in {'list', 'vector', 'set'}:
            return TypeFact(kind=result_kind, container=ContainerFact(
                element=self._element_join(args, facts),
            ))

        if op == 'dict':
            pairs = tuple(zip(args[0::2], args[1::2]))
            return TypeFact(kind='dict', container=self._dict_container(pairs, facts, value_defs))

        if op == 'vector-fill' and len(args) >= 2:
            count = self._constant_value(args[0], value_defs)
            empty = isinstance(count, MenaiInteger) and count.value == 0
            element = BOTTOM if empty else facts.get(args[1].id, BOTTOM)
            return TypeFact(kind='vector', container=ContainerFact(element=element))

        receiver = facts.get(args[0].id, BOTTOM) if args else BOTTOM
        if op in _ELEMENT_PRESERVING_OPS:
            return TypeFact(kind=result_kind, container=receiver.container)

        if op in _ELEMENT_ADD_OPS:
            value = facts.get(args[-1].id, BOTTOM)
            element = join(receiver.element_fact(), value)
            return TypeFact(kind=result_kind, container=ContainerFact(element=element))

        if op in {'list-concat', 'vector-concat'} and len(args) >= 2:
            other = facts.get(args[1].id, BOTTOM)
            element = join(receiver.element_fact(), other.element_fact())
            return TypeFact(kind=result_kind, container=ContainerFact(element=element))

        if op in {'set-union', 'set-intersection', 'set-difference'} and len(args) >= 2:
            other = facts.get(args[1].id, BOTTOM)
            element = join(receiver.element_fact(), other.element_fact())
            return TypeFact(kind='set', container=ContainerFact(element=element))

        if op == 'dict-with' and len(args) >= 3:
            return self._dict_with_fact(receiver, args, facts, value_defs)

        if op == 'dict-without' and len(args) >= 2:
            return self._dict_without_fact(receiver, args, value_defs)

        if op == 'dict-merge' and len(args) >= 2:
            other = facts.get(args[1].id, BOTTOM)
            if other.is_bottom():
                return BOTTOM

            return TypeFact(kind='dict', container=join_container(receiver.container, other.container))

        if op in _ELEMENT_KIND_OPS:
            return TypeFact(kind=result_kind, container=ContainerFact(
                element=TypeFact(kind=_ELEMENT_KIND_OPS[op]),
            ))

        return TypeFact(kind=result_kind)

    def _dict_with_fact(
        self,
        receiver: TypeFact,
        args: tuple[MenaiCFGValue, ...],
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """Return the fact of a dict-with result, recording the stored value."""
        value = facts.get(args[2].id, BOTTOM)
        container = receiver.container
        if container is None:
            return TypeFact(kind='dict', container=ContainerFact(element=ANY))

        key = self._constant_value(args[1], value_defs)
        if key is not None:
            merged = {repr(entry_key): (entry_key, entry_value)
                      for entry_key, entry_value in container.entries}
            merged[repr(key)] = (key, value)
            entries = tuple(sorted(merged.values(), key=lambda item: repr(item[0])))

        else:
            entries = tuple((entry_key, join(entry_value, value))
                            for entry_key, entry_value in container.entries)

        return TypeFact(kind='dict', container=ContainerFact(
            element=join(container.element, value),
            entries=entries,
            complete=container.complete if key is not None else False,
        ))

    def _dict_without_fact(
        self,
        receiver: TypeFact,
        args: tuple[MenaiCFGValue, ...],
        value_defs: dict[int, object],
    ) -> TypeFact:
        """Return the fact of a dict-without result."""
        container = receiver.container
        if container is None:
            return TypeFact(kind='dict')

        key = self._constant_value(args[1], value_defs)
        if key is None:
            return TypeFact(kind='dict', container=ContainerFact(
                element=container.element,
                entries=container.entries,
                complete=False,
            ))

        entries = tuple((entry_key, entry_value)
                        for entry_key, entry_value in container.entries
                        if entry_key != key)
        return TypeFact(kind='dict', container=ContainerFact(
            element=container.element,
            entries=entries,
            complete=container.complete,
        ))

    def _rewrite_field_access(
        self,
        info: _FunctionInfo,
        facts: dict[int, TypeFact],
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Rewrite struct-get/struct-with calls to their index-based forms where the
        receiver's struct type and the field index are both known.

        The receiver's type is read from the block-local facts, not the global
        per-value facts: a receiver whose type is proven only by a
        struct-is-instance? branch refinement has no definition-site fact, so
        the refinement must be visible here for the rewrite to fire.

        Returns the (possibly new) function and whether any instruction was
        rewritten.
        """
        func = info.func
        changed = False
        value_defs = _value_defs(func)
        preds_by_block = predecessors_by_block(func)
        orphaned_symbols: set[int] = set()
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            # Merge the global per-value facts with this block's incoming facts,
            # block-local winning: a value defined in this block has only a
            # global fact, while a value refined by a struct-is-instance? branch
            # has a refined fact that exists only in the block-local facts.
            block_facts = dict(facts)
            block_facts.update(self._block_incoming(
                block, preds_by_block, facts, info.param_facts, value_defs, info,
            ))
            new_instrs: list = []
            for instr in block.instrs:
                if not isinstance(instr, MenaiCFGBuiltinInstr):
                    new_instrs.append(instr)
                    continue

                if instr.op not in _FIELD_BY_SYMBOL_OPS:
                    new_instrs.append(instr)
                    continue

                index = self._resolve_field_index(instr, block_facts, value_defs)
                if index is None:
                    new_instrs.append(instr)
                    continue

                # A field the receiver is proven to hold a constant in is
                # replaced by that constant.  Nothing is left behind: the access
                # disappears rather than becoming an unreachable arm, and the
                # constant instructions feeding it are removed below when they
                # lose their last use.
                #
                # Only a constant that arrived across a function boundary folds
                # here, as a call's result or a parameter's argument.  A struct
                # this function constructs itself is left alone: nothing is
                # learned from it that the constructor does not already state,
                # and reading one is how a program hides a value from the
                # constant folder, which the opcode tests depend on.
                constant = self._foldable_field_constant(info, instr, index, value_defs)
                if constant is not None:
                    orphaned_symbols.add(instr.args[1].id)
                    new_instrs.append(MenaiCFGConstInstr(result=instr.result, value=constant))
                    changed = True
                    continue

                # The symbol argument is replaced by the resolved index, so the
                # constant instruction that defined it may become dead.  Record
                # it; it is removed below if no other instruction still uses it.
                orphaned_symbols.add(instr.args[1].id)

                if instr.op == 'struct-get':
                    new_instrs.append(MenaiCFGStructGetIndexedInstr(
                        result=instr.result,
                        struct=instr.args[0],
                        index=index,
                    ))

                else:
                    new_instrs.append(MenaiCFGStructWithIndexedInstr(
                        result=instr.result,
                        struct=instr.args[0],
                        index=index,
                        value=instr.args[2],
                    ))

                changed = True

            new_blocks.append(replace(block, instrs=tuple(new_instrs)))

        if not changed:
            return func, False

        func = replace(func, blocks=tuple(new_blocks))
        if orphaned_symbols:
            func = self._remove_dead_consts(func, orphaned_symbols)

        return func, True

    def _foldable_field_constant(
        self,
        info: _FunctionInfo,
        instr: MenaiCFGBuiltinInstr,
        index: int,
        value_defs: dict[int, object],
    ) -> MenaiValue | None:
        """
        Return the constant a struct-get's field is proven to hold, or None.

        `index` is the field the access resolved to.  A constant is reported
        only when it arrived across a function boundary: the receiver is a
        parameter, a loop-carried phi, or a call's result.  A struct this
        function constructs itself is not folded, because its constructor
        already states the value where it is written and reading it back is a
        way to keep a value opaque to the constant folder.

        The lookup is transitive where it matters.  A call result's fields are
        the callee's return fields and a phi's are the intersection of its
        incoming values', so `_field_facts_of_definition` has already followed
        the chain of boundaries; this method only checks where it started.
        """
        if instr.op != 'struct-get':
            return None

        receiver = instr.args[0]
        if isinstance(value_defs.get(receiver.id), MenaiCFGMakeStructInstr):
            return None

        return info.field_facts.get(receiver.id, ANY_FIELDS).get(index)

    @staticmethod
    def _remove_dead_consts(
        func: MenaiCFGFunction,
        candidates: set[int],
    ) -> MenaiCFGFunction:
        """
        Remove constant instructions defining an orphaned value that has no
        remaining uses anywhere in the function.

        A candidate is only removed when nothing else references its value id,
        so a constant that is still live (or shared) is left in place.  This is
        a pure optimisation: the removed instructions are constant loads whose
        result is never observed.
        """
        referenced = _referenced_value_ids(func)
        dead = candidates - referenced
        if not dead:
            return func

        return replace(
            func,
            blocks=tuple(
                replace(
                    block,
                    instrs=tuple(
                        instr for instr in block.instrs
                        if not (
                            isinstance(instr, MenaiCFGConstInstr)
                            and instr.result.id in dead
                        )
                    ),
                )
                for block in func.blocks
            ),
        )

    @staticmethod
    def _resolve_field_index(
        instr: MenaiCFGBuiltinInstr,
        facts: dict[int, TypeFact],
        value_defs: dict[int, object],
    ) -> int | None:
        """
        Return the constant field index for a struct-get/struct-with call, or
        None if the receiver's struct type or the field name is not known.
        """
        if len(instr.args) < 2:
            return None

        receiver_fact = facts.get(instr.args[0].id, BOTTOM)
        if receiver_fact.kind != 'struct' or receiver_fact.struct_type is None:
            return None

        field_instr = value_defs.get(instr.args[1].id)
        if not isinstance(field_instr, MenaiCFGConstInstr) or not isinstance(field_instr.value, MenaiSymbol):
            return None

        try:
            return receiver_fact.struct_type.field_index(field_instr.value.name)

        except KeyError:
            return None


def _parent_map(
    root: MenaiCFGFunction,
) -> dict[int, tuple[MenaiCFGFunction, MenaiCFGMakeClosureInstr]]:
    """
    Map each function id to the function and make_closure instruction that
    create it.  The root has no entry.
    """
    result: dict[int, tuple[MenaiCFGFunction, MenaiCFGMakeClosureInstr]] = {}
    for func in collect_functions(root):
        for block in func.blocks:
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    result[id(instr.function)] = (func, instr)

    return result


def _rebuild_function_tree(
    root: MenaiCFGFunction,
    rewritten: dict[int, MenaiCFGFunction],
) -> MenaiCFGFunction:
    """
    Rebuild a function tree, substituting rewritten functions.

    `rewritten` maps the id of an original function to its rewritten
    replacement.  Each function's blocks are rebuilt with any MakeClosure
    instruction's nested function replaced by its rewritten form, and the
    function itself is replaced by its rewritten form when present.  The
    rewrite only changes block contents, never the tree's shape, so the
    substitution is a straight walk of the original tree.
    """
    def rebuild(func: MenaiCFGFunction) -> MenaiCFGFunction:
        original_id = id(func)
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            new_instrs = []
            block_changed = False
            for instr in block.instrs:
                if isinstance(instr, MenaiCFGMakeClosureInstr):
                    new_child = rebuild(instr.function)
                    if new_child is not instr.function:
                        instr = MenaiCFGMakeClosureInstr(
                            result=instr.result,
                            function=new_child,
                            captures=instr.captures,
                            needs_patching=instr.needs_patching,
                        )
                        block_changed = True

                new_instrs.append(instr)

            if block_changed:
                block = replace(block, instrs=tuple(new_instrs))

            new_blocks.append(block)

        func = replace(func, blocks=tuple(new_blocks))
        return rewritten.get(original_id, func)

    return rebuild(root)


def _free_var_callee(
    instr: MenaiCFGFreeVarInstr,
    parent_closure: MenaiCFGMakeClosureInstr,
    parent_callees: dict[int, set[int]],
    name_of: dict[int, str | None],
) -> set[int]:
    """
    Resolve a free variable to the functions its capture may denote.

    A free variable's index is a position in the child function's free_vars
    list.  The list is ordered sibling free vars first, then outer free vars.
    The make_closure instruction's captures are the outer captures, and the
    codegen places them in the tail of the slot range, so captures[i]
    corresponds to free_vars[len(free_vars) - len(captures) + i].

    Sibling free vars are not in the captures list; they are installed by
    PATCH_CLOSURE after all sibling closures exist.  A sibling free var is
    resolved by finding the parent value that may denote a function of the same
    name.  `name_of` maps a function id to its binding name for that lookup.
    """
    free_vars = parent_closure.function.free_vars
    captures = parent_closure.captures
    outer_start = len(free_vars) - len(captures)

    if instr.index >= outer_start:
        captured = captures[instr.index - outer_start]
        return set(parent_callees.get(captured.id, set()))

    result: set[int] = set()
    for callees in parent_callees.values():
        for func_id in callees:
            if name_of.get(func_id) == instr.var_name:
                result.add(func_id)

    return result


def _free_var_unknown(instr: MenaiCFGFreeVarInstr, info: _FunctionInfo) -> bool:
    """
    Return True if a free variable may denote an unnamed function.

    An outer capture mirrors the parent value that fills its capture slot: the
    free variable denotes whatever that value denotes, so it is unknown exactly
    when that value is.  `_free_var_callee` resolves the slot the same way, and
    the two must agree or the flag would describe a different value from the one
    the known set was taken from.

    A sibling free variable names a $letrec sibling by name, and a sibling
    binding is a closure created in the parent: exactly one known function, so it
    is never unknown.  If its capture could not be resolved at all, its known set
    is empty and the parameter it is passed to is flagged unknown by
    `_flag_unknown_args`, which covers that case without a flag here.
    """
    if info.parent is None or info.parent_closure is None:
        return False

    parent_closure = info.parent_closure
    free_vars = parent_closure.function.free_vars
    outer_start = len(free_vars) - len(parent_closure.captures)
    if instr.index < outer_start:
        return False

    captured = parent_closure.captures[instr.index - outer_start]
    return captured.id in info.parent.unknown_of_value


def _union_of_args(
    args: tuple[MenaiCFGValue, ...],
    callee_of_value: dict[int, set[int]],
) -> set[int]:
    """Return the union of the functions a sequence of values may denote."""
    result: set[int] = set()
    for arg in args:
        result |= callee_of_value.get(arg.id, set())

    return result


def _escaping_value_ids(
    func: MenaiCFGFunction,
    callee_of_value: dict[int, set[int]],
) -> set[int]:
    """
    Return the ids of the values in `func` that occupy an escaping position.

    A value escapes when it can be invoked by code the analysis cannot see.
    That is the case when it is:

      - the callee of a call or apply whose callee is not resolved: the value is
        invoked there, and the analysis cannot see the call site;
      - an argument to a call or apply whose callee is not resolved, because the
        unresolved callee may invoke it;
      - a returned value, because the caller may invoke it.  This includes the
        module body's result, which the host receives and may invoke.

    A resolved call is not an escape: the analysis sees that call site, so the
    callee is a known function whose parameters are propagated normally, and the
    arguments reach known parameters.  If a resolved callee itself escapes for
    some other reason, its parameters are degraded and the degradation reaches
    the arguments through the ordinary fixed point.

    A value installed into a closure's capture slot does not escape by itself:
    it becomes reachable from the closure, and escapes only if the closure does.
    That is handled by the transitive closure rule in `_escaping_functions`.

    `callee_of_value` is the function's resolved-callee map, used to tell a
    resolved call site from an unresolved one.
    """
    escaping: set[int] = set()

    def is_resolved(value_id: int) -> bool:
        """True if the value denotes at least one known function."""
        return bool(callee_of_value.get(value_id))

    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGCallInstr):
                if not is_resolved(instr.func.id):
                    escaping.add(instr.func.id)
                    for arg in instr.args:
                        escaping.add(arg.id)

            elif isinstance(instr, MenaiCFGApplyInstr):
                escaping.add(instr.func.id)
                escaping.add(instr.arg_list.id)

        term = block.terminator
        if isinstance(term, MenaiCFGReturnTerm):
            escaping.add(term.value.id)

        elif isinstance(term, MenaiCFGTailCallTerm):
            if not is_resolved(term.func.id):
                escaping.add(term.func.id)
                for arg in term.args:
                    escaping.add(arg.id)

        elif isinstance(term, MenaiCFGTailApplyTerm):
            escaping.add(term.func.id)
            escaping.add(term.arg_list.id)

    return escaping


def _join_param(target: list[TypeFact], index: int, fact: TypeFact) -> bool:
    """Join a fact into one of a parameter-fact list's entries; True if changed."""
    new_fact = join(target[index], fact)
    if new_fact != target[index]:
        target[index] = new_fact
        return True

    return False


def _flag_unknown_params(
    callee: _FunctionInfo,
    args: tuple[MenaiCFGValue, ...],
    callee_of_value: dict[int, set[int]],
    unknown_of_value: set[int],
) -> bool:
    """
    Flag each of `callee`'s parameters that receives an unnamed argument.

    An argument is unnamed when its known callee-set is empty, or when its value
    is flagged unknown, which means it may denote a function the analysis cannot
    name in addition to the functions it resolved.  Either way the parameter may
    denote a function outside the known subset, so a call through it must return
    ANY rather than the join of the known callees' return facts.

    A variadic callee's rest parameter receives a packed list, not the argument
    values, so it is not flagged here; a function in that list reaches a call
    through the container-flow rules.

    Returns True if any parameter was newly flagged.
    """
    param_count = callee.func.param_count()
    if param_count == 0:
        return False

    changed = False
    fixed = param_count - 1 if callee.func.is_variadic else param_count
    for index in range(min(fixed, len(args))):
        arg_id = args[index].id
        if (
            not callee.param_callee_unknown[index]
            and (not callee_of_value.get(arg_id, set()) or arg_id in unknown_of_value)
        ):
            callee.param_callee_unknown[index] = True
            changed = True

    return changed


def _saturate(info: '_FunctionInfo') -> None:
    """
    Replace one function's type and field facts with ANY.

    ANY is the top of both lattices, so guard insertion emits a check at every
    typed use and no consumer can rely on a fact the analysis did not finish
    proving.
    """
    info.param_facts = [ANY] * info.func.param_count()
    info.return_fact = ANY
    info.value_facts = {
        value_id: ANY for value_id in _value_defs(info.func)
    }
    info.field_facts = {}
    info.param_fields = [ANY_FIELDS] * info.func.param_count()
    info.return_fields = ANY_FIELDS


def _value_defs(func: MenaiCFGFunction) -> dict[int, object]:
    """Map each defined SSA value id in a function to its defining instruction."""
    result: dict[int, object] = {}
    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, _VALUE_INSTR_TYPES):
                result[instr.result.id] = instr

    return result


def _constant_fields(
    args: tuple[MenaiCFGValue, ...],
    value_defs: dict[int, object],
) -> StructFieldFacts:
    """
    Return the fields a struct constructor proves are constant.

    A field is recorded only when its operand is defined by a constant
    instruction.  Any other operand leaves the field unproven, which is the
    sound direction: a field the constructor does not fix is simply absent from
    the map, and an absent field forbids the access from folding.
    """
    result: StructFieldFacts = {}
    for index, arg in enumerate(args):
        definition = value_defs.get(arg.id)
        if isinstance(definition, MenaiCFGConstInstr):
            result[index] = definition.value

    return result


def _effective_param_fields(
    external: StructFieldFacts | None,
    internal: StructFieldFacts | None,
) -> StructFieldFacts:
    """
    Return a parameter's effective field facts from both call-site kinds.

    `None` means no call site of that kind contributed.  A parameter with one
    kind only takes that kind, and with both it takes their intersection; with
    neither it stays ANY.
    """
    if external is None:
        return ANY_FIELDS if internal is None else internal

    if internal is None:
        return external

    return join_fields(external, internal)


def _all_callee_ids(info: _FunctionInfo) -> set[int]:
    """
    Return every function id that some value in `info` may denote.

    This is the union over all values of the per-value callee sets, i.e. the
    functions whose return facts this function's call results depend on.
    """
    result: set[int] = set()
    for callees in info.callee_of_value.values():
        result |= callees

    return result


def _fact_key(fact: TypeFact) -> tuple:
    """
    Return a hashable key for a TypeFact.

    The key includes the union members and the container component, so a cache
    that holds a result derived from a fact notices every change in it.
    """
    return fact_key(fact)


def _referenced_value_ids(func: MenaiCFGFunction) -> set[int]:
    """
    Return the set of every SSA value id referenced (used) anywhere in a
    function.

    This covers instruction operands and terminator operands.  A value's
    defining instruction is not itself a reference.
    """
    referenced: set[int] = set()
    for block in func.blocks:
        for instr in block.instrs:
            referenced.update(_instr_value_uses(instr))

        if block.terminator is not None:
            referenced.update(_term_value_uses(block.terminator))

    return referenced


def _instr_value_uses(instr: object) -> list[int]:
    """Return the ids of every SSA value used as an operand by instr."""
    if isinstance(instr, MenaiCFGConstInstr):
        return []

    if isinstance(instr, MenaiCFGBuiltinInstr):
        return [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGCallInstr):
        return [instr.func.id] + [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGApplyInstr):
        return [instr.func.id, instr.arg_list.id]

    if isinstance(instr, MenaiCFGMakeClosureInstr):
        return [capture.id for capture in instr.captures]

    if isinstance(instr, MenaiCFGMakeStructInstr):
        return [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGMakeEnumInstr):
        return []

    if isinstance(instr, MenaiCFGMakeListInstr):
        return [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGMakeVectorInstr):
        return [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGMakeSetInstr):
        return [arg.id for arg in instr.args]

    if isinstance(instr, MenaiCFGMakeDictInstr):
        return [val.id for pair in instr.pairs for val in pair]

    if isinstance(instr, MenaiCFGPatchClosureInstr):
        return [instr.closure.id, instr.value.id]

    if isinstance(instr, MenaiCFGPhiInstr):
        return [val.id for val, _ in instr.incoming]

    return []


def _term_value_uses(term: object) -> list[int]:
    """Return the ids of every SSA value used as an operand by a terminator."""
    if isinstance(term, MenaiCFGBranchTerm):
        return [term.cond.id]

    if isinstance(term, MenaiCFGSwitchIntegerTerm):
        return [term.value.id]

    if isinstance(term, MenaiCFGSwitchEnumTerm):
        return [term.value.id]

    if isinstance(term, MenaiCFGReturnTerm):
        return [term.value.id]

    if isinstance(term, MenaiCFGTailCallTerm):
        return [term.func.id] + [arg.id for arg in term.args]

    if isinstance(term, MenaiCFGTailApplyTerm):
        return [term.func.id, term.arg_list.id]

    if isinstance(term, MenaiCFGSelfLoopTerm):
        return [arg.id for arg in term.args]

    if isinstance(term, MenaiCFGRaiseTerm):
        return [term.message.id]

    return []


def _call_graph_sccs(infos: list[_FunctionInfo]) -> dict[int, int]:
    """
    Map each function id to the id of its strongly-connected component in the
    call graph.

    The call graph's edges are the resolved callees of each function.  Two
    functions share an SCC exactly when each can reach the other through calls,
    which is the condition under which parameter-fact propagation between them
    would be circular.  Tarjan's algorithm is used, iteratively so that a deep
    call graph cannot exhaust the Python recursion limit.
    """
    graph: dict[int, list[int]] = {
        id(info.func): [
            callee_id
            for callees in info.callee_of_value.values()
            for callee_id in callees
        ]
        for info in infos
    }

    index_counter = 0
    stack: list[int] = []
    on_stack: set[int] = set()
    index: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    scc_of: dict[int, int] = {}
    scc_id = 0

    for root in graph:
        if root in index:
            continue

        work: list[tuple[int, int]] = [(root, 0)]
        while work:
            node, child_index = work[-1]
            if child_index == 0:
                index[node] = index_counter
                lowlink[node] = index_counter
                index_counter += 1
                stack.append(node)
                on_stack.add(node)

            successors = graph[node]
            if child_index < len(successors):
                work[-1] = (node, child_index + 1)
                successor = successors[child_index]
                if successor not in index:
                    work.append((successor, 0))

                elif successor in on_stack:
                    lowlink[node] = min(lowlink[node], index[successor])

                continue

            work.pop()
            if lowlink[node] == index[node]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    scc_of[member] = scc_id
                    if member == node:
                        break

                scc_id += 1

            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])

    return scc_of
