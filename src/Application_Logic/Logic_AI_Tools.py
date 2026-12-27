"""
AI agent tools — a small set of READ-ONLY, sandboxed lookups the chat agent can
call to ground its answers in the real codebase.

The tools answer the questions a model asks about firmware directly: which
symbol is this (``find_symbols``), what does it do (``get_function`` with its
code), who uses it (``find_references``), who calls it (``get_call_graph``) and
which architecture port is it (``get_ports``). ``search_code`` and ``read_file``
cover the rest. The lookups themselves live in Logic_AI_Code_Search.

Every result is capped (``max_chars``, set from the model's context window) and
says how to narrow it: one generated file can be larger than any context window.

Safety: there is NO write capability and NO execution. Source comes from the
release's stored copy; a filesystem folder (``source_root``) is path-jailed via
``_contain`` (realpath both sides + os.sep boundary guard, Windows-case aware).
If neither is configured the file tools refuse rather than falling back to the
current working directory.
"""
from __future__ import annotations

import fnmatch
import inspect
import json
import os
import re
from collections import Counter
from typing import Dict, List, Optional

from . import Logic_AI_Code_Search as code_search
from .Logic_AI_Code_Search import Symbol, name_tokens as _name_tokens
from .Logic_AI_Providers import Tool

MAX_LIST = 200                 # files listed
MAX_FILE_LINES = 300           # lines per read_file call
MAX_FUNCTION_LINES = 250       # lines of one function's body
MAX_FUNCTIONS = 5              # functions per get_function call
MAX_HITS = 50                  # search_code hits shown
MAX_REFERENCES = 80
MAX_PORTS = 80
MAX_GRAPH_DEPTH = 6
MAX_GRAPH_LINES = 200
DEFAULT_MAX_CHARS = 16_000
_MIN_CHARS, _MAX_CHARS = 5_000, 24_000

_SRC_EXTS = (".c", ".h", ".cpp", ".hpp", ".cc", ".hh", ".cxx",
             ".py", ".pyw", ".rs", ".go", ".java", ".js", ".ts")

# Tools that read the source text, so they need a release with source.
SOURCE_TOOLS = frozenset({"read_file", "list_files", "search_code", "find_references"})

def lookup_rules(names) -> str:
    """How to look things up, for the tools a chat has."""
    rules = []
    if "find_symbols" in names:
        rules.append("- Don't know the exact name? Call find_symbols with a few plain words."
                     + (" Don't guess names in search_code." if "search_code" in names else ""))
    known = [text for name, text in (
        ("get_function", "get_function shows a function's code (ask for several at once)"),
        ("find_references", "find_references shows who writes, reads or calls something"))
        if name in names]
    if known:
        rules.append("- Know the name? " + "; ".join(known) + ".")
    if "read_file" in names and known:
        rules.append("- Read a file only for what those don't show, and only the lines you need.")
    rules.append("- Stop looking once you can answer. If something can't be found, say so instead "
                 "of guessing.")
    return "\n".join(rules)


class ToolError(Exception):
    """Raised for sandbox violations / bad tool input (returned to the model)."""


