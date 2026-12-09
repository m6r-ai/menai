"""
Menai CFG pass: fold an element accessor applied to a phi over container literals.

An element-selecting accessor whose receiver is a phi in the same block
distributes into a phi over the elements the accessor selects:

    %c = phi [(list a0 a1) <- p0, (list b0 b1) <- p1]
    %x = list-first %c

becomes

    %c = phi [(list a0 a1) <- p0, (list b0 b1) <- p1]
    %x = phi [a0 <- p0, b0 <- p1]

The element values already exist on their own paths, so the fold names them
rather than recomputing anything.  An element that reaches the merge is still
evaluated exactly once, which is the property ADR-0070's accessor-on-a-literal
fold gets by deleting the literal along with the accessor.  Once nothing reads
the container phi any more the cleanup sweeps it and the constructors feeding
it, so a value that was carried out of a function inside a tuple and taken
apart again at the call site stops being built at all.

Why this is a CFG pass
----------------------
ADR-0070 folds an accessor applied to a literal at IR level, because there the
literal is written inline as the accessor's argument or bound by a `let`.  A
value that reaches a *merge* has no such form: the receiver is a binding whose
value is an if-tree of literals, so an IR-level version would distribute
through that if-tree, duplicating every condition once per reader and
rebuilding, per element, the join the if-tree already has.  The phi is that
join, and it exists only once the CFG is built.

Being stated over the phi rather than over the if-tree also covers shapes no
single tree describes: a phi produced by exit-block merging, and the
single-entry phi that branch constant propagation leaves when one arm wins.

The pass runs before MenaiCFGInterprocTypeAnalysis, which is the consumer of
what it produces.  A phi joined from two or more literals is only known to be a
list, and a list proves nothing about its elements, so the type of a value read
out of one cannot be reported.  Read through the fold, `tag` becomes a phi of
the arms' enum constants, which the analysis joins to a proven enum type that
MenaiCFGPredicateFold and MenaiCFGEnumInstanceFold then fold on.

Scope
-----
Only the accessors that *select* an element are folded, and the element they
select is one of the literal's own operand values.  An accessor that computes a
value from the literal's shape — `list-length`, `list-rest`, `list-null?` —
would have to manufacture a fresh value on each arm, which is a different and
larger transformation; it is declined here.

Soundness
---------
Every fold agrees with the VM.  The accessor is left alone unless every arm's
literal actually has the selected element, because replacing an accessor that
would raise with a value would suppress the raise.  Every incoming value of the
phi must be a container literal of the kind the accessor reads: a phi arm that
is not one carries a container whose shape is unknown.

The fold preserves the CFG's phi invariant rather than working around it.  The
new phi sits in the block the accessor was in and names exactly the
predecessors the container phi names, so every entry names a real predecessor
and any edge that supplied one phi's value supplies the other's.  That matters
where the phi's result is a loop-carried variable: a back edge names the values
it carries and the VCode builder derives the back edge's copies from those
names, so a value that crossed an edge without being carried would be read at
the top of the next iteration with nothing having written it.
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
    Fold an element accessor whose receiver is a phi over container literals.

    See the module docstring for the transformation, its scope and its
    soundness argument.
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
        next_value_id = _next_value_id(func)
        replacements: dict[int, MenaiCFGValue] = {}
        new_blocks: list[MenaiCFGBlock] = []

        for block in func.blocks:
            block_phis = {
                instr.result.id: instr
                for instr in block.instrs
                if isinstance(instr, MenaiCFGPhiInstr)
            }
            added: list[MenaiCFGPhiInstr] = []
            kept: list[MenaiCFGInstr] = []

            for instr in block.instrs:
                folded = _fold_accessor(instr, block_phis, definitions)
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
        func = substitute_value_in_function(func, replacements)
        return clean_up_after_branch_rewrite(func), True


def _fold_accessor(
    instr: MenaiCFGInstr,
    block_phis: dict[int, MenaiCFGPhiInstr],
    definitions: dict[int, MenaiCFGInstr],
) -> tuple[MenaiCFGBuiltinInstr, tuple[tuple[MenaiCFGValue, int], ...]] | None:
    """
    Return the accessor and the incoming pairs of the phi that replaces it, or None.

    `block_phis` maps the SSA value ids defined by phis in the instruction's own
    block; the receiver must be one of them, so that the new phi's entries name
    the same predecessors as the ones the accessor read.  `definitions` maps
    every other defined value id in the function to its defining instruction.
    """
    if not isinstance(instr, MenaiCFGBuiltinInstr):
        return None

    container_kind = _ACCESSOR_CONTAINERS.get(instr.op)
    if container_kind is None or not instr.args:
        return None

    index = _selected_index(instr.op, instr.args, definitions)
    if index is None:
        return None

    receiver = block_phis.get(instr.args[0].id)
    if receiver is None:
        return None

    literal_type = MenaiCFGMakeListInstr if container_kind == 'list' else MenaiCFGMakeVectorInstr
    incoming: list[tuple[MenaiCFGValue, int]] = []
    for value, predecessor in receiver.incoming:
        literal = definitions.get(value.id)
        if not isinstance(literal, literal_type):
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
    that arm's shape, and folding it would suppress the raise.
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
