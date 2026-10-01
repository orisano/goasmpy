# goasm_arm64.py : DSL for generating Go Plan 9 ARM64 assembly

import io
import linecache
import re
import sys
import textwrap
import tokenize

g_text = []

# Auto-label counter
_label_counter = 0
_func_depth = 0
_last_source_location = None
_layout_blank_cache = {}
_claimed_registers = set()


def _layout_blank_lines(filename):
    """Return blank source lines that are outside multiline expressions."""
    cached = _layout_blank_cache.get(filename)
    if cached is not None:
        return cached
    lines = linecache.getlines(filename)
    depth_by_line = [0] * (len(lines) + 1)
    depth = 0
    next_line = 1
    try:
        tokens = tokenize.generate_tokens(io.StringIO("".join(lines)).readline)
        for token in tokens:
            while next_line <= min(token.start[0], len(lines)):
                depth_by_line[next_line] = depth
                next_line += 1
            if token.type == tokenize.OP:
                if token.string in "([{":
                    depth += 1
                elif token.string in ")]}" and depth:
                    depth -= 1
    except (IndentationError, tokenize.TokenError):
        pass
    while next_line <= len(lines):
        depth_by_line[next_line] = depth
        next_line += 1
    result = {
        number for number, line in enumerate(lines, 1)
        if not line.strip() and depth_by_line[number] == 0
    }
    _layout_blank_cache[filename] = result
    return result


class MemOperand:
    def __init__(self, base, offset):
        self.base = base
        self._offset = offset

    def __str__(self):
        if isinstance(self._offset, str):
            # "name+0(Rn)" form so the plan9 preprocessor expands name as
            # an object-like macro instead of trying a function-like call.
            return f"{self._offset}({self.base})"
        if self._offset == 0:
            return f"({self.base})"
        return f"{self._offset}({self.base})"


class Mem:
    def __init__(self, base, index):
        self.base = base
        self.index = index

    def __str__(self):
        return f"({self.base})({self.index})"


class FPArg:
    def __init__(self, name, offset):
        self.name = name
        self.offset = offset

    def __str__(self):
        return f"{self.name}+{self.offset}(FP)"


def _argument_attribute(name):
    name = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


class Args:
    """A validated, named function argument frame."""

    def __init__(self, size, **offsets):
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("Args size must be a non-negative integer")
        values = {}
        seen_offsets = set()
        for name, offset in offsets.items():
            if not isinstance(offset, int) or isinstance(offset, bool):
                raise TypeError(f"argument offset must be an integer: {name}")
            if offset < 0 or offset >= size:
                raise ValueError(f"argument offset is outside the {size}-byte frame: {name}")
            attribute = _argument_attribute(name)
            if attribute == "size":
                raise ValueError("argument name is reserved: size")
            if attribute in values:
                raise ValueError(f"argument names collide after normalization: {name}")
            if offset in seen_offsets:
                raise ValueError(f"argument offsets must be unique: {offset}")
            values[attribute] = FPArg(name, offset)
            seen_offsets.add(offset)
        self.size = size
        self._values = values

    def __getattr__(self, name):
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name) from None


class Imm:
    def __init__(self, value, fmt="dec"):
        self.value = value
        self.fmt = fmt

    def __str__(self):
        if self.fmt == "hex":
            return f"$0x{self.value:X}"
        return f"${self.value}"


class Raw:
    """An operand already written in Go assembler syntax."""

    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text


class ShiftedReg:
    def __init__(self, reg, op, amount):
        self.reg = reg
        self.op = op
        self.amount = amount

    def __str__(self):
        return f"{self.reg}{self.op}{self.amount}"


class Reg:
    def __init__(self, idx, name):
        self.idx = idx
        self.name = name

    def __str__(self):
        return self.name

    def __add__(self, other):
        if isinstance(other, (int, str)):
            return MemOperand(self, other)
        if isinstance(other, (Reg, ShiftedReg)):
            return Mem(self, other)
        return NotImplemented

    def __sub__(self, other):
        if isinstance(other, int):
            return MemOperand(self, -other)
        return NotImplemented

    def lsl(self, n):
        return ShiftedReg(self, "<<", n)

    def asr(self, n):
        return ShiftedReg(self, "->", n)

    def offset(self, n):
        return MemOperand(self, n)


