# goasm_amd64.py : DSL for generating Go Plan 9 AMD64 assembly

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


class ScaledIndex:
    """Represents reg*scale for use in memory addressing."""

    def __init__(self, reg, scale):
        assert scale in (1, 2, 4, 8), f"scale must be 1, 2, 4, or 8; got {scale}"
        self.reg = reg
        self.scale = scale

    def __str__(self):
        return f"{self.reg}*{self.scale}"

    def __radd__(self, other):
        if isinstance(other, MemOperand):
            return MemOperand(other.base, other._offset, index=self.reg, scale=self.scale)
        if isinstance(other, Reg):
            return MemOperand(other, 0, index=self.reg, scale=self.scale)
        return NotImplemented


class MemOperand:
    """Represents an AMD64 memory operand: offset(base) or offset(base)(index*scale)."""

    def __init__(self, base, offset, index=None, scale=None):
        self.base = base
        self._offset = offset
        self.index = index
        self.scale = scale if scale is not None else 1

    def idx(self, index, scale=1):
        """Return a new MemOperand with an index register added."""
        return MemOperand(self.base, self._offset, index=index, scale=scale)

    def __add__(self, other):
        if isinstance(other, int):
            new_offset = (self._offset + other) if isinstance(self._offset, int) else self._offset
            return MemOperand(self.base, new_offset, index=self.index, scale=self.scale)
        if isinstance(other, ScaledIndex):
            return MemOperand(self.base, self._offset, index=other.reg, scale=other.scale)
        if isinstance(other, Reg):
            return MemOperand(self.base, self._offset, index=other, scale=1)
        return NotImplemented

    def __radd__(self, other):
        if isinstance(other, int):
            return self.__add__(other)
        return NotImplemented

    def __str__(self):
        if self.index is not None:
            scale = self.scale if self.scale is not None else 1
            index_part = f"({self.index}*{scale})"
            if isinstance(self._offset, str):
                return f"{self._offset}({self.base}){index_part}"
            if self._offset == 0:
                return f"({self.base}){index_part}"
            return f"{self._offset}({self.base}){index_part}"
        else:
            if isinstance(self._offset, str):
                return f"{self._offset}({self.base})"
            if self._offset == 0:
                return f"({self.base})"
            return f"{self._offset}({self.base})"


class Imm:
    """Immediate value with optional hex formatting."""

    def __init__(self, value, fmt="dec"):
        self.value = value
        self.fmt = fmt

    def __str__(self):
        if self.fmt == "hex":
            return f"$0x{self.value:X}"
        return f"${self.value}"


class Hex:
    """Hexadecimal immediate with assembler-friendly lower-case rendering."""

    def __init__(self, value):
        self.value = value

    def __str__(self):
        return f"$0x{self.value:x}"


class Char:
    """Character immediate such as $'\\n' or $'\\\\'."""

    _escapes = {
        "\\": r"\\",
        "'": r"\'",
        "\a": r"\a",
        "\b": r"\b",
        "\f": r"\f",
        "\n": r"\n",
        "\r": r"\r",
        "\t": r"\t",
        "\v": r"\v",
    }

    def __init__(self, value):
        if not isinstance(value, str) or len(value) != 1:
            raise ValueError("Char requires exactly one character")
        self.value = value

    def __str__(self):
        value = self._escapes.get(self.value, self.value)
        return f"$'{value}'"


class PackedChars:
    """Pack one to eight characters into a little-endian immediate."""

    def __init__(self, value):
        encoded = value.encode("latin1")
        if not 1 <= len(encoded) <= 8:
            raise ValueError("PackedChars requires one to eight single-byte characters")
        self.value = encoded

    def __str__(self):
        return f"$0x{int.from_bytes(self.value, 'little'):x}"


class Expr:
    """Parenthesized immediate expression evaluated by the Go assembler."""

    def __init__(self, text):
        self.text = text

    def __str__(self):
        return f"$({self.text})"


class Raw:
    """An operand that is already written in Go assembler syntax.

    Raw is intentionally small: it covers symbolic expressions and the few
    unusual operands for which adding a dedicated Python type would make a
    generator harder to read.  Registers, immediates, and ordinary memory
    operands should keep using their typed counterparts.
    """

    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text


