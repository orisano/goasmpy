# goasmpy

A small Python DSL for generating Go's [Plan 9 assembly](https://go.dev/doc/asm) for AMD64 and ARM64.

Writing Plan 9 assembly by hand for non-trivial code (SIMD kernels, branchy state machines, table-driven lookups) is error-prone and tedious. goasmpy lets you express the same code in Python with named registers, structured control flow, and ordinary loops/conditionals to emit the instruction stream — while staying a thin layer over the underlying assembler (one Python call per instruction, no hidden register allocation).

## Modules

- `goasm_amd64` — AMD64 mnemonics (MOV*, ADD/SUB, SHL/SHR, CMOV*, TEST/CMP, LEA, jumps, ...) plus `MemOperand` / `ScaledIndex` for `offset(base)(index*scale)` addressing.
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

init()  # emits #include "textflag.h"

emit_raw('TEXT ·Add(SB), NOSPLIT, $0-24')
MOVQ(MemOperand(Reg("SP"), 8), Reg("AX"))   # a
ADDQ(MemOperand(Reg("SP"), 16), Reg("AX"))  # + b
MOVQ(Reg("AX"), MemOperand(Reg("SP"), 24))  # ret
emit("RET")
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
| `emit(line)` | Append an indented line (used internally by every mnemonic). |
| `emit_raw(line)` | Append a line with no leading tab — use for `TEXT ·Name(SB), ...` directives. |
| `comment(text)` | Emit `// text`. |
| `blank()` | Emit a blank line. |
| `L(label)` | Emit a label definition. `Label("loop")` / `Label.auto()` create label objects. |
| `term()` | Print the accumulated buffer to stdout. |

Mnemonics accept `comment="..."` as a keyword to append a trailing `// comment`.

## Operand types

**AMD64**

- `Reg("AX")`, `Reg("R10")`, etc. — general purpose / XMM registers.
- `Imm(123)` — immediate; renders as `$123`.
- `MemOperand(base, offset, index=None, scale=None)` — `offset(base)` or `offset(base)(index*scale)`.
- `ScaledIndex(reg, scale)` — sugar so `MemOperand(BASE, 0) + ScaledIndex(IDX, 4)` builds the indexed form.
- `FPArg(offset)` — `name+offset(FP)` argument references.

**ARM64**

- `Reg("R0")`, `Reg("V0")`, etc.
- `Imm(123)` — `$123`.
- `MemOperand(base, offset)` — `offset(base)` (offset may be an integer or a symbolic name like `"len"`).
- `Mem(base, index)` — `(base)(index)` indexed form.
- `ShiftedReg(reg, "LSL", n)` — `reg<<n` style operand.
- `Condition("EQ")`, `Condition("NE")`, ... — passed to `CSEL`/`CSINC`/etc.
- `FPArg(offset)` — `name+offset(FP)`.

## Why a thin Python DSL

- **No Go toolchain extension** — the output is plain `.s` files committed alongside Go source. `go build` works unmodified.
- **Reuse Python's control flow** — generate unrolled loops, computed jump tables, or families of similar functions without copy-pasting assembly.
- **Stay close to the metal** — every Python call corresponds to one instruction. No virtual registers, no spilling, no peephole optimizer hiding the real instruction stream.

## Status

Stable enough to drive production code generation, but the mnemonic set is added to on demand. If an instruction you need is missing, adding it is usually a few lines — see how existing mnemonics in the same file are defined via `_emit_instr`.

## Acknowledgements

Inspired by [herumi/s_xbyak](https://github.com/herumi/s_xbyak), which takes the same approach of generating assembly from Python for the Xbyak ecosystem.

## License

Apache License 2.0. See [LICENSE](LICENSE).