class _RegisterScope:
    def __init__(self, values):
        if not values:
            raise ValueError("bindregs requires at least one register")
        if not all(isinstance(value, Reg) for value in values):
            raise TypeError("bindregs accepts only Reg values")
        self.values = values
        self.keys = tuple(value.name for value in values)
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("registers cannot be bound more than once")

    def __enter__(self):
        conflicts = _claimed_registers.intersection(self.keys)
        if conflicts:
            raise ValueError(f"register already bound: {', '.join(sorted(conflicts))}")
        _claimed_registers.update(self.keys)
        return self.values[0] if len(self.values) == 1 else self.values

    def __exit__(self, *args):
        _claimed_registers.difference_update(self.keys)
        return False


def bindregs(*values):
    """Give one or more physical registers concise, interval-local names."""
    return _RegisterScope(values)


class _TemporaryRegisterScope:
    def __init__(self, values):
        if len(values) == 1 and isinstance(values[0], int):
            count = values[0]
            if count <= 0:
                raise ValueError("tempregs count must be positive")
            self.count = count
            self.values = None
        else:
            if not values or not all(isinstance(value, Reg) for value in values):
                raise TypeError("tempregs accepts a count or physical registers")
            if any(value.name not in _TEMP_REGISTER_NAMES for value in values):
                raise ValueError("tempregs accepts temporary general-purpose registers only")
            self.count = len(values)
            self.values = values
        self.keys = ()

    def __enter__(self):
        if self.values is None:
            available = [
                value for value in _TEMP_REGISTER_POOL
                if value.name not in _claimed_registers
            ]
            if len(available) < self.count:
                raise ValueError(
                    f"requested {self.count} temporary registers; "
                    f"only {len(available)} available"
                )
            self.values = tuple(available[:self.count])
        self.keys = tuple(value.name for value in self.values)
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("temporary registers must be unique")
        conflicts = _claimed_registers.intersection(self.keys)
        if conflicts:
            raise ValueError(
                f"temporary register already bound: {', '.join(sorted(conflicts))}"
            )
        _claimed_registers.update(self.keys)
        return self.values[0] if len(self.values) == 1 else self.values

    def __exit__(self, *args):
        _claimed_registers.difference_update(self.keys)
        return False


def tempregs(*values):
    """Acquire temporary GPRs and release them when the block ends."""
    return _TemporaryRegisterScope(values)


class Condition:
    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name


class Label:
    def __init__(self, name=None):
        global _label_counter
        if name is None:
            self._name = f"_label_{_label_counter}"
            _label_counter += 1
        else:
            self._name = name
        self._defined = False

    def __str__(self):
        return self._name

    @classmethod
    def auto(cls):
        return cls()


class Labels:
    """Lazily-created named labels, primarily for forward references."""

    def __init__(self):
        self._labels = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._labels.setdefault(name, Label(name))


def fmt_operand(op):
    if isinstance(op, int):
        return f"${op}"
    if isinstance(op, Imm):
        return str(op)
    if isinstance(op, Label):
        return str(op)
    return str(op)


# Code generation engine

def init(*includes):
    """Initialize code generation. Extra includes are added after textflag.h.

    Example: init("go_asm.h") emits both #include "textflag.h" and #include "go_asm.h".
    """
    global g_text, _func_depth, _last_source_location
    g_text.clear()
    _func_depth = 0
    _last_source_location = None
    _claimed_registers.clear()
    g_text.append('#include "textflag.h"')
    for inc in includes:
        g_text.append(f'#include "{inc}"')
    g_text.append("")


def reset():
    """Reset the output buffer without emitting a preamble."""
    global _label_counter, _func_depth, _last_source_location
    g_text.clear()
    _label_counter = 0
    _func_depth = 0
    _last_source_location = None
    _claimed_registers.clear()


