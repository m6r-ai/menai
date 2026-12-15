"""
Type facts for CFG interprocedural type analysis.

A TypeFact records what is statically known about the type of an SSA value.
The lattice has four levels:

    BOTTOM          no information yet (the initial value)
    Known(kind, struct_type, enum_type, container)   a proven type
    Union(members)   a value that may have one of several proven types
    ANY             conflicting proven types (top)

BOTTOM is the bottom element and ANY is the top element.  Keeping "no
information" and "conflicting information" distinct is what makes the
interprocedural fixed point converge: joining two different known kinds yields a
Union above both, not BOTTOM, so parameter facts only ever move up the lattice.

A Union is flattened, deduplicates facts of the same kind, and is bounded at
``_MAX_UNION_ARMS`` members.  A join that would exceed the bound falls back to
ANY, because a larger union no longer decides a guard and the join must stay
cheap.  A union of one member is that member.  A union never holds ANY as a
member: ANY absorbs every fact, so a union holding it names nothing, and two
unions differing only in which ANY members they hold are each below the other,
which no fixed point can converge on.  A join that would need such a member
(two members of the same kind whose merge exceeds the nesting bound) is ANY.

The struct type is carried only when the kind is 'struct' and the specific
struct type identity is known.  MenaiStructType equality and hashing are
tag-based, so facts compare and join by struct type identity.  The enum type is
carried analogously.

Containers carry a `ContainerFact`, a *may* description of what the value can
hold.  For a list, vector, byte string, string or set it is a single element
fact: the join over every element the value may hold.  For a dict it is a map
from a constant key to the fact of the value that key may hold, plus an element
fact that is the join over values.  The polarity is deliberately may, not must:

    - BOTTOM as an element fact means the container is empty;
    - ANY as an element fact means its elements are unknown;
    - a dict entry that is present means the key *may* hold that fact;
    - a dict with `complete` set has every key in its entry map, so a key
      absent from the map is absent from the dict.

A join over elements is a join, so a loop's empty seed contributes nothing and
a loop that adds an integer to an empty vector yields `Union{none, integer}`.
A join where either side has no container component yields no component: the
paths do not agree closely enough to say what the value holds.

Join rules:

    BOTTOM  ⊔ x              = x
    ANY     ⊔ x              = ANY
    Known(k) ⊔ Known(k)      = Known(k)                (k != 'struct'/'enum')
    Known('struct', t) ⊔ Known('struct', t) = Known('struct', t)
    Known('struct', t1) ⊔ Known('struct', t2) = Known('struct', None)  (t1 != t2)
    Known('enum', t) ⊔ Known('enum', t) = Known('enum', t)
    Known('enum', t1) ⊔ Known('enum', t2) = Known('enum', None)  (t1 != t2)
    Known(k1) ⊔ Known(k2)    = Union{Known(k1), Known(k2)}   (k1 != k2)
    Union{...} ⊔ x           = Union{..., x}            (bounded by the arm limit)

A join of two different struct types yields Known('struct', None): the value is
still known to be a struct, but its specific type identity is lost, so field
accesses cannot be resolved to indices.  The enum case is analogous: a join of
two different enum types yields Known('enum', None), so the value is still known
to be an enum but its specific type identity is lost.
"""

from __future__ import annotations

from dataclasses import dataclass

from menai.menai_value import (
    MenaiBoolean,
    MenaiBytes,
    MenaiDict,
    MenaiFloat,
    MenaiFunction,
    MenaiInteger,
    MenaiList,
    MenaiNone,
    MenaiSet,
    MenaiString,
    MenaiStruct,
    MenaiStructType,
    MenaiEnum,
    MenaiEnumType,
    MenaiSymbol,
    MenaiValue,
    MenaiVector,
)

_MAX_UNION_ARMS = 4

# A container fact can nest: a vector of vectors, a dict whose value is a dict.
# A loop that wraps a container in itself would grow that nesting once per
# iteration without end, so joins stop at this depth and return ANY.  The
# bound is a termination guarantee, not a semantic one.
_MAX_FACT_DEPTH = 6

# A constant container is described by walking its contents.  These bounds keep
# that walk cheap on every compilation; exceeding one forfeits precision and
# never changes a result.
_CONSTANT_DEPTH = 4
_CONSTANT_ELEMENT_BUDGET = 100_000
_MAX_DICT_ENTRIES = 32

