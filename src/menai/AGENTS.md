# AGENTS.md - Menai compiler core

Guardrails for `src/menai/`: AST, desugaring, IR, CFG, VCode, bytecode and the type
analyses. Each pass's module docstring describes what it does and where it sits; the rules
below span files and are easy to violate by accident.

The root [`AGENTS.md`](../../AGENTS.md) covers how to work in the repository, and
[`vm/AGENTS.md`](vm/AGENTS.md) covers the C VM.

## Architectural invariants

### The IR tree is immutable — passes return new trees

No IR pass may mutate its input. Each returns a new tree plus a changed flag, which the pass
manager uses to drive its fixed-point loop. A mutating pass corrupts the tree in ways that
only surface later in an unrelated pass.
See [ADR-0005](../../docs/adr/0005-ir-tree-immutability.md).

### The inliner does not inline recursive or mutually-recursive calls

One rule refuses both: a lambda bound elsewhere is not inlined when it has sibling captures.
A self-recursive lambda captures its own binding name, and a mutually-recursive one captures
its sibling, so this covers both. Inlining either would reintroduce the call the substitution
just removed, and the fixed-point loop cannot terminate. There is no separate recursion test,
and adding one back would be dead code — it would test the same condition.

The guard must be intrinsic to the lambda, never keyed on the walk position. A call site is
re-walked with the call site's `$letrec` group names after a body is inlined, so a
position-keyed guard misses a self-call in a freshly inlined body and inlines without bound.
Mutual recursion is covered by the sibling-capture rule; a direct lambda application
(`((lambda ...) arg)`) is exempt.

Because the guard reads the lambda's captures, and those are recomputed from the body, a pass
that rewrites a function's own body from recursion into a loop retires the guard for that
function: it no longer captures itself, so the inliner substitutes it at every call site and
duplicates the loop there. A loop is sound to inline, but this is a silent, corpus-wide change
to inlining decisions — it cost 73% more executed instructions on `jpeg-decode`. Do not make
that conversion without accounting for it.
See [ADR-0059](../../docs/adr/0059-inliner-guards-are-intrinsic-to-the-lambda.md), which
supersedes [ADR-0031](../../docs/adr/0031-inliner-does-not-inline-recursive-calls.md), and
[ADR-0078](../../docs/adr/0078-inliner-recursion-guard-is-the-sibling-capture-rule.md),
which supersedes ADR-0059 in part.

### The inliner recomputes capture lists from the rewritten body

Closure conversion binds a lambda's names *only* from its capture lists, so the inliner
rebuilds `sibling_free_vars` and `outer_free_vars` from the optimised body rather than
copying them; a name the body reads but the lists omit is unresolvable. The sibling/outer
split follows the `$letrec` group, so the walk threads group names down to binding values,
and a lambda body resets them to empty because it is not inside its own group.

`_free_vars` is load-bearing for this and must stay exact: a name wrongly reported becomes a
spurious capture, a name missed becomes an unresolvable one. A builtin call's function
position names an opcode, not a binding, and must not be reported. Do not revisit an
identity-based capture rule without first addressing closure conversion.
See [ADR-0059](../../docs/adr/0059-inliner-guards-are-intrinsic-to-the-lambda.md).

### Single-binding tail-recursive groups become loops before inlining

`MenaiIRLetrecToLoop` converts a `$letrec` with a single self-referencing binding whose body
is a single tail call into a `MenaiIRLoop`, replacing the self-calls with `MenaiIRRecur`
back-edges. It runs before the inliner so calls inside the loop body can be inlined. Only
single-binding groups are converted: a self-recursive function sharing a group with other
bindings is not, and moving it into its own group makes it eligible.
See [ADR-0032](../../docs/adr/0032-single-binding-tail-recursive-letrecs-become-loops.md).

### A loop parameter shadows, and carries callee identity only when invariant

`MenaiIRLetrecToLoop` runs before the inliner, so a helper loop's parameters are `MenaiIRLoop`
params by the time the inliner walks the loop body. They must be entered into its scope stack:
a call whose function position is a loop param otherwise resolves to an outer binding of the
same name and is inlined as that binding's body, ignoring the value the param holds.