class FPArg:
    """Frame pointer argument: name+offset(FP)."""

    def __init__(self, name, offset):
        self.name = name
        self.offset = offset

    def __str__(self):
        return f"{self.name}+{self.offset}(FP)"


def _argument_attribute(name):
    name = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


class Args:
    """A validated, named function argument frame.

    Assembly names are declared once while Python access uses snake_case::

        args = Args(24, dst=0, src=8, srcLen=16)
        MOVQ(args.src_len, length)
    """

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


class Reg:
    """AMD64 general-purpose register."""

    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name

    def __add__(self, other):
        if isinstance(other, int):
            return MemOperand(self, other)
        if isinstance(other, str):
            return MemOperand(self, other)
        if isinstance(other, ScaledIndex):
            return MemOperand(self, 0, index=other.reg, scale=other.scale)
        if isinstance(other, Reg):
            return MemOperand(self, 0, index=other, scale=1)
        return NotImplemented

    def __radd__(self, other):
        if isinstance(other, int):
            return MemOperand(self, other)
        return NotImplemented

    def __sub__(self, other):
        if isinstance(other, int):
            return MemOperand(self, -other)
        return NotImplemented

    def __mul__(self, scale):
        return ScaledIndex(self, scale)

    def __rmul__(self, scale):
        return ScaledIndex(self, scale)

    @property
    def byte(self):
        """Return the low-byte view of this general-purpose register."""
        name = {
            "AX": "AL", "BX": "BL", "CX": "CL", "DX": "DL",
        }.get(self.name)
        if name is not None:
            return globals()[name]
        if self.name in {f"R{index}" for index in range(8, 16)}:
            return self
        raise ValueError(f"{self} has no addressable byte view")

    @property
    def high_byte(self):
        """Return the legacy high-byte view of AX, BX, CX, or DX."""
        name = {
            "AX": "AH", "BX": "BH", "CX": "CH", "DX": "DH",
        }.get(self.name)
        if name is None:
            raise ValueError(f"{self} has no addressable high-byte view")
        return globals()[name]


def _register_key(value):
    return {
        "AL": "AX", "AH": "AX", "BL": "BX", "BH": "BX",
        "CL": "CX", "CH": "CX", "DL": "DX", "DH": "DX",
    }.get(value.name, value.name)


class _RegisterScope:
    def __init__(self, values):
        if not values:
            raise ValueError("bindregs requires at least one register")
        if not all(isinstance(value, Reg) for value in values):
            raise TypeError("bindregs accepts only Reg values")
        self.values = values
        self.keys = tuple(_register_key(value) for value in values)
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("register views cannot be bound more than once")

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
    """Give one or more physical registers concise, interval-local names.

    The context manager emits no assembly::

        with bindregs(SI, DI, CX) as (source, destination, length):
            MOVQ(source, destination)
    """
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
            if any(_register_key(value) not in _TEMP_REGISTER_NAMES for value in values):
                raise ValueError("tempregs accepts temporary general-purpose registers only")
            self.count = len(values)
            self.values = values
        self.keys = ()

    def __enter__(self):
        if self.values is None:
            available = [
                value for value in _TEMP_REGISTER_POOL
                if _register_key(value) not in _claimed_registers
            ]
            if len(available) < self.count:
                raise ValueError(
                    f"requested {self.count} temporary registers; "
                    f"only {len(available)} available"
                )
            self.values = tuple(available[:self.count])
        self.keys = tuple(_register_key(value) for value in self.values)
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("temporary register views must be unique")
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
    """Acquire temporary GPRs and release them when the block ends.

    A count selects free registers from the standard scratch pool. Physical
    registers may be supplied for instructions with fixed-register constraints::

        with tempregs(2) as (tmp0, tmp1):
            MOVQ(tmp0, tmp1)

        with tempregs(AX, DX) as (low, high):
            MULQ(source)
    """
    return _TemporaryRegisterScope(values)


class Label:
    """Named or auto-numbered label."""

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


# ---------------------------------------------------------------------------
# Registers
# ---------------------------------------------------------------------------

