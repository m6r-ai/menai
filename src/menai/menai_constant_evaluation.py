"""
Evaluation of a builtin call whose operands are all compile-time constants.

The evaluator is one implementation shared by the two places that fold a
builtin call: the CFG constant folder, which needs the result early enough to
delete the branch that consumes it, and the VCode operand folder, which folds a
constant into an instruction word.  Keeping one implementation is not only about
duplication: the answer must agree, or a call folded at one level and left alone
at the other would produce two different programs from the same source.

The work is delegated to the AST constant folder's own fold functions, which are
the specification of what each foldable builtin computes on constants.  This
module supplies the value/literal conversion around them and the policy that
decides when folding is allowed.

Policy
------
A builtin is evaluated only when the AST folder folds it at all and only when it
cannot raise.  A raising builtin is refused: the folder already declined it, and
this evaluator runs on a program the folder has walked, so a builtin whose
operands only became constant during inlining or an earlier fold has never been
considered by the folder.  Evaluating it would turn a runtime error into a
silently folded value.

Only ValueError is caught, and it means "the fold function declined".  An
ArithmeticError is not a declined fold: it is a fold function failing to
reproduce the VM's result, and swallowing it would leave the expression to be
evaluated at run time where it should have been folded.  Letting it propagate
reports the fault instead of hiding it.
"""

from menai.ast.menai_ast import (
    MenaiASTBoolean,
    MenaiASTFloat,
    MenaiASTInteger,
    MenaiASTNode,
    MenaiASTString,
)
from menai.ast.menai_ast_constant_folder import MenaiASTConstantFolder
from menai.menai_builtin_registry import BUILTINS
from menai.menai_value import (
    MenaiBoolean,
    MenaiFloat,
    MenaiInteger,
    MenaiString,
    MenaiValue,
)

_FOLDER = MenaiASTConstantFolder()


def value_to_ast(value: MenaiValue) -> MenaiASTNode | None:
    """
    Return the AST literal node for value, or None if it has no literal form.

    Only the scalar types the AST folder's fold functions accept are converted.
    A value with no literal form yields None, and the caller leaves the
    enclosing builtin unfolded.
    """
    if isinstance(value, MenaiInteger):
        return MenaiASTInteger(value.value)

    if isinstance(value, MenaiFloat):
        return MenaiASTFloat(value.value)

    if isinstance(value, MenaiBoolean):
        return MenaiASTBoolean(value.value)

    if isinstance(value, MenaiString):
        return MenaiASTString(value.value)

    return None


def ast_to_value(node: MenaiASTNode) -> MenaiValue | None:
    """Return the MenaiValue for an AST literal node, or None."""
    if isinstance(node, MenaiASTInteger):
        return MenaiInteger(node.value)

    if isinstance(node, MenaiASTFloat):
        return MenaiFloat(node.value)

    if isinstance(node, MenaiASTBoolean):
        return MenaiBoolean(node.value)

    if isinstance(node, MenaiASTString):
        return MenaiString(node.value)

    return None


def evaluate_constant_builtin(op: str, args: tuple[MenaiValue, ...]) -> MenaiValue | None:
    """
    Return the value of op applied to args, or None if it cannot be folded.

    See the module docstring for which builtins are eligible and why a raising
    one is refused.
    """
    if f'${op}' not in MenaiASTConstantFolder.FOLDABLE_BUILTINS:
        return None

    info = BUILTINS.get(op)
    if info is None or info.may_raise:
        return None

    ast_args: list[MenaiASTNode] = []
    for arg in args:
        node = value_to_ast(arg)
        if node is None:
            return None

        ast_args.append(node)

    fold = _FOLDER._builtin_jump_table.get(f'${op}')  # pylint: disable=protected-access
    if fold is None:
        return None

    try:
        result = fold(ast_args)

    except ValueError:
        return None

    if result is None:
        return None

    return ast_to_value(result)