A param resolves to a lambda only when it cannot change, which every back-edge passing the
param's own name in its position establishes. A param that any back-edge rebinds resolves to
nothing. A resolved lambda is not inlined when a name it captures from outside the loop
collides with a loop param, because the inlined body would resolve that name to the loop's
value.

Inlining every call through such a param leaves the param dead, and its init plan — the
callback's closure — is then never read but still built, so the inliner drops the param, its
init plan and the argument in that position from every back-edge. Only an init plan that
cannot raise may be dropped, because a raise is observable.
See [ADR-0069](../../docs/adr/0069-loop-parameters-carry-callee-identity.md).

### An accessor on a container literal folds, and the literal goes with it

The IR optimizer folds `list-length`, `list-first`, `list-last`, `list-rest`, `list-nth`,
`vector-length` and `vector-nth` applied to a container literal, because a variadic prelude
wrapper dispatches on a literal rest list. It runs at IR level rather than in the CFG so the
dispatch arm is dead before branch constant propagation, which is early in the CFG pass list.

Two rules are not negotiable. An accessor that would raise for the literal's shape is not
folded, so `(list-first ())` stays a call. And a folded element must still be evaluated once,
so where the literal is a binding each element is bound to its own variable and the literal
becomes unreferenced. Folding `list-length` deletes the literal and every element nothing else
reads — safe because Menai is pure, and consistent with dead-binding elimination.
See [ADR-0070](../../docs/adr/0070-accessor-on-a-container-literal-folds.md).

### An element accessor also folds where the CFG can see its receiver's shape, before the type analysis

`MenaiCFGAccessorFold` folds the accessors that *select* an element — `list-first`,
`list-last`, `list-nth` at a constant index, `vector-nth` at a constant index — when the
receiver is a container literal the CFG can see the shape of. Two shapes qualify: a phi, in
the same block, whose every incoming value is a literal, which folds to a phi over the
selected elements; and a literal the accessor can reach without a phi — built in its own
block, or in the one block that block is entered from — which folds to the element itself.
The selected element already exists on its own path, so the fold names it and duplicates
nothing. `list-length`, `list-rest` and `list-null?` would have to manufacture a value per arm
and are not folded.

It must run before `MenaiCFGInterprocTypeAnalysis`, which is its consumer: a phi of container
literals is only known to be a list, so nothing about its elements is provable, whereas the
phi the fold leaves joins the arms' own facts.

The new phi keeps the container phi's predecessors rather than re-keying anything or inserting
a block. That is not a style choice: a back edge names the values it carries, so a value that
crossed an edge without being carried would be read next iteration with nothing having written
it.

One round can fold an accessor that reads an accessor it also folds, so the substitution the
pass applies has to follow every chain to its end. Folding one and leaving a use naming the
other leaves a read whose definition the same round removed, and nothing downstream reports it:
the slot allocator is the first to notice, with an internal error.
See [ADR-0081](../../docs/adr/0081-element-accessor-distributes-through-a-phi.md).

### A phi result is defined once per arm, and the slot allocator must survive that

Phi elimination writes a phi result from every predecessor, so its register id has several
definitions. `allocate_slots` scans linearly and gives each definition its own lifetime, which
makes such a register look dead between its copies; it hands the slot to the next value that
needs one, and the next copy writes over it. Nothing is damaged while nothing else is live
across the copies — a join holding one phi result — and everything is damaged when two are, so a
pass that adds a second phi to a join must expect this: it was a real miscompile in
`deflate-compress` before the allocator repaired it.

The repair is deliberately narrow. A register whose own definitions never had another value
allocated into its slot between them is left where the scan put it, so adding a phi does not
silently shift the slots of everything else in the function. Do not widen it to a blanket
reservation: that moves unrelated slots, and it costs a copy in every loop that was relying on
two values sharing one.

### A `COPY` retains its source and `MOVE` is reserved for a transfer

`Opcode.COPY` (formerly `MOVE`), `MenaiVCodeCopy` and `is_phi_copy` are one operation: it
retains the source, so both slots hold a reference afterwards. That is why staging an operand
into the outgoing zone leaves a callee's parameter doubly referenced for as long as it runs.
`MOVE` is the other operation: it consumes its source, so it can only be used where the
source is dead afterwards.