def _append(line):
    """Append output, mirroring blank lines from the generator source."""
    global _last_source_location
    frame = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename == __file__:
        frame = frame.f_back
    if frame is not None:
        location = (frame.f_code.co_filename, frame.f_code, frame.f_lineno)
        previous = _last_source_location
        if (
            previous is not None
            and previous[0] == location[0]
            and previous[1] is location[1]
            and location[2] > previous[2]
        ):
            layout_blanks = _layout_blank_lines(location[0])
            blank_count = sum(
                line in layout_blanks for line in range(previous[2] + 1, location[2])
            )
            g_text.extend("" for _ in range(blank_count))
        _last_source_location = location
    g_text.append(line)


def emit(line):
    _append("\t" + line)


def emit_raw(line):
    _append(line)


def term():
    print(render(), end="")


def render():
    """Return the current assembly buffer with one trailing newline."""
    return "\n".join(g_text) + "\n"


def comment(text, indent=None):
    """Emit one or more dedented comment lines."""
    if indent is None:
        indent = _func_depth > 0
    prefix = "\t//" if indent else "//"
    text = textwrap.dedent(text).strip("\n")
    for line in text.split("\n"):
        _append(prefix + (" " + line if line else ""))


def generated(source):
    """Emit the standard generated-file marker for a generator source."""
    comment(f"Code generated from {source}; DO NOT EDIT.")


def build_constraint(expression):
    _append(f"//go:build {expression}")


def include(filename):
    _append(f'#include "{filename}"')


def blank():
    _append("")


def L(label=None):
    """Define and return a label so the definition can bind a Python name."""
    if label is None or isinstance(label, str):
        label = Label(label)
    if not isinstance(label, Label):
        raise TypeError("L expects a Label, string, or no argument")
    if label._defined:
        raise ValueError(f"label already defined: {label}")
    label._defined = True
    _append(f"{label}:")
    return label


# General-purpose registers R0-R30
R0  = Reg(0,  "R0")
R1  = Reg(1,  "R1")
R2  = Reg(2,  "R2")
R3  = Reg(3,  "R3")
R4  = Reg(4,  "R4")
R5  = Reg(5,  "R5")
R6  = Reg(6,  "R6")
R7  = Reg(7,  "R7")
R8  = Reg(8,  "R8")
R9  = Reg(9,  "R9")
R10 = Reg(10, "R10")
R11 = Reg(11, "R11")
R12 = Reg(12, "R12")
R13 = Reg(13, "R13")
R14 = Reg(14, "R14")
R15 = Reg(15, "R15")
R16 = Reg(16, "R16")
R17 = Reg(17, "R17")
R18 = Reg(18, "R18")
R19 = Reg(19, "R19")
R20 = Reg(20, "R20")
R21 = Reg(21, "R21")
R22 = Reg(22, "R22")
R23 = Reg(23, "R23")
R24 = Reg(24, "R24")
R25 = Reg(25, "R25")
R26 = Reg(26, "R26")
R27 = Reg(27, "R27")
R28 = Reg(28, "R28")
R29 = Reg(29, "R29")
R30 = Reg(30, "R30")

# Special registers
RSP = Reg(31, "RSP")
ZR  = Reg(31, "ZR")

_TEMP_REGISTER_POOL = (
    R0, R1, R2, R3, R4, R5, R6, R7, R8, R9, R10, R11, R12, R13, R14, R15, R16, R17,
)
_TEMP_REGISTER_NAMES = {
    f"R{index}" for index in range(27) if index != 18
}

# Condition codes
EQ = Condition("EQ")
NE = Condition("NE")
HS = Condition("HS")
LO = Condition("LO")
HI = Condition("HI")
LS = Condition("LS")
PL = Condition("PL")
MI = Condition("MI")
GE = Condition("GE")
LT = Condition("LT")


# ---------------------------------------------------------------------------
# Instruction emitters
# ---------------------------------------------------------------------------