def output_cap(window_tokens: Optional[int]) -> int:
    """Characters one result may have: about an eighth of the context window."""
    if not window_tokens:
        return DEFAULT_MAX_CHARS
    return max(_MIN_CHARS, min(_MAX_CHARS, int(window_tokens) * 3 // 8))


def find_function(funcs, name: str):
    """(resolved name, suggestions) for a function name a model asked about:
    exact, case-insensitive, then by name parts — a port or wrapper name such
    as 'p_torque_Compute' finds 'Pwt_Torque_Compute'. Resolved is None when
    it's ambiguous or unknown; suggestions then lists close names."""
    if not name:
        return None, []
    if name in funcs:
        return name, []
    low = name.lower()
    exact = [f for f in funcs if f.lower() == low]
    if len(exact) == 1:
        return exact[0], []
    sub = [f for f in funcs if low in f.lower()]
    if len(sub) == 1:
        return sub[0], []
    want = [t for t in _name_tokens(name) if len(t) > 1 and t not in ("fn", "func")]
    scored = []
    for f in funcs:
        have = set(_name_tokens(f))
        hit = sum(1 for t in want if t in have)
        if hit:
            scored.append((hit, -abs(len(have) - len(want)), f))
    scored.sort(reverse=True)
    if want and scored and scored[0][0] == len(want) \
            and (len(scored) == 1 or scored[1][0] < len(want)):
        return scored[0][2], []
    return None, (sub or [f for _h, _l, f in scored])[:8]


def _schema(required=(), **props) -> dict:
    out = {"type": "object", "properties": props}
    if required:
        out["required"] = list(required)
    return out


def _text(description: str) -> dict:
    return {"type": "string", "description": description}


def _int(description: str) -> dict:
    return {"type": "integer", "description": description}


def default_tools() -> List[Tool]:
    """Provider-neutral definitions for the read-only tool set, the ones to
    reach for first at the top."""
    return [
        Tool("find_symbols",
             "START HERE when you don't know the exact name. Finds functions, variables, struct "
             "fields, enum constants, macros, types and architecture ports from plain words, "
             "best match first, e.g. 'window pinch current limit'. Knows common abbreviations "
             "(threshold = thresh). Returns names with file:line.",
             _schema(["query"], query=_text("a few plain words"),
                     kind={"type": "string", "enum": ["any", "function", "variable", "macro",
                                                      "type", "port"],
                           "description": "only this kind (default any)"})),
        Tool("get_function",
             "Show functions: the code with line numbers, callers, calls, variables read and "
             "written, and the architecture port. Prefer this over read_file.",
             _schema(["names"], names={"type": "array", "items": {"type": "string"},
                                       "description": f"up to {MAX_FUNCTIONS} function names"})),
        Tool("find_references",
             "Every place a variable, struct field, macro, enum constant, type or function is "
             "used, by function, marked write, read, call or definition. For 'who writes X' and "
             "'who calls Y'.",
             _schema(["name"], name=_text("exact name, e.g. g_state.phase or Motor_Init"))),
        Tool("get_call_graph",
             "The callers or callees of a function as a tree, with file:line.",
             _schema(["name"], name=_text("function name"),
                     direction={"type": "string", "enum": ["callers", "callees", "both"],
                                "description": "default both"},
                     depth=_int(f"levels, 1 to {MAX_GRAPH_DEPTH} (default 2)"))),
        Tool("get_ports",
             "The architecture ports of every model: model, port, direction, and the function or "
             "variable it is matched to.",
             _schema(filter=_text("words that must all appear in the model, port or function "
                                  "name; empty lists the models"))),
        Tool("search_code",
             "Text search in the source, for what the symbol tools don't cover: comments, "
             "literals, code patterns. Hits are grouped by file and show the function they are "
             "in; generated files come last.",
             _schema(["query"], query=_text("the text, or a regular expression with regex=true"),
                     path=_text("only this file, folder or glob"),
                     regex={"type": "boolean", "description": "query is a regular expression"})),
        Tool("read_file",
             f"Read lines of a file, with line numbers, {MAX_FILE_LINES} at most per call. For a "
             "longer file without start_line, returns its list of functions.",
             _schema(["path"], path=_text("path as the other tools give it"),
                     start_line=_int("first line"), end_line=_int("last line"))),
        Tool("list_files", "List the source files. pattern: a glob ('*.c', 'powertrain/*') "
             "or a word in the path ('torque'); empty lists everything.",
             _schema(pattern=_text("glob or word"))),
        Tool("get_mind_map", "Get the compact mind-map index for the current model.", _schema()),
        Tool("get_requirements", "Get the imported requirements for the current project.",
             _schema()),
        Tool("get_diff", "What changed in the code since the previous source: the changed files, "
             "or one file's diff.",
             _schema(file_path=_text("a changed file; empty lists them"))),
    ]


def offered_tools(tools: List[Tool], db, has_source: bool, has_model_map: bool, model_id,
                  diff_hash: str = "") -> List[Tool]:
    """The code tools that can return something here. Every definition costs
    context in every request, and a tool that only answers "nothing here" costs a
    request as well. ``has_model_map``: the model's mind map is in the prompt."""
    from .Logic_AI_Context import META_REQUIREMENTS

    left_out = set()
    if not has_source:
        left_out |= SOURCE_TOOLS
    if has_model_map:
        left_out.add("get_mind_map")
    if not db.get_meta(META_REQUIREMENTS):
        left_out.add("get_requirements")
    if not (diff_hash and model_id is not None and db.has_code_diff(model_id, diff_hash)):
        left_out.add("get_diff")
    return [t for t in tools if t.name not in left_out]


class _FolderSource:
    """A path-jailed folder read like a release's stored source."""

    def __init__(self, executor: "ToolExecutor"):
        self._ex = executor

    def list_files(self, exts=None):
        from .Logic_Source_Store import SourceFile
        root = os.path.realpath(self._ex.source_root)
        out = []
        for dirpath, _dirs, names in os.walk(root):
            for n in names:
                if not n.lower().endswith(_SRC_EXTS):
                    continue
                rel = self._ex._rel(os.path.join(dirpath, n))
                try:
                    target = self._ex._contain(rel)        # re-validate EVERY file
                    size = os.path.getsize(target)
                except (ToolError, OSError):
                    continue
                out.append(SourceFile(rel, size, os.path.splitext(n)[1].lower()))
        return sorted(out, key=lambda f: f.rel_path)

    def read_file(self, rel: str) -> Optional[str]:
        target = self._ex._contain(rel)
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None


class ToolExecutor:
    """Runs the read-only tools for one chat request."""

    def __init__(self, source_root: Optional[str], db=None,
                 model_id: int = -1, diff_hash: str = "",
                 provider=None, release_id=None, window_tokens: Optional[int] = None):
        # #2E: source may come from a DB release provider (preferred) or a legacy
        # filesystem path. release_id pins per-release mind/code maps.
        self.source_root = source_root
        self.db = db
        self.model_id = model_id
        self.diff_hash = diff_hash
        self.provider = provider
        self.release_id = release_id
        self.max_chars = output_cap(window_tokens)
        self._idx: Optional[code_search.CodeIndex] = None
        self._port_rows: Optional[List[dict]] = None
        self._seen: set = set()

    # ------------------------------------------------------------------
    # Path jail
    # ------------------------------------------------------------------
    def _contain(self, candidate: str) -> str:
        if not self.source_root:
            raise ToolError("No source sandbox configured; file tools are disabled.")
        if not isinstance(candidate, str) or not candidate.strip():
            raise ToolError("Empty path.")
        root = os.path.realpath(self.source_root)
        target = os.path.realpath(os.path.join(root, candidate))
        nroot, ntarget = os.path.normcase(root), os.path.normcase(target)
        # The '+ os.sep' guard stops '/root-evil' from matching '/root'.
        if ntarget != nroot and not ntarget.startswith(nroot + os.sep):
            raise ToolError("Path escapes the sandbox root.")
        return target

    def _rel(self, abspath: str) -> str:
        return os.path.relpath(abspath, os.path.realpath(self.source_root)).replace(os.sep, "/")

    # ------------------------------------------------------------------
    # Shared state
    # ------------------------------------------------------------------
    def _code_map(self) -> dict:
        get = getattr(self.db, "get_model_code_map", None)
        return (get(self.model_id, release_id=self.release_id) if get else None) or {}

    def _source(self):
        if self.provider is not None:
            return self.provider
        return _FolderSource(self) if self.source_root else None

    def _index_key(self) -> Optional[tuple]:
        """What the index is built from, without reading any of it: the stored
        files' content hashes and the Code Map's date and size."""
        if self.provider is None or self.db is None or not getattr(self.db, "db_path", None):
            return None
        files = hash(tuple((f.rel_path, f.content_hash) for f in self.provider.list_files()))
        stamp = self.db._conn.execute(
            "SELECT updated_at, length(code_map_json) FROM release_code_maps WHERE release_id=?",
            (self.release_id,)).fetchone()
        return (self.db.db_path, self.release_id, files, tuple(stamp) if stamp else None)

    def index(self) -> code_search.CodeIndex:
        if self._idx is None:
            self._idx = code_search.get_index(self._source(), self._code_map, self._index_key())
        return self._idx

    def _need_source(self) -> code_search.CodeIndex:
        if self._source() is None:
            raise ToolError("No source sandbox configured; file tools are disabled.")
        return self.index()

    def _ports(self) -> List[dict]:
        """Every model's ports: {model, name, function, variable, direction, more}."""
        if self._port_rows is not None:
            return self._port_rows
        rows: List[dict] = []
        if self.db is not None and hasattr(self.db, "get_model_rows"):
            from .Logic_CallTree_Test import cell_text
            from .Logic_Project_Map import extract_ports
            layout = self.db.load_column_layout()
            port_col = next((c[0] for c in layout if c[1] == "Port Search"), None)
            # The columns that describe a port rather than match it.
            more = [c[0] for i, c in enumerate(layout)
                    if c[1] in ("Static Text", "Review Status")
                    and not (i and layout[i - 1][1].endswith("Search"))
                    and "direction" not in c[0].lower()]
            for m in self.db.get_all_models():
                if m.get("is_deleted"):
                    continue
                notes: Dict[str, str] = {}
                for r in self.db.get_model_rows(m["id"]) if port_col and more else ():
                    text = "; ".join(f"{c}: {v}" for c in more if (v := cell_text(r.get(c))))
                    if text:
                        notes.setdefault(cell_text(r.get(port_col)), text)
                for p in extract_ports(self.db, layout, m["id"]):
                    rows.append({**p, "model": m["name"], "more": notes.get(p["name"], "")})
        self._port_rows = rows
        return rows

    @staticmethod
    def _port_target(p: dict) -> str:
        return p.get("function") or p.get("variable") or "(not matched)"

    def _cap(self, text: str, hint: str = "Ask for something narrower.") -> str:
        if len(text) <= self.max_chars:
            return text
        cut = text.rfind("\n", 0, self.max_chars)
        return text[:cut if cut > 0 else self.max_chars] + f"\n(cut here to save context. {hint})"

    # ------------------------------------------------------------------
    # Symbols
    # ------------------------------------------------------------------
    @staticmethod
    def _symbol_line(s: Symbol) -> str:
        where = f"  {s.file}:{s.line}" if s.file and s.line else (f"  {s.file}" if s.file else "")
        return f"{s.kind} {s.name}{where}" + (f"  {s.detail}" if s.detail else "")

    def find_symbols(self, query: str, kind: str = "any") -> str:
        query = str(query or "").strip()
        if not query:
            raise ToolError("Empty query.")
        ix = self.index()
        ports = [Symbol("port", p["name"], f"model {p['model']}", 0, f"→ {self._port_target(p)}")
                 for p in self._ports()]
        found, total = ix.find(query, str(kind or "any"), extra=ports)
        if not found:
            return ("No symbol shares a word with that. Try other words, or search_code for "
                    "text in comments and literals.")
        head = f"{total} symbols share words with the query" + (
            f"; the best {len(found)}:" if total > len(found) else ":")
        lines = [head] + [self._symbol_line(s) for s in found]
        if ix.macros_left_out:
            lines.append("(Not every macro of the generated files is listed; search_code finds "
                         "them by name.)")
        return self._cap("\n".join(lines))

    def get_function(self, names=None, name: str = "") -> str:
        wanted = names if names else name
        if isinstance(wanted, str):
            wanted = [w for w in re.split(r"[\s,]+", wanted) if w]
        wanted = list(dict.fromkeys(str(w).strip().rstrip("()") for w in wanted or () if w))
        if not wanted:
            raise ToolError("Give at least one function name.")
        blocks = [self._function_block(n) for n in wanted[:MAX_FUNCTIONS]]
        if len(wanted) > MAX_FUNCTIONS:
            blocks.append(f"(Only the first {MAX_FUNCTIONS} are shown. Ask again for: "
                          f"{', '.join(wanted[MAX_FUNCTIONS:])})")
        return self._cap("\n\n".join(blocks), "Ask for fewer functions at once.")

    def _function_block(self, asked: str) -> str:
        ix = self.index()
        note = ""
        name = ix.function_named(asked)
        if name is None:
            # A variable or macro must not silently become some similar function.
            other = [s for s in ix.lookup(asked) if s.kind != "function"]
            if other:
                return (f"{asked} is a {other[0].kind}, not a function:\n"
                        + "\n".join(self._symbol_line(s) for s in other[:5])
                        + "\nUse find_references to see who uses it.")
            port = next((p for p in self._ports() if p["name"].lower() == asked.lower()
                         and p.get("function")), None)
            if port:
                name = ix.function_named(port["function"]) or port["function"]
                note = f"({asked} is a port of {port['model']}, matched to {name}.)\n"
            elif ix.definitions(asked):
                name = asked          # in the source, not in the Code Map
            else:
                name, close = find_function(ix.functions, asked)
                if name is None:
                    return (f"No function named {asked}."
                            + (f" Close names: {', '.join(close)}." if close
                               else " Try find_symbols with plain words."))
                note = f"(No function is named exactly {asked}; this is the closest.)\n"
        f = ix.functions.get(name) or {}
        places = ix.definitions(name)
        span = places[0] if places else None
        lines = [f"## {name}"]
        if span:
            path, first, last = span
            lines.append(f"{path}:{first}-{last}")
            shown = min(last, first + MAX_FUNCTION_LINES - 1)
            lines += self._numbered(ix.lines(path), first, shown)
            if shown < last:
                lines.append(f"({last - shown} more lines: read_file path={path} "
                             f"start_line={shown + 1})")
        elif f:
            where = f"{f['file']}:{f.get('line_start') or 0}" if f.get("file") else "binary only"
            lines.append(f"{f.get('signature') or name}  ({where}; its source isn't available)")
            if f.get("conditions"):
                lines.append("conditions: " + "; ".join(f["conditions"][:20]))
        else:
            lines.append("(not in the source or the Code Map)")
        if len(places) > 1:
            lines.append("Other functions of this name (the calls and variables below may be "
                         "theirs): " + ", ".join(f"{p}:{a}-{b}" for p, a, b in places[1:10]))
        for label, values in (("called by", ix.callers.get(name)), ("calls", f.get("calls")),
                              ("writes", f.get("writes_vars")), ("reads", f.get("reads_vars"))):
            values = list(values or ())
            if values:
                lines.append(f"{label}: " + ", ".join(values[:40])
                             + (f" (+{len(values) - 40} more)" if len(values) > 40 else ""))
            elif label == "called by":
                lines.append("called by: no caller found")
        for p in self._ports():
            if p.get("function") == name:
                lines.append(f"port: {p['name']} (model {p['model']}"
                             + (f", {p['direction']}" if p.get("direction") else "") + ")")
        return note + "\n".join(lines)

    @staticmethod
    def _numbered(lines: List[str], first: int, last: int) -> List[str]:
        cap = code_search.MAX_LINE
        return [f"{i:5} {s if len(s) <= cap else s[:cap] + ' …'}"
                for i, s in enumerate(lines[first - 1:last], first)]

    def find_references(self, name: str) -> str:
        name = str(name or "").strip().rstrip("()")
        if not name:
            raise ToolError("Give a name.")
        ix = self._need_source()
        refs, matched, done = ix.references(name)
        if not refs:
            if not done:
                return f"The search for '{name}' took too long and was stopped. Try search_code with a path."
            return (f"'{name}' isn't used anywhere in the source. Check the name with "
                    "find_symbols.")
        kinds = Counter(r.kind for r in refs)
        head = (f"{len(refs)} uses of {matched} in {len({r.file for r in refs})} file(s): "
                + ", ".join(f"{n} {k}" for k, n in kinds.most_common()))
        if matched.lower() != ".".join(p for p in re.split(r"\.|->", name) if p).lower():
            head += (f"\n(Never written as {name}, so this is every {matched}, which may include "
                     "other structs' fields.)")
        lines = [head]
        shown = 0
        group = None
        per_group: Counter = Counter()
        for r in refs:
            if shown >= MAX_REFERENCES:
                break
            key = (r.file, r.function)
            per_group[key] += 1
            if per_group[key] > (4 if ix.generated.get(r.file) else 15):
                continue
            if key != group:
                group = key
                lines.append(f"{r.file} — " + (r.function or "outside functions")
                             + (" [generated]" if ix.generated.get(r.file) else ""))
            lines.append(f"  {r.kind} {r.line}: {r.text}")
            shown += 1
        if shown < len(refs):
            lines.append(f"({len(refs) - shown} more not shown)")
        if not done:
            lines.append("(The search was stopped before it had read every file.)")
        return self._cap("\n".join(lines))

    def get_call_graph(self, name: str, depth=2, direction: str = "both") -> str:
        ix = self.index()
        if not ix.functions:
            return "(no code map available — build it in the Code Map tab)"
        asked = str(name or "").strip().rstrip("()")
        root = ix.function_named(asked)
        note = ""
        if root is None:
            root, close = find_function(ix.functions, asked)
            if root is None:
                return (f"No function named {asked}."
                        + (f" Close names: {', '.join(close)}." if close
                           else " Try find_symbols."))
            note = f"(No function is named exactly {asked}; this is the closest.)\n"
        try:
            depth = max(1, min(int(depth), MAX_GRAPH_DEPTH))
        except (TypeError, ValueError):
            depth = 2
        direction = {"forward": "callees", "backward": "callers"}.get(str(direction), str(direction))
        if direction not in ("callers", "callees"):
            direction = "both"

        def label(n):
            f = ix.functions.get(n) or {}
            return n + (f"  {f['file']}:{f.get('line_start') or 0}" if f.get("file") else "")

        lines: List[str] = []
        for which, title, following in (
                ("callees", "Calls made by", lambda n: (ix.functions.get(n) or {}).get("calls") or ()),
                ("callers", "Callers of", lambda n: ix.callers.get(n) or ())):
            if direction not in (which, "both"):
                continue
            lines.append(f"{title} {label(root)}:")
            before, seen = len(lines), {root}

            def walk(n, level):
                for c in following(n):
                    if len(lines) > MAX_GRAPH_LINES:
                        return
                    again = c in seen
                    seen.add(c)
                    row = "  " * level + label(c)
                    if following(c):
                        if again:
                            row += "  (expanded elsewhere)" if c != root else "  (recursion)"
                        elif level >= depth:
                            row += f"  (+{len(following(c))} deeper)"
                    lines.append(row)
                    if not again and level < depth:
                        walk(c, level + 1)
            walk(root, 1)
            if len(lines) == before:
                lines.append("  none found")
        if len(lines) > MAX_GRAPH_LINES:
            lines.append("(cut here — use a smaller depth)")
        return note + self._cap("\n".join(lines), "Use a smaller depth.")

    def get_ports(self, filter: str = "") -> str:  # noqa: A002 — the tool's argument name
        ports = self._ports()
        if not ports:
            return "(no architecture ports in this project)"
        words = [w for w in re.split(r"[\s,]+", str(filter or "").lower()) if w and w != "*"]
        per_model = Counter(p["model"] for p in ports)
        models = ", ".join(f"{m} ({n})" for m, n in per_model.items())
        if not words:
            return f"{len(ports)} ports. Models: {models}. Give a filter to list ports."
        hits = [p for p in ports
                if all(w in f"{p['model']} {p['name']} {p['function']} {p['variable']} "
                            f"{p['direction']} {p['operation']}".lower() for w in words)]
        if not hits:
            return f"No port matches '{filter}'. Models: {models}. find_symbols takes plain words."
        lines = [f"{len(hits)} ports (model | port | → matched to):"]
        for p in hits[:MAX_PORTS]:
            row = f"{p['model']} | {p['name']} | → {self._port_target(p)}"
            if p.get("direction"):
                row += f" | {p['direction']}"
            if p.get("more") and len(hits) <= 15:
                row += f" | {p['more']}"
            lines.append(row)
        if len(hits) > MAX_PORTS:
            lines.append(f"(+{len(hits) - MAX_PORTS} more — add words to the filter)")
        return self._cap("\n".join(lines), "Add words to the filter.")

    # ------------------------------------------------------------------
    # Text
    # ------------------------------------------------------------------
    def search_code(self, query: str, path: str = "", regex=False) -> str:
        query = str(query or "")
        if not query.strip():
            raise ToolError("Empty query.")
        ix = self._need_source()
        paths = ix.resolve_paths(path)
        if not paths:
            return (f"No file or folder matches the path '{path}'. Leave path out to search "
                    "everything, or use list_files.")
        if isinstance(regex, str):
            regex = regex.strip().lower() in ("true", "1", "yes")
        note = ""
        if regex:
            try:
                rx = ix.compile_regex(query)
            except ValueError as e:
                raise ToolError(f"That regular expression can't be used: {e}.") from e
            hits, done = ix.search_lines(rx.search, paths)
        else:
            hits, done = ix.search_text(query.strip(), paths)
            words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]
            if not hits and done and len(words) > 1:
                hits, done = ix.search_lines(
                    lambda s: all(w in s.lower() for w in words), paths)
                note = " (no line has that exact text; these have all of its words)"
        stopped = "" if done else "\n(The search was stopped before it had read every file.)"
        if not hits:
            where = f" in {path}" if path else ""
            out = f"No line{where} matches.{stopped}"
            if not regex:
                found, _n = ix.find(query, limit=8)
                if found:
                    out += " Symbols with similar names:\n" + "\n".join(
                        self._symbol_line(s) for s in found)
            return out
        total = sum(len(h) for h in hits.values())
        lines = [f"{total} hits in {len(hits)} file(s){note}:"]
        left = MAX_HITS
        rest = 0
        for p, nums in hits.items():
            gen = ix.generated.get(p, False)
            if left <= 0:
                rest += 1
                continue
            take = min(left, len(nums), 5 if gen else 25)
            lines.append(f"{p} ({len(nums)}{', generated' if gen else ''})")
            text = ix.lines(p)
            for n in nums[:take]:
                fn = ix.function_at(p, n)
                lines.append(f"  {n}: {text[n - 1].strip()[:200]}" + (f"   [in {fn}]" if fn else ""))
            if len(nums) > take:
                lines.append(f"  (+{len(nums) - take} more in this file)")
            left -= take
        if rest:
            lines.append(f"(+{rest} more files — add a path or a longer query)")
        return self._cap("\n".join(lines) + stopped, "Add a path or a longer query.")

    def _resolve_file(self, path: str) -> Optional[str]:
        ix = self._need_source()
        rel = (path or "").strip().replace("\\", "/").lstrip("/")
        if ix.has_file(rel):
            return rel
        low = rel.lower()
        base = low.rsplit("/", 1)[-1]
        for test in (lambda f: f == low, lambda f: low.endswith("/" + f) or f.endswith("/" + low),
                     lambda f: f.rsplit("/", 1)[-1] == base):
            same = [f for f in ix.files if test(f.lower())]
            if len(same) == 1:
                return same[0]
        return None

    def read_file(self, path: str, start_line=None, end_line=None) -> str:
        path = str(path or "").strip()
        if self.provider is None:
            self._contain(re.sub(r":\d+(-\d+)?$", "", path))      # refuses anything outside the jail
        # 'a.c:120-180', as answers cite code.
        cited = re.match(r"^(.*?):(\d+)(?:-(\d+))?$", path)
        if cited:
            path = cited[1]
            start_line = start_line or cited[2]
            end_line = end_line or cited[3]
        rel = self._resolve_file(path)
        if rel is None:
            stem = path.lower().replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
            close = [f for f in self.index().files if stem and stem in f.lower()][:8]
            raise ToolError(f"Not a file in this release's source: {path}."
                            + (f" Did you mean: {', '.join(close)}?" if close
                               else " Use list_files to see the files."))
        ix = self.index()
        lines = ix.lines(rel)
        count = len(lines) - (1 if lines and not lines[-1] else 0)
        try:
            first = max(1, int(start_line)) if start_line not in (None, "") else None
            last = int(end_line) if end_line not in (None, "") else None
        except (TypeError, ValueError):
            raise ToolError("start_line and end_line must be numbers.") from None
        if first is None and last is None and count > MAX_FILE_LINES:
            outline = ix.outline(rel)
            if outline:
                return self._cap(
                    f"{rel} has {count} lines, so here are its functions. Use get_function for "
                    "their code, or read_file with start_line.\n"
                    + "\n".join(f"  {a}-{b} {n}" for a, b, n in outline))
        first = first or 1
        if first > count:
            raise ToolError(f"{rel} has only {count} lines.")
        last = min(count, last if last and last >= first else count, first + MAX_FILE_LINES - 1)
        body = f"{rel}, lines {first}-{last} of {count}\n" + "\n".join(
            self._numbered(lines, first, last))
        return self._cap(body, "Read fewer lines at a time.")

    def list_files(self, pattern: str = "*") -> str:
        ix = self._need_source()
        pat = (str(pattern or "*")).strip().lower() or "*"
        # A plain word: files whose path contains it.
        if not any(ch in pat for ch in "*?["):
            pat = f"*{pat}*"
        out = [f for f in ix.files if fnmatch.fnmatch(f.lower(), pat)
               or fnmatch.fnmatch(f.lower().rsplit("/", 1)[-1], pat)]
        if not out:
            return "(no matching files)"
        more = len(out) - MAX_LIST
        return self._cap("\n".join(out[:MAX_LIST]) + (
            f"\n(+{more} more — use a narrower pattern)" if more > 0 else ""),
            "Use a narrower pattern.")

    # ------------------------------------------------------------------
    # Project
    # ------------------------------------------------------------------
    def get_mind_map(self) -> str:
        if self.db is None:
            return "(no project database)"
        from . import Logic_AI_Context as ctx
        mm = self.db.get_model_mindmap(self.model_id, release_id=self.release_id)
        return self._cap(ctx.mind_map_to_text(mm), "The symbol tools cover the rest.")

    def get_requirements(self) -> str:
        if self.db is None:
            return "(no project database)"
        from . import Logic_AI_Context as ctx
        raw = self.db.get_meta(ctx.META_REQUIREMENTS)
        if not raw:
            return "(no requirements imported)"
        try:
            reqs = json.loads(raw)
        except (ValueError, TypeError):
            return "(requirements unreadable)"
        return self._cap("\n".join(f"- {r.get('id', '')}: {r.get('text', '')}" for r in reqs),
                         "The rest isn't available here.")

    def get_diff(self, file_path: Optional[str] = None) -> str:
        if self.db is None or not self.diff_hash:
            return "(no diff available — generate diffs first)"
        diffs = self.db.get_code_diffs(self.model_id, self.diff_hash)
        if file_path:
            low = str(file_path).lower()
            one = [d for d in diffs if d["file_path"].lower() == low
                   or d["file_path"].lower().endswith("/" + low)]
            if not one:
                return f"(no diff for {file_path})"
            return self._cap("\n".join(f"=== {d['file_path']} ({d['status']}) ===\n"
                                       f"{d['unified_diff']}" for d in one),
                             "get_function shows the new code of one function.")
        blob = "\n".join(f"=== {d['file_path']} ({d['status']}) ===\n{d['unified_diff']}"
                         for d in diffs)
        if len(blob) <= self.max_chars:
            return blob or "(nothing changed)"
        rows = []
        for d in diffs:
            body = (d["unified_diff"] or "").splitlines()
            plus = sum(1 for s in body if s.startswith("+") and not s.startswith("+++"))
            minus = sum(1 for s in body if s.startswith("-") and not s.startswith("---"))
            rows.append(f"{d['file_path']} ({d['status']}, +{plus} -{minus})")
        return self._cap(f"{len(diffs)} changed files. Give file_path for one file's diff.\n"
                         + "\n".join(rows))

    # ------------------------------------------------------------------
    _TOOLS = ("find_symbols", "get_function", "find_references", "get_call_graph", "get_ports",
              "search_code", "read_file", "list_files", "get_mind_map", "get_requirements",
              "get_diff")

    def forget(self) -> None:
        """Earlier results were removed from the conversation, so the same call
        may be made again."""
        self._seen.clear()

    def execute(self, name: str, args: dict) -> str:
        if name not in self._TOOLS:
            raise ToolError(f"There is no tool named {name}. Tools: {', '.join(self._TOOLS)}.")
        args = {k: v for k, v in (args or {}).items() if v is not None}
        key = (name, json.dumps(args, sort_keys=True, default=str))
        if key in self._seen:
            return "(You already made this exact call. Its result is above; use that.)"
        tool = getattr(self, name)
        try:
            inspect.signature(tool).bind(**args)
        except TypeError:
            spec = next(t for t in default_tools() if t.name == name).input_schema
            raise ToolError(f"{name} takes: {', '.join(spec['properties']) or 'no arguments'}"
                            + (f" (required: {', '.join(spec['required'])})"
                               if spec.get("required") else "") + ".") from None
        out = tool(**args)
        self._seen.add(key)
        return out