AX  = Reg("AX")
BX  = Reg("BX")
CX  = Reg("CX")
DX  = Reg("DX")
SI  = Reg("SI")
DI  = Reg("DI")
BP  = Reg("BP")
SP  = Reg("SP")
R8  = Reg("R8")
R9  = Reg("R9")
R10 = Reg("R10")
R11 = Reg("R11")
R12 = Reg("R12")
R13 = Reg("R13")
R14 = Reg("R14")
R15 = Reg("R15")

# Byte/word register names used by Plan 9 assembly.  Keeping these as Reg
# objects makes generated sources consistent even when an instruction mixes
# scalar and vector operands.
AL = Reg("AL")
BL = Reg("BL")
CL = Reg("CL")
DL = Reg("DL")
AH = Reg("AH")
BH = Reg("BH")
CH = Reg("CH")
DH = Reg("DH")

_TEMP_REGISTER_POOL = (AX, BX, CX, DX, R8, R9, R10, R11, R12, R13, R14, R15)
_TEMP_REGISTER_NAMES = {_register_key(value) for value in (*_TEMP_REGISTER_POOL, BP)}


class Local(MemOperand):
    """A named slot in the current function's stack frame.

    Bind the slot once and use the resulting value as an ordinary memory
    operand::

        tail = Local("tail", -16)
        MOVOU(vector, tail)
        MOVB(value, tail.idx(index))
    """

    def __init__(self, name, offset):
        if not (
            isinstance(name, str)
            and name
            and (name[0].isalpha() or name[0] == "_")
            and all(character.isalnum() or character == "_" for character in name)
        ):
            raise ValueError("Local name must be an identifier")
        if not isinstance(offset, int) or isinstance(offset, bool):
            raise TypeError("Local offset must be an integer")
        self.name = name
        self.offset = offset
        sign = "+" if offset >= 0 else ""
        super().__init__(SP, f"{name}{sign}{offset}")


# ---------------------------------------------------------------------------
# Code generation engine
# ---------------------------------------------------------------------------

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


def fmt_operand(op):
    if isinstance(op, int):
        return f"${op}"
    return str(op)


def _emit_instr(name, *operands, comment=None):
    parts = [fmt_operand(op) for op in operands]
    line = name
    if parts:
        line += " " + ", ".join(parts)
    if comment:
        line = line.ljust(45) + "// " + comment
    emit(line)


# ---------------------------------------------------------------------------
# Instructions
# ---------------------------------------------------------------------------

# Data movement

def MOVQ(src, dst, **kw):
    """dst = (uint64)src"""
    _emit_instr("MOVQ", src, dst, **kw)

def MOVL(src, dst, **kw):
    """dst = (uint32)src"""
    _emit_instr("MOVL", src, dst, **kw)

def MOVW(src, dst, **kw):
    """dst = (uint16)src"""
    _emit_instr("MOVW", src, dst, **kw)

def MOVB(src, dst, **kw):
    """dst = (uint8)src"""
    _emit_instr("MOVB", src, dst, **kw)

def MOVBLZX(src, dst, **kw):
    """dst = zero_extend_byte_to_32(src)"""
    _emit_instr("MOVBLZX", src, dst, **kw)

def MOVWLZX(src, dst, **kw):
    """dst = zero_extend_word_to_32(src)"""
    _emit_instr("MOVWLZX", src, dst, **kw)


# Arithmetic

def ADDQ(src, dst, **kw):
    """dst += src  (64-bit)"""
    _emit_instr("ADDQ", src, dst, **kw)

def ADDL(src, dst, **kw):
    """dst += src  (32-bit)"""
    _emit_instr("ADDL", src, dst, **kw)

def SUBQ(src, dst, **kw):
    """dst -= src  (64-bit)"""
    _emit_instr("SUBQ", src, dst, **kw)

def SUBL(src, dst, **kw):
    """dst -= src  (32-bit)"""
    _emit_instr("SUBL", src, dst, **kw)

def INCQ(dst, **kw):
    """dst++  (64-bit)"""
    _emit_instr("INCQ", dst, **kw)