def _emit_instr(name, *operands, comment=None):
    parts = [fmt_operand(op) for op in operands]
    line = name
    if parts:
        line += " " + ", ".join(parts)
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


# Data movement

def MOVD(src, dst, **kw):
    """dst = (uint64)src"""
    _emit_instr("MOVD", src, dst, **kw)

def MOVW(src, dst, **kw):
    """dst = (int32)src  (sign-extended to 64-bit when loading)"""
    _emit_instr("MOVW", src, dst, **kw)

def MOVWU(src, dst, **kw):
    """dst = (uint32)src"""
    _emit_instr("MOVWU", src, dst, **kw)

def MOVB(src, dst, **kw):
    """dst = (int8)src"""
    _emit_instr("MOVB", src, dst, **kw)

def MOVBU(src, dst, **kw):
    """dst = (uint8)src"""
    _emit_instr("MOVBU", src, dst, **kw)

def MOVBU_P(src, dst, **kw):
    """dst = (uint8)*src; src.base++  (post-increment load)"""
    _emit_instr("MOVBU.P", src, dst, **kw)

def MOVH(src, dst, **kw):
    """dst = (int16)src"""
    _emit_instr("MOVH", src, dst, **kw)

def MOVHU(src, dst, **kw):
    """dst = (uint16)src"""
    _emit_instr("MOVHU", src, dst, **kw)

def MOVHU_W(src, dst, **kw):
    """dst = (uint16)*src; src.base += offset  (pre-increment load)"""
    _emit_instr("MOVHU.W", src, dst, **kw)


# Arithmetic

def ADD(*args, **kw):
    """dst = x + y  (64-bit)"""
    _emit_instr("ADD", *args, **kw)

def ADDS(*args, **kw):
    """dst = x + y; set flags  (64-bit)"""
    _emit_instr("ADDS", *args, **kw)

def ADDW(*args, **kw):
    """dst = x + y  (32-bit)"""
    _emit_instr("ADDW", *args, **kw)

def ADDSW(*args, **kw):
    """dst = x + y; set flags  (32-bit)"""
    _emit_instr("ADDSW", *args, **kw)

def ADCW(*args, **kw):
    """dst = x + y + carry  (32-bit)"""
    _emit_instr("ADCW", *args, **kw)

def SUB(*args, **kw):
    """dst = x - y  (64-bit)"""
    _emit_instr("SUB", *args, **kw)

def SUBS(*args, **kw):
    """dst = x - y; set flags  (64-bit)"""
    _emit_instr("SUBS", *args, **kw)

def SUBW(*args, **kw):
    """dst = x - y  (32-bit)"""
    _emit_instr("SUBW", *args, **kw)

def SUBSW(*args, **kw):
    """dst = x - y; set flags  (32-bit)"""
    _emit_instr("SUBSW", *args, **kw)

def NEG(*args, **kw):
    """dst = -src"""
    _emit_instr("NEG", *args, **kw)

def MULW(*args, **kw):
    """dst = x * y  (32-bit)"""
    _emit_instr("MULW", *args, **kw)

def CMP(*args, **kw):
    """x - y; set flags  (64-bit, result discarded)"""
    _emit_instr("CMP", *args, **kw)

def CMPW(*args, **kw):
    """x - y; set flags  (32-bit, result discarded)"""
    _emit_instr("CMPW", *args, **kw)

def CMN(*args, **kw):
    """x + y; set flags  (64-bit, result discarded)"""
    _emit_instr("CMN", *args, **kw)

def TSTW(*args, **kw):
    """x & y; set flags  (32-bit, result discarded)"""
    _emit_instr("TSTW", *args, **kw)


# Logic

def AND(*args, **kw):
    """dst = x & y  (64-bit)"""
    _emit_instr("AND", *args, **kw)

def ANDW(*args, **kw):
    """dst = x & y  (32-bit)"""
    _emit_instr("ANDW", *args, **kw)

