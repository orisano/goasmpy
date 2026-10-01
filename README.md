# goasmpy

A small Python DSL for generating Go's [Plan 9 assembly](https://go.dev/doc/asm) for AMD64 and ARM64.

Writing Plan 9 assembly by hand for non-trivial code (SIMD kernels, branchy state machines, table-driven lookups) is error-prone and tedious. goasmpy lets you express the same code in Python with named registers, structured operands, and small semantic helpers while keeping register choice explicit.

## Modules

- `goasm_amd64` — AMD64 mnemonics (scalar, SSE, AVX2, AVX-512, and mask operations), X/Y/Z/K registers, plus `MemOperand` / `ScaledIndex` for `offset(base)(index*scale)` addressing.
- `goasm_arm64` — ARM64 mnemonics (MOV*, ADD/SUB, AND/ORR/EOR, LSL/LSR, CMP, CSEL/CSINC, LDP/STP, B/BEQ/..., ...) plus `MemOperand` / `Mem` / `ShiftedReg`.

The two modules are independent — import the one for the target architecture.

## Installation

There is no PyPI package. Vendor the file you need, or add this repo to `PYTHONPATH`:

```sh
git clone https://github.com/orisano/goasmpy.git
export PYTHONPATH=/path/to/goasmpy:$PYTHONPATH
```

Requires Python 3.8+. No third-party dependencies.

## Usage

A minimal AMD64 example — a function that returns `a + b`:

```python
# gen_add_amd64.py
from goasm_amd64 import *

reset()
generated("gen_add_amd64.py")
include("textflag.h")

args = Args(24, a=0, b=8, ret=16)
with Func(Global("Add"), frame=0, args=args, flags=(NOSPLIT,)):
    with bindregs(AX) as result:
        MOVQ(args.a, result)
        ADDQ(args.b, result)
        MOVQ(result, args.ret)
        RET()

term()  # prints the assembled .s text to stdout
```

Generate the `.s` file:

```sh
python gen_add_amd64.py > add_amd64.s
```

Pair it with a Go stub:

```go
//go:noescape
func Add(a, b int64) int64
```

The same pattern applies to ARM64 with `from goasm_arm64 import *`.

## Core API

Both modules expose the same generation primitives:

| Function | Purpose |
| --- | --- |
| `init(*includes)` | Reset the output buffer. Always emits `#include "textflag.h"`; extra includes (e.g. `"go_asm.h"`) appended after. |
| `reset()` | Reset the output buffer without adding a preamble; useful when preserving build tags or custom includes. |
| `generated(source)` | Emit the standard generated-file marker. |
| `include(filename)` | Emit an assembler include without exposing preprocessor syntax. |
| `Func(Global(name), ...)` | Declare a function and hide Plan 9 global-symbol spelling. |
| `Args(size, name=offset, ...)` | Declare a function signature and expose named argument operands. |
| `Local(name, offset)` | Declare a named stack slot while hiding Plan 9 stack syntax. |
| `bindregs(...)` / `tempregs(...)` | Bind physical registers to scoped role names or scratch registers. |
| `data(Global(name), values)` | Declare a typed read-only global data table. |
| `comment(text, indent=False)` | Emit a source comment. |
| `L(label)` | Define and return a label, allowing `loop = L(labels.loop)`. |
| `render()` | Return the generated source as a newline-terminated string. |
| `term()` | Print the accumulated buffer to stdout. |

Mnemonics accept `comment="..."` as a keyword to append a trailing `// comment`.

## Operand types

**AMD64**

- `Reg("AX")`, `Reg("R10")`, etc. — registers; predefined constants cover GPRs plus X0-X31, Y0-Y31, Z0-Z31, and K0-K7.
- `Imm(123)` — immediate; renders as `$123`.
- `Hex(0xff)` / `Char("\\n")` / `PackedChars("\\u20")` — typed numeric, character, and packed-character immediates.
- `MemOperand(base, offset, index=None, scale=None)` — `offset(base)` or `offset(base)(index*scale)`.
- `ScaledIndex(reg, scale)` — sugar so `MemOperand(BASE, 0) + ScaledIndex(IDX, 4)` builds the indexed form.
- `Args(size, name=offset, ...)` — named function arguments without exposing `FP` syntax.
- `Global(name)` / `Static(name)` — global and file-local symbols with backend spelling fully encapsulated.

Forward labels use a `Labels` namespace and become ordinary variables at the
definition point:

```python
labels = Labels()
JMP(labels.done)
# ...
done = L(labels.done)
JNE(done)
```

Common SIMD mnemonics are regular Python callables, for example
`VPCMPB(1, Z4, Z0, K1)` and `VMOVDQU8(Z0, K1, DI + 0)`. For an opcode that is
newer than goasmpy's mnemonic list, `instruction("VNEWOP", src, dst)` emits it
without waiting for a library update.

`broadcast_byte(value, destination, scratch=..., seed=...)` represents the
common scalar-load and SIMD-broadcast operation without forcing generators to
repeat the `MOVL` / `VMOVD` / `VPBROADCASTB` sequence. Scratch and seed
registers remain explicit.

**ARM64**

- `Reg("R0")`, `Reg("V0")`, etc.
- `Imm(123)` — `$123`.
- `MemOperand(base, offset)` — `offset(base)` (offset may be an integer or a symbolic name like `"len"`).
- `Mem(base, index)` — `(base)(index)` indexed form.
- `ShiftedReg(reg, "LSL", n)` — `reg<<n` style operand.
- `Condition("EQ")`, `Condition("NE")`, ... — passed to `CSEL`/`CSINC`/etc.
- `FPArg(name, offset)` — `name+offset(FP)`.

## Why a thin Python DSL

- **No Go toolchain extension** — the output is plain `.s` files committed alongside Go source. `go build` works unmodified.
- **Use Python where it adds meaning** — computed jump tables, families of functions, and named compound SIMD operations avoid copy-paste without turning ordinary instruction runs into data tables.
- **Stay close to the metal** — physical and scratch registers remain explicit. There is no spilling or peephole optimizer hiding the resulting instruction stream.

## Status

Stable enough to drive production code generation, but the mnemonic set is added to on demand. If an instruction you need is missing, adding it is usually a few lines — see how existing mnemonics in the same file are defined via `_emit_instr`.

## Acknowledgements

Inspired by [herumi/s_xbyak](https://github.com/herumi/s_xbyak), which takes the same approach of generating assembly from Python for the Xbyak ecosystem.

## License

Apache License 2.0. See [LICENSE](LICENSE).