A copy of a slot onto itself is a no-op and is eliminated; a *move* of a slot onto itself
would clear the value and must be rejected. Do not generalise the copy rule to a transfer, and
do not add a consume flag to the copy — the passes that rebuild instructions by explicit
constructor call drop a new field silently, so a transfer must be its own instruction type.
See [ADR-0075](../../docs/adr/0075-a-copy-and-a-move-are-different-operations.md).

### A transfer is emitted only where the slot is dead afterwards

`MOVE` clears its source slot, so the emitter may only use it where nothing can read the
slot afterwards, and it asks `SlotLiveness` for the answer. Two rules are load-bearing:

It asks about the **slot**, not the register. The allocator hands a freed slot to the next
register that needs one, so a read by that later register is a read of the value being
transferred, and a per-register answer misses it.

`definition_lifetimes` is the wrong answer. It is positional, which is sound for freeing a
slot (a definition dominates its uses) and not for consuming one: a loop re-executes its
body, and a definition reached from the back edge does not kill the value it replaces.
Both mistakes produce a wrong program, not a slow one — they were a segfault each.
See [ADR-0076](../../docs/adr/0076-move-transfers-a-value.md).

### A staged operand position is declared in three places that must agree

Which instructions write operands into the outgoing zone, and at which offset, is
stated three times: the instruction's operand fields in `menai_vcode.py`,
`_outgoing_args` in `menai_vcode_allocator.py` (which decides where a register may
be back-propagated to) and `_stage_operands` in `menai_bytecode_builder.py` (which
performs the write). A disagreement is silent: the allocator gives a register a
slot the emitter never writes, or the emitter stages a value the allocator did not
keep live, and either produces a wrong program rather than a slow one.

Those fields are `MenaiVCodeOperand`, not `MenaiVCodeReg`, so that a constant can
occupy a staged position: `fold_constants` folds a value constant into one, the
emitter writes it with a `LOAD_CONST` instead of a `COPY`, and the register that
held it — with the load that defined it — stops existing. A *function* operand is
never staged, because the outgoing zone can only be written by a load; a
capture-less closure in an argument position keeps its register and its copy.

### A phi a terminator names is never rewritten away

A back edge names its loop-carried variables in a list on the terminator, and VCode lowering
derives the back edge's copies from that list rather than from the target block's phis; the
slot allocator gives each of those values a fixed slot. Such a phi is therefore part of the
terminator's representation and must survive every pass unchanged, whatever else could be
proved about it. Merging it into a phi in another block does not work either: two nested loops
each own their carried variables, and one slot cannot be updated by both back edges.

Rewriting a phi's incoming list is sound only while every entry still names a predecessor of
the block holding the phi. Flattening a chain of phis rewrites a consuming phi's entries to
the intermediate block's predecessors, which is valid only when that block is bypassed — so
every phi in it must be removed in the same round. A block that keeps a phi is still on every
path, and the entries would describe a graph that does not execute.

Inlining a nested loop whose initial value is the enclosing loop's parameter produces exactly
this shape: a loop header holding the enclosing loop's parameter phi alongside the loop's
accumulator phi.
See [ADR-0071](../../docs/adr/0071-phi-chain-collapse-must-bypass-its-block.md).

### CFG passes declare their scope via their base class

A pass is handed the root `MenaiCFGFunction`; there is no module object. The module is the
root plus every function reachable through `MenaiCFGMakeClosureInstr`, enumerated by
`collect_functions`. Scope is declared by base class — `MenaiCFGPerFunctionPass` (implement
`_optimize_function`; traversal and write-back are inherited) or `MenaiCFGWholeProgramPass`
(implement `_optimize_module`; the pass owns its traversal). Do not write one against the
other's contract.
See [ADR-0020](../../docs/adr/0020-cfg-pass-scope-contracts.md).

### Type facts distinguish "no information" from "conflicting information"

A pass that caches a result between fixed-point visits keys the cache on a summary of
the data the result was computed from. That summary must be derived from the data: a
collection is summarised by its contents, and an object only by an identity recorded on
it for the purpose, never by `id()`. `id()` answers "the same object", which is a
different question from "the same data" — a container that is rebuilt on every
recomputation is a fresh object each time, and once the old one is freed the allocator
reuses its address, so an address-keyed cache reports changed data as unchanged. The
consumer of the cache then acts on a stale verdict; for the type facts that means a
guard inserted where none is needed, or omitted where one is, and the emitted code stops
being a function of its input.
See [ADR-0080](../../docs/adr/0080-cache-keys-derive-from-data.md).