def ORR(*args, **kw):
    """dst = x | y  (64-bit)"""
    _emit_instr("ORR", *args, **kw)

def ORRW(*args, **kw):
    """dst = x | y  (32-bit)"""
    _emit_instr("ORRW", *args, **kw)

def EORW(*args, **kw):
    """dst = x ^ y  (32-bit)"""
    _emit_instr("EORW", *args, **kw)


# Shift

def LSL(*args, **kw):
    """dst = x << n  (64-bit)"""
    _emit_instr("LSL", *args, **kw)

def LSLW(*args, **kw):
    """dst = x << n  (32-bit)"""
    _emit_instr("LSLW", *args, **kw)

def LSRW(*args, **kw):
    """dst = x >> n  (32-bit, logical/unsigned)"""
    _emit_instr("LSRW", *args, **kw)


# Conditional select

def CSEL(cond, src1, src2, dst, **kw):
    """dst = cond ? src1 : src2  (64-bit)"""
    _emit_instr("CSEL", cond, src1, src2, dst, **kw)

def CSELW(cond, src1, src2, dst, **kw):
    """dst = cond ? src1 : src2  (32-bit)"""
    _emit_instr("CSELW", cond, src1, src2, dst, **kw)

def CSINCW(cond, src1, src2, dst, **kw):
    """dst = cond ? src1 : src2 + 1  (32-bit)"""
    _emit_instr("CSINCW", cond, src1, src2, dst, **kw)


# Load/Store pair

def STP(r1, r2, mem, **kw):
    """*mem = r1; *(mem+8) = r2  (store pair)"""
    comment = kw.get("comment")
    base_str = str(mem.base)
    if isinstance(mem._offset, str):
        line = f"STP\t({r1}, {r2}), ({mem._offset})({base_str})"
    elif mem._offset == 0:
        line = f"STP\t({r1}, {r2}), ({base_str})"
    else:
        line = f"STP\t({r1}, {r2}), {mem._offset}({base_str})"
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)

def LDP(mem, r1, r2, **kw):
    """r1 = *mem; r2 = *(mem+8)  (load pair)"""
    comment = kw.get("comment")
    line = f"LDP\t{fmt_operand(mem)}, ({r1}, {r2})"
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


# Branch

def B(label, **kw):
    """goto label"""
    _emit_instr("B", label, **kw)

def BEQ(label, **kw):
    """if == goto label"""
    _emit_instr("BEQ", label, **kw)

def BNE(label, **kw):
    """if != goto label"""
    _emit_instr("BNE", label, **kw)

def BHI(label, **kw):
    """if unsigned > goto label"""
    _emit_instr("BHI", label, **kw)

def BHS(label, **kw):
    """if unsigned >= goto label"""
    _emit_instr("BHS", label, **kw)

def BLO(label, **kw):
    """if unsigned < goto label"""
    _emit_instr("BLO", label, **kw)

def BLS(label, **kw):
    """if unsigned <= goto label"""
    _emit_instr("BLS", label, **kw)

def BLT(label, **kw):
    """if signed < goto label"""
    _emit_instr("BLT", label, **kw)

def BGE(label, **kw):
    """if signed >= goto label"""
    _emit_instr("BGE", label, **kw)


# Conditional branch

def CBZ(reg, label, **kw):
    """if reg == 0 goto label"""
    _emit_instr("CBZ", reg, label, **kw)

def TBZ(bit, reg, label, **kw):
    """if reg[bit] == 0 goto label"""
    comment = kw.get("comment")
    line = f"TBZ\t${bit}, {fmt_operand(reg)}, {label}"
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


# Strb/Ldrb wrappers for offset loads/stores were already covered by
# MOVB/MOVBU. We add a couple of arithmetic forms used by the unescape
# generator.

def MOVK(src, dst, **kw):
    """dst[hw] = src  (16-bit keep; lets you set a half-word in place)."""
    _emit_instr("MOVK", src, dst, **kw)


# Bit manipulation