_CONTAINER_KINDS = frozenset({'list', 'vector', 'dict', 'set', 'bytes', 'string'})

_VALUE_TYPE_MAP = {
    MenaiNone: 'none',
    MenaiBoolean: 'boolean',
    MenaiInteger: 'integer',
    MenaiFloat: 'float',
    MenaiString: 'string',
    MenaiSymbol: 'symbol',
    MenaiList: 'list',
    MenaiDict: 'dict',
    MenaiSet: 'set',
    MenaiVector: 'vector',
    MenaiFunction: 'function',
    MenaiBytes: 'bytes',
    MenaiStruct: 'struct',
    MenaiStructType: 'structtype',
    MenaiEnum: 'enum',
    MenaiEnumType: 'enumtype',
}


@dataclass(frozen=True)
class TypeFact:
    """
    What is statically known about the type of an SSA value.

    `kind` is one of:
      - 'bottom' — no information yet
      - a Menai type name — a proven type
      - 'union' — one of several proven types
      - 'any' — conflicting proven types (top)

    `struct_type` is set only when `kind == 'struct'` and the specific struct
    type identity is known; it is None when the value is a struct of unknown
    identity.  `enum_type` is analogous.  `members` is non-empty only for a
    union.  `container` describes what a container value may hold.
    """
    kind: str
    struct_type: MenaiStructType | None = None
    enum_type: MenaiEnumType | None = None
    members: tuple['TypeFact', ...] = ()
    container: 'ContainerFact | None' = None

    def is_bottom(self) -> bool:
        """True if no type information is known yet."""
        return self.kind == 'bottom'

    def is_any(self) -> bool:
        """True if the value has conflicting proven types."""
        return self.kind == 'any'

    def is_union(self) -> bool:
        """True if the value may have one of several proven types."""
        return self.kind == 'union'

    def is_known(self) -> bool:
        """True if a single type is proven."""
        return self.kind not in ('bottom', 'any', 'union')

    def is_struct_of(self, struct_type: MenaiStructType) -> bool:
        """True if this fact proves the value is a struct of the given type."""
        return self.kind == 'struct' and self.struct_type == struct_type

    def is_enum_of(self, enum_type: MenaiEnumType) -> bool:
        """True if this fact proves the value is an enum of the given type."""
        return self.kind == 'enum' and self.enum_type == enum_type

    def element_fact(self) -> TypeFact:
        """
        Return the fact of an element read from this container.

        A union contributes the element facts of its container members: a read
        from a value that is not a container raises, so any path that returns a
        value went through a container member.  A union with no container member,
        and a non-container, yield ANY.
        """
        if self.is_union():
            result = BOTTOM
            found = False
            for member in self.members:
                if member.kind in _CONTAINER_KINDS:
                    result = join(result, member.element_fact())
                    found = True

            return result if found else ANY

        if self.kind not in _CONTAINER_KINDS:
            return ANY

        if self.container is None:
            return ANY

        return self.container.element

    def entry_fact(self, key: MenaiValue) -> TypeFact:
        """
        Return the fact of `key` read from this dict, without its default.

        A key present in the entry map may hold that fact.  A key absent from a
        complete dict is absent, so BOTTOM is returned and the read's default
        supplies the value.  A key absent from an incomplete dict may hold any
        value the dict holds, so the element fact is returned.  A receiver that
        is not a dict yields ANY.
        """
        if self.is_union():
            result = BOTTOM
            found = False
            for member in self.members:
                if member.kind == 'dict':
                    result = join(result, member.entry_fact(key))
                    found = True

            return result if found else ANY

        if self.kind != 'dict':
            return ANY

        if self.container is None:
            return ANY

        for entry_key, entry_value in self.container.entries:
            if entry_key == key:
                return entry_value

        if self.container.complete:
            return BOTTOM

        return self.container.element

    def exact_entry_fact(self, key: MenaiValue, default: TypeFact) -> TypeFact | None:
        """
        Return the fact of `key` when every path that returns has that exact entry.

        This is the complete-dict case: every key is in the entry map, so a key
        that is present holds exactly the recorded fact and a key that is absent
        returns `default`.  A union contributes its dict members: a non-dict
        member raises on the read, so any path that returns went through a
        dict, and a missing entry on a complete member returns the default
        rather than being dropped from the join.  None means the entry is not
        exact, and the caller must join the read's default instead.
        """
        if self.is_union():
            result = BOTTOM
            found = False
            for member in self.members:
                if member.kind != 'dict':
                    continue

                exact = member.exact_entry_fact(key, default)
                if exact is None:
                    return None

                result = join(result, exact)
                found = True

            return result if found else None

        if self.kind != 'dict' or self.container is None or not self.container.complete:
            return None

        for entry_key, entry_value in self.container.entries:
            if entry_key == key:
                return entry_value

        return default

    def with_kind(self, kind: str) -> TypeFact:
        """
        Narrow this fact to the members that satisfy a type predicate.

        This is the true edge of a runtime test: a value tested as `kind` is of
        that kind on the path where the test succeeded.  ANY narrows to the
        tested kind because the test proves it; BOTTOM stays BOTTOM because
        there was nothing to narrow.
        """
        if self.is_bottom():
            return BOTTOM

        if self.is_any():
            return TypeFact(kind=kind)

        if self.is_union():
            kept = [member for member in self.members if member.kind == kind]
            return make_union(kept)

        return self if self.kind == kind else BOTTOM

    def without_kind(self, kind: str) -> TypeFact:
        """
        Remove the members that satisfy a type predicate.

        This is the false edge of a runtime test: a value tested as `kind` is
        not that kind on the path where the test failed.
        """
        if self.is_bottom() or self.is_any():
            return self

        if self.is_union():
            kept = [member for member in self.members if member.kind != kind]
            return make_union(kept)

        return BOTTOM if self.kind == kind else self