The same reasoning applies to an *order*. A pass that runs a worklist over program objects,
and especially one that stops at a budget, decides by the order it visits them: where a budget
expires is a point in the sequence, so what the pass gives up on, or leaves unproven, follows
from that sequence. Program objects are identified by `id()`, so a collection of ids may be a
key, a membership test or a counter, but it must never be the order a schedule runs in — a set
of ids iterates by address, which is a property of the process, not of the program. Derive the
order from the program's structure instead — for functions, their position in
`collect_functions` — and state a budget in a quantity that scales with the program rather than
as a flat count a larger program outgrows.
See [ADR-0090](../../docs/adr/0090-a-schedule-is-derived-from-the-program.md).

The interprocedural analysis' lattice is BOTTOM (no information), a known kind, and ANY
(conflicting kinds), and the three must stay distinct. BOTTOM is the fixed-point identity, so
it is not "unknown": a call site with an unknown argument type must degrade the parameter it
feeds, not be dropped by the join. Conflating them lets a value of one type be reported as
proven for a parameter an unknown value can also reach — a miscompile, not a missed
optimisation. The analysis is a pure optimisation; where a type cannot be proven the existing
runtime path is used.
See [ADR-0027](../../docs/adr/0027-recursion-cycle-parameter-grounding.md).

### Function provenance must follow containers

A function value that reaches a call by a route the resolution does not follow contributes no
call site, so the callee's parameter is never degraded and the reported type can be more
precise than reality — again a miscompile, because the struct field rewrite and predicate
folding both consume the fact.

Every builtin that moves a value into or out of a container must be in `_CONTAINER_FLOW_OPS`;
a missing entry lets a function that does escape appear not to. A function that can reach an
unresolvable call site has its parameters left unconstrained, including one returned to the
host. Callee resolution tracks a parameter as the union of the functions passed into it, and
that union is a *may*-set carrying an "unknown" flag: a phi of a known closure and an unnamed
value denotes the closure *and possibly something else*. A direct self tail call is a call site
like any other for that union: omitting its arguments leaves the parameter's known set a strict
subset of the functions that arrive, and nothing flags it.

The flag propagates through phis, containers, free variables and call results exactly as the
known set does, and it follows an argument into the callee's parameter, so a parameter passed on
to another function stays flagged however many hops away it is used. A call through an unknown
value returns ANY.

A parameter flag and the value-level flag of the argument that sets it are mutually dependent,
so the two are iterated to a joint fixed point before any fact is consumed. Propagating each
once, in either order, leaves a function-valued parameter two hops from the unnamed value
unflagged; a call through it is then resolved to its known subset alone and its result type is
over-reported, which lets predicate folding delete a branch that must be taken.
See [ADR-0035](../../docs/adr/0035-function-provenance-must-follow-containers.md) and
[ADR-0058](../../docs/adr/0058-parameter-callee-sets.md).

### Predicate folding may consume any fact the analysis reports

`MenaiCFGPredicateFold` folds a type predicate when the analysis proves its argument's type,
including facts from parameters, free variables and call results. That is sound because the
parameters of every escaping function are left unconstrained.
See [ADR-0036](../../docs/adr/0036-predicate-fold-may-consume-interprocedural-facts.md).

### The type-signature table is the builtins' operand and result contract

`BUILTIN_TYPE_SIGNATURES` is the only place the compiler learns a builtin's argument and
result types, and both are consumed as proven facts. An operand an opcode reads as a given
type must be declared as that type, because the declaration is what the VM's generated
operand check enforces: the opcode raises on a mismatch where the declaration is specific,
and imposes nothing where it is `any`. The result type becomes the call's proven fact, which
predicate folding consumes.

Declaring `any` is safe and forfeits optimisation and checking; declaring a specific type
that is wrong raises on a correct program. Every declared result type is checked against the
type the builtin actually produces, so drift fails a test.

The per-opcode operand contract is the projection of the same declarations into the VM,
generated mechanically so no position the table declares can be left unchecked; an
undeclared contract is a build failure rather than a silent pass.
See [ADR-0094](../../docs/adr/0094-the-vm-checks-its-operands.md), which supersedes
[ADR-0084](../../docs/adr/0084-the-signature-table-describes-what-the-vm-checks.md).