def RBIT(src, dst, **kw):
    """dst = bit-reverse(src)  (64-bit)"""
    _emit_instr("RBIT", src, dst, **kw)

def RBITW(src, dst, **kw):
    """dst = bit-reverse(src)  (32-bit)"""
    _emit_instr("RBITW", src, dst, **kw)

def CLZ(src, dst, **kw):
    """dst = count leading zeros(src)  (64-bit)"""
    _emit_instr("CLZ", src, dst, **kw)

def CLZW(src, dst, **kw):
    """dst = count leading zeros(src)  (32-bit)"""
    _emit_instr("CLZW", src, dst, **kw)


# ---------------------------------------------------------------------------
# Symbol references
# ---------------------------------------------------------------------------
#
# Plan 9 assembly distinguishes two textual forms for a named symbol:
#   - "name(SB)"   : memory reference (read the bytes stored at the symbol)
#   - "$name(SB)"  : immediate (the symbol's address as a value)
# It also imposes a couple of naming conventions on the symbol name itself:
#   - "·name"      : a Go-visible package-level identifier
#   - "name<>"     : a file-local rodata symbol declared via DATA/GLOBL
#
# GoSym and LocalSym hide all four of these by emitting the right
# decorations for you. The `.addr` accessor switches to the immediate
# form when you need the address itself.


class _Sym:
    """Base class for symbol references; subclasses set the textual prefix
    and suffix conventions appropriate to their flavor."""

    def __init__(self, name):
        self.name = name

    # Subclasses override.
    def _decorated(self):
        raise NotImplementedError

    def __str__(self):
        return f"{self._decorated()}(SB)"

    @property
    def addr(self):
        """The address of the symbol as an immediate operand."""
        return _SymAddr(self)


class _SymAddr:
    def __init__(self, sym):
        self.sym = sym

    def __str__(self):
        return f"${self.sym._decorated()}(SB)"


class GoSym(_Sym):
    """A Go-visible package-level identifier (variable or function).

    Renders as `·name(SB)`; .addr renders as `$·name(SB)`.
    """

    def _decorated(self):
        return f"·{self.name}"


class LocalSym(_Sym):
    """A file-local symbol declared via DATA/GLOBL.

    Renders as `name<>(SB)`; .addr renders as `$name<>(SB)`.
    """

    def _decorated(self):
        return f"{self.name}<>"


# Names used by generators.  They describe linkage without exposing Plan 9's
# middle-dot package prefix or (SB) pseudo-register.
Global = GoSym
Static = LocalSym


NOSPLIT = "NOSPLIT"
NOFRAME = "NOFRAME"
RODATA = "RODATA"
NOPTR = "NOPTR"


def _symbol_name(symbol):
    if isinstance(symbol, _Sym):
        return symbol._decorated()
    if not isinstance(symbol, str):
        raise TypeError("symbol must be a GoSym, LocalSym, or string")
    if symbol.startswith("·") or symbol.endswith("<>"):
        return symbol
    return f"·{symbol}"


def TEXT(name, *, frame=0, args=0, flags=()):
    """Emit a Go TEXT directive with explicit frame and argument sizes."""
    if isinstance(args, Args):
        args = args.size
    if isinstance(flags, str):
        flags = (flags,)
    symbol = _symbol_name(name)
    flag_text = "|".join(flags)
    middle = f", {flag_text}" if flag_text else ""
    _append(f"TEXT {symbol}(SB){middle}, ${frame}-{args}")


def DATA(symbol, offset, width, value):
    """Emit one typed DATA fragment."""
    if not isinstance(value, int):
        raise TypeError("DATA value must be an integer")
    mask = (1 << (width * 8)) - 1
    value_text = f"$0x{value & mask:0{width * 2}x}"
    _append(f"DATA {_symbol_name(symbol)}+{offset}(SB)/{width}, {value_text}")


def GLOBL(symbol, size, flags=(RODATA, NOPTR)):
    """Emit a GLOBL directive."""
    if isinstance(flags, str):
        flags = (flags,)
    _append(f"GLOBL {_symbol_name(symbol)}(SB), {'|'.join(flags)}, ${size}")


