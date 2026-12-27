"""
Code search for the AI agent: a symbol index over one release's source, and the
lookups the chat tools (Logic_AI_Tools) are built on.

A model that doesn't know a name used to guess keywords for a plain substring
search, then read whole files. This index lets it ask in plain words
(``find``), see a function's code (``function_span``), and ask who uses a name
(``references``) without either.

Sources of truth: the release's Code Map for functions (file, line, calls), and
one pass over the source for macros, enum constants, types, struct fields and
file-scope variables, which the Code Map keeps without a location. Where a
function starts and ends always comes from the text itself, so a Code Map built
from an older copy of the source can't point at the wrong lines.

The source is read as C by a small scanner, not a parser: it blanks comments and
strings (``mask``), then follows braces and #if branches. That is enough to tell
a write from a comment, and it copes with code no single build would accept.

An index is built once per release content and reused between chat requests
(``get_index``). Source text is read through the release's provider and kept in
a size-capped cache, since generated files are often many MB.
"""
from __future__ import annotations

import bisect
import fnmatch
import math
import re
from re import _parser as re_parser
import threading
import time
from collections import OrderedDict, defaultdict
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

TEXT_CACHE_BYTES = 96_000_000      # source text kept in memory per index
MAX_GENERATED_MACROS = 150_000     # macros of generated files kept in the index
MAX_LINE = 400                     # characters shown of one source line
REGEX_LINE = 400                   # characters of a line a regex is run on
SCAN_SECONDS = 20.0                # one lookup stops scanning after this long


class Symbol(NamedTuple):
    kind: str        # function | variable | field | constant | macro | type
    name: str
    file: str        # "" when only the binary has it
    line: int
    detail: str


class Reference(NamedTuple):
    file: str
    line: int
    kind: str        # definition | write | call | address taken | read | reference |
                     # macro | declaration | comment
    function: str    # "" at file scope
    text: str


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NON_WORD = re.compile(r"[^a-z0-9]+")

# The abbreviations embedded C uses for the words people ask with.
SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "threshold": ("thresh", "thrsh", "thr", "limit", "lim"),
    "limit": ("lim", "max", "min", "thresh"),
    "maximum": ("max",), "minimum": ("min",),
    "current": ("curr", "cur", "ma", "amp"),
    "voltage": ("volt", "vol", "mv"),
    "temperature": ("temp", "tmp", "therm"),
    "speed": ("spd", "rpm", "velocity", "kph"),
    "velocity": ("speed", "spd", "vel"),
    "torque": ("trq", "tq"), "pressure": ("press", "prs"),
    "position": ("pos",), "angle": ("ang",),
    "filter": ("filt", "flt", "lpf"),
    "error": ("err", "fault", "flt", "dtc"),
    "fault": ("flt", "err", "error", "dtc"),
    "failure": ("fail", "fault", "err"),
    "battery": ("batt", "bat", "bms"), "engine": ("eng",),
    "motor": ("mot", "mtr"), "window": ("win", "wdw"),
    "button": ("btn", "sw", "switch"), "switch": ("sw", "btn"),
    "calibration": ("cal", "calib", "cfg", "param"),
    "configuration": ("config", "cfg", "cnf"), "config": ("cfg", "cnf"),
    "setting": ("cfg", "config", "param"), "parameter": ("param", "par", "prm"),
    "initialise": ("init",), "initialize": ("init",),
    "initialisation": ("init",), "initialization": ("init",),
    "checksum": ("crc", "chksum", "cks"),
    "mode": ("state", "phase"), "state": ("sts", "stat", "mode", "phase"),
    "status": ("sts", "stat", "state"),
    "request": ("req", "rqst"), "response": ("resp", "rsp"),
    "message": ("msg",), "signal": ("sig",), "buffer": ("buf",),
    "counter": ("cnt", "ctr", "count"), "count": ("cnt", "ctr"),
    "timer": ("tmr",), "timeout": ("tmo", "tout"), "time": ("tm", "ms"),
    "number": ("num", "nr", "no"), "value": ("val",),
    "command": ("cmd",), "control": ("ctrl", "ctl"), "average": ("avg", "mean"),
    "calculate": ("calc", "compute", "comp"), "compute": ("calc", "comp"),
    "read": ("rd", "get"), "write": ("wr", "set"), "enable": ("en", "ena"),
    "disable": ("dis",), "diagnostic": ("diag", "dcm", "dem"),
    "interrupt": ("isr", "irq"), "memory": ("mem", "nvm"),
    "received": ("rx",), "receive": ("rx", "rcv"),
    "transmit": ("tx",), "send": ("tx", "snd"),
    "brake": ("brk",), "steering": ("steer", "str"), "vehicle": ("veh",),
    "door": ("dr",), "output": ("out",), "input": ("in", "inp"),
}
_STOP = frozenset(
    "the a an of to in for and or is are was be which what where when who how why does do "
    "did function functions variable variables that this these those it its on at by with "
    "from any all there code file sets used uses use called call calls".split())


