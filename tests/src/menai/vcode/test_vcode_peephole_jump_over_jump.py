"""
Tests for jump-over-jump elimination across a block boundary.

The pass replaces JUMP_IF_TRUE/FALSE @L1 followed by JUMP @L2 with the inverted
conditional targeting @L2, and removes the JUMP.  That is only sound when the
conditional and the JUMP are in the same block: after the rewrite the
conditional's not-taken arm is the fall-through, and it walks over the labels
that sat between the two.

A label between them that another jump targets begins a block control can enter
without executing the conditional.  The JUMP that follows such a label is that
block's own exit, not the conditional's not-taken arm; consuming it leaves
anyone entering at the label running on into whatever the JUMP's target block
happens to be laid out after.

Covers:
  1. A targeted label between the conditional and the JUMP prevents the rewrite.
  2. An untargeted label between them does not prevent it.
  3. A loop whose widening test compiles through such a pair computes the right
     code sizes.
"""

from menai import Menai
from menai.vcode.menai_vcode import (
    MenaiVCodeCopy,
    MenaiVCodeFunction,
    MenaiVCodeJump,
    MenaiVCodeJumpIfFalse,
    MenaiVCodeJumpIfTrue,
    MenaiVCodeLabel,
    MenaiVCodeOperand,
    MenaiVCodeReg,
    MenaiVCodeReturn,
)
from menai.vcode.menai_vcode_peephole import _eliminate_jump_over_jump

_COND = MenaiVCodeReg(id=0)
_OTHER = MenaiVCodeReg(id=1)
_TAIL = MenaiVCodeReg(id=2)


def _instrs(*instrs):
    return list(instrs)


def _conditionals(instrs):
    return [
        instr
        for instr in instrs
        if isinstance(instr, (MenaiVCodeJumpIfTrue, MenaiVCodeJumpIfFalse))
    ]


class TestTargetedLabel:
    """A label another jump targets marks a block entry, not a marker."""

    def test_rewrite_is_refused(self):
        """
        Both branches enter the block that the label between the conditional and
        the jump begins, and that block ends in a jump to the shared end block.
        The pair therefore spans a block boundary, and neither instruction is
        rewritten: the conditional keeps its polarity and its target.
        """
        instrs = _instrs(
            MenaiVCodeJumpIfTrue(cond=_COND, label="then"),
            MenaiVCodeLabel(name="else"),
            MenaiVCodeJump(label="end"),
            MenaiVCodeLabel(name="then"),
            MenaiVCodeJumpIfFalse(cond=_OTHER, label="else"),
            MenaiVCodeLabel(name="end"),
            MenaiVCodeCopy(dst=_TAIL, src=_OTHER),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_TAIL)),
        )

        result, changed = _eliminate_jump_over_jump(instrs)

        assert not changed, "the pair spans a block boundary and must be left alone"
        assert result == instrs

    def test_entry_at_the_label_keeps_its_exit(self):
        """
        A jump that enters at the label must still find the jump that ends that
        block, so the block cannot lose its exit.
        """
        instrs = _instrs(
            MenaiVCodeJumpIfFalse(cond=_COND, label="first"),
            MenaiVCodeLabel(name="second"),
            MenaiVCodeJump(label="end"),
            MenaiVCodeLabel(name="first"),
            MenaiVCodeJumpIfTrue(cond=_OTHER, label="second"),
            MenaiVCodeLabel(name="end"),
            MenaiVCodeCopy(dst=_TAIL, src=_OTHER),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_TAIL)),
        )

        result, _ = _eliminate_jump_over_jump(instrs)

        assert any(
            isinstance(instr, MenaiVCodeJump) and instr.label == "end"
            for instr in result
        ), "the block entered at the label must keep the jump that leaves it"


class TestUntargetedLabel:
    """A label no jump targets is a marker, and the pair is one block's tail."""

    def test_rewrite_applies(self):
        """
        With no jump entering at the label, the conditional and the jump that
        follows it are a single block's tail.  The conditional is inverted to
        take the jump's target and the jump is removed.
        """
        instrs = _instrs(
            MenaiVCodeJumpIfTrue(cond=_COND, label="then"),
            MenaiVCodeLabel(name="marker"),
            MenaiVCodeJump(label="end"),
            MenaiVCodeLabel(name="then"),
            MenaiVCodeLabel(name="end"),
            MenaiVCodeCopy(dst=_TAIL, src=_COND),
            MenaiVCodeReturn(value=MenaiVCodeOperand.of_reg(_TAIL)),
        )

        result, changed = _eliminate_jump_over_jump(instrs)

        assert changed
        assert not any(isinstance(instr, MenaiVCodeJump) for instr in result), (
            "the redundant jump should be removed"
        )
        assert [(type(instr).__name__, instr.label) for instr in _conditionals(result)] == [
            ("MenaiVCodeJumpIfFalse", "end")
        ]


_LZW_SHAPED_LOOP = """
(let
  ((data (string-hex->bytes "443405"))
   (read-code
    (lambda (b bit-pos width)
      (let ((start-byte (integer/ bit-pos 8))
            (start-bit (integer% bit-pos 8))
            (nbytes (integer/ (integer+ (integer+ start-bit width) 7) 8)))
        (let ((gather
               (lambda (k acc)
                 (if (integer>=? k nbytes)
                     acc
                     (gather
                       (integer+ k 1)
                       (integer-bit-or
                         acc
                         (integer-bit-shift-left
                           (bytes-nth b (integer+ start-byte k))
                           (integer* 8 k))))))))
          (list
            (integer-bit-and
              (integer-bit-shift-right (gather 0 0) start-bit)
              (integer- (integer-bit-shift-left 1 width) 1))
            (integer+ bit-pos width))))))
   (loop
    (lambda (bit-pos code-size next-code previous acc)
      (let ((read (read-code data bit-pos code-size)))
        (let ((code (list-first read)))
          (if (integer=? code 4)
              (loop (list-nth read 1) 3 6 #none acc)
              (if (integer=? code 5)
                  acc
                  (if (or (none? previous) (integer>=? next-code 4096))
                      (loop (list-nth read 1) code-size next-code code (bytes-append-u8 acc code))
                      (loop
                        (list-nth read 1)
                        (if (and (integer=? (integer+ next-code 1) (integer-bit-shift-left 1 code-size))
                                 (integer<? code-size 12))
                            (integer+ code-size 1)
                            code-size)
                        (integer+ next-code 1)
                        code
                        (bytes-append-u8 acc code))))))))))

  (bytes->list (loop 0 3 6 #none (bytes-concat))))
"""


class TestCodeSizeGrowthLoop:
    """A loop whose widening test drives a code size reads every code correctly."""

    def test_codes_are_read_with_the_growing_width(self):
        """
        The stream holds a clear code, four codes and an end code.  Reading each
        code at the width the dictionary has grown to yields the four codes in
        order.
        """
        assert Menai().evaluate(_LZW_SHAPED_LOOP) == [0, 1, 2, 3]