BOTTOM = TypeFact(kind='bottom')
ANY = TypeFact(kind='any')


@dataclass(frozen=True)
class ContainerFact:
    """
    A may-description of what a container value can hold.

    `element` is the join over every element the value may hold.  `entries` maps
    a constant dict key to the fact of the value that key may hold.  `complete`
    is True when every key the dict can hold is in `entries`, so a key absent
    from the map is absent from the dict.
    """
    element: TypeFact = ANY
    entries: tuple[tuple[MenaiValue, TypeFact], ...] = ()
    complete: bool = False


def _fact_sort_key(fact: TypeFact) -> tuple[str, str, str]:
    """Return a deterministic sort key for a union member."""
    return fact.kind, repr(fact.struct_type), repr(fact.enum_type)


def _merge_known(a: TypeFact, b: TypeFact, depth: int = 0) -> TypeFact:
    """Join two facts of the same known kind, preserving container components."""
    if depth >= _MAX_FACT_DEPTH:
        return ANY

    if a.kind == 'struct':
        if a.struct_type != b.struct_type:
            return TypeFact(kind='struct')

        return TypeFact(kind='struct', struct_type=a.struct_type,
                        container=join_container(a.container, b.container, depth + 1))

    if a.kind == 'enum':
        if a.enum_type != b.enum_type:
            return TypeFact(kind='enum')

        return TypeFact(kind='enum', enum_type=a.enum_type,
                        container=join_container(a.container, b.container, depth + 1))

    return TypeFact(kind=a.kind, container=join_container(a.container, b.container, depth + 1))


def make_union(facts: list[TypeFact] | tuple[TypeFact, ...], depth: int = 0) -> TypeFact:
    """
    Build a normalized union from `facts`.

    Nested unions are flattened, BOTTOM is dropped, ANY absorbs, and facts of
    the same kind are merged.  A union that would exceed the arm limit becomes
    ANY.  A union of one member is that member.
    """
    if depth >= _MAX_FACT_DEPTH:
        return ANY

    members: list[TypeFact] = []
    for fact in facts:
        if fact.is_bottom():
            continue

        if fact.is_any():
            return ANY

        if fact.is_union():
            for member in fact.members:
                updated = _add_member(members, member, depth)
                if updated is None:
                    return ANY

                members = updated

        else:
            updated = _add_member(members, fact, depth)
            if updated is None:
                return ANY

            members = updated

    if len(members) == 1:
        return members[0]

    members.sort(key=_fact_sort_key)
    return TypeFact(kind='union', members=tuple(members))


