"""
Struct field constants for CFG interprocedural analysis.

A StructFieldFacts records, per struct field index, the value a struct is proven
to hold in that field.  It answers a different question from `TypeFact`: that
lattice says *what kind of value* an SSA value is, and this one says *which
constant* one of its fields is.  Together they let a struct's field read fold to
a constant, which is what removes a branch that tests it.

The polarity is the opposite of `TypeFact`'s, and deliberately so.  A field a
value does not prove is unproven, not unknown-in-a-way-that-joins-away: a value
with no fields recorded might hold anything, so it is the *top* of this lattice.
An empty map is therefore ANY, not BOTTOM, and joining is an intersection:

    join(a, b) = { index: value for index, value in a if b[index] == value }

    join(ANY, x) = ANY
    join({0: 0}, {0: 0}) = {0: 0}
    join({0: 0}, {0: 1}) = ANY          (the paths disagree)
    join({0: 0}, {1: 3}) = ANY          (each path proves a different field)

Iterating a join to a fixed point therefore only ever *removes* fields, which
terminates because the set of field indices is fixed by the struct type.  Start
every value at ANY and intersect in what its definitions prove; there is no
"first contribution wins" rule to get wrong, and no way for a later iteration to
add a field back.

Constants compare by `MenaiValue.__eq__`, which is structural for every type,
so two independently constructed `MenaiInteger(0)` values are the same constant.
`join_fields` returns one of its arguments when the intersection is one of them,
so the fixed point's "did anything change" test can compare by identity as well
as by equality.
"""

from menai.menai_value import MenaiValue

StructFieldFacts = dict[int, MenaiValue]

# The top of the lattice: no field is proven, so the value might hold anything.
ANY_FIELDS: StructFieldFacts = {}


def join_fields(a: StructFieldFacts, b: StructFieldFacts) -> StructFieldFacts:
    """
    Intersect two field-constant maps, keeping only the fields both prove.

    A field survives only when both sides prove it holds the same constant.  See
    the module docstring for why this is an intersection rather than a union.
    """
    if not a:
        return a

    if not b:
        return b

    shared = {index: value for index, value in a.items() if b.get(index) == value}

    if len(shared) == len(a):
        return a

    if len(shared) == len(b):
        return b

    return shared