def INCL(dst, **kw):
    """dst++  (32-bit)"""
    _emit_instr("INCL", dst, **kw)

def DECQ(dst, **kw):
    """dst--  (64-bit)"""
    _emit_instr("DECQ", dst, **kw)

def DECL(dst, **kw):
    """dst--  (32-bit)"""
    _emit_instr("DECL", dst, **kw)

def NEGQ(dst, **kw):
    """dst = -dst  (64-bit)"""
    _emit_instr("NEGQ", dst, **kw)

def NEGL(dst, **kw):
    """dst = -dst  (32-bit)"""
    _emit_instr("NEGL", dst, **kw)

def IMULL(src, dst, **kw):
    """dst *= src  (32-bit signed multiply)"""
    _emit_instr("IMULL", src, dst, **kw)

def SBBL(src, dst, **kw):
    """dst -= src + CF  (32-bit subtract with borrow)"""
    _emit_instr("SBBL", src, dst, **kw)


# Logic

def ANDQ(src, dst, **kw):
    """dst &= src  (64-bit)"""
    _emit_instr("ANDQ", src, dst, **kw)

def ANDL(src, dst, **kw):
    """dst &= src  (32-bit)"""
    _emit_instr("ANDL", src, dst, **kw)

def ORQ(src, dst, **kw):
    """dst |= src  (64-bit)"""
    _emit_instr("ORQ", src, dst, **kw)

def ORL(src, dst, **kw):
    """dst |= src  (32-bit)"""
    _emit_instr("ORL", src, dst, **kw)

def XORL(src, dst, **kw):
    """dst ^= src  (32-bit)"""
    _emit_instr("XORL", src, dst, **kw)

def XORQ(src, dst, **kw):
    """dst ^= src  (64-bit)"""
    _emit_instr("XORQ", src, dst, **kw)

def NOTL(dst, **kw):
    """dst = ~dst  (32-bit)"""
    _emit_instr("NOTL", dst, **kw)

def NOTQ(dst, **kw):
    """dst = ~dst  (64-bit)"""
    _emit_instr("NOTQ", dst, **kw)


# Shift

def SHLL(count, dst, **kw):
    """dst <<= count  (32-bit logical left shift)"""
    _emit_instr("SHLL", count, dst, **kw)

def SHRL(count, dst, **kw):
    """dst >>= count  (32-bit logical right shift)"""
    _emit_instr("SHRL", count, dst, **kw)

def SARL(count, dst, **kw):
    """dst >>= count  (32-bit arithmetic right shift)"""
    _emit_instr("SARL", count, dst, **kw)

def SHRQ(count, dst, **kw):
    """dst >>= count  (64-bit logical right shift)"""
    _emit_instr("SHRQ", count, dst, **kw)

def SHLQ(count, dst, **kw):
    """dst <<= count  (64-bit logical left shift)"""
    _emit_instr("SHLQ", count, dst, **kw)


# Compare/Test

def CMPL(a, b, **kw):
    """flags = a - b  (32-bit). Go Plan 9 CMP X, Y computes X - Y.
    Swap only when first arg is immediate (Go asm requires reg/mem first)."""
    if isinstance(a, (int, Imm)):
        _emit_instr("CMPL", b, a, **kw)
    else:
        _emit_instr("CMPL", a, b, **kw)

def CMPQ(a, b, **kw):
    """flags = a - b  (64-bit). Go Plan 9 CMP X, Y computes X - Y.
    Swap only when first arg is immediate (Go asm requires reg/mem first)."""
    if isinstance(a, (int, Imm)):
        _emit_instr("CMPQ", b, a, **kw)
    else:
        _emit_instr("CMPQ", a, b, **kw)

def TESTL(a, b, **kw):
    """a & b; set flags  (32-bit, result discarded)"""
    _emit_instr("TESTL", a, b, **kw)

def TESTQ(a, b, **kw):
    """a & b; set flags  (64-bit, result discarded)"""
    _emit_instr("TESTQ", a, b, **kw)


# LEA

def LEAQ(mem, dst, **kw):
    """dst = address of mem  (64-bit)"""
    _emit_instr("LEAQ", mem, dst, **kw)

