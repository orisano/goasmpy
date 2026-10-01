import unittest

from goasmpy.goasm_amd64 import (
    AX,
    Args,
    BX,
    Char,
    CX,
    DI,
    Func,
    Global,
    JMP,
    K1,
    K7,
    L,
    Labels,
    Local,
    NOSPLIT,
    SI,
    X31,
    Y31,
    Z0,
    Z1,
    Z31,
    MemOperand,
    VPCMPB,
    VMOVDQU8,
    VMOVDQU64,
    VZEROUPPER,
    MOVQ,
    bindregs,
    broadcast_byte,
    data,
    comment,
    instruction,
    jump_if_any_bits_set,
    jump_if_equal,
    jump_if_zero,
    render,
    reset,
    tempregs,
)


class SIMDTest(unittest.TestCase):
    def test_vector_and_mask_registers(self):
        self.assertEqual(str(X31), "X31")
        self.assertEqual(str(Y31), "Y31")
        self.assertEqual(str(Z31), "Z31")
        self.assertEqual(str(K7), "K7")

    def test_avx512_emission(self):
        reset()
        data(Global("table"), [0x0102030405060708] * 2)
        with Func(Global("classify"), frame=0, args=0, flags=(NOSPLIT,)):
            VMOVDQU64(Global("table"), Z1)
            VPCMPB(1, Z1, Z0, K1)
            VMOVDQU8(Z0, K1, MemOperand(DI, 0))
            VZEROUPPER()
        self.assertEqual(
            render(),
            "DATA ·table+0(SB)/8, $0x0102030405060708\n"
            "DATA ·table+8(SB)/8, $0x0102030405060708\n"
            "GLOBL ·table(SB), RODATA|NOPTR, $16\n"
            "TEXT ·classify(SB), NOSPLIT, $0-0\n"
            "\tVMOVDQU64 ·table(SB), Z1\n"
            "\tVPCMPB $1, Z1, Z0, K1\n"
            "\tVMOVDQU8 Z0, K1, (DI)\n"
            "\tVZEROUPPER\n",
        )

    def test_byte_broadcast_hides_scalar_seed_sequence(self):
        reset()
        broadcast_byte(Char('"'), Z1, scratch=AX)
        broadcast_byte(Char('\\'), Y31, scratch=AX, seed=X31, comment="slash")
        self.assertEqual(
            render(),
            "\tMOVL $'\"', AX\n"
            "\tVPBROADCASTB AX, Z1\n"
            + "\t" + "MOVL $'\\\\', AX".ljust(45) + "// slash\n"
            + "\tVMOVD AX, X31\n"
            + "\tVPBROADCASTB X31, Y31\n",
        )

    def test_forward_label_is_bound_at_definition(self):
        reset()
        labels = Labels()
        JMP(labels.done)
        done = L(labels.done)
        self.assertEqual(str(done), "done")
        self.assertEqual(render(), "\tJMP done\ndone:\n")

    def test_character_literal(self):
        self.assertEqual(str(Char("\n")), "$'\\n'")
        self.assertEqual(str(Char("\\")), "$'\\\\'")

    def test_unknown_instruction_escape_hatch(self):
        reset()
        instruction("VEXAMPLE", Z0, Z1)
        self.assertEqual(render(), "\tVEXAMPLE Z0, Z1\n")

    def test_condition_shorthands(self):
        reset()
        labels = Labels()
        jump_if_zero(DI, labels.empty)
        jump_if_equal(DI, 16, labels.sixteen, width=8)
        jump_if_any_bits_set(DI, 0x80, labels.high_bit, width=8)
        self.assertEqual(
            render(),
            "\tTESTQ DI, DI\n"
            "\tJZ empty\n"
            "\tCMPB DI, $16\n"
            "\tJE sixteen\n"
            "\tTESTB $128, DI\n"
            "\tJNZ high_bit\n",
        )

    def test_condition_width_is_checked(self):
        reset()
        with self.assertRaisesRegex(ValueError, "condition width"):
            jump_if_zero(DI, Labels().done, width=24)

    def test_multiple_registers_can_be_bound_in_one_scope(self):
        reset()
        with bindregs(SI, DI, AX) as (source, destination, scratch):
            MOVQ(source, scratch)
            MOVQ(scratch, destination)
        self.assertEqual(render(), "\tMOVQ SI, AX\n\tMOVQ AX, DI\n")

    def test_named_stack_local_hides_plan9_slot_syntax(self):
        reset()
        tail = Local("tail", -16)
        MOVQ(AX, tail)
        MOVQ(tail.idx(DI), AX)
        self.assertEqual(
            render(),
            "\tMOVQ AX, tail-16(SP)\n\tMOVQ tail-16(SP)(DI*1), AX\n",
        )

    def test_function_arguments_are_declared_once(self):
        reset()
        args = Args(24, dst=0, srcLen=16)
        with Func(Global("arguments"), args=args):
            MOVQ(args.dst, AX)
            MOVQ(args.src_len, BX)
        self.assertEqual(
            render(),
            "TEXT ·arguments(SB), $0-24\n"
            "\tMOVQ dst+0(FP), AX\n"
            "\tMOVQ srcLen+16(FP), BX\n",
        )
        with self.assertRaisesRegex(ValueError, "outside the 8-byte frame"):
            Args(8, ret=8)

    def test_temporary_registers_are_allocated_and_released(self):
        reset()
        with bindregs(AX) as accumulator:
            with tempregs(2) as (tmp0, tmp1):
                self.assertIs(accumulator, AX)
                self.assertIs(tmp0, BX)
                self.assertIs(tmp1, CX)
                self.assertEqual(str(tmp0.byte), "BL")
        with tempregs(1) as tmp:
            self.assertIs(tmp, AX)

    def test_pinned_temporary_cannot_overlap_a_role_register(self):
        reset()
        with bindregs(AX):
            with self.assertRaisesRegex(ValueError, "already bound: AX"):
                with tempregs(AX):
                    pass

    def test_source_blank_line_is_emitted(self):
        reset()
        MOVQ(SI, AX)

        MOVQ(AX, DI)
        self.assertEqual(render(), "\tMOVQ SI, AX\n\n\tMOVQ AX, DI\n")

    def test_multiline_comment_is_dedented(self):
        reset()
        with Func(Global("comments")):
            comment(
                """
                first line
                  indented detail

                final line
                """
            )
        self.assertEqual(
            render(),
            "TEXT ·comments(SB), $0-0\n"
            "\t// first line\n"
            "\t//   indented detail\n"
            "\t//\n"
            "\t// final line\n",
        )


if __name__ == "__main__":
    unittest.main()