def _add_member(members: list[TypeFact], fact: TypeFact, depth: int = 0) -> list[TypeFact] | None:
    """
    Add `fact` to `members`, merging a member of the same kind.

    None means the union cannot describe the result and must become ANY: either
    it would exceed the arm limit, or `fact` is ANY, or merging it into a member
    of its own kind yielded ANY because the nesting bound was reached.  A union
    may not hold ANY as a member.  ANY absorbs every fact, so a union with an ANY
    member is neither top nor a join of the arms its members name, and two such
    unions are each below the other, so a fixed point cannot converge on them.
    """
    if fact.is_any():
        return None

    if fact.is_union():
        for member in fact.members:
            result = _add_member(members, member, depth)
            if result is None:
                return None

            members = result

        return members

    for index, existing in enumerate(members):
        if existing.kind == fact.kind:
            merged = _merge_known(existing, fact, depth + 1)
            if merged.is_any():
                return None

            members[index] = merged
            return members

    if len(members) >= _MAX_UNION_ARMS:
        return None

    members.append(fact)
    return members


def join_container(
    a: ContainerFact | None,
    b: ContainerFact | None,
    depth: int = 0,
) -> ContainerFact | None:
    """
    Join two container components.

    No component on either side means no component: the paths do not agree
    closely enough to describe the contents.  Element facts join.  Dict entries
    are unioned, with a shared key's fact joined.  A dict is complete only when
    both sides are complete.
    """
    if a is None or b is None:
        return None

    if a is b:
        return a

    if depth >= _MAX_FACT_DEPTH:
        return ContainerFact(element=ANY)

    merged: dict[object, tuple[MenaiValue, TypeFact]] = {}
    for key, value in a.entries:
        merged[_key_identity(key)] = (key, value)

    for key, value in b.entries:
        identity = _key_identity(key)
        if identity in merged:
            old_key, old_value = merged[identity]
            merged[identity] = (old_key, join(old_value, value, depth + 1))

        else:
            merged[identity] = (key, value)

    entries = tuple(
        sorted(merged.values(), key=lambda item: repr(item[0]))
    )
    same_keys = (
        {_key_identity(key) for key, _ in a.entries}
        == {_key_identity(key) for key, _ in b.entries}
    )
    return ContainerFact(
        element=join(a.element, b.element, depth + 1),
        entries=entries,
        # A complete dict's key set is the whole key set, so a join of two
        # complete dicts is complete only when both name the same keys.  A key
        # present in one and absent from the other may be absent on a path, so
        # the joined entry map no longer describes every path exactly.
        complete=a.complete and b.complete and same_keys,
    )


def _key_identity(key: MenaiValue) -> object:
    """Return a hashable identity for a dict key, for entry-map joins."""
    return repr(key)


def join(a: TypeFact, b: TypeFact, depth: int = 0) -> TypeFact:
    """
    Least upper bound of two type facts.

    Returns the most precise fact implied by both inputs.  See the module
    docstring for the join rules.

    Equal operands return that operand: a join is idempotent, and comparing is
    cheaper than rebuilding.  A fold over a homogeneous collection joins the
    same fact with itself once per element, so this is the common case, not an
    optimisation for an unlikely one.
    """
    if a is b or (a == b):
        return a

    if depth >= _MAX_FACT_DEPTH:
        return ANY

    if a.is_bottom():
        return b

    if b.is_bottom():
        return a

    if a.is_any() or b.is_any():
        return ANY

    if a.is_union() or b.is_union():
        return make_union([a, b], depth + 1)

    if a.kind != b.kind:
        return make_union([a, b], depth + 1)

    return _merge_known(a, b, depth)


def fact_for_value(value: object) -> TypeFact:
    """
    Return the type fact for a constant MenaiValue instance.

    Container values record their contents, so a literal table, fixture dict or
    vector built by a constant constructor is precise before any transfer runs.
    The walk is bounded by depth and a work budget; beyond it the contents are
    ANY, which forfeits precision but never changes a result.
    """
    return _fact_for_value(value, 0, [_CONSTANT_ELEMENT_BUDGET])