def LEAL(mem, dst, **kw):
    """dst = address of mem  (32-bit)"""
    _emit_instr("LEAL", mem, dst, **kw)


# Conditional move (32-bit)

def CMOVLCC(src, dst, **kw):
    """if carry clear (unsigned >=): dst = src  (32-bit)"""
    _emit_instr("CMOVLCC", src, dst, **kw)

def CMOVLCS(src, dst, **kw):
    """if carry set (unsigned <): dst = src  (32-bit)"""
    _emit_instr("CMOVLCS", src, dst, **kw)

def CMOVLEQ(src, dst, **kw):
    """if equal: dst = src  (32-bit)"""
    _emit_instr("CMOVLEQ", src, dst, **kw)

def CMOVLNE(src, dst, **kw):
    """if not equal: dst = src  (32-bit)"""
    _emit_instr("CMOVLNE", src, dst, **kw)

def CMOVLMI(src, dst, **kw):
    """if minus (negative): dst = src  (32-bit)"""
    _emit_instr("CMOVLMI", src, dst, **kw)

def CMOVLPL(src, dst, **kw):
    """if plus (non-negative): dst = src  (32-bit)"""
    _emit_instr("CMOVLPL", src, dst, **kw)

def CMOVLHI(src, dst, **kw):
    """if unsigned >: dst = src  (32-bit)"""
    _emit_instr("CMOVLHI", src, dst, **kw)

def CMOVLLS(src, dst, **kw):
    """if unsigned <=: dst = src  (32-bit)"""
    _emit_instr("CMOVLLS", src, dst, **kw)


# Conditional move (64-bit)

def CMOVQCC(src, dst, **kw):
    """if carry clear (unsigned >=): dst = src  (64-bit)"""
    _emit_instr("CMOVQCC", src, dst, **kw)

def CMOVQCS(src, dst, **kw):
    """if carry set (unsigned <): dst = src  (64-bit)"""
    _emit_instr("CMOVQCS", src, dst, **kw)

def CMOVQEQ(src, dst, **kw):
    """if equal: dst = src  (64-bit)"""
    _emit_instr("CMOVQEQ", src, dst, **kw)

def CMOVQNE(src, dst, **kw):
    """if not equal: dst = src  (64-bit)"""
    _emit_instr("CMOVQNE", src, dst, **kw)

def CMOVQMI(src, dst, **kw):
    """if minus (negative): dst = src  (64-bit)"""
    _emit_instr("CMOVQMI", src, dst, **kw)

def CMOVQPL(src, dst, **kw):
    """if plus (non-negative): dst = src  (64-bit)"""
    _emit_instr("CMOVQPL", src, dst, **kw)


# Branch

def JMP(label, **kw):
    """goto label"""
    _emit_instr("JMP", label, **kw)

def JCC(label, **kw):
    """if carry clear (unsigned >=): goto label"""
    _emit_instr("JCC", label, **kw)

def JCS(label, **kw):
    """if carry set (unsigned <): goto label"""
    _emit_instr("JCS", label, **kw)

def JEQ(label, **kw):
    """if equal: goto label"""
    _emit_instr("JEQ", label, **kw)

def JNE(label, **kw):
    """if not equal: goto label"""
    _emit_instr("JNE", label, **kw)

def JMI(label, **kw):
    """if minus (negative): goto label"""
    _emit_instr("JMI", label, **kw)

def JPL(label, **kw):
    """if plus (non-negative): goto label"""
    _emit_instr("JPL", label, **kw)

def JHI(label, **kw):
    """if unsigned >: goto label"""
    _emit_instr("JHI", label, **kw)

def JLS(label, **kw):
    """if unsigned <=: goto label"""
    _emit_instr("JLS", label, **kw)

def JGT(label, **kw):
    """if signed >: goto label"""
    _emit_instr("JGT", label, **kw)

def JGE(label, **kw):
    """if signed >=: goto label"""
    _emit_instr("JGE", label, **kw)

def JLT(label, **kw):
    """if signed <: goto label"""
    _emit_instr("JLT", label, **kw)