### Menai is pure — dead code elimination is always safe

Any expression whose result is unused can be discarded unconditionally, and passes may rely
on that without checking for side effects.
See [ADR-0007](../../docs/adr/0007-dead-code-elimination-always-safe.md).

### A pass removes the blocks its own rewrite disconnects, then sweeps

A fold that makes an edge unconditional — a constant branch, a type predicate, a switch —
disconnects the arm it did not take, and the definitions only that arm read are dead.  The
pass must remove the disconnected blocks *and then* sweep the unread definitions, in that
order, before it returns.  The order is not a detail: `prune_dead_definitions` counts
references in every block of the function, so while the dead arm is still in the list the
chain it reads looks live, survives in a reachable block, and is emitted and executed for
nothing.  Removing a capture has the same consequence for the value that filled it.

`clean_up_after_branch_rewrite` performs that sequence, and the block bypass the sweep then
makes possible, in the order the three require; a pass that rewrites a branch calls it rather
than repeating the three calls, so the order is stated once.

Do not leave either to a pass later in the list.  The passes that own these transformations
run early, so "a later pass will clean it up" means "it will not be cleaned up".

Removing a block also removes the phi entries that name it.  A join is reachable in its own
right, so it outlives an arm the rewrite disconnected, and its phi still pairs a value with a
predecessor that is no longer there.  Such an entry describes a path that cannot be taken, and
while it remains it keeps its value's reference count above zero, which is the same leak the
sweep exists to prevent.  `remove_unreachable_blocks` drops the entries with the blocks, and
`assert_cfg_invariants` fails the pass that returns a CFG where one is still dangling — the
VCode builder silently emits no copy for a missing predecessor, so nothing else reports it.

### Empty-block bypass is not reusable after loops are rotated

`MenaiCFGSimplifyBlocks` collapses blocks that are pure indirections, and that is sound where
it runs: no loop has been rotated yet.  It is not a general-purpose cleanup to call from a
later pass.  `MenaiCFGLICM` retargets every back edge at the loop-entry block it created, and
`MenaiCFGLoopRotation` recognises a back edge that is already rotated by the target it chose,
so collapsing a block a back edge names either skips the loop's test on every iteration after
the first or makes rotation rotate the loop again.  This is "a phi a terminator names is never
rewritten away" ([ADR-0071](../../docs/adr/0071-phi-chain-collapse-must-bypass-its-block.md))
applied to the block a terminator names, not only to the values it names.  Loop-invariant
code motion must not leave its loop-entry block empty in the first place; removing the
resulting block afterwards is not equivalent.

`bypass_empty_blocks` is the exception that proves the rule: it declines any block a
`MenaiCFGSelfLoopTerm` targets, so it is the one form of block bypass that is safe wherever it
runs.  That guard is the precondition for `clean_up_after_branch_rewrite` being callable from
a pass at any position; a bypass that does not make the same check is not interchangeable
with it.

### A raising read is hoisted only where its check would have run

Purity makes *elimination* safe, not *motion*: a Menai expression can raise — the VM
checks each typed operand against the contract its opcode declares, and raises on a
mismatch — and a raise is observable (there are no handlers, so it terminates the program).
Hoisting an expression to a point that executes on more paths can therefore make a program
raise where it previously completed, or compute a value on a path whose reader never runs.

For loop-invariant code motion a single dominance condition satisfies both: the
instruction's block must dominate the *hoist target*, not merely every back-edge block,
because the zero-trip path executes the preamble and no iteration at all.
See [ADR-0085](../../docs/adr/0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md)
and [ADR-0086](../../docs/adr/0086-a-loop-invariant-read-moves-with-the-guard-on-its-result.md),
both narrowed by [ADR-0094](../../docs/adr/0094-the-vm-checks-its-operands.md): the check
now lives inside the read it protects, so there is no separate guard to move with it.

### Empty-block bypass is not reusable after loops are rotated