def name_tokens(name: str) -> List[str]:
    """'Pwt_TorqueCompute' → ['pwt', 'torque', 'compute']."""
    parts = _CAMEL.sub(r"\1_\2", _CAMEL_ACRONYM.sub(r"\1_\2", name or "")).lower()
    return [t for t in _NON_WORD.split(parts) if t]


def _stem(word: str) -> str:
    return word[:-1] if (len(word) > 3 and word.endswith("s")
                         and not word.endswith(("ss", "us", "is"))) else word


def query_words(query: str) -> List[str]:
    """The words of a plain-language question worth matching, in order."""
    out: List[str] = []
    for t in name_tokens(query):
        w = _stem(t)
        if t not in _STOP and w not in _STOP and w not in out:
            out.append(w)
    return out


# ---------------------------------------------------------------------------
# Source patterns
# ---------------------------------------------------------------------------
_DEFINE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+(\w+)([^\n]*)", re.M)
# 'struct [attributes] [tag] {'. Not 'struct X y = {' (an initialiser).
_BLOCK = re.compile(r"\b(struct|union|enum)\b((?:\s+\w+|\s*\(\([^()]*(?:\([^()]*\))?[^()]*\)\))*)"
                    r"\s*(?::[ \t]*[\w \t]+)?\{")
_AFTER_BLOCK = re.compile(r"(?:\s*(?:__attribute__\s*\(\([^()]*(?:\([^()]*\))?[^()]*\)\)|__\w+|"
                          r"PACKED\w*|packed))*\s*(\w*)")
_FILE_VAR = re.compile(
    r"^(?!return\b|typedef\b|else\b|goto\b|case\b|break\b|continue\b|using\b|#)"
    r"([A-Za-z_][\w \t*]*[ \t*])(\w+)[ \t]*((?:\[[^\]\n]*\][ \t]*)*)(?:=|;)", re.M)