def _fact_for_value(value: object, depth: int, budget: list[int]) -> TypeFact:
    """Recursive worker for `fact_for_value`."""
    if isinstance(value, MenaiStruct):
        return TypeFact(kind='struct', struct_type=value.struct_type)

    if isinstance(value, MenaiEnum):
        return TypeFact(kind='enum', enum_type=value.enum_type)

    if isinstance(value, (MenaiList, MenaiVector, MenaiSet)):
        if isinstance(value, MenaiList):
            kind = 'list'

        elif isinstance(value, MenaiVector):
            kind = 'vector'

        else:
            kind = 'set'

        return TypeFact(kind=kind, container=_elements_fact(value.elements, depth, budget))

    if isinstance(value, MenaiDict):
        return TypeFact(kind='dict', container=_dict_fact(value, depth, budget))

    if isinstance(value, MenaiBytes):
        element = BOTTOM if not value.value else TypeFact(kind='integer')
        return TypeFact(kind='bytes', container=ContainerFact(element=element))

    if isinstance(value, MenaiString):
        element = BOTTOM if not value.value else TypeFact(kind='string')
        return TypeFact(kind='string', container=ContainerFact(element=element))

    for cls, name in _VALUE_TYPE_MAP.items():
        if isinstance(value, cls):
            return TypeFact(kind=name)

    return BOTTOM


def _elements_fact(
    elements: tuple[MenaiValue, ...],
    depth: int,
    budget: list[int],
) -> ContainerFact:
    """Return the element component of a constant sequence."""
    if depth >= _CONSTANT_DEPTH:
        return ContainerFact(element=ANY)

    element = BOTTOM
    for item in elements:
        if budget[0] <= 0:
            return ContainerFact(element=ANY)

        budget[0] -= 1
        element = join(element, _fact_for_value(item, depth + 1, budget))

    return ContainerFact(element=element)


def _dict_fact(value: MenaiDict, depth: int, budget: list[int]) -> ContainerFact:
    """Return the entry and element component of a constant dict."""
    if depth >= _CONSTANT_DEPTH:
        return ContainerFact(element=ANY)

    if len(value.pairs) > _MAX_DICT_ENTRIES:
        return ContainerFact(element=ANY)

    element = BOTTOM
    entries: list[tuple[MenaiValue, TypeFact]] = []
    for key, item in value.pairs:
        if budget[0] <= 0:
            return ContainerFact(element=ANY)

        budget[0] -= 1
        item_fact = _fact_for_value(item, depth + 1, budget)
        element = join(element, item_fact)
        entries.append((key, item_fact))

    return ContainerFact(element=element, entries=tuple(entries), complete=True)


def limit_fact_depth(fact: TypeFact, depth: int = 0) -> TypeFact:
    """
    Return `fact` with any container nesting deeper than the bound removed.

    A recursive function that maps a container into itself builds a fact whose
    element is the fact itself, one level per fixed-point iteration.  The join
    bounds depth, but an analysis can also construct such a fact directly from
    a call's return fact.  Applying this before storing a fact keeps every
    fact finite, so the fixed point terminates.  Exceeding the bound forfeits
    precision; it never changes a result.
    """
    if depth >= _MAX_FACT_DEPTH:
        return ANY

    if fact.is_union():
        members = tuple(limit_fact_depth(member, depth + 1) for member in fact.members)
        if all(new is old for new, old in zip(members, fact.members)):
            return fact

        return make_union(members, depth)

    if fact.container is None:
        return fact

    element = limit_fact_depth(fact.container.element, depth + 1)
    entries = tuple(
        (key, limit_fact_depth(value, depth + 1))
        for key, value in fact.container.entries
    )
    unchanged = element is fact.container.element and all(
        new_value is old_value
        for (_, new_value), (_, old_value) in zip(entries, fact.container.entries)
    )
    if unchanged:
        return fact

    return TypeFact(
        kind=fact.kind,
        struct_type=fact.struct_type,
        enum_type=fact.enum_type,
        container=ContainerFact(
            element=element,
            entries=entries,
            complete=fact.container.complete,
        ),
    )


def fact_key(fact: TypeFact) -> tuple:
    """
    Return a hashable key that describes `fact` by its data.

    Used to key caches that must notice a change in the fact, never by object
    identity (ADR-0080).
    """
    return (
        fact.kind,
        fact.struct_type,
        fact.enum_type,
        tuple(fact_key(member) for member in fact.members),
        _container_key(fact.container),
    )


def _container_key(container: ContainerFact | None) -> tuple | None:
    """Return a hashable key for a container component."""
    if container is None:
        return None

    return (
        fact_key(container.element),
        container.complete,
        tuple((repr(key), fact_key(value)) for key, value in container.entries),
    )
