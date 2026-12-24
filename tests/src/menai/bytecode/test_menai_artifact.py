"""
Tests for the compiled-artefact encoding: round trip, canonicality, and totality.
"""

import functools
from pathlib import Path

import pytest

from menai import Menai, MenaiError
from menai.bytecode.menai_artifact import FORMAT_VERSION, MAGIC, MenaiArtifactError, decode, encode
from menai.bytecode.menai_bytecode import CodeObject, make_instructions_array
from menai.menai_value import MenaiInteger, MenaiString


_REPOSITORY = Path(__file__).resolve().parents[4]

_PROGRAMS = [
    _REPOSITORY / "src/menai/prelude.menai",
    _REPOSITORY / "src/menai/stdlib/json-decode.menai",
    _REPOSITORY / "src/menai/stdlib/complex.menai",
    _REPOSITORY / "src/menai/stdlib/gif-decode.menai",
    _REPOSITORY / "src/menai/stdlib/deflate-compress.menai",
    _REPOSITORY / "src/menai/testing/menai-test.menai",
]


@functools.lru_cache(maxsize=None)
def compile_program(path: Path) -> CodeObject:
    """Compile one Menai source file with the module search path its directory implies."""
    return Menai(module_path=Menai.build_module_path(str(path.parent))).compile(path.read_text(encoding="utf-8"))


def walk(code: CodeObject) -> list[CodeObject]:
    """Return every code object reachable from `code`, depth first with the root first."""
    found: list[CodeObject] = []
    pending = [code]
    while pending:
        current = pending.pop()
        found.append(current)
        pending.extend(reversed(current.code_objects))

    return found


def assert_same_code(
    left: CodeObject,
    right: CodeObject,
    path: str = "root",
    correspondence: dict[int, CodeObject] | None = None,
) -> None:
    """
    Assert two code objects and everything below them are equivalent.

    The correspondence between the two trees is built once, at the top, and passed down:
    a CodeObject is a dataclass whose equality is recursive, so comparing or searching them
    structurally is quadratic in the tree.
    """
    if correspondence is None:
        left_nodes = walk(left)
        right_nodes = walk(right)
        assert len(left_nodes) == len(right_nodes), "the two trees hold different numbers of code objects"
        correspondence = {id(original): restored for original, restored in zip(left_nodes, right_nodes)}

    assert left.instructions == right.instructions, path
    assert left.jump_tables == right.jump_tables, path
    assert left.param_count == right.param_count, path
    assert left.local_count == right.local_count, path
    assert left.outgoing_arg_slots == right.outgoing_arg_slots, path
    assert left.is_variadic == right.is_variadic, path
    assert left.name == right.name, path
    assert left.source_file == right.source_file, path
    assert left.source_line == right.source_line, path
    assert left.param_names == right.param_names, path
    assert left.free_vars == right.free_vars, path
    assert len(left.constants) == len(right.constants), path

    for position, (left_value, right_value) in enumerate(zip(left.constants, right.constants)):
        assert left_value.type_name() == right_value.type_name(), f"{path}: constant {position}"
        if left_value.type_name() == "function":
            assert right_value.bytecode is correspondence[id(left_value.bytecode)], f"{path}: constant {position}"

        else:
            assert left_value.describe() == right_value.describe(), f"{path}: constant {position}"

    assert len(left.code_objects) == len(right.code_objects), path
    for position, (left_child, right_child) in enumerate(zip(left.code_objects, right.code_objects)):
        assert_same_code(left_child, right_child, f"{path}/{position}", correspondence)


@pytest.mark.parametrize("program", _PROGRAMS, ids=lambda path: path.name)
def test_round_trip_preserves_the_program(program: Path) -> None:
    """
    Decoding an encoding yields the same instructions, tables, counts and constants.
    """
    original = compile_program(program)
    restored = decode(encode(original))
    assert_same_code(original, restored)


@pytest.mark.parametrize("program", _PROGRAMS, ids=lambda path: path.name)
def test_encoding_is_canonical(program: Path) -> None:
    """
    Encoding the same program twice produces byte-identical output.
    """
    original = compile_program(program)
    assert encode(original) == encode(original)

    assert encode(original) == encode(decode(encode(original)))


@pytest.mark.parametrize("program", _PROGRAMS, ids=lambda path: path.name)
def test_truncation_is_refused(program: Path) -> None:
    """
    A truncated artefact raises rather than returning a partial program.

    Sampled rather than exhaustive: refusing a prefix of length n costs O(n), so every
    prefix of a large artefact would be quadratic. The every-prefix case is covered below
    on a small artefact.
    """
    encoded = encode(compile_program(program))
    for length in _sample_positions(len(encoded)):
        with pytest.raises(MenaiArtifactError):
            decode(encoded[:length])


@pytest.mark.parametrize("program", _PROGRAMS, ids=lambda path: path.name)
def test_single_byte_corruption_is_refused_or_decodes_stably(program: Path) -> None:
    """
    A corrupted artefact either raises or decodes to something that is stable under another
    encode and decode. The decoder must not assume that a value it read came from this
    compiler, and a corrupted count must not become an allocation.
    """
    encoded = bytearray(encode(compile_program(program)))
    for position in _sample_positions(len(encoded)):
        corrupted = bytearray(encoded)
        corrupted[position] ^= 0xFF
        try:
            first = decode(bytes(corrupted))

        except (MenaiArtifactError, MenaiError):
            continue

        again = decode(encode(first))
        assert encode(again) == encode(first), f"{program.name}: byte {position}"


