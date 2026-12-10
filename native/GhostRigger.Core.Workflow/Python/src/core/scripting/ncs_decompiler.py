"""GhostStudio's own NCS -> NWScript decompiler.

PyKotor 2.3.1's ``NCSDecompiler.decompile`` only follows the entry block, so any
script whose work sits behind the ``JSR main`` stub came back as an empty
``void main()`` (for example the K1 ``k_s31b_mask.ncs`` Revan mask script), and
its DeNCS port is not shipped in the wheel. This module rebuilds source by
simulating the NWScript stack over Bioware-shaped bytecode:

* ``void main()`` and ``int StartingConditional()`` entry stubs and user
  subroutines (parameters and return slots are inferred from each frame);
* local declarations, assignments, engine ``ACTION`` calls with trailing default
  arguments dropped, user subroutine calls and discarded results;
* ``STORE_STATE`` action closures (``DelayCommand`` / ``AssignCommand``
  arguments);
* ``if`` / ``else``, ``while`` and short-circuit ``&&`` / ``||``;
* ``return`` with or without a value.

Anything else (globals, structs, ``switch``, ``break`` / ``continue``) raises
:class:`NcsDecompileUnsupported`; callers fall back to another decompiler. The
recovered source is only a reconstruction: callers must recompile it and
compare bytes before treating it as exact.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Sequence


class NcsDecompileUnsupported(Exception):
    """The bytecode uses a shape this decompiler does not reconstruct."""


_TYPE_SIZE = {"vector": 12, "action": 0, "void": 0}
_PREFIX = {
    "int": "n",
    "float": "f",
    "string": "s",
    "object": "o",
    "effect": "e",
    "location": "l",
    "talent": "t",
    "event": "ev",
    "vector": "v",
    "itemproperty": "ip",
}
_RSADD = {
    "RSADDI": "int",
    "RSADDF": "float",
    "RSADDS": "string",
    "RSADDO": "object",
    "RSADDEFF": "effect",
    "RSADDEVT": "event",
    "RSADDLOC": "location",
    "RSADDTAL": "talent",
}
_COMPARE = (("NEQUAL", "!=", 9), ("EQUAL", "==", 9), ("GEQ", ">=", 10), ("GT", ">", 10), ("LEQ", "<=", 10), ("LT", "<", 10))
_BINARY: dict[str, tuple[str, int, str]] = {
    "LOGANDII": ("&&", 5, "int"),
    "LOGORII": ("||", 4, "int"),
    "INCORII": ("|", 6, "int"),
    "EXCORII": ("^", 7, "int"),
    "BOOLANDII": ("&", 8, "int"),
    "SHLEFTII": ("<<", 11, "int"),
    "SHRIGHTII": (">>", 11, "int"),
    "USHRIGHTII": (">>>", 11, "int"),
    "MODII": ("%", 13, "int"),
}
for _name, _op, _prec in (("ADD", "+", 12), ("SUB", "-", 12), ("MUL", "*", 13), ("DIV", "/", 13)):
    for _suffix, _type in (
        ("II", "int"),
        ("IF", "float"),
        ("FI", "float"),
        ("FF", "float"),
        ("SS", "string"),
        ("VV", "vector"),
        ("VF", "vector"),
        ("FV", "vector"),
    ):
        _BINARY[_name + _suffix] = (_op, _prec, _type)
_UNARY = {"NOTI": ("!", "int"), "NEGI": ("-", "int"), "NEGF": ("-", "float"), "COMPI": ("~", "int")}


def _size(type_name: str) -> int:
    return _TYPE_SIZE.get(type_name, 4)


def _compare_op(op: str) -> tuple[str, int] | None:
    if op.endswith("TT"):
        return None
    for prefix, text, prec in _COMPARE:
        if op.startswith(prefix):
            return text, prec
    return None


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _float_text(value: float) -> str:
    packed = struct.pack("<f", value)
    if value != value or value in (float("inf"), float("-inf")):
        raise NcsDecompileUnsupported("non-finite float constant")
    for places in range(1, 13):
        text = f"{value:.{places}f}"
        if struct.pack("<f", float(text)) == packed:
            return text
    return repr(float(value))


@dataclass(eq=False)
class _Entry:
    kind: str  # var | temp | action | ret
    type: str
    text: str
    size: int
    prec: int = 100
    read: bool = False


@dataclass(eq=False)
class _Decl:
    var: _Entry
    indent: int
    init: str | None = None


@dataclass(eq=False)
class _Func:
    start: int
    end: int
    name: str
    analyzed: bool = False
    analyzing: bool = False
    params: int = 0
    ret: int = 0
    param_types: list[str] | None = None
    ret_type: str = "void"
    lines: list[str] = field(default_factory=list)

    @property
    def exit(self) -> int:
        return self.end - 1


class GhostNcsDecompiler:
    """Rebuild NWScript source from an NCS instruction list (see module docstring)."""

    def __init__(self, ncs: Any, functions: Sequence[Any], constants: Sequence[Any] = ()):
        self.ins = list(getattr(ncs, "instructions", ()) or ())
        self.ops = [str(getattr(row.ins_type, "name", "")) for row in self.ins]
        self._index = {id(row): position for position, row in enumerate(self.ins)}
        self.functions = list(functions)
        self.constants = {str(row.name): row.value for row in constants}
        self.func_at: dict[int, _Func] = {}
        self.loop_heads: dict[int, int] = {}
        self._skip_head: set[int] = set()
        self._closure_depth = 0
        self.cur: _Func | None = None
        self._base_len = 0
        self._names = 0

    # -- helpers -----------------------------------------------------------------
    def args(self, i: int) -> list[Any]:
        return list(getattr(self.ins[i], "args", ()) or ())

    def target(self, i: int) -> int:
        jump = getattr(self.ins[i], "jump", None)
        if jump is None or id(jump) not in self._index:
            raise NcsDecompileUnsupported(f"instruction {i} has no jump target")
        return self._index[id(jump)]

    def _engine(self, routine: int) -> Any:
        if not 0 <= routine < len(self.functions):
            raise NcsDecompileUnsupported(f"unknown engine routine {routine}")
        return self.functions[routine]

    @staticmethod
    def _type(datatype: Any) -> str:
        return str(getattr(datatype, "value", datatype)).lower()

    def _new_name(self, type_name: str, stem: str = "Local") -> str:
        self._names += 1
        return f"{_PREFIX.get(type_name, 'x')}{stem}{self._names}"

    # -- frame analysis ----------------------------------------------------------
    def _delta(self, i: int) -> int:
        op, args = self.ops[i], self.args(i)
        if op in _RSADD or op.startswith("CONST"):
            return 4
        if op == "CPTOPSP":
            return int(args[1])
        if op in ("CPDOWNSP", "NOP", "INCxSP", "DECxSP") or op in _UNARY:
            return 0
        if op == "MOVSP":
            return int(args[0])
        if op == "ACTION":
            engine = self._engine(int(args[0]))
            params = list(engine.params)[: int(args[1])]
            return _size(self._type(engine.returntype)) - sum(_size(self._type(p.datatype)) for p in params)
        if op == "JSR":
            callee = self.func_at.get(self.target(i))
            if callee is None:
                raise NcsDecompileUnsupported(f"JSR {i} does not reach a function start")
            self._analyze(callee)
            return -callee.params
        if op in ("EQUALTT", "NEQUALTT"):
            return 4 - 2 * int(args[0])
        if op in ("ADDVV", "SUBVV"):
            return -12
        if op in ("MULVF", "MULFV", "DIVVF", "DIVFV"):
            return -4
        if op in _BINARY or _compare_op(op):
            return -4
        raise NcsDecompileUnsupported(f"opcode {op} at {i}")

    def _analyze(self, func: _Func) -> None:
        if func.analyzed:
            return
        if func.analyzing:
            raise NcsDecompileUnsupported("recursive subroutine")
        func.analyzing = True
        if self.ops[func.exit] != "RETN":
            raise NcsDecompileUnsupported(f"{func.name} does not end in RETN")
        depth = {func.start: 0}
        work = [func.start]
        returns: set[int] = set()
        lowest_write = 0
        while work:
            i = work.pop()
            d = depth[i]
            if not func.start <= i < func.end:
                raise NcsDecompileUnsupported(f"{func.name} jumps outside its body")
            op = self.ops[i]
            if op == "RETN":
                returns.add(d)
                continue
            if op == "STORE_STATE":
                if self.ops[i + 1] != "JMP":
                    raise NcsDecompileUnsupported("STORE_STATE without a closure jump")
                follow = [(self.target(i + 1), d)]
            elif op == "JMP":
                follow = [(self.target(i), d)]
            elif op in ("JZ", "JNZ"):
                follow = [(self.target(i), d - 4), (i + 1, d - 4)]
            else:
                if op == "CPDOWNSP":
                    lowest_write = min(lowest_write, d + int(self.args(i)[0]))
                follow = [(i + 1, d + self._delta(i))]
            for j, nd in follow:
                if j in depth:
                    if depth[j] != nd:
                        raise NcsDecompileUnsupported(f"inconsistent stack depth at {j}")
                else:
                    depth[j] = nd
                    work.append(j)
        if len(returns) != 1:
            raise NcsDecompileUnsupported(f"{func.name} returns with different stack depths")
        func.params = -returns.pop()
        if func.params < 0:
            raise NcsDecompileUnsupported(f"{func.name} leaves values on the stack")
        func.ret = max(0, -func.params - lowest_write)
        func.analyzing = False
        func.analyzed = True

    # -- entry -------------------------------------------------------------------
    def decompile(self) -> str:
        ops = self.ops
        if len(ops) >= 2 and ops[0] == "JSR" and ops[1] == "RETN":
            stub, main_ret = 2, "void"
        elif len(ops) >= 3 and ops[:3] == ["RSADDI", "JSR", "RETN"]:
            stub, main_ret = 3, "int"
        else:
            raise NcsDecompileUnsupported("entry stub with globals or an unknown shape")
        starts = sorted({self.target(i) for i, op in enumerate(ops) if op == "JSR"})
        if not starts or starts[0] != stub:
            raise NcsDecompileUnsupported("code between the entry stub and the first function")
        main_start = self.target(stub - 2)
        for number, start in enumerate(starts):
            end = starts[number + 1] if number + 1 < len(starts) else len(ops)
            self.func_at[start] = _Func(start, end, "")
        subs = 0
        for start in starts:
            func = self.func_at[start]
            if start == main_start:
                func.name = "main" if main_ret == "void" else "StartingConditional"
                func.param_types, func.ret_type = [], main_ret
            else:
                subs += 1
                func.name = f"sub{subs}"
        for i, op in enumerate(ops):
            if op == "JMP" and self.target(i) <= i:
                self.loop_heads[self.target(i)] = max(i, self.loop_heads.get(self.target(i), -1))
        main = self.func_at[main_start]
        self._analyze(main)
        if main.params or main.ret != (4 if main_ret == "int" else 0):
            raise NcsDecompileUnsupported("entry function frame does not match its stub")
        queue = [main]
        done: set[int] = set()
        while queue:
            func = queue.pop(0)
            if func.start in done:
                continue
            done.add(func.start)
            queue.extend(self._decompile_function(func))
        missing = [func.name for func in self.func_at.values() if func.start not in done]
        if missing:
            raise NcsDecompileUnsupported("unreached subroutines: " + ", ".join(missing))
        ordered = [self.func_at[start] for start in starts]
        lines: list[str] = [self._signature(func) + ";" for func in ordered if func.start != main_start]
        if lines:
            lines.append("")
        for func in ordered:
            lines.append(self._signature(func) + " {")
            lines.extend(func.lines)
            lines.append("}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _signature(self, func: _Func) -> str:
        params = ", ".join(f"{t} {self._param_name(t, k)}" for k, t in enumerate(func.param_types or []))
        return f"{func.ret_type} {func.name}({params})"

    @staticmethod
    def _param_name(type_name: str, number: int) -> str:
        return f"{_PREFIX.get(type_name, 'x')}Param{number + 1}"

    def _decompile_function(self, func: _Func) -> list[_Func]:
        self._analyze(func)
        stack: list[_Entry] = []
        if func.ret:
            stack.append(_Entry("ret", func.ret_type, "<return>", func.ret))
        types = list(func.param_types or [])
        if sum(_size(t) for t in types) != func.params:
            raise NcsDecompileUnsupported(f"{func.name} parameter sizes do not match its frame")
        for number in reversed(range(len(types))):
            stack.append(_Entry("var", types[number], self._param_name(types[number], number), _size(types[number])))
        self.cur, self._base_len, self._names = func, len(stack), 0
        self._called: list[_Func] = []
        out: list[Any] = []
        self._run(func.start, func.exit, stack, out, 1)
        func.lines = self._render(out)
        return self._called

    @staticmethod
    def _render(out: list[Any]) -> list[str]:
        lines = []
        for item in out:
            if isinstance(item, _Decl):
                init = f" = {item.init}" if item.init is not None else ""
                lines.append("    " * item.indent + f"{item.var.type} {item.var.text}{init};")
            else:
                indent, text = item
                lines.append("    " * indent + text)
        return lines

    # -- statements ----------------------------------------------------------------
    @staticmethod
    def _require_clean(stack: list[_Entry]) -> None:
        if any(entry.kind not in ("var", "ret") for entry in stack):
            raise NcsDecompileUnsupported("statement while values are pending on the stack")

    def _stmt(self, out: list[Any], indent: int, stack: list[_Entry], text: str) -> None:
        self._require_clean(stack)
        out.append((indent, text))

    def _locate(self, stack: list[_Entry], offset: int, size: int) -> tuple[_Entry, str]:
        address = sum(entry.size for entry in stack) + int(offset)
        start = 0
        for entry in stack:
            if start <= address < start + entry.size or (entry.size == 0 and address == start and size == 0):
                if address == start and size == entry.size:
                    return entry, ""
                if entry.type == "vector" and size == 4 and (address - start) % 4 == 0:
                    return entry, "." + "xyz"[(address - start) // 4]
                break
            start += entry.size
        raise NcsDecompileUnsupported(f"stack access {offset}/{size} does not match a value")

    def _pop_bytes(self, stack: list[_Entry], count: int) -> list[_Entry]:
        popped: list[_Entry] = []
        total = 0
        while total < count:
            if not stack:
                raise NcsDecompileUnsupported("stack underflow")
            popped.append(stack.pop())
            total += popped[-1].size
        if total != count:
            raise NcsDecompileUnsupported("pop splits a value")
        return popped

    def _wrap(self, entry: _Entry, prec: int, right: bool = False) -> str:
        if entry.prec < prec or (right and entry.prec == prec):
            return f"({entry.text})"
        return entry.text

    def _literal(self, i: int) -> _Entry:
        op, value = self.ops[i], self.args(i)[0]
        if op == "CONSTI":
            number = int(value) & 0xFFFFFFFF
            if number >= 1 << 31:
                # Retail CONSTI -1; GhostStudio's compiler turns "-1" into CONSTI 1 + NEGI,
                # while the two's-complement hex literal keeps the original single CONSTI.
                return _Entry("temp", "int", f"0x{number:08X} /* {number - (1 << 32)} */", 4)
            return _Entry("temp", "int", str(number), 4)
        if op == "CONSTF":
            text = _float_text(float(value))
            return _Entry("temp", "float", text, 4, 14 if text.startswith("-") else 100)
        if op == "CONSTS":
            return _Entry("temp", "string", _quote(str(value)), 4)
        if op == "CONSTO":
            names = {0: "OBJECT_SELF", 1: "OBJECT_INVALID", 0x7F000000: "OBJECT_INVALID"}
            if int(value) not in names:
                raise NcsDecompileUnsupported(f"object constant {value}")
            return _Entry("temp", "object", names[int(value)], 4)
        raise NcsDecompileUnsupported(f"constant opcode {op}")

    def _is_default(self, param: Any, text: str) -> bool:
        default = getattr(param, "default", None)
        if default is None:
            return False
        kind, raw = self._type(param.datatype), str(default).strip()
        if kind == "int":
            value: Any = self.constants.get(raw, raw)
            try:
                return text == str(int(str(value), 0))
            except ValueError:
                return False
        if kind == "float":
            try:
                return struct.pack("<f", float(text)) == struct.pack("<f", float(raw.rstrip("fF")))
            except ValueError:
                return False
        if kind == "string":
            if len(raw) >= 2 and raw[0] == raw[-1] == '"':
                raw = raw[1:-1]
            return text == _quote(raw)
        if kind == "object":
            return text == raw
        return False

    def _run(self, lo: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> None:
        i = lo
        while i < hi:
            if i in self.loop_heads and i not in self._skip_head:
                i = self._while(i, hi, stack, out, indent)
                continue
            op, args = self.ops[i], self.args(i)
            if op in _RSADD:
                var = _Entry("var", _RSADD[op], self._new_name(_RSADD[op]), 4)
                self._require_clean(stack)
                stack.append(var)
                out.append(_Decl(var, indent))
            elif op.startswith("CONST"):
                stack.append(self._literal(i))
            elif op == "CPTOPSP":
                if self._is_short_circuit(i, stack):
                    i = self._short_circuit(i, stack)
                    continue
                entry, part = self._locate(stack, int(args[0]), int(args[1]))
                if entry.kind != "var":
                    raise NcsDecompileUnsupported(f"copy of a pending value at {i}")
                entry.read = True
                stack.append(_Entry("temp", "float" if part else entry.type, entry.text + part, int(args[1])))
            elif op == "CPDOWNSP":
                i = self._assign(i, hi, stack, out, indent)
                continue
            elif op == "MOVSP":
                i = self._movsp(i, hi, stack, out, indent)
                continue
            elif op == "ACTION":
                self._action(i, stack, out, indent)
            elif op == "JSR":
                self._call(i, stack, out, indent)
            elif op == "STORE_STATE":
                i = self._closure(i, stack)
                continue
            elif op == "JZ":
                i = self._if(i, hi, stack, out, indent)
                continue
            elif op in ("RETN", "JMP"):
                if self._closure_depth or (op == "JMP" and self.target(i) != self.cur.exit) or self.cur.ret:
                    raise NcsDecompileUnsupported(f"unstructured {op} at {i}")
                self._stmt(out, indent, stack, "return;")
            elif op in ("INCxSP", "DECxSP"):
                entry, part = self._locate(stack, int(args[0]), 4)
                suffix = "++" if op == "INCxSP" else "--"
                top = stack[-1] if stack else None
                if top is not None and top.kind == "temp" and top.text == entry.text + part and self.ops[i - 1] == "CPTOPSP":
                    top.text, top.prec = top.text + suffix, 15
                else:
                    self._stmt(out, indent, stack, f"{entry.text}{part}{suffix};")
            elif op in _UNARY:
                symbol, type_name = _UNARY[op]
                value = stack.pop()
                if value.kind != "temp":
                    raise NcsDecompileUnsupported(f"{op} on a non-value")
                stack.append(_Entry("temp", type_name, symbol + self._wrap(value, 14), 4, 14))
            elif op in _BINARY or _compare_op(op):
                right, left = stack.pop(), stack.pop()
                if right.kind != "temp" or left.kind != "temp":
                    raise NcsDecompileUnsupported(f"{op} on a non-value")
                symbol, prec, type_name = _BINARY[op] if op in _BINARY else (*_compare_op(op), "int")
                text = f"{self._wrap(left, prec)} {symbol} {self._wrap(right, prec, right=True)}"
                stack.append(_Entry("temp", type_name, text, _size(type_name), prec))
            elif op == "NOP":
                pass
            else:
                raise NcsDecompileUnsupported(f"opcode {op} at {i}")
            i += 1

    def _assign(self, i: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> int:
        offset, size = (int(value) for value in self.args(i)[:2])
        value = stack[-1] if stack else None
        if value is None or value.kind != "temp" or value.size != size:
            raise NcsDecompileUnsupported(f"assignment of a non-value at {i}")
        target, part = self._locate(stack, offset, size)
        if target.kind == "ret":
            if self._closure_depth:
                raise NcsDecompileUnsupported("return inside an action closure")
            j = i + 1
            while j < len(self.ops) and self.ops[j] == "MOVSP":
                j += 1
            if not (self.ops[j] == "RETN" or (self.ops[j] == "JMP" and self.target(j) == self.cur.exit)):
                raise NcsDecompileUnsupported(f"return value without an exit at {i}")
            stack.pop()
            self._stmt(out, indent, stack, f"return {value.text};")
            return j if j >= hi else j + 1
        if target.kind != "var" or self.ops[i + 1] != "MOVSP" or self.args(i + 1) != [-size]:
            raise NcsDecompileUnsupported(f"assignment shape at {i}")
        stack.pop()
        self._require_clean(stack)
        last = out[-1] if out else None
        if isinstance(last, _Decl) and last.var is target and last.init is None and not target.read and not part:
            last.init = value.text
        else:
            out.append((indent, f"{target.text}{part} = {value.text};"))
        return i + 2

    def _movsp(self, i: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> int:
        count = -int(self.args(i)[0])
        probe = list(stack)
        popped = self._pop_bytes(probe, count)
        if all(entry.kind == "temp" for entry in popped):
            if len(popped) != 1:
                raise NcsDecompileUnsupported(f"discards several values at {i}")
            stack[:] = probe
            self._stmt(out, indent, stack, popped[0].text + ";")
            return i + 1
        if not all(entry.kind == "var" for entry in popped):
            raise NcsDecompileUnsupported(f"mixed stack cleanup at {i}")
        j = i + 1
        if not self._closure_depth and j < hi and (
            self.ops[j] == "RETN" or (self.ops[j] == "JMP" and self.target(j) == self.cur.exit)
        ):
            if len(probe) != self._base_len or self.cur.ret:
                raise NcsDecompileUnsupported(f"partial return cleanup at {i}")
            self._stmt(out, indent, stack, "return;")
            return j + 1
        stack[:] = probe
        return i + 1

    def _action(self, i: int, stack: list[_Entry], out: list[Any], indent: int) -> None:
        routine, argc = (int(value) for value in self.args(i)[:2])
        engine = self._engine(routine)
        params = list(engine.params)
        if argc > len(params):
            raise NcsDecompileUnsupported(f"{engine.name} called with {argc} arguments")
        texts: list[str] = []
        for param in params[:argc]:
            kind = self._type(param.datatype)
            value = stack.pop() if stack else None
            if value is None:
                raise NcsDecompileUnsupported("stack underflow in engine call")
            if kind == "action":
                if value.kind != "action":
                    raise NcsDecompileUnsupported(f"{engine.name} action argument is not a closure")
            elif value.kind != "temp" or value.size != _size(kind):
                raise NcsDecompileUnsupported(f"{engine.name} argument {param.name} does not match")
            texts.append(value.text)
        if argc == len(params):
            while texts and self._is_default(params[len(texts) - 1], texts[-1]):
                texts.pop()
        note = ""
        if argc < len(params):
            # e.g. retail K1 ActionStartConversation passes 11 arguments; the compiler's table has 12.
            note = f" /* bytecode passes {argc} of {len(params)} arguments */"
        text = f"{engine.name}({', '.join(texts)}{note})"
        result = self._type(engine.returntype)
        if result == "void":
            self._stmt(out, indent, stack, text + ";")
        else:
            stack.append(_Entry("temp", result, text, _size(result)))

    def _call(self, i: int, stack: list[_Entry], out: list[Any], indent: int) -> None:
        callee = self.func_at[self.target(i)]
        self._analyze(callee)
        args = self._pop_bytes(stack, callee.params)
        if any(entry.kind != "temp" for entry in args):
            raise NcsDecompileUnsupported(f"{callee.name} argument is not a value")
        types = [entry.type for entry in args]
        if callee.param_types is None:
            callee.param_types = types
            self._called.append(callee)
        elif callee.param_types != types:
            raise NcsDecompileUnsupported(f"{callee.name} called with different argument types")
        text = f"{callee.name}({', '.join(entry.text for entry in args)})"
        if not callee.ret:
            self._stmt(out, indent, stack, text + ";")
            return
        slot = stack[-1] if stack else None
        last = out[-1] if out else None
        if slot is None or slot.kind != "var" or slot.size != callee.ret or not (isinstance(last, _Decl) and last.var is slot):
            raise NcsDecompileUnsupported(f"{callee.name} return slot not found")
        out.pop()
        if callee.ret_type == "void":
            callee.ret_type = slot.type
        stack[-1] = _Entry("temp", callee.ret_type, text, callee.ret)

    def _closure(self, i: int, stack: list[_Entry]) -> int:
        saved_bp, saved_sp = (int(value) for value in self.args(i)[:2])
        if saved_bp or self.ops[i + 1] != "JMP":
            raise NcsDecompileUnsupported(f"STORE_STATE shape at {i}")
        end = self.target(i + 1)
        if end <= i + 2 or self.ops[end - 1] != "RETN":
            raise NcsDecompileUnsupported(f"action closure at {i} does not end in RETN")
        probe = list(stack)
        saved = list(reversed(self._pop_bytes(probe, saved_sp)))
        if any(entry.kind not in ("var", "ret") for entry in saved):
            raise NcsDecompileUnsupported("action closure saves pending values")
        body: list[Any] = []
        self._closure_depth += 1
        try:
            self._run(i + 2, end - 1, saved, body, 0)
        finally:
            self._closure_depth -= 1
        if len(body) != 1 or isinstance(body[0], _Decl) or not body[0][1].endswith(";"):
            raise NcsDecompileUnsupported(f"action closure at {i} is not a single call")
        stack.append(_Entry("action", "action", body[0][1][:-1], 0))
        return end

    def _is_short_circuit(self, i: int, stack: list[_Entry]) -> bool:
        if self.args(i)[:2] != [-4, 4] or not stack or stack[-1].kind != "temp":
            return False
        if i + 1 >= len(self.ops) or self.ops[i + 1] not in ("JZ", "JNZ"):
            return False
        end = self.target(i + 1)
        expected = "LOGANDII" if self.ops[i + 1] == "JZ" else "LOGORII"
        return end > i + 2 and self.ops[end - 1] == expected

    def _short_circuit(self, i: int, stack: list[_Entry]) -> int:
        end = self.target(i + 1)
        probe = list(stack)
        side: list[Any] = []
        self._run(i + 2, end - 1, probe, side, 0)
        if side or len(probe) != len(stack) + 1 or probe[-1].kind != "temp":
            raise NcsDecompileUnsupported(f"short-circuit operand at {i}")
        symbol, prec, _ = _BINARY[self.ops[end - 1]]
        left, right = stack[-1], probe[-1]
        stack[-1] = _Entry("temp", "int", f"{self._wrap(left, prec)} {symbol} {self._wrap(right, prec, right=True)}", 4, prec)
        return end

    def _block(self, lo: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> None:
        inner = list(stack)
        self._run(lo, hi, inner, out, indent)
        if len(inner) != len(stack) or any(a is not b for a, b in zip(inner, stack)):
            raise NcsDecompileUnsupported(f"block {lo}-{hi} does not restore the stack")

    def _if(self, i: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> int:
        end = self.target(i)
        if not i < end <= hi:
            raise NcsDecompileUnsupported(f"conditional jump at {i} leaves its block")
        condition = stack.pop() if stack else None
        if condition is None or condition.kind != "temp":
            raise NcsDecompileUnsupported(f"condition at {i} is not a value")
        self._require_clean(stack)
        last = end - 1
        then_hi, else_range, after = end, None, end
        if self.ops[last] == "JMP" and self.target(last) >= end:
            join = self.target(last)
            then_hi = last
            if join > end:
                if join > hi:
                    raise NcsDecompileUnsupported(f"else branch at {end} leaves its block")
                else_range, after = (end, join), join
        out.append((indent, f"if ({condition.text}) {{"))
        self._block(i + 1, then_hi, stack, out, indent + 1)
        if else_range:
            out.append((indent, "} else {"))
            self._block(else_range[0], else_range[1], stack, out, indent + 1)
        out.append((indent, "}"))
        return after

    def _while(self, head: int, hi: int, stack: list[_Entry], out: list[Any], indent: int) -> int:
        back = self.loop_heads[head]
        if back >= hi:
            raise NcsDecompileUnsupported(f"loop at {head} leaves its block")
        test = next((k for k in range(head, back) if self.ops[k] == "JZ" and self.target(k) == back + 1), None)
        if test is None:
            raise NcsDecompileUnsupported(f"loop at {head} has no exit test")
        probe = list(stack)
        side: list[Any] = []
        self._skip_head.add(head)
        try:
            self._run(head, test, probe, side, 0)
        finally:
            self._skip_head.discard(head)
        if side or len(probe) != len(stack) + 1 or probe[-1].kind != "temp":
            raise NcsDecompileUnsupported(f"loop condition at {head}")
        self._require_clean(stack)
        out.append((indent, f"while ({probe[-1].text}) {{"))
        self._block(test + 1, back, stack, out, indent + 1)
        out.append((indent, "}"))
        return back + 1


def decompile_ncs_source(ncs: Any, *, game: str) -> str:
    """Return NWScript source for ``ncs`` (a PyKotor NCS) or raise NcsDecompileUnsupported."""

    from pykotor.common.scriptdefs import KOTOR_CONSTANTS, KOTOR_FUNCTIONS, TSL_CONSTANTS, TSL_FUNCTIONS

    k2 = str(game).strip().upper() in {"K2", "TSL", "KOTOR2"}
    return GhostNcsDecompiler(
        ncs,
        TSL_FUNCTIONS if k2 else KOTOR_FUNCTIONS,
        TSL_CONSTANTS if k2 else KOTOR_CONSTANTS,
    ).decompile()


def describe_ncs_difference(original: Sequence[Any], rebuilt: Sequence[Any], limit: int = 3) -> str:
    """Short human summary of where two NCS instruction lists differ."""

    def row(ins: Any) -> str:
        return f"{getattr(ins.ins_type, 'name', '?')} {list(getattr(ins, 'args', ()) or ())}"

    notes = []
    for position in range(max(len(original), len(rebuilt))):
        left = row(original[position]) if position < len(original) else "<end>"
        right = row(rebuilt[position]) if position < len(rebuilt) else "<end>"
        if left != right:
            notes.append(f"#{position} {left} -> {right}")
            if len(notes) >= limit:
                break
    if len(original) != len(rebuilt):
        notes.append(f"{len(original)} vs {len(rebuilt)} instructions")
    return "; ".join(notes) or "instruction lists match; byte layout differs"


__all__ = ["GhostNcsDecompiler", "NcsDecompileUnsupported", "decompile_ncs_source", "describe_ncs_difference"]