_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)|//[^\n]*", re.S)
_COMMENT_OR_STRING = re.compile(
    r"/\*.*?(?:\*/|\Z)|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.S)
_NOT_NEWLINE = re.compile(r"[^\n]")
_DIRECTIVE_LINES = re.compile(r"^[ \t]*#(?:[^\n]*\\\n)*[^\n]*", re.M)
# What the function scanner stops at: a directive with its continued lines, or
# a brace or semicolon.
_STRUCTURE = re.compile(r"^[ \t]*#[ \t]*(\w*)(?:[^\n]*\\\n)*[^\n]*|[{};]", re.M)
_ENUMERATOR = re.compile(r"(\w+)\s*(?:=\s*(.+))?$", re.S)
_FIELD_NAME = re.compile(r"(\w+)\s*(?:\[[^\[\]]*\]\s*)*(?::\s*\w+)?$")
_FUNCTION_POINTER = re.compile(r"\(\s*\*\s*(\w+)\s*(?:\[[^\]]*\]\s*)?\)\s*\(")
_INDEX = r"\[(?:[^\[\]]|\[(?:[^\[\]]|\[[^\[\]]*\])*\])*\]"
_ASSIGN = re.compile(rf"\s*(?:(?:\.|->)\s*\w+\s*|{_INDEX}\s*)*\)?\s*"
                     r"(?:(?:[-+*/%|&^]|<<|>>)?=(?!=)|\+\+|--)")
_STEP_BEFORE = re.compile(r"(?:\+\+|--)\s*(?:\(\s*)?\*?\s*(?:[\w.>\-\[\]]*(?:\.|->))?$")
_ADDRESS_BEFORE = re.compile(r"(?:^|[^&\w)\]])\s*&\s*(?:\(\s*)?(?:[\w.>\-\[\]]*(?:\.|->))?$")
_KIND_RANK = {k: n for n, k in enumerate((
    "definition", "write", "call", "address taken", "read", "reference", "macro",
    "declaration", "comment"))}
_STRING = "\x02"      # what mask() puts in place of a string


def mask(text: str) -> str:
    """The text with comments blanked and strings filled with a marker, every
    character and line keeping its place."""
    def blank(m):
        fill = " " if m[0][0] == "/" else _STRING
        return _NOT_NEWLINE.sub(fill, m[0]) if "\n" in m[0] else fill * len(m[0])
    return _COMMENT_OR_STRING.sub(blank, text)


def _closing(masked: str, start: int) -> int:
    """The place of the '}' that closes the block whose body starts at ``start``."""
    depth = 1
    for m in re.finditer(r"[{}]", masked[start:start + 400_000]):
        depth += 1 if m[0] == "{" else -1
        if not depth:
            return start + m.start()
    return -1


_GENERATED_NAME = re.compile(r"(?:^|/)(?:rte(?:_[^/]*)?|[^/]*_(?:gen|cfg|lcfg|pbcfg|generated))\.\w+$")
_GENERATED_MARK = re.compile(r"\b(?:auto-?generated|generated (?:by|file|code|from)|"
                             r"do not (?:edit|modify))|/\*\s*generated\s*\*/", re.I)


def _slow_pattern(nodes, inside: bool = False) -> bool:
    """Whether a parsed regex repeats something that can itself match in several
    ways, like (a+)+ or (\\w|\\w\\w)*: one line can then take days, and a running
    regex can't be interrupted."""
    for op, value in nodes:
        name = str(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            low, high, body = value
            if inside and low != high and high > 1:
                return True
            if _slow_pattern(body, inside or high > 9):
                return True
        elif name == "BRANCH":
            if inside or any(_slow_pattern(b, inside) for b in value[1]):
                return True
        elif name in ("SUBPATTERN", "ASSERT", "ASSERT_NOT", "ATOMIC_GROUP"):
            body = value if name == "ATOMIC_GROUP" else value[-1]
            if _slow_pattern(body, inside):
                return True
    return False


def is_generated(path: str, head: str) -> bool:
    """Files a code generator wrote (RTE, configuration tables): they repeat
    every name, so they come last in results."""
    return bool(_GENERATED_NAME.search(path.lower()) or _GENERATED_MARK.search(head[:1500]))


class CodeIndex:
    """Symbols and text of one release. Thread-safe for lookups."""

    def __init__(self, provider, code_map: Optional[dict]):
        self.provider = provider
        code_map = code_map or {}
        self.functions: Dict[str, dict] = code_map.get("functions") or {}
        self.files: List[str] = [f.rel_path for f in provider.list_files()] if provider else []
        self._file_set = set(self.files)
        self._lock = threading.RLock()
        self._texts: "OrderedDict[str, List[Optional[str]]]" = OrderedDict()   # [text, masked]
        self._text_bytes = 0
        self._last_lines: Tuple[str, List[str]] = ("", [])
        self._definitions: Dict[str, List[Tuple[str, int, int]]] = {}
        self._by_lower = {f.lower(): f for f in self.functions}
        self.callers: Dict[str, List[str]] = defaultdict(list)
        for caller, f in self.functions.items():
            for callee in f.get("calls") or ():
                self.callers[callee].append(caller)
        # path → its functions as (first line, last line, name, offset of the name)
        self._found: Dict[str, List[Tuple[int, int, str, int]]] = {}
        self.generated: Dict[str, bool] = {}
        self.symbols: List[Symbol] = []
        self.macros_left_out = 0
        self._by_token: Dict[str, List[int]] = defaultdict(list)
        self._build(code_map)

    # ------------------------------------------------------------------
    # Text
    # ------------------------------------------------------------------
    def _entry(self, path: str, masked: bool) -> List[Optional[str]]:
        with self._lock:
            entry = self._texts.get(path)
            if entry is None:
                data = (self.provider.read_file(path) if self.provider else None) or ""
                entry = [data.replace("\r\n", "\n"), None]
                if len(data) <= TEXT_CACHE_BYTES // 4:
                    self._texts[path] = entry
                    self._text_bytes += len(entry[0])
            else:
                self._texts.move_to_end(path)
            if masked and entry[1] is None:
                entry[1] = mask(entry[0])
                if path in self._texts:
                    self._text_bytes += len(entry[1])
            while self._text_bytes > TEXT_CACHE_BYTES and len(self._texts) > 1:
                _p, old = self._texts.popitem(last=False)
                self._text_bytes -= len(old[0]) + len(old[1] or "")
            return list(entry)

    def text(self, path: str) -> str:
        return self._entry(path, False)[0]

    def masked(self, path: str) -> str:
        """The file with its comments and strings blanked; see mask()."""
        return self._entry(path, True)[1]

    def lines(self, path: str) -> List[str]:
        last = self._last_lines             # lookups go through one file at a time
        if last[0] != path:
            last = self._last_lines = (path, self.text(path).split("\n"))
        return last[1]

    def has_file(self, path: str) -> bool:
        return path in self._file_set

    # ------------------------------------------------------------------
    # Building
    # ------------------------------------------------------------------
    def _add(self, sym: Symbol, extra: str = "") -> None:
        i = len(self.symbols)
        self.symbols.append(sym)
        for t in set(name_tokens(sym.name)) | set(name_tokens(extra)):
            self._by_token[_stem(t)].append(i)

    def _build(self, code_map: dict) -> None:
        for n, f in self.functions.items():
            self._add(Symbol("function", n, f.get("file") or "", int(f.get("line_start") or 0),
                             " ".join((f.get("signature") or "").split())))
        known_vars = code_map.get("global_variables") or {}
        located = set()
        generated_macros = 0
        for path in self.files:
            text, code = self._entry(path, True)
            gen = self.generated[path] = is_generated(path, text)
            pos = line = 0

            def line_of(offset, _t=text):
                nonlocal pos, line
                if offset < pos:
                    pos = line = 0
                line += _t.count("\n", pos, offset)
                pos = offset
                return line + 1

            for m in _DEFINE.finditer(code):
                if gen:
                    generated_macros += 1
                    if generated_macros > MAX_GENERATED_MACROS:
                        self.macros_left_out += 1
                        continue
                self._add(Symbol("macro", m[1], path, line_of(m.start(1)),
                                 " ".join(_COMMENT.sub(" ", text[m.start(2):m.end(2)]).split())[:80]))
            for m in _BLOCK.finditer(code):
                self._add_block(m, code, path, line_of)
            for m in _FILE_VAR.finditer(code):
                name = m[2]
                if name in self.functions or (known_vars and gen and name not in known_vars):
                    continue
                located.add(name)
                self._add(Symbol("variable", name, path, line_of(m.start(2)),
                                 (" ".join(m[1].split()) + " " + name + m[3].strip())[:120]))
        for n, typ in known_vars.items():
            if n not in located:
                self._add(Symbol("variable", n, "", 0, str(typ or "")))

    def _add_block(self, m, code: str, path: str, line_of) -> None:
        """An enum, struct or union: its type, and its constants or fields."""
        start, end = m.end(), _closing(code, m.end())
        if end < 0:
            return
        line = line_of(m.start())            # before the members: line_of counts forwards
        tags = [t for t in re.findall(r"\w+", re.sub(r"\(\(.*?\)\)", " ", m[2]))
                if not t.startswith("__") and not t.lower().startswith("packed")]
        after = _AFTER_BLOCK.match(code, end + 1)[1]
        typedef = re.search(r"\btypedef\b[\s\w]*$", code[max(0, m.start() - 60):m.start()])
        name = (after if typedef or not tags else "") or (tags[-1] if tags else after)
        body = _DIRECTIVE_LINES.sub(lambda c: _NOT_NEWLINE.sub(" ", c[0]), code[start:end])
        if m[1] == "enum":
            guards = [d.start() for d in re.finditer(r"^[ \t]*#[ \t]*(?:el|if)", code[start:end], re.M)]
            members = self._add_constants(body, start, guards, name, path, line_of)
        else:
            members = self._add_fields(body, start, name, path, line_of) if name else []
        if name:
            self._add(Symbol("type", name, path, line,
                             (f"{m[1]} {{" + ", ".join(members))[:240] + "}"))

    def _add_constants(self, body, start, guards, name, path, line_of) -> List[str]:
        members, value, offset = [], -1, 0       # value None: it depends on the build
        for part in body.split(","):
            e = _ENUMERATOR.match(part.strip())
            if e:
                at = offset + len(part) - len(part.lstrip())
                if guards and guards[0] < at:
                    value = None
                    guards = [g for g in guards if g > at]
                if e[2]:
                    try:
                        value = int(e[2].strip().strip("()").rstrip("uUlL"), 0)
                    except ValueError:
                        value = None
                elif value is not None:
                    value += 1
                shown = str(value) if value is not None else " ".join(
                    (e[2] or "? (depends on the build or an expression)").split())
                self._add(Symbol("constant", e[1], path, line_of(start + at), f"= {shown}"[:80]
                                 + (f"  (enum {name})" if name else "")), name)
                members.append(e[1])
            offset += len(part) + 1
        return members

    def _add_fields(self, body, start, name, path, line_of) -> List[str]:
        # A nested struct's own fields are its own block's; here it is one field.
        depth, flat = 0, []
        for piece in re.split(r"([{}])", body):
            if piece in ("{", "}"):
                depth += 1 if piece == "{" else -1
                flat.append(" ")
            else:
                flat.append(_NOT_NEWLINE.sub(" ", piece) if depth > 0 else piece)
        members, offset = [], 0
        for part in "".join(flat).split(";"):
            pointer = _FUNCTION_POINTER.search(part)
            if pointer:
                named = [(pointer[1], pointer.start(1), "function pointer")]
            else:
                named, at, kind = [], 0, ""
                for piece in part.split(","):
                    f = _FIELD_NAME.search(piece.rstrip())
                    if f:
                        kind = kind or " ".join(piece[:f.start(1)].split())
                        if kind:             # a lone word is no declaration
                            named.append((f[1], at + f.start(1), kind))
                    at += len(piece) + 1
            for field, at, kind in named:
                self._add(Symbol("field", f"{name}.{field}", path, line_of(start + offset + at),
                                 kind[:80]))
                members.append(field)
            offset += len(part) + 1
        return members

    # ------------------------------------------------------------------
    # Functions
    # ------------------------------------------------------------------
    def function_named(self, name: str) -> Optional[str]:
        return name if name in self.functions else self._by_lower.get((name or "").lower())

    def _header_name(self, header: str) -> Optional[Tuple[str, int]]:
        """(name, its offset) when the text before a '{' is a function's header."""
        # A constructor's initialiser list: 'Foo::Foo(int a) : x(a)'.
        cut = re.search(r"\)\s*:(?!:)", header)
        if cut:
            header = header[:cut.start() + 1]
        depth, opened, groups, stray = 0, 0, [], False
        for m in re.finditer(r"[()=]", header):
            if m[0] == "(":
                if not depth:
                    opened = m.start()
                depth += 1
            elif m[0] == ")":
                depth -= 1
                if not depth:
                    groups.append((opened, m.end()))
            elif not depth:
                stray = True                 # 'x = {': an initialiser
        if not groups or depth or stray:
            return None
        names = []
        for start, _end in groups:
            n = re.search(r"([A-Za-z_]\w*)\s*$", header[:start])
            if n and n[1] not in ("__attribute__", "__declspec", "throw", "noexcept", "alignas"):
                names.append((n[1], n.start(1)))
        if not names or re.fullmatch(r"if|while|for|switch|do|else|sizeof|return", names[-1][0]):
            return None
        if names[-1][0] not in self.functions:
            # 'ISR(Timer_Isr) {' and the like: the Code Map knows the name.
            for w in re.finditer(r"[A-Za-z_]\w*", header):
                if w[0] in self.functions:
                    return w[0], w.start()
        return names[-1]

    def _functions_in(self, path: str) -> List[Tuple[int, int, str, int]]:
        """The functions defined in a file, in order, as (first line, last line,
        name, offset of the name). Of each #if … #else only one branch counts
        for the braces, so code split across branches doesn't end a function
        early or run it into the next."""
        rows = self._found.get(path)
        if rows is not None:
            return rows
        code = self.masked(path)
        rows = []
        depth = 0
        since = 0                    # where the text before the next '{' starts
        branches: List[int] = []     # brace depth at each open #if
        wrappers: List[int] = []     # depths of 'extern "C" {' and 'namespace x {'
        current = None               # [start, name, offset, end]
        for m in _STRUCTURE.finditer(code):
            token = m[0]
            if token == "{":
                if depth == len(wrappers) and (current is None or current[3] is None):
                    header = code[since:m.start()]
                    if re.fullmatch(rf"\s*(?:extern[\s{_STRING}]*|(?:inline\s+)?namespace\b[\s\w:]*)", header):
                        wrappers.append(depth)
                    else:
                        found = self._header_name(header)
                        if found:
                            first = since + len(header) - len(header.lstrip())
                            current = [first, found[0], since + found[1], None]
                depth += 1
            elif token == "}":
                depth = max(0, depth - 1)
                if wrappers and depth == wrappers[-1]:
                    wrappers.pop()
                elif current and depth == len(wrappers):
                    current[3] = m.start()
                    if not branches or min(branches) >= 0 and all(b <= depth for b in branches):
                        rows.append(current)
                        current = None
                if depth == len(wrappers):
                    since = m.end()
            elif token == ";":
                if depth == len(wrappers):
                    since = m.end()
            else:
                word = m[1] or ""
                if word in ("if", "ifdef", "ifndef"):
                    branches.append(depth)
                elif word in ("else", "elif", "elifdef", "elifndef") and branches:
                    depth = branches[-1]
                    if current and current[3] is None and depth == len(wrappers):
                        current = None               # its header is written once per branch
                elif word == "endif" and branches:
                    branches.pop()
                    if current and current[3] is not None and depth == len(wrappers) and not any(
                            b > depth for b in branches):
                        rows.append(current)
                        current = None
                if depth == len(wrappers) and current is None:
                    since = m.end()
                elif current and current[3] is not None and depth > len(wrappers):
                    current[3] = None                # only one branch closed it
        if current and current[3] is not None:
            rows.append(current)
        out = []
        pos = line = 0
        for start, name, at, end in rows:
            line += code.count("\n", pos, start)
            out.append((line + 1, line + 1 + code.count("\n", start, end), name, at))
            pos = start
        self._found[path] = out
        return out

    def definitions(self, name: str) -> List[Tuple[str, int, int]]:
        """Every (file, first line, last line) where a function of this name is
        defined, the Code Map's file first. Static functions of different files
        can share a name."""
        hit = self._definitions.get(name)
        if hit is not None:
            return hit
        out = []
        if re.fullmatch(r"\w+", name or ""):
            home = (self.functions.get(name) or {}).get("file") or ""
            deadline = time.monotonic() + SCAN_SECONDS
            for path in sorted(self.files, key=lambda p: p != home):
                if name in self.text(path):
                    out += [(path, a, b) for a, b, n, _at in self._functions_in(path) if n == name]
                if time.monotonic() > deadline:
                    return out
        self._definitions[name] = out
        return out

    def function_span(self, name: str) -> Optional[Tuple[str, int, int]]:
        found = self.definitions(name)
        return found[0] if found else None

    def outline(self, path: str) -> List[Tuple[int, int, str]]:
        return [(a, b, n) for a, b, n, _at in self._functions_in(path)]

    def function_at(self, path: str, line: int) -> str:
        rows = self._functions_in(path)
        k = bisect.bisect_right(rows, (line, float("inf"))) - 1
        return rows[k][2] if k >= 0 and line <= rows[k][1] else ""

    # ------------------------------------------------------------------
    # Plain-language search
    # ------------------------------------------------------------------
    def _expand(self, word: str) -> Dict[str, float]:
        """Index tokens a query word stands for, with how well each fits."""
        out = {word: 1.0}
        for s in SYNONYMS.get(word, ()):
            out.setdefault(s, 0.7)
        for long, shorts in SYNONYMS.items():
            if word in shorts:
                out.setdefault(long, 0.7)
        if len(word) >= 4:
            for t in self._by_token:
                if t not in out and (t.startswith(word) or (len(t) >= 4 and word.startswith(t))):
                    out[t] = 0.6
        return out

    def find(self, query: str, kind: str = "any", limit: int = 25,
             extra: Iterable[Symbol] = ()) -> Tuple[List[Symbol], int]:
        """Symbols whose name shares words with ``query``, best first, and how
        many matched. ``extra`` symbols (the architecture ports) are ranked with
        them. Rare words count more; generated files count less."""
        words = query_words(query)
        exact = (query or "").strip().lower()
        kinds = {"any": None, "variable": {"variable", "field"},
                 "macro": {"macro", "constant"}}.get(kind, {kind})
        extra = list(extra)
        base = len(self.symbols)
        hits: Dict[int, Dict[int, float]] = defaultdict(dict)
        with_word = [0] * len(words)
        for wi, w in enumerate(words):
            expanded = self._expand(w)
            ids: Dict[int, float] = {}
            for token, weight in expanded.items():
                for i in self._by_token.get(token, ()):
                    if ids.get(i, 0) < weight:
                        ids[i] = weight
            for j, s in enumerate(extra):
                best = max((expanded.get(_stem(t), 0) for t in name_tokens(s.name)), default=0)
                if best:
                    ids[base + j] = best
            with_word[wi] = len(ids)
            for i, weight in ids.items():
                hits[i][wi] = weight
        total = base + len(extra) + 1
        rarity = [math.log(1 + total / (1 + n)) for n in with_word]
        rows = []
        for i, found in hits.items():
            s = self.symbols[i] if i < base else extra[i - base]
            if kinds is not None and s.kind not in kinds:
                continue
            score = sum(weight * rarity[wi] for wi, weight in found.items())
            score *= 0.5 + 0.5 * len(found) / len(words)
            if self.generated.get(s.file):
                score *= 0.3
            if s.name.lower() == exact:
                score += 100
            rows.append((score - 0.004 * len(s.name), -i, s))
        rows.sort(key=lambda r: (-r[0], -r[1]))
        return [s for _score, _i, s in rows[:limit]], len(rows)

    def lookup(self, name: str) -> List[Symbol]:
        """Symbols with exactly this name (a field also by its bare name)."""
        low = (name or "").lower()
        toks = name_tokens(name)
        if not toks:
            return []
        ids = min((self._by_token.get(_stem(t), []) for t in toks), key=len)
        return [s for s in (self.symbols[i] for i in ids)
                if s.name.lower() == low or (s.kind == "field"
                                             and s.name.lower().endswith("." + low))]

    # ------------------------------------------------------------------
    # Text search
    # ------------------------------------------------------------------
    def resolve_paths(self, path: Optional[str]) -> List[str]:
        """The files a model's ``path`` means: a file, a folder, a glob, or the
        end of a path. [] when it means none."""
        p = (path or "").strip().replace("\\", "/").strip("/")
        while p.startswith("./"):
            p = p[2:]
        if p in ("", "."):
            return list(self.files)
        low = p.lower()
        exact = [f for f in self.files if f.lower() == low]
        if exact:
            return exact
        inside = [f for f in self.files if f.lower().startswith(low + "/")]
        if inside:
            return inside
        if any(ch in p for ch in "*?["):
            return [f for f in self.files if fnmatch.fnmatch(f.lower(), low)
                    or fnmatch.fnmatch(f.lower().rsplit("/", 1)[-1], low)]
        return [f for f in self.files if f.lower().endswith("/" + low)
                or low.endswith("/" + f.lower()) or f"/{low}/" in f"/{f.lower()}"]

    def _ordered(self, paths: Iterable[str]) -> List[str]:
        return sorted(paths, key=lambda p: (self.generated.get(p, False), p))

    def search_text(self, query: str, paths: Iterable[str]) -> Tuple[Dict[str, List[int]], bool]:
        """{file: [line, …]} holding ``query`` (any case), and whether the scan
        finished."""
        low = query.lower()
        out: Dict[str, List[int]] = {}
        deadline = time.monotonic() + SCAN_SECONDS
        for path in self._ordered(paths):
            if time.monotonic() > deadline:
                return out, False
            text = self.text(path).lower()
            at = text.find(low)
            hits: List[int] = []
            pos = line = 0
            while at >= 0:
                line += text.count("\n", pos, at)
                pos = at
                hits.append(line + 1)
                nl = text.find("\n", at)
                if nl < 0:
                    break
                at = text.find(low, nl)
            if hits:
                out[path] = hits
        return out, True

    def search_lines(self, test, paths: Iterable[str]) -> Tuple[Dict[str, List[int]], bool]:
        out: Dict[str, List[int]] = {}
        deadline = time.monotonic() + SCAN_SECONDS
        for path in self._ordered(paths):
            if time.monotonic() > deadline:
                return out, False
            hits = []
            for i, s in enumerate(self.lines(path), 1):
                if test(s[:REGEX_LINE]):
                    hits.append(i)
                if not i % 500 and time.monotonic() > deadline:
                    if hits:
                        out[path] = hits
                    return out, False
            if hits:
                out[path] = hits
        return out, True

    @staticmethod
    def compile_regex(pattern: str) -> "re.Pattern":
        """A model's regex, refused when it could run for minutes."""
        if len(pattern) > 300:
            raise ValueError("the pattern is too long")
        try:
            slow = _slow_pattern(re_parser.parse(pattern, re.I))
            compiled = re.compile(pattern, re.I)
        except (re.error, RecursionError, OverflowError) as e:
            raise ValueError(str(e)) from e
        if slow:
            raise ValueError("a repeated group that itself repeats or has alternatives, like "
                             "(a+)+, is too slow")
        return compiled

    # ------------------------------------------------------------------
    # References
    # ------------------------------------------------------------------
    def references(self, name: str) -> Tuple[List[Reference], str, bool]:
        """Every use of ``name`` (``variable``, ``variable.field``,
        ``Type.field`` or a function), the text that was matched, and whether
        the scan finished. ``variable.field`` that is never written that way
        falls back to the field's name alone."""
        parts = [p for p in re.split(r"\.|->", (name or "").strip()) if p]
        if not parts:
            return [], "", True
        tries = [parts]
        if len(parts) > 1:
            tries.append(parts[-1:])
        done = True
        for ps in tries:
            rx = re.compile(r"\b" + r"\s*(?:\[[^\]]*\]\s*)?(?:\.|->)\s*".join(
                re.escape(p) for p in ps) + r"\b")
            found, done = self._scan(rx, ps[-1])
            if found or not done:
                return found, ".".join(ps), done
        return [], ".".join(parts), done

    def _scan(self, rx, last: str) -> Tuple[List[Reference], bool]:
        out: List[Reference] = []
        is_function = last in self.functions
        deadline = time.monotonic() + SCAN_SECONDS
        for path in self._ordered(self.files):
            if time.monotonic() > deadline:
                return out, False
            if last not in self.text(path):
                continue
            text, code = self._entry(path, True)
            names = {at for _a, _b, n, at in self._functions_in(path) if n == last}
            pos = line = 0
            for m in rx.finditer(text):
                line += text.count("\n", pos, m.start())
                pos = m.start()
                fn = self.function_at(path, line + 1)
                kind = self._kind(text, code, m, fn, is_function, names)
                # One entry a line, for the use that matters most: 'if (x) { x = 0; }'
                # writes x.
                if out and out[-1].file == path and out[-1].line == line + 1:
                    if _KIND_RANK[kind] < _KIND_RANK[out[-1].kind]:
                        out[-1] = out[-1]._replace(kind=kind)
                    continue
                a = text.rfind("\n", 0, m.start()) + 1
                b = text.find("\n", m.start())
                out.append(Reference(path, line + 1, kind, fn,
                                     text[a:len(text) if b < 0 else b].strip()[:200]))
        return out, True

    @staticmethod
    def _kind(text: str, code: str, m, fn: str, is_function: bool, definitions) -> str:
        if code[m.start()] != text[m.start()]:
            return "comment"                          # or inside a string
        if m.start() in definitions:
            return "definition"
        line_start = code.rfind("\n", 0, m.start()) + 1
        before = code[line_start:m.start()]
        after = code[m.end():m.end() + 200]
        if before.lstrip().startswith("#"):
            return "macro"
        called = after.lstrip().startswith("(")
        if is_function:
            if not fn:
                # In a table of callbacks it is used, not declared.
                return "declaration" if called else "reference"
            return "call" if called else "reference"
        if not fn:
            return "declaration"
        if _ASSIGN.match(after) or _STEP_BEFORE.search(before[-200:]):
            return "write"
        return "address taken" if _ADDRESS_BEFORE.search(before[-200:]) else "read"


# ---------------------------------------------------------------------------
# One index per release content, shared by chat requests
# ---------------------------------------------------------------------------
_CACHE: "OrderedDict[tuple, CodeIndex]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 2


def get_index(provider, load_code_map, key: Optional[tuple]) -> CodeIndex:
    """The index for ``key`` (what identifies the source and Code Map it is
    built from), built on first use. ``load_code_map`` is only called to build.
    ``key`` None means don't cache."""
    if key is None:
        return CodeIndex(provider, load_code_map())
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            hit.provider = provider      # the project may have been reopened
            return hit
        index = CodeIndex(provider, load_code_map())
        _CACHE[key] = index
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
        return index


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
