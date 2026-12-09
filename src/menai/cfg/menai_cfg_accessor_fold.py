"""
Menai CFG pass: fold an element accessor whose receiver's shape the CFG can see.

A container the CFG can see the shape of has no elements to speak of, only
operands, and an accessor that selects one of them is that operand.  Two shapes
make the receiver's shape visible, and both fold:

    %c = phi [(list a0 a1) <- p0, (list b0 b1) <- p1]      %c = make_list [a0, a1]
    %x = list-first %c                                    %x = list-first %c

    %x = phi [a0 <- p0, b0 <- p1]                         %x = a0

The phi case distributes the accessor into one phi per selected element; the
literal case names the element directly.  The element values already exist on
their own paths, so the fold names them rather than recomputing anything, and an
element is still evaluated exactly once — the property ADR-0070's
accessor-on-a-literal fold gets by deleting the literal along with the accessor.
Once nothing reads the container any more the cleanup sweeps it and the
constructors feeding it, so a value that was carried out of a function inside a
tuple and taken apart again at the call site stops being built at all.

The literal case is ADR-0070's inline-literal shape, which the IR optimizer
misses whenever the literal is wrapped in the `if` that chooses between building
it and raising: the binding's value is then not a literal, and by the time the
CFG exists there is no phi either, because the arm that raises has no successor
to merge with.  `read-chunk` in `png-decode` is that shape — it builds a tuple on
one path and raises on the other, and its caller reads the tuple's first element
to decide what to do with the chunk — so the read sits one block past the
construction, in the block whose only predecessor is the one that built it.

Why this is a CFG pass
----------------------
ADR-0070 folds an accessor applied to a literal at IR level, because there the
literal is written inline as the accessor's argument or bound by a `let`, and an
if-tree that selects between literals is still visible as a tree.  A value that
reaches a *merge* has no such form: an IR-level version would have to distribute
the accessor through the if-tree, duplicating every condition once per reader and
rebuilding, per element, the join the if-tree already has.  The phi is that join,
and it exists only once the CFG is built.

Being stated over the phi rather than over the if-tree also covers shapes no
single tree describes: a phi produced by exit-block merging, and the single-entry
phi that branch constant propagation leaves when one arm wins.

The pass runs before MenaiCFGInterprocTypeAnalysis, which is the consumer of what
it produces.  A phi joined from two or more literals is only known to be a list,
and a list proves nothing about its elements, so the type of a value read out of
one cannot be reported.  Read through the fold, `tag` becomes a phi of the arms'
enum constants, which the analysis joins to a proven enum type that
MenaiCFGPredicateFold and MenaiCFGEnumInstanceFold then fold on.  The literal case
matters for the same reason: `png-decode`'s chunk type is a `bytes->string`
result, and only through the folded read does the analysis report it as a string.

Scope
-----
Only the accessors that *select* an element are folded, and the element they
select is one of the literal's own operand values.  An accessor that computes a
value from the literal's shape — `list-length`, `list-rest`, `list-null?` —
would have to manufacture a fresh value on each arm, which is a different and
larger transformation; it is declined here.

Soundness
---------
Every fold agrees with the VM.  The accessor is left alone unless the literal
actually has the selected element, because replacing an accessor that would
raise with a value would suppress the raise.  Every incoming value of a phi must
be a container literal of the kind the accessor reads: a phi arm that is not one
carries a container whose shape is unknown.

Naming an element of a literal built in the same block does not depend on it
being unread elsewhere, and does not duplicate its evaluation: the literal is
still built and the element is one of its operands, so the accessor reads a value
that was already computed.  Deleting the literal is left to the sweep, which does
it only when nothing else reads it (ADR-0007).  That is why this case needs no
"every use is an accessor" condition of the kind ADR-0070's binding case
requires.

A literal in the block the accessor's block is entered from is read the same way,
and that is sound because there is only one way into the accessor's block: every
execution of it follows an execution of that predecessor, so the element is
defined when the accessor runs.  The entry block is excluded, since it runs
before any predecessor and so is the one block a single predecessor does not
account for.  The element's live range grows to span the edge, which is the cost
of not building the tuple; a literal further away than that predecessor is
declined, because the element would then have to stay live across more of the
function for a reader this replaces.

The fold preserves the CFG's phi invariant rather than working around it.  The
new phi sits in the block the accessor was in and names exactly the predecessors
the container phi names, so every entry names a real predecessor and any edge
that supplied one phi's value supplies the other's.  That matters where the phi's
result is a loop-carried variable: a back edge names the values it carries and
the VCode builder derives the back edge's copies from those names, so a value
that crossed an edge without being carried would be read at the top of the next
iteration with nothing having written it.
"""

