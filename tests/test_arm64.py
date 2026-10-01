import unittest

from goasmpy.goasm_arm64 import Args, R0, R1, R2, bindregs, reset, tempregs


class TemporaryRegisterTest(unittest.TestCase):
    def test_argument_names_use_python_spelling(self):
        args = Args(16, srcLen=8)
        self.assertEqual(str(args.src_len), "srcLen+8(FP)")

    def test_temporaries_skip_bound_registers_and_are_released(self):
        reset()
        with bindregs(R0) as source:
            with tempregs(2) as (tmp0, tmp1):
                self.assertIs(source, R0)
                self.assertIs(tmp0, R1)
                self.assertIs(tmp1, R2)
        with tempregs(1) as tmp:
            self.assertIs(tmp, R0)


if __name__ == "__main__":
    unittest.main()