def JLE(label, **kw):
    """if signed <=: goto label"""
    _emit_instr("JLE", label, **kw)


# SSE / SSE2 (128-bit XMM registers)

X0  = Reg("X0")
X1  = Reg("X1")
X2  = Reg("X2")
X3  = Reg("X3")
X4  = Reg("X4")
X5  = Reg("X5")
X6  = Reg("X6")
X7  = Reg("X7")
X8  = Reg("X8")
X9  = Reg("X9")
X10 = Reg("X10")
X11 = Reg("X11")
X12 = Reg("X12")
X13 = Reg("X13")
X14 = Reg("X14")
X15 = Reg("X15")

# AVX/AVX-512 extend the vector register file and add YMM, ZMM, and mask
# registers.  Go's assembler spells these Xn, Yn, Zn, and Kn respectively.
for _prefix, _limit in (("X", 32), ("Y", 32), ("Z", 32), ("K", 8)):
    for _index in range(_limit):
        globals().setdefault(f"{_prefix}{_index}", Reg(f"{_prefix}{_index}"))


def instruction(name, *operands, **kw):
    """Emit an instruction by mnemonic.

    This is the escape hatch for new assembler opcodes.  Common scalar and
    SIMD mnemonics are exported below as regular callables, while this helper
    keeps goasmpy forward-compatible with new Go assembler instructions.
    """
    _emit_instr(name, *operands, **kw)


def _declare_instructions(names):
    """Create thin mnemonic wrappers without obscuring their instruction."""
    for name in names.split():
        if name in globals():
            continue

        def emit_instruction(*operands, _name=name, **kw):
            _emit_instr(_name, *operands, **kw)

        emit_instruction.__name__ = name
        emit_instruction.__doc__ = f"Emit the Go AMD64 {name} instruction."
        globals()[name] = emit_instruction


_declare_instructions("""
    ADCQ ADDB BSRQ BTQ BTRQ BTSQ BZHIQ CALL CMOVQHI CMPB CMPW CVTSD2SQ
    CVTSQ2SD DIVQ DIVSD IMUL3Q MOVBQSX MOVBQZX MOVD MOVLQSX MOVLQZX MOVSD
    MOVUPS MOVWQSX MOVWQZX MULQ MULSD ORB PADDB PADDQ PADDW PCMPGTB PEXTRB
    PEXTRD PEXTRW PINSRD PMADDUBSW PMINUB PMULHUW PMULLD PMULLW PMULULQ
    POPCNTQ PSHUFB PSLLW PSRLL PSRLQ PSRLW PSUBB PSUBUSB PSUBW PUNPCKLQDQ
    PXOR SARQ SBBQ SETCS SETNE SHRW TESTB TESTW UCOMISD

    JA JAE JB JBE JC JE JG JL JNC JNZ JP JZ

    KANDQ KMOVQ KORQ KORTESTQ KXORQ

    VALIGND VBROADCASTI128 VBROADCASTI32X4 VINSERTI128 VMOVD VMOVDQA
    VMOVDQA64 VMOVDQU VMOVDQU32 VMOVDQU64 VMOVDQU8 VMOVQ VPADDB VPADDD
    VPALIGNR VPAND VPANDD VPBROADCASTB VPBROADCASTD VPCLMULQDQ VPCMPB
    VPCMPEQB VPCMPGTB VPCMPUB VPCOMPRESSB VPCOMPRESSD VPERM2I128 VPERMB
    VPMAXUB VPMOVB2M VPMOVMSKB VPMULHUW VPMULLW VPOR VPORD VPSHUFB
    VPSRLDQ VPSRLW VPSUBB VPSUBUSB VPTEST VPTESTMB VPXOR VPXORD VZEROUPPER
""")


def broadcast_byte(value, destination, *, scratch, seed=None, comment=None):
    """Broadcast one byte value across an XMM/YMM/ZMM register.

    Go's assembler needs a scalar move first. AVX and SSE forms additionally
    need an XMM seed register; AVX-512 can broadcast the scratch GPR directly.
    """
    MOVL(value, scratch, comment=comment)
    if seed is None:
        VPBROADCASTB(scratch, destination)
    else:
        VMOVD(scratch, seed)
        VPBROADCASTB(seed, destination)