def data(symbol, values, *, width=8, flags=(RODATA, NOPTR)):
    """Declare a complete Go-visible data symbol from fixed-width integers."""
    symbol = symbol if isinstance(symbol, _Sym) else Global(symbol)
    values = tuple(values)
    for index, value in enumerate(values):
        DATA(symbol, index * width, width, value)
    GLOBL(symbol, len(values) * width, flags)
    return symbol


def rodata(name, qwords):
    """Declare a file-local read-only data symbol holding consecutive 8-byte
    values, and return a LocalSym pointing to it.

    Each entry in `qwords` may be any Python int up to 64 bits.
    """
    symbol = LocalSym(name)
    values = tuple(qwords)
    for index, value in enumerate(values):
        DATA(symbol, index * 8, 8, value)
    GLOBL(symbol, len(values) * 8)
    return symbol


# ---------------------------------------------------------------------------
# NEON / SIMD
# ---------------------------------------------------------------------------

class VLane:
    """Vector register lane like V3.H[0] or V3.D[1]."""

    def __init__(self, reg, elem, index):
        self.reg = reg
        self.elem = elem
        self.index = index

    def __str__(self):
        return f"{self.reg.name}.{self.elem}[{self.index}]"


class VArr:
    """Vector register with element-arrangement suffix like V0.B16, V3.H8."""

    def __init__(self, reg, arrangement):
        self.reg = reg
        self.arrangement = arrangement

    def __str__(self):
        return f"{self.reg.name}.{self.arrangement}"


class VReg:
    """NEON 128-bit vector register (V0..V31)."""

    def __init__(self, idx, name):
        self.idx = idx
        self.name = name

    def __str__(self):
        return self.name

    # Arrangement properties.
    @property
    def B16(self):
        return VArr(self, "B16")
    @property
    def B8(self):
        return VArr(self, "B8")
    @property
    def H8(self):
        return VArr(self, "H8")
    @property
    def H4(self):
        return VArr(self, "H4")
    @property
    def S4(self):
        return VArr(self, "S4")
    @property
    def S2(self):
        return VArr(self, "S2")
    @property
    def D2(self):
        return VArr(self, "D2")

    # Lane access.
    def B(self, i):
        return VLane(self, "B", i)
    def H(self, i):
        return VLane(self, "H", i)
    def S(self, i):
        return VLane(self, "S", i)
    def D(self, i):
        return VLane(self, "D", i)


# Vector registers V0..V31.
V0  = VReg(0,  "V0")
V1  = VReg(1,  "V1")
V2  = VReg(2,  "V2")
V3  = VReg(3,  "V3")
V4  = VReg(4,  "V4")
V5  = VReg(5,  "V5")
V6  = VReg(6,  "V6")
V7  = VReg(7,  "V7")
V8  = VReg(8,  "V8")
V9  = VReg(9,  "V9")
V10 = VReg(10, "V10")
V11 = VReg(11, "V11")
V12 = VReg(12, "V12")
V13 = VReg(13, "V13")
V14 = VReg(14, "V14")
V15 = VReg(15, "V15")
V16 = VReg(16, "V16")
V17 = VReg(17, "V17")
V18 = VReg(18, "V18")
V19 = VReg(19, "V19")
V20 = VReg(20, "V20")
V21 = VReg(21, "V21")
V22 = VReg(22, "V22")
V23 = VReg(23, "V23")
V24 = VReg(24, "V24")
V25 = VReg(25, "V25")
V26 = VReg(26, "V26")
V27 = VReg(27, "V27")
V28 = VReg(28, "V28")
V29 = VReg(29, "V29")
V30 = VReg(30, "V30")
V31 = VReg(31, "V31")


def _vlist(vs):
    """Format a vector list operand: [V0.B16] or [V0.B16, V1.B16]."""
    if isinstance(vs, (VArr, VLane)):
        vs = [vs]
    return "[" + ", ".join(str(v) for v in vs) + "]"