`MenaiCFGSimplifyBlocks` collapses blocks that are pure indirections, and that is sound where
it runs: no loop has been rotated yet.  It is not a general-purpose cleanup to call from a
later pass.  `MenaiCFGLICM` retargets every back edge at the loop-entry block it created, and
`MenaiCFGLoopRotation` recognises a back edge that is already rotated by the target it chose,
so collapsing a block a back edge names either skips the loop's test on every iteration after
the first or makes rotation rotate the loop again.  This is "a phi a terminator names is never
rewritten away" ([ADR-0071](../../docs/adr/0071-phi-chain-collapse-must-bypass-its-block.md))
applied to the block a terminator names, not only to the values it names.  Loop-invariant
code motion must not leave its loop-entry block empty in the first place; removing the
resulting block afterwards is not equivalent.

`bypass_empty_blocks` is the exception that proves the rule: it declines any block a
`MenaiCFGSelfLoopTerm` targets, so it is the one form of block bypass that is safe wherever it
runs.  That guard is the precondition for `clean_up_after_branch_rewrite` being callable from
a pass at any position; a bypass that does not make the same check is not interchangeable
with it.

### A check executes where its read does

Purity makes *elimination* safe, not *motion*: Menai expressions can raise or read an operand
whose type the compiler had to check, a raise is observable (there are no handlers, so it
terminates the program), and moving an expression to a point that executes on more paths can
make a program raise where it previously completed.  It can also compute a value on a path
whose reader never runs, or leave a check behind while the read it protects moves — and the
unchecked opcode then reinterprets the payload, which corrupts memory rather than raising.

Two conditions, both required, and the second is the one that is easy to lose.  Nothing may be
left unchecked: a moving instruction must reach the point it moves to with its operand's guard
still in front of it.  And nothing new may fire: every path that executes the moved check must
reach a read of that value.  For loop-invariant code motion a single dominance condition
satisfies both — the instruction's block must dominate the *hoist target*, not merely every
back-edge block, because the zero-trip path executes the preamble and no iteration at all.

A check proven redundant may be deleted: it never fires, so the error and the result are
unchanged.  That is unrestricted, and it is how a guard that loop rotation duplicated is
removed.  Only motion is constrained.

The check on a loop-invariant value read only in the body is therefore paid once per
iteration unless something puts it on a path that runs exactly when the body's reads run.
Loop rotation creates such a path: its header test executes on the first iteration only, so
a block inserted between the header and the body runs exactly when the first body read runs.
That is where `MenaiCFGLoopRotation` peels the body's movable head.  It is the recovery
ADR-0083 leaves available, because deleting the check needs a type the analysis can prove and
an element read out of an untyped container has none.

A guard whose operand is the *result* of a loop-invariant read cannot move without the read,
and the read cannot move without the guard: moving the read alone leaves the later reader
unchecked.  The peel therefore moves the two together, which is why a peeled read's result is
live across every later iteration and the VCode builder must treat it as hoisted.  Two
constraints bound what may move.  A value a back edge rebinds is not invariant however it was
defined — when a loop is not the whole function its parameters are defined outside the loop
region and look invariant, and a check moved for them would speak only for the first
iteration's value.  And a read that a phi in the same block carries must not move, because phi
elimination writes the phi's incoming values as copies at the end of the predecessor, ahead of
that block's own instructions.
See [ADR-0083](../../docs/adr/0083-a-type-check-executes-where-its-read-does.md).
See [ADR-0085](../../docs/adr/0085-an-inlined-argument-is-evaluated-where-the-call-evaluated-it.md).
See [ADR-0086](../../docs/adr/0086-a-loop-invariant-read-moves-with-the-guard-on-its-result.md).

### Reordering a block must respect closure patches

One constraint is not expressible as data edges: every patch-closure instruction for a
`$letrec` group must execute before any closure in that group is called (an unset capture
slot fails as "cannot call non-function value").

`MenaiCFGSchedule` implements it and leaves a block containing patch-closure instructions
unscheduled; its module docstring is the reference. The general rule for any future
reordering pass: an instruction that defines no result is not automatically position-free.

### `$letrec` reaching the IR builder is always a genuine mutually-recursive group

The desugarer guarantees each `$letrec` is one strongly connected component; non-recursive
bindings are hoisted to `let`. Not every binding in the group is necessarily a lambda: a
non-lambda binding whose RHS contains a nested lambda closing over the group belongs there,
and the CFG builder evaluates such values after the sibling closures exist and patches nested
lambdas afterwards. IR passes may not assume all `$letrec` bindings are lambdas.
See [ADR-0008](../../docs/adr/0008-letrec-is-genuine-mutual-recursion.md).