def MOVOU(src, dst, **kw):
    """128-bit unaligned move (movdqu)"""
    _emit_instr("MOVOU", src, dst, **kw)

def MOVO(src, dst, **kw):
    """128-bit aligned move (movdqa / movaps)"""
    _emit_instr("MOVO", src, dst, **kw)

def PCMPEQB(src, dst, **kw):
    """dst[i] = (dst[i] == src[i]) ? 0xFF : 0  (16 bytes)"""
    _emit_instr("PCMPEQB", src, dst, **kw)

def POR(src, dst, **kw):
    """dst |= src  (128-bit bitwise OR)"""
    _emit_instr("POR", src, dst, **kw)

def PAND(src, dst, **kw):
    """dst &= src  (128-bit bitwise AND)"""
    _emit_instr("PAND", src, dst, **kw)

def PMOVMSKB(src, dst, **kw):
    """dst = sign bit of each byte of src packed into low 16 bits  (32-bit GPR)"""
    _emit_instr("PMOVMSKB", src, dst, **kw)


# Bit scan

def BSFL(src, dst, **kw):
    """dst = position of lowest set bit in src  (32-bit; undefined if src == 0)"""
    _emit_instr("BSFL", src, dst, **kw)

def BSFQ(src, dst, **kw):
    """dst = position of lowest set bit in src  (64-bit; undefined if src == 0)"""
    _emit_instr("BSFQ", src, dst, **kw)


# Misc

def IMULQ(src, dst, **kw):
    """dst *= src  (64-bit signed multiply)"""
    _emit_instr("IMULQ", src, dst, **kw)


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

    def at(self, offset):
        """Return a memory reference at a byte offset from this symbol."""
        return _SymOffset(self, offset)

    @property
    def addr(self):
        """The address of the symbol as an immediate operand."""
        return _SymAddr(self)


class _SymAddr:
    def __init__(self, sym):
        self.sym = sym

    def __str__(self):
        return f"${self.sym._decorated()}(SB)"


class _SymOffset:
    def __init__(self, sym, offset):
        self.sym = sym
        self.offset = offset

    def __str__(self):
        sign = "+" if self.offset >= 0 else ""
        return f"{self.sym._decorated()}{sign}{self.offset}(SB)"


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
    """Emit one typed DATA fragment.

    Integer values are rendered as fixed-width hexadecimal, which makes SIMD
    tables stable and immediately shows the byte layout in generated source.
    """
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
    symbol = symbol if isinstance(symbol, _Sym) else GoSym(symbol)
    values = tuple(values)
    for index, value in enumerate(values):
        DATA(symbol, index * width, width, value)
    GLOBL(symbol, len(values) * width, flags)
    return symbol


def repeat_byte(value, count=8):
    """Repeat one byte into an integer, useful for SIMD constants."""
    if isinstance(value, str):
        if len(value) != 1:
            raise ValueError("repeat_byte string must contain one character")
        value = ord(value)
    if not 0 <= value <= 0xff:
        raise ValueError("repeat_byte value must fit in one byte")
    return int.from_bytes(bytes((value,)) * count, "little")


def NO_LOCAL_POINTERS():
    """Emit funcdata.h's stack-pointer metadata directive."""
    emit("NO_LOCAL_POINTERS")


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


# Stack

def PUSHQ(src, **kw):
    """push 64-bit value onto stack"""
    _emit_instr("PUSHQ", src, **kw)

def POPQ(dst, **kw):
    """pop 64-bit value from stack"""
    _emit_instr("POPQ", dst, **kw)


# Return

def RET(**kw):
    """return to caller"""
    c = kw.get("comment")
    if c:
        emit("RET".ljust(45) + "// " + c)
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


def _condition_instruction(kind, width):
    """Return a width-specific flag-setting instruction."""
    instructions = {
        "compare": {8: CMPB, 16: CMPW, 32: CMPL, 64: CMPQ},
        "test": {8: TESTB, 16: TESTW, 32: TESTL, 64: TESTQ},
    }
    try:
        return instructions[kind][width]
    except KeyError:
        raise ValueError("condition width must be 8, 16, 32, or 64") from None