def VLD1(mem, vs, **kw):
    """vs = *mem  (one or more contiguous vector loads)"""
    comment = kw.get("comment")
    line = f"VLD1\t{fmt_operand(mem)}, {_vlist(vs)}"
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


def VST1(vs, mem, **kw):
    """*mem = vs  (one or more contiguous vector stores)"""
    comment = kw.get("comment")
    line = f"VST1\t{_vlist(vs)}, {fmt_operand(mem)}"
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


def VDUP(src, dst, **kw):
    """dst[i] = src for every lane of dst  (broadcast)"""
    _emit_instr("VDUP", src, dst, **kw)


def VMOV(src, dst, **kw):
    """Move between a vector lane and a GPR, or between vector registers."""
    _emit_instr("VMOV", src, dst, **kw)


def VCMEQ(vm, vn, vd, **kw):
    """vd[i] = (vn[i] == vm[i]) ? all-ones : 0  (element-wise compare equal)"""
    _emit_instr("VCMEQ", vm, vn, vd, **kw)


def VORR(vm, vn, vd, **kw):
    """vd = vn | vm  (128-bit bitwise OR)"""
    _emit_instr("VORR", vm, vn, vd, **kw)


def VAND(vm, vn, vd, **kw):
    """vd = vn & vm  (128-bit bitwise AND)"""
    _emit_instr("VAND", vm, vn, vd, **kw)


def VADDP(vm, vn, vd, **kw):
    """vd[i] = pair-wise add across vn and vm  (NEON ADDP)"""
    _emit_instr("VADDP", vm, vn, vd, **kw)


# Misc

def RET(**kw):
    """return to caller"""
    comment = kw.get("comment")
    if comment:
        emit("RET".ljust(45) + "// " + comment)
    else:
        emit("RET")


# ---------------------------------------------------------------------------
# High-level helpers
# ---------------------------------------------------------------------------

class Func:
    """Context manager that declares one global Go assembly function."""

    def __init__(
        self,
        symbol,
        *,
        frame=0,
        args=0,
        flags=(),
        nosplit=False,
        noframe=False,
    ):
        self.symbol = symbol if isinstance(symbol, _Sym) else Global(symbol)
        self.frame = frame
        self.args = args
        if isinstance(flags, str):
            flags = (flags,)
        self.flags = list(flags)
        if nosplit:
            self.flags.append(NOSPLIT)
        if noframe:
            self.flags.append(NOFRAME)

    def __enter__(self):
        global _func_depth
        TEXT(self.symbol, frame=self.frame, args=self.args, flags=self.flags)
        _func_depth += 1
        return self

    def __exit__(self, *args):
        global _func_depth
        _func_depth -= 1
        return False


class StackFrame:
    def __init__(self, saves=None, frame_extra=0, call_ret=True):
        self.saves = saves or []
        self.frame_extra = frame_extra
        self.call_ret = call_ret

    def __enter__(self):
        saves = self.saves
        save_size = len(saves) * 8
        total = save_size + self.frame_extra
        # Align to 16
        total = (total + 15) & ~15
        self.total = total

        SUB(self.total, RSP, RSP)

        # Save pairs with STP, odd remainder with MOVD
        off = 0
        i = 0
        while i + 1 < len(saves):
            STP(saves[i], saves[i+1], RSP.offset(off))
            off += 16
            i += 2
        if i < len(saves):
            MOVD(saves[i], RSP.offset(off))
        return self

    def __exit__(self, *args):
        saves = self.saves
        off = 0
        i = 0
        while i + 1 < len(saves):
            LDP(RSP.offset(off), saves[i], saves[i+1])
            off += 16
            i += 2
        if i < len(saves):
            MOVD(RSP.offset(off), saves[i])

        ADD(self.total, RSP, RSP)
        if self.call_ret:
            RET()


def section(title):
    emit_raw("// " + "=" * 60)
    emit_raw("// " + title)
    emit_raw("// " + "=" * 60)