### The prelude and the builtin registry must stay consistent

Opcode-backed builtins have an entry in `BUILTINS` in `menai_builtin_registry.py`, the single
source of truth for existence, opcode and surface arity. Prelude-only functions (e.g.
`map-list`, `filter-list`, `fold-list`) are Menai lambdas in `prelude.menai` and MUST NOT be
added to `BUILTINS`.
See [ADR-0026](../../docs/adr/0026-single-builtin-table.md).

### Name-based lowering must respect lexical shadowing

The desugarer rewrites `(integer+ a b)` to `($integer+ a b)` and the semantic analyser
validates arity, both by name. Both must first check whether an enclosing `let`/`lambda`/
`match` binds the name; if so, the call is the user's binding and neither the rewrite nor the
arity check may fire. The same gate applies to the builtin sequence pattern head lookup
(`(: list ...)`, `(: vector ...)`), because `list` and `vector` are also prelude binding names:
a head resolving to a non-type binding is a compile-time error, never a fallback to the
builtin.

The prelude is desugared as an ordinary program, so its own `let` bindings shadow the
builtins; it must write every opcode-backed call in explicit `$` form. Struct and enum type
recognition resolves against separate lexical type scopes, so a type is not visible outside the
binder that declares it.

A missed gate is silent: the form still compiles and runs, with the wrong meaning.
See [ADR-0062](../../docs/adr/0062-name-resolution-respects-lexical-shadowing.md).

### `let` bindings are mutually visible; evaluation is dependency-ordered

Every binding name is visible to every binding value and to the body, regardless of source
order, so `(let ((y (integer* x 2)) (x 5)) ...)` evaluates `y` to 10. `MenaiASTDependencyAnalyzer`
groups bindings into strongly-connected components and the desugarer emits them in topological
order as nested `$let` and `$letrec` forms, so a chain of dependent bindings is written as one
flat `let`. Do not infer nested source `let`s from nested `$let` nodes, and do not "simplify" a
flat `let` into nested ones — the desugarer re-splits it.

A non-lambda binding may not depend on another non-lambda binding in the same group: neither
has a value when the other is evaluated, so there is no base case. A reference shielded by a
lambda is fine, which is what makes self- and mutual recursion work.
See [ADR-0054](../../docs/adr/0054-let-is-the-only-binding-form.md).

### Modules export named bindings; namespaces are second-class

A module body ends with `(export name ...)`; `(import "name")` loads a namespace and
`(:: namespace member)` resolves at compile time. The resolver consumes the export form when
the module is imported, and lowers it to a dict of name to value when the module is compiled
directly as a program, so the desugarer only ever sees a stray `export` and rejects it.

A namespace may only be bound by a `let` binding and used as `::`'s first argument — it cannot
be passed, stored, returned or called. That is what makes every member access statically
resolvable. Member access is a disjoint form: the shape of the form decides its meaning. A
namespace name used as a call head is therefore an error, not member access.

The resolver alpha-renames a module's bindings with a per-import prefix. It must not rename a
namespace member name (a key, not a reference) nor a struct pattern head's member name. A
pattern head that names a module's *type* must be renamed, because it is a reference to the
module binding; an enum pattern's variant is a quoted symbol and is left alone, and it binds
nothing. If a type pattern head is not renamed, the desugarer can no longer resolve it to the
type binding and silently falls back to treating the pattern as a list destructuring pattern.
That is not a local failure: a list pattern compiles to a `list?`/`list-length`/`list-nth`
test chain, so a `match` over an enum degrades from a jump table into a long comparison chain
and can explode the CFG of any function it is inlined into.
See [ADR-0023](../../docs/adr/0023-second-class-module-namespaces.md).

### Exception blocks are laid out after the normal path

Blocks ending in a raise come after all normal-path blocks, the ordering is stable and the
entry block stays first. Emitted layout is derived from the CFG, not its block-list order, so
the partition must be applied to the layout order explicitly.
See [ADR-0030](../../docs/adr/0030-exception-blocks-emitted-last.md).