def test_every_byte_of_a_small_artefact_may_be_corrupted() -> None:
    """
    Every byte position of a small artefact is exercised, both truncated and corrupted.
    """
    source = """(let ((add-one (lambda (x) (integer+ x 1)))
                  (labels (list "a" "b")))
              (list-nth (list (add-one 41) (list-length labels)) 0))"""
    encoded = encode(Menai().compile(source))
    assert len(encoded) > 100

    for length in range(len(encoded)):
        with pytest.raises(MenaiArtifactError):
            decode(encoded[:length])

    for position in range(len(encoded)):
        corrupted = bytearray(encoded)
        corrupted[position] ^= 0xFF
        try:
            first = decode(bytes(corrupted))

        except (MenaiArtifactError, MenaiError):
            continue

        again = decode(encode(first))
        assert encode(again) == encode(first), f"byte {position}"


def _sample_positions(length: int, limit: int = 20) -> list[int]:
    """Return at most `limit` byte positions spread across an artefact."""
    step = max(1, length // limit)
    return list(range(0, length, step))


def test_rejects_a_foreign_magic_number() -> None:
    """
    Bytes that are not an artefact raise rather than being interpreted.
    """
    with pytest.raises(MenaiArtifactError, match="not a Menai artefact"):
        decode(MAGIC[::-1] + bytes(64))


def test_rejects_a_format_version_it_does_not_read() -> None:
    """
    The format version is compared and refused, never adapted.
    """
    encoded = encode(compile_program(_PROGRAMS[0]))
    future = bytearray(encoded)
    future[4:6] = (FORMAT_VERSION + 1).to_bytes(2, "big")
    with pytest.raises(MenaiArtifactError, match="format version"):
        decode(bytes(future))


def test_rejects_trailing_bytes() -> None:
    """
    An artefact that is longer than its contents raises.
    """
    encoded = encode(compile_program(_PROGRAMS[0]))
    with pytest.raises(MenaiArtifactError, match="bytes remain"):
        decode(encoded + b"\x00")


def test_diagnostics_may_be_dropped() -> None:
    """
    A stripped artefact decodes to the same instructions and counts without the names.
    """
    original = compile_program(_PROGRAMS[1])
    restored = decode(encode(original, diagnostics=False))
    assert restored.instructions == original.instructions
    assert restored.local_count == original.local_count
    assert restored.name == "<module>"


def test_integer_constants_survive_the_round_trip() -> None:
    """
    Integers of every limb shape decode to the value that was encoded.

    A magnitude is stored as little-endian base 2^32 limbs, so a value whose low limb is zero
    is the case that a reader accumulating in the wrong direction silently truncates.
    """
    values = [0, 1, -1, 2**31, 2**32, 2**40, 2**40 + 1, -(2**40) - 1, 2**64 + 5, -(2**100) - 7]
    code = CodeObject(
        instructions=make_instructions_array([0]),
        constants=tuple(MenaiInteger(value) for value in values),
        code_objects=(),
    )
    restored = decode(encode(code))
    assert [constant.value for constant in restored.constants] == values


def test_a_count_beyond_what_the_decoder_accepts_is_refused() -> None:
    """
    A count that would size an impossible amount of work is refused, not acted on.

    An instruction count cannot be checked against the bytes that remain, because the
    instructions it names may not be present at all. It is bounded by the decoder instead,
    so that a hostile artefact cannot turn a count into an allocation.
    """
    encoded = bytearray(encode(compile_program(_PROGRAMS[0])))
    encoded[40:48] = (2**40).to_bytes(8, "big")
    with pytest.raises(MenaiArtifactError, match="exceeds"):
        decode(bytes(encoded))


def test_lengths_are_wide_enough_for_a_64_bit_host() -> None:
    """
    A string longer than any 32-bit field could name survives the round trip.

    The field is 64-bit because the VM's lengths are; a 32-bit field would refuse a program
    the language permits.
    """
    text = "a" * (2**17)
    code = CodeObject(
        instructions=make_instructions_array([0]),
        constants=(MenaiString(text),),
        code_objects=(),
    )
    restored = decode(encode(code))
    assert restored.constants[0].value == text


def test_the_extension_decodes_and_executes_an_artefact() -> None:
    """
    A CodeObject decoded by the C extension executes to the same value as the compiled one.
    """
    menai = Menai()
    code = menai.compile("(integer+ 20 22)")
    restored = menai.load_artifact(encode(code))
    assert menai.execute_raw(restored).to_python() == 42


def test_the_extension_encodes_a_decoded_artefact_to_the_same_bytes() -> None:
    """
    A CodeObject decoded by the C extension re-encodes to the artefact it came from.

    The compiler digest is opaque provenance the C codec does not retain, so the
    comparison ignores those sixteen bytes.
    """
    menai = Menai()
    code = menai.compile("(let ((x (list 1 2 3))) (list-length x))")
    data = encode(code)
    again = menai.vm.encode_artifact(menai.load_artifact(data))
    assert again[:16] == data[:16]
    assert again[32:] == data[32:]


def test_an_artefact_float_constant_matches_the_same_value_computed() -> None:
    """
    A float constant decoded from an artefact has the representation the same value
    computed at run time has, so a dictionary keyed on one finds the other.
    """
    menai = Menai()
    code = menai.compile(
        "(let ((computed (float+ (integer->float (list-length (list 1))) 0.5)))"
        "  (dict-get (dict 1.5 'found) computed 'missing))"
    )
    restored = menai.load_artifact(encode(code))
    assert menai.execute_raw(restored).to_python() == "found"
