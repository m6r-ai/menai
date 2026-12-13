"""
CFG pass: fold a builtin call whose operands are all constants.

A builtin call whose every operand is defined by a constant instruction is
evaluated and replaced by a constant, and a branch whose condition is then a
constant becomes an unconditional jump.  The block the branch no longer reaches
is disconnected, so an arm that tested a provable constant is deleted rather
than compiled.

This exists because the fold that produces such a call happens in the CFG, after
the AST constant folder has run.  The struct field fold in
`MenaiCFGInterprocTypeAnalysis`, for instance, turns a field read into a
constant, which leaves `(integer=? <that constant> <other constant>)` behind; the
AST folder could never have seen it, and the VCode folder sees it only once the
CFG has already chosen its blocks.  Folding it here is what lets the branch and
its arm disappear.

Evaluation is delegated to `menai.menai_constant_evaluation`, the same evaluator
the VCode folder uses, so a call folded at one level cannot be folded differently
at the other.  A builtin that the evaluator declines — because the AST folder
does not fold it, an operand has no literal form, or it may raise — is left
alone.

The branch case is deliberately restricted to a condition that is a boolean
constant.  Menai has no truthiness: a branch condition is a boolean, so a
constant condition is exactly `#t` or `#f` and the target is known.  A constant
of any other type would be a type error at run time, which the pass must not turn
into a silently chosen branch.

Folding a branch to a jump leaves the other successor with no predecessors.  The
pass does not delete it: `clean_up_after_branch_rewrite` removes blocks that
became unreachable, so the deletion stays in one place and this pass only
rewrites terminators.
"""

from dataclasses import replace

from menai.cfg.menai_cfg import (
    MenaiCFGBlock,
    MenaiCFGBuiltinInstr,
    MenaiCFGBranchTerm,
    MenaiCFGConstInstr,
    MenaiCFGFunction,
    MenaiCFGJumpTerm,
)
from menai.cfg.menai_cfg_optimization_pass import (
    MenaiCFGContext,
    MenaiCFGPerFunctionPass,
    clean_up_after_branch_rewrite,
)
from menai.menai_constant_evaluation import evaluate_constant_builtin
from menai.menai_value import MenaiBoolean, MenaiValue


class MenaiCFGFoldConstants(MenaiCFGPerFunctionPass):
    """
    Fold constant-operand builtin calls and branches on constant conditions.

    See the module docstring for what is folded and why it runs here.
    """

    def _optimize_function(
        self,
        func: MenaiCFGFunction,
        context: MenaiCFGContext,
    ) -> tuple[MenaiCFGFunction, bool]:
        """Fold every constant-operand builtin, then every constant branch."""
        changed = False
        while True:
            folded, folded_changed = self._fold_builtins(func)
            rewired, rewired_changed = self._fold_branches(folded)
            if not folded_changed and not rewired_changed:
                return rewired, changed

            func = rewired
            changed = True

    def _fold_builtins(self, func: MenaiCFGFunction) -> tuple[MenaiCFGFunction, bool]:
        """
        Replace each builtin with all-constant operands by a constant.

        A replaced instruction keeps its result value, so its readers need no
        rewrite.  The instructions that defined the operands are left in place:
        a later use may still read them, and dead-constant removal is not this
        pass's job.
        """
        constants = _constant_values(func)
        changed = False
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            new_instrs: list = []
            for instr in block.instrs:
                replacement = _folded_builtin(instr, constants)
                if replacement is None:
                    new_instrs.append(instr)
                    continue

                new_instrs.append(replacement)
                changed = True

            new_blocks.append(replace(block, instrs=tuple(new_instrs)))

        if not changed:
            return func, False

        return replace(func, blocks=tuple(new_blocks)), True

    def _fold_branches(self, func: MenaiCFGFunction) -> tuple[MenaiCFGFunction, bool]:
        """
        Replace a branch on a constant boolean condition by a direct jump.

        The unreachable successor is left for `clean_up_after_branch_rewrite`,
        which is also what clears the definitions the branch orphaned.
        """
        constants = _constant_values(func)
        changed = False
        new_blocks: list[MenaiCFGBlock] = []
        for block in func.blocks:
            term = block.terminator
            if isinstance(term, MenaiCFGBranchTerm):
                condition = constants.get(term.cond.id)
                if isinstance(condition, MenaiBoolean):
                    target = term.true_block if condition.value else term.false_block
                    block = replace(block, terminator=MenaiCFGJumpTerm(target=target))
                    changed = True

            new_blocks.append(block)

        if not changed:
            return func, False

        cleaned = clean_up_after_branch_rewrite(replace(func, blocks=tuple(new_blocks)))
        return cleaned, True


def _constant_values(func: MenaiCFGFunction) -> dict[int, MenaiValue]:
    """Return the value each constant instruction in `func` defines."""
    result: dict[int, MenaiValue] = {}
    for block in func.blocks:
        for instr in block.instrs:
            if isinstance(instr, MenaiCFGConstInstr):
                result[instr.result.id] = instr.value

    return result


def _folded_builtin(
    instr: object,
    constants: dict[int, MenaiValue],
) -> MenaiCFGConstInstr | None:
    """
    Return the constant instruction `instr` folds to, or None.

    Only a builtin whose every operand is a constant is folded.  The result
    keeps the instruction's own result value, so no reader is rewritten.
    """
    if not isinstance(instr, MenaiCFGBuiltinInstr):
        return None

    args: list[MenaiValue] = []
    for arg in instr.args:
        value = constants.get(arg.id)
        if value is None:
            return None

        args.append(value)

    folded = evaluate_constant_builtin(instr.op, tuple(args))
    if folded is None:
        return None

    return MenaiCFGConstInstr(result=instr.result, value=folded)