def _compare_and_jump(left, right, target, branch, *, width, comment):
    _condition_instruction("compare", width)(left, right)
    branch(target, comment=comment)


def _test_and_jump(left, right, target, branch, *, width, comment):
    _condition_instruction("test", width)(left, right)
    branch(target, comment=comment)


def jump_if_zero(value, target, *, width=64, comment=None):
    """Jump when value is zero."""
    _test_and_jump(value, value, target, JZ, width=width, comment=comment)


def jump_if_nonzero(value, target, *, width=64, comment=None):
    """Jump when value is not zero."""
    _test_and_jump(value, value, target, JNZ, width=width, comment=comment)


def jump_if_negative(value, target, *, width=64, comment=None):
    """Jump when the signed value is negative."""
    _test_and_jump(value, value, target, JL, width=width, comment=comment)


def jump_if_nonnegative(value, target, *, width=64, comment=None):
    """Jump when the signed value is zero or positive."""
    _test_and_jump(value, value, target, JGE, width=width, comment=comment)


def jump_if_positive(value, target, *, width=64, comment=None):
    """Jump when the signed value is positive."""
    _test_and_jump(value, value, target, JG, width=width, comment=comment)


def jump_if_nonpositive(value, target, *, width=64, comment=None):
    """Jump when the signed value is zero or negative."""
    _test_and_jump(value, value, target, JLE, width=width, comment=comment)


def jump_if_any_bits_set(value, mask, target, *, width=64, comment=None):
    """Jump when at least one bit selected by mask is set in value."""
    _test_and_jump(mask, value, target, JNZ, width=width, comment=comment)


def jump_if_no_bits_set(value, mask, target, *, width=64, comment=None):
    """Jump when every bit selected by mask is clear in value."""
    _test_and_jump(mask, value, target, JZ, width=width, comment=comment)


def jump_if_equal(left, right, target, *, width=64, comment=None):
    """Jump when left equals right."""
    _compare_and_jump(left, right, target, JE, width=width, comment=comment)


def jump_if_not_equal(left, right, target, *, width=64, comment=None):
    """Jump when left does not equal right."""
    _compare_and_jump(left, right, target, JNE, width=width, comment=comment)


def jump_if_unsigned_greater(left, right, target, *, width=64, comment=None):
    """Jump when unsigned left is greater than unsigned right."""
    _compare_and_jump(left, right, target, JA, width=width, comment=comment)


def jump_if_unsigned_greater_or_equal(left, right, target, *, width=64, comment=None):
    """Jump when unsigned left is greater than or equal to unsigned right."""
    _compare_and_jump(left, right, target, JAE, width=width, comment=comment)


def jump_if_unsigned_less(left, right, target, *, width=64, comment=None):
    """Jump when unsigned left is less than unsigned right."""
    _compare_and_jump(left, right, target, JB, width=width, comment=comment)


def jump_if_unsigned_less_or_equal(left, right, target, *, width=64, comment=None):
    """Jump when unsigned left is less than or equal to unsigned right."""
    _compare_and_jump(left, right, target, JBE, width=width, comment=comment)


def jump_if_signed_greater(left, right, target, *, width=64, comment=None):
    """Jump when signed left is greater than signed right."""
    _compare_and_jump(left, right, target, JG, width=width, comment=comment)


def jump_if_signed_greater_or_equal(left, right, target, *, width=64, comment=None):
    """Jump when signed left is greater than or equal to signed right."""
    _compare_and_jump(left, right, target, JGE, width=width, comment=comment)


def jump_if_signed_less(left, right, target, *, width=64, comment=None):
    """Jump when signed left is less than signed right."""
    _compare_and_jump(left, right, target, JL, width=width, comment=comment)


def jump_if_signed_less_or_equal(left, right, target, *, width=64, comment=None):
    """Jump when signed left is less than or equal to signed right."""
    _compare_and_jump(left, right, target, JLE, width=width, comment=comment)


def section(title):
    emit_raw("// " + "=" * 60)
    emit_raw("// " + title)
    emit_raw("// " + "=" * 60)