from dataclasses import replace

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBuiltinInstr,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGInstr,
    MenaiCFGMakeListInstr,
    MenaiCFGMakeVectorInstr,
    MenaiCFGPhiInstr,
    MenaiCFGValue,
    predecessors_by_block,
    result_id_in_instr,
    value_ids_in_instr,
    value_ids_in_term,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    clean_up_after_branch_rewrite,
    substitute_value_in_function,
)
from menai.menai_value import MenaiInteger


_ACCESSOR_CONTAINERS = {
    'list-first': 'list',
    'list-last': 'list',
    'list-nth': 'list',
    'vector-nth': 'vector',
}


class MenaiCFGAccessorFold(MenaiCFGPerFunctionPass):
    """
    Fold an element accessor whose receiver the CFG can see the shape of.

    The receiver is either a phi over container literals, in which case the fold
    produces a phi, or a container literal close enough to the accessor for the
    element to be in hand, in which case the fold names the element itself.  See
    the module docstring for the transformation, its scope and its soundness
    argument.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """Fold every foldable accessor, to a fixed point within the function."""
        changed_overall = False

        while True:
            func, changed = self._fold_once(func)
            if not changed:
                break

            changed_overall = True

        return func, changed_overall

    def _fold_once(
        self,
        func: MenaiCFGFunction,
    ) -> tuple[MenaiCFGFunction, bool]:
        """
        Fold every foldable accessor in the function once.

        Returns the (possibly new) function and whether any accessor was folded.
        """
        definitions = _value_definitions(func)
        literals_by_block = _literals_by_block(func)
        predecessors = predecessors_by_block(func)
        entry_id = func.entry().id
        next_value_id = _next_value_id(func)
        replacements: dict[int, MenaiCFGValue] = {}
        new_blocks: list[MenaiCFGBlock] = []

        for block in func.blocks:
            block_phis = {
                instr.result.id: instr
                for instr in block.instrs
                if isinstance(instr, MenaiCFGPhiInstr)
            }
            block_literals = _reachable_literals(
                block, literals_by_block, predecessors, entry_id
            )
            added: list[MenaiCFGPhiInstr] = []
            kept: list[MenaiCFGInstr] = []

            for instr in block.instrs:
                folded_element = _fold_element(instr, block_literals, definitions)
                if folded_element is not None:
                    accessor, element = folded_element
                    kept.append(instr)
                    replacements[accessor.result.id] = element
                    continue

                folded = _fold_phi_accessor(instr, block_phis, definitions)
                if folded is None:
                    kept.append(instr)
                    continue

                accessor, incoming = folded
                phi = MenaiCFGPhiInstr(
                    result=MenaiCFGValue(id=next_value_id, hint=accessor.result.hint),
                    incoming=incoming,
                )
                next_value_id += 1
                added.append(phi)
                replacements[accessor.result.id] = phi.result

            if not added:
                new_blocks.append(block)
                continue

            new_blocks.append(
                replace(
                    block,
                    instrs=_with_leading_phis(tuple(kept), tuple(added)),
                )
            )

        if not replacements:
            return func, False

        func = replace(func, blocks=tuple(new_blocks))
        func = substitute_value_in_function(func, _resolved(replacements))
        return clean_up_after_branch_rewrite(func), True


def _resolved(replacements: dict[int, MenaiCFGValue]) -> dict[int, MenaiCFGValue]:
    """
    Return the replacements with every chain followed to its end.

    One round can fold an accessor that reads another accessor the same round
    folded, so a use maps to an id that is itself replaced.  Substituting once
    would leave the use naming a value whose definition the same round removed,
    so each entry is followed until it names a value that is not replaced.
    """
    resolved: dict[int, MenaiCFGValue] = {}
    for replaced_id, value in replacements.items():
        seen = {replaced_id}
        while value.id in replacements and value.id not in seen:
            seen.add(value.id)
            value = replacements[value.id]

        resolved[replaced_id] = value

    return resolved


def _literal_definitions(block: MenaiCFGBlock) -> dict[int, MenaiCFGInstr]:
    """Map the ids of the container literals a block constructs to their instructions."""
    return {
        instr.result.id: instr
        for instr in block.instrs
        if isinstance(instr, (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr))
    }


def _literals_by_block(func: MenaiCFGFunction) -> dict[int, dict[int, MenaiCFGInstr]]:
    """Map each block id to the container literals that block constructs."""
    result: dict[int, dict[int, MenaiCFGInstr]] = {}
    for block in func.blocks:
        literals = _literal_definitions(block)
        if literals:
            result[block.id] = literals

    return result


def _reachable_literals(
    block: MenaiCFGBlock,
    literals_by_block: dict[int, dict[int, MenaiCFGInstr]],
    predecessors: dict[int, list[MenaiCFGBlock]],
    entry_id: int,
) -> dict[int, MenaiCFGInstr]:
    """
    Return the literals whose elements are in hand where `block` executes.

    That is the literals `block` builds itself, plus — when `block` is entered
    from exactly one place and is not the entry block — the literals built by
    that one predecessor.  Every execution of `block` then follows that
    predecessor, so those elements are already computed, which is the same
    property the accessor had before the fold replaced the literal with them.
    """
    result = dict(literals_by_block.get(block.id, {}))
    predecessors_here = predecessors.get(block.id, [])
    if block.id == entry_id or len(predecessors_here) != 1:
        return result

    result.update(literals_by_block.get(predecessors_here[0].id, {}))
    return result


def _container_kind(instr: MenaiCFGInstr) -> str | None:
    """Return 'list' or 'vector' for a container-constructing instruction, else None."""
    if isinstance(instr, MenaiCFGMakeListInstr):
        return 'list'

    if isinstance(instr, MenaiCFGMakeVectorInstr):
        return 'vector'

    return None


def _accessor_selection(
    instr: MenaiCFGInstr,
    literals: dict[int, MenaiCFGInstr],
    definitions: dict[int, MenaiCFGInstr],
) -> tuple[int, MenaiCFGValue] | None:
    """
    Return the accessor's receiver id and the element it selects, or None.

    `literals` is the set of container literals the caller will read a shape
    from, keyed by result id; `definitions` supplies the operand an index is read
    from.  Which literals a caller passes is the only difference between folding
    a phi's arms and folding a container the accessor can reach without a phi.
    """
    if not isinstance(instr, MenaiCFGBuiltinInstr):
        return None

    kind = _ACCESSOR_CONTAINERS.get(instr.op)
    if kind is None or not instr.args:
        return None

    index = _selected_index(instr.op, instr.args, definitions)
    if index is None:
        return None

    receiver_id = instr.args[0].id
    literal = literals.get(receiver_id)
    if not isinstance(literal, (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr)):
        return None

    if _container_kind(literal) != kind:
        return None

    element = _selected_element(literal, index)
    if element is None:
        return None

    return receiver_id, element


def _fold_element(
    instr: MenaiCFGInstr,
    block_literals: dict[int, MenaiCFGInstr],
    definitions: dict[int, MenaiCFGInstr],
) -> tuple[MenaiCFGBuiltinInstr, MenaiCFGValue] | None:
    """Return the accessor and the element it reads, or None."""
    selection = _accessor_selection(instr, block_literals, definitions)
    if selection is None or not isinstance(instr, MenaiCFGBuiltinInstr):
        return None

    return instr, selection[1]


def _fold_phi_accessor(
    instr: MenaiCFGInstr,
    block_phis: dict[int, MenaiCFGPhiInstr],
    definitions: dict[int, MenaiCFGInstr],
) -> tuple[MenaiCFGBuiltinInstr, tuple[tuple[MenaiCFGValue, int], ...]] | None:
    """
    Return the accessor and the incoming pairs of the phi that replaces it, or None.

    `block_phis` maps the SSA value ids defined by phis in the instruction's own
    block; the receiver must be one of them, so that the new phi's entries name
    the same predecessors as the ones the accessor read.  `definitions` maps
    every defined value id in the function to its defining instruction, so that
    each arm's literal can be found wherever it was built.
    """
    if not isinstance(instr, MenaiCFGBuiltinInstr):
        return None

    kind = _ACCESSOR_CONTAINERS.get(instr.op)
    if kind is None or not instr.args:
        return None

    index = _selected_index(instr.op, instr.args, definitions)
    if index is None:
        return None

    receiver = block_phis.get(instr.args[0].id)
    if receiver is None:
        return None

    incoming: list[tuple[MenaiCFGValue, int]] = []
    for value, predecessor in receiver.incoming:
        literal = definitions.get(value.id)
        if not isinstance(literal, (MenaiCFGMakeListInstr, MenaiCFGMakeVectorInstr)):
            return None

        if _container_kind(literal) != kind:
            return None

        element = _selected_element(literal, index)
        if element is None:
            return None

        incoming.append((element, predecessor))

    return (instr, tuple(incoming)) if incoming else None


def _selected_index(
    op: str,
    args: tuple[MenaiCFGValue, ...],
    definitions: dict[int, MenaiCFGInstr],
) -> int | None:
    """
    Return the index an element accessor reads, or None.

    The index is counted from the start of the container, and -1 means the last
    element.  An index operand that is not an integer literal, or is negative,
    is not a shape the fold can decide.
    """
    if op == 'list-first':
        return 0 if len(args) == 1 else None

    if op == 'list-last':
        return -1 if len(args) == 1 else None

    if len(args) != 2:
        return None

    index_instr = definitions.get(args[1].id)
    if not isinstance(index_instr, MenaiCFGConstInstr):
        return None

    if not isinstance(index_instr.value, MenaiInteger) or index_instr.value.value < 0:
        return None

    return index_instr.value.value


def _selected_element(
    literal: MenaiCFGMakeListInstr | MenaiCFGMakeVectorInstr,
    index: int,
) -> MenaiCFGValue | None:
    """
    Return the element of `literal` at `index`, or None if it has none.

    A negative index counts from the end.  An out-of-range index returns None so
    the caller declines the whole fold: the accessor would raise at runtime for
    that shape, and folding it would suppress the raise.
    """
    count = len(literal.args)
    position = count + index if index < 0 else index
    if not 0 <= position < count:
        return None

    return literal.args[position]


def _with_leading_phis(
    instrs: tuple[MenaiCFGInstr, ...],
    added: tuple[MenaiCFGPhiInstr, ...],
) -> tuple[MenaiCFGInstr, ...]:
    """
    Return `instrs` with `added` placed after the phi instructions already leading it.

    A block's phis must be a prefix: the VCode builder reads them from the front
    of the block and stops at the first instruction that is not a phi, so a phi
    anywhere else would never have its elimination copy emitted.
    """
    prefix = 0
    while prefix < len(instrs) and isinstance(instrs[prefix], MenaiCFGPhiInstr):
        prefix += 1

    return instrs[:prefix] + added + instrs[prefix:]


def _value_definitions(func: MenaiCFGFunction) -> dict[int, MenaiCFGInstr]:
    """Map each defined SSA value id in a function to its defining instruction."""
    result: dict[int, MenaiCFGInstr] = {}
    for block in func.blocks:
        for instr in block.instrs:
            result_id = result_id_in_instr(instr)
            if result_id is not None:
                result[result_id] = instr

    return result


def _next_value_id(func: MenaiCFGFunction) -> int:
    """
    Return one above the highest SSA value id used anywhere in `func`.

    SSA value ids are unique within a function, so a fresh definition must be
    numbered above every id already present, whether it is defined or only read.
    """
    highest = -1
    for block in func.blocks:
        for instr in block.instrs:
            result_id = result_id_in_instr(instr)
            if result_id is not None:
                highest = max(highest, result_id)

            for value_id in value_ids_in_instr(instr):
                highest = max(highest, value_id)

        if block.terminator is not None:
            for value_id in value_ids_in_term(block.terminator):
                highest = max(highest, value_id)

    return highest + 1
