"""
Hooks from sources that already have the test code in them
==========================================================
Large test code is written outside the app, straight into a copy of the project.
This module compares that copy (the *integrated* sources) with the originals and
turns what was added into hooks, so the app can apply it to any release and in
test builds like a hook written here.

For every file that differs:

* added lines become a **hook**, one per place;
* lines that were changed or removed can't be a hook as such, because a hook only
  adds. They become a pair: the original lines are switched off with ``#if 0`` and
  the new ones follow. That works in C code only, and not inside a macro or a
  comment;
* a file that can't be expressed that way, or that isn't C, is offered as a
  **changed file**: a whole copy that replaces the original in a build;
* a file the originals don't have is a **new file**.

A file is only offered as hooks when applying them to the original gives the
integrated file back, line by line (``_rebuilds``). Nothing is guessed.

``compare`` and everything above it is pure: texts in, plans out. ``build`` and
``apply`` at the end do it for a test project of the open project.
"""
from __future__ import annotations

import bisect
import difflib
import hashlib
import json
import os
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import Logic_Code_Injection as injection
from . import Logic_Project_Files as project_files
from .Logic_Code_Injection import source_lines

C_EXTENSIONS = {".c", ".h", ".cpp", ".hpp", ".cc", ".hh", ".cxx"}
OFF, ON = injection.REPLACE_START, injection.REPLACE_END       # OFF: how the line starts

HOOKS, FILE, NEW, SKIP = "hooks", "file", "new", "skip"

_MAX_ANCHOR = 60             # lines of context a hook may need to be found again
_SMALL_GAP = 1500            # lines difflib is asked to compare at most
_CONDITION = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b")


class Text(str):
    """A C file's text with ``\n`` line ends. ``lossy`` is what a source import
    makes of it: characters that aren't UTF-8 are U+FFFD there. ``known`` is False
    when only that is left of the file. ``stored`` keeps its own line ends."""

    lossy: str
    known: bool
    stored: str
    utf8: bool
    raw: Optional[bytes]

    @classmethod
    def of(cls, text, lossy=None, stored=None, utf8=True, raw=None) -> "Text":
        if isinstance(text, cls):
            return text
        # A byte order mark is about the file, not its first line.
        plain = _LINE_ENDS.sub("\n", text).removeprefix("\ufeff")
        out = cls(plain)
        out.raw = raw
        out.lossy = plain if lossy is None else lossy.removeprefix("\ufeff")
        out.known = lossy is not None or "\ufffd" not in plain
        out.stored = text if stored is None else stored
        out.utf8 = utf8
        return out

    def in_utf8_file(self) -> "Text":
        """This text for a file that was UTF-8 before: only the lines that aren't
        are in another encoding, not all of them."""
        if self.utf8 or self.raw is None:
            return self
        return Text.of(project_files.decode_by_line(self.raw), lossy=self.lossy, utf8=False,
                       raw=self.raw)


_LINE_ENDS = re.compile(r"\r\n|\r")


@dataclass
class Hook:
    index: int                # 0-based line of the original it is inserted before
    code: str
    line_above: str = ""
    line_below: str = ""
    function: str = ""
    replaces: int = 0         # original lines switched off, for the pair's first hook


@dataclass
class FilePlan:
    rel_path: str
    status: str               # hooks | file | new
    hooks: List[Hook] = field(default_factory=list)
    added: int = 0
    removed: int = 0          # original lines that were changed or taken out
    note: str = ""
    text: str = ""            # the integrated file
    is_code: bool = True

    def modes(self) -> List[str]:
        """The ways this file can be taken over, the best first."""
        if self.status == NEW:
            return [NEW, SKIP]
        return ([HOOKS] if self.hooks else []) + [FILE, SKIP]


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------
def _key(line: str) -> str:
    """Lines that differ only in trailing blanks are the same line."""
    return line.rstrip()


def _anchored(a: List[str], b: List[str]) -> List[Tuple[int, int]]:
    """Pairs of lines that occur once in both texts, in the same order in both
    (patience diff): sure points to split a comparison of long files at."""
    ca, cb = Counter(a), Counter(b)
    at = {line: j for j, line in enumerate(b) if cb[line] == 1}
    pairs = [(i, at[line]) for i, line in enumerate(a) if ca[line] == 1 and line in at and line]
    # The longest run of pairs that is increasing in b, too.
    tails: List[int] = []
    tail_at: List[int] = []
    back = [-1] * len(pairs)
    for n, (_i, j) in enumerate(pairs):
        k = bisect.bisect_left(tails, j)
        if k == len(tails):
            tails.append(j)
            tail_at.append(n)
        else:
            tails[k], tail_at[k] = j, n
        back[n] = tail_at[k - 1] if k else -1
    out, n = [], tail_at[-1] if tail_at else -1
    while n >= 0:
        out.append(pairs[n])
        n = back[n]
    return out[::-1]


def changes(a: List[str], b: List[str]) -> List[Tuple[int, int, int, int]]:
    """``(a1, a2, b1, b2)``: lines a1..a2 of ``a`` became b1..b2 of ``b``."""
    ka, kb = [_key(s) for s in a], [_key(s) for s in b]
    out: List[Tuple[int, int, int, int]] = []

    def compare(a1, a2, b1, b2, split=True):
        while a1 < a2 and b1 < b2 and ka[a1] == kb[b1]:
            a1, b1 = a1 + 1, b1 + 1
        while a1 < a2 and b1 < b2 and ka[a2 - 1] == kb[b2 - 1]:
            a2, b2 = a2 - 1, b2 - 1
        if a1 == a2 or b1 == b2:
            if a1 != a2 or b1 != b2:
                out.append((a1, a2, b1, b2))
            return
        points = _anchored(ka[a1:a2], kb[b1:b2]) if split else []
        if points:
            i, j = a1, b1
            for x, y in points:
                compare(i, a1 + x, j, b1 + y, True)
                i, j = a1 + x + 1, b1 + y + 1
            compare(i, a2, j, b2, True)
        elif (a2 - a1) + (b2 - b1) <= _SMALL_GAP:
            sm = difflib.SequenceMatcher(None, ka[a1:a2], kb[b1:b2], autojunk=False)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag != "equal":
                    out.append((a1 + i1, a1 + i2, b1 + j1, b1 + j2))
        else:
            out.append((a1, a2, b1, b2))
    compare(0, len(ka), 0, len(kb))
    # Neighbours that touch are one change.
    merged: List[Tuple[int, int, int, int]] = []
    for c in out:
        if merged and merged[-1][1] == c[0] and merged[-1][3] == c[2]:
            merged[-1] = (merged[-1][0], c[1], merged[-1][2], c[3])
        else:
            merged.append(c)
    return merged


def _balance(lines: Iterable[str]) -> Tuple[int, int]:
    """(lowest, final) brace depth over the lines."""
    depth = low = 0
    for s in lines:
        for ch in injection.clean_line(s):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                low = min(low, depth)
    return low, depth


def _slide(a: List[str], b: List[str], change) -> Tuple[int, int, int, int]:
    """The same insertion where a person would put it. A diff may report an added
    function as '}', blank, 'void New(void)', '{ …': shifted, it is the whole
    function."""
    a1, a2, b1, b2 = change
    if a1 != a2:
        return change
    best, best_score = change, None
    for direction in (-1, 1):
        i, j1, j2 = a1, b1, b2
        for _ in range(200):
            low, final = _balance(b[j1:j2])
            head = injection.clean_line(b[j1])
            score = (low < 0 or final != 0, head.startswith("}") or not b[j1].strip(),
                     len(b[j1]) - len(b[j1].lstrip()), abs(i - a1))
            if best_score is None or score < best_score:
                best, best_score = (i, i, j1, j2), score
            if direction < 0:
                if i == 0 or j1 == 0 or _key(a[i - 1]) != _key(b[j2 - 1]):
                    break
                i, j1, j2 = i - 1, j1 - 1, j2 - 1
            else:
                if i >= len(a) or j2 >= len(b) or _key(a[i]) != _key(b[j1]):
                    break
                i, j1, j2 = i + 1, j1 + 1, j2 + 1
    return best


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------
_TOKENS = re.compile(r'''/\*(?s:.*?)(?:\*/|\Z)|//(?:\\\n|[^\n])*'''
                     r'''|"(?:\\(?s:.)|[^"\\\n])*"|['](?:\\(?s:.)|[^'\\\n])*[']''')


def _unsafe_lines(text: str) -> Set[int]:
    """Lines that start inside a comment, a string or a continued line: a
    preprocessor line put before one of them wouldn't be one."""
    out = {n + 1 for n, line in enumerate(text.split("\n")) if line.endswith("\\")}
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    for m in _TOKENS.finditer(text):
        first = bisect.bisect_right(starts, m.start())
        out.update(range(first, bisect.bisect_left(starts, m.end())))
    return out


def _conditions_close(lines: List[str]) -> bool:
    """Whether #if … #endif inside the lines belong together, so an #if 0 around
    them ends where it should."""
    depth = 0
    for s in lines:
        m = _CONDITION.match(s)
        if not m:
            continue
        if m[1].startswith("if"):
            depth += 1
        elif depth == 0:
            return False
        elif m[1] == "endif":
            depth -= 1
    return depth == 0


def _anchor(lines: List[str], hook: Hook) -> bool:
    """Give the hook as many surrounding lines as it takes to be found at its own
    place and nowhere else. False when even many don't do it."""
    for context in (injection.ANCHOR_CONTEXT, 6, 12, 25, _MAX_ANCHOR):
        above, below = injection.anchor_context(lines, hook.index, context)
        found = injection.resolve_injection(lines, above, below)
        if found["index"] == hook.index and found["confidence"] == injection.CONFIDENCE_EXACT:
            hook.line_above, hook.line_below = above, below
            return True
    return False


def _rebuilds(original: str, hooks: List[Hook], *wanted: List[str]) -> bool:
    """Applying the hooks gives the integrated file: with the switched-off parts
    taken out again, line for line. ``wanted``: the ways a line may be written."""
    text, results = injection.apply_injections(original, [
        {"id": n, "line_above_code": h.line_above, "line_below_code": h.line_below,
         "injected_code": h.code} for n, h in enumerate(hooks)])
    if not all(r["applied"] for r in results):
        return False
    unsafe = _unsafe_lines(text)
    out, off = [], 0
    for n, line in enumerate(source_lines(text)):
        if line.startswith(OFF):
            if n in unsafe:
                return False
            off = 1
        elif off:
            m = _CONDITION.match(line)
            if m and m[1].startswith("if"):
                off += 1
            elif m and m[1] == "endif":
                off -= 1
                if not off and n in unsafe:
                    return False
        else:
            out.append(_key(line))
    return all(len(out) == len(w) for w in wanted) and all(
        line in forms for line, *forms in zip(out, *([_key(x) for x in w] for w in wanted)))


def without_exported_pairs(text: str) -> str:
    """The text without the originals an export of this app switched off: they
    come back from the comparison."""
    if OFF not in text:
        return text
    out, off = [], 0
    for line in text.split("\n"):
        m = _CONDITION.match(line)
        if line.startswith(OFF):
            off = 1
        elif off:
            if m and m[1].startswith("if"):
                off += 1
            elif m and m[1] == "endif":
                off -= 1
        else:
            out.append(line)
    return "\n".join(out)


def make_hooks(original: str, integrated: str) -> Tuple[List[Hook], int, int, str]:
    """``(hooks, lines added, original lines changed, why not)``. No hooks when
    they wouldn't give the integrated file back; the last item says why.

    The places are found in the original as a release stores it; the code comes
    from the integrated file as it is."""
    original, integrated = Text.of(original), Text.of(integrated)
    a, code = source_lines(original.lossy), source_lines(integrated)
    exact = original.known and integrated.known
    b = code if exact else source_lines(integrated.lossy)
    before = source_lines(original) if exact else a
    found = [_slide(before, b, c) for c in changes(before, b)]
    added = sum(b2 - b1 for _a1, _a2, b1, b2 in found)
    removed = sum(a2 - a1 for a1, a2, _b1, _b2 in found)
    unsafe = _unsafe_lines(original.lossy)
    hooks: List[Hook] = []
    for a1, a2, b1, b2 in found:
        new = "\n".join(code[b1:b2])
        if a1 == a2:
            hooks.append(Hook(a1, new))
            continue
        if a1 in unsafe or a2 in unsafe:
            return [], added, removed, f"Line {a1 + 1} is changed inside a macro or comment."
        if not _conditions_close(a[a1:a2]):
            return [], added, removed, f"The change at line {a1 + 1} goes across an #if."
        hooks.append(Hook(a1, injection.replace_start(a[a1:a2]), replaces=a2 - a1))
        hooks.append(Hook(a2, ON + ("\n" + new if b1 != b2 else "")))
    at = [h.index for h in hooks]
    if len(set(at)) != len(at):
        return [], added, removed, "Two changes meet at the same line."
    for h in hooks:
        if not _anchor(a, h):
            return [], added, removed, (f"The place at line {h.index + 1} can't be told apart "
                                        "from others in the file.")
    if not _rebuilds(original.lossy, hooks, code, source_lines(integrated.lossy)):
        return [], added, removed, "Hooks wouldn't give the same file back."
    return hooks, added, removed, ""


def _name_functions(rel_path: str, original: str, hooks: List[Hook]) -> None:
    from .Logic_Code_Index import file_function_list
    try:
        functions = sorted(file_function_list(original, rel_path), key=lambda f: f.line_start)
    except Exception:  # noqa: BLE001 — the name is a label, the anchors find the place
        return
    lines = source_lines(original)
    for h in hooks:
        name = next((f.name for f in functions if f.line_start <= h.index < f.line_end), "")
        # Only a name the place can be checked by, later, in another release.
        h.function = name if name and injection.in_function(lines, h.index, name) else ""


def plan_file(rel_path: str, original: Optional[str], integrated: str) -> Optional[FilePlan]:
    """What to do with one file; None when it's the same."""
    is_code = os.path.splitext(rel_path)[1].lower() in C_EXTENSIONS
    integrated = Text.of(integrated)
    if original is None:
        return FilePlan(rel_path, NEW, added=len(source_lines(integrated)), text=integrated.stored,
                        is_code=is_code)
    original = Text.of(original)
    if original.known and original.utf8:
        integrated = integrated.in_utf8_file()
    exported = is_code and OFF in integrated
    if exported:
        integrated = Text.of(without_exported_pairs(integrated),
                             lossy=without_exported_pairs(integrated.lossy),
                             stored=integrated.stored, utf8=integrated.utf8, raw=integrated.raw)
    exact = original.known and integrated.known
    a, b = [[_key(s) for s in source_lines(t if exact else t.lossy)] for t in (original, integrated)]
    if a == b:
        return None                                   # line ends or trailing blanks only
    if not is_code:
        found = changes(a, b)
        return FilePlan(rel_path, FILE, added=sum(c[3] - c[2] for c in found),
                        removed=sum(c[1] - c[0] for c in found), text=integrated.stored, is_code=False,
                        note="Not C code, so the whole file is kept.")
    hooks, added, removed, why = make_hooks(original, integrated)
    if hooks:
        _name_functions(rel_path, original.lossy, hooks)
    notes = [why]
    if not exact:
        notes.append("The original isn't UTF-8, and its file isn't on this PC as it was imported: "
                     "differences in special characters can't be seen.")
    elif not integrated.utf8 and original.utf8:
        notes.append("The integrated file isn't UTF-8, but the original is. New special characters "
                     "will be written as UTF-8, which changes texts in quotes that hold them.")
    return FilePlan(rel_path, HOOKS if hooks else FILE, hooks, added, removed,
                    " ".join(filter(None, notes)), integrated.stored)


# ---------------------------------------------------------------------------
# Two folders
# ---------------------------------------------------------------------------
def align(originals: Iterable[str], integrated: Iterable[str]) -> Tuple[str, str]:
    """``(strip, add)``: the folder to take off an integrated path, and the one
    to put before it, to get the original's path. The two trees are often rooted
    at different levels ('Project/src/a.c' and 'src/a.c')."""
    by_name: Dict[str, List[str]] = {}
    for p in originals:
        by_name.setdefault(p.rsplit("/", 1)[-1].lower(), []).append(p)
    votes: Counter = Counter()
    for p in integrated:
        for o in by_name.get(p.rsplit("/", 1)[-1].lower(), ())[:20]:
            x, y = p.split("/"), o.split("/")
            n = 0
            while n < min(len(x), len(y)) and x[-1 - n].lower() == y[-1 - n].lower():
                n += 1
            votes[("/".join(x[:-n]), "/".join(y[:-n]))] += 1
    if not votes:
        return "", ""
    top = max(votes.values())
    # As they are, when that fits as well as anything else.
    return ("", "") if votes[("", "")] == top else votes.most_common(1)[0][0]


def original_path(rel: str, shift: Tuple[str, str]) -> Optional[str]:
    """The original's path of an integrated file; None outside the aligned part."""
    strip, add = shift
    if strip:
        if not rel.lower().startswith(strip.lower() + "/"):
            return None
        rel = rel[len(strip) + 1:]
    return f"{add}/{rel}" if add else rel


def compare(originals: Dict[str, Callable[[], Optional[str]]],
            integrated: Iterable[Tuple[str, Callable[[], Optional[str]]]],
            total: int = 0, progress: Callable[[str, Optional[float]], None] = lambda m, p=None: None,
            cancelled: Callable[[], bool] = lambda: False) -> Tuple[List[FilePlan], dict]:
    """The plan for two trees. Both map a path to a function that reads it, so
    only one file of each is in memory. A reader returns None for a file that
    can't be used (binary, too large)."""
    names = {p.lower(): p for p in originals}
    integrated = list(integrated)
    shift = align(originals, [p for p, _r in integrated])
    plans, same, unread, outside = [], 0, 0, 0
    seen = set()
    for n, (path, read) in enumerate(integrated, 1):
        if cancelled():
            raise InterruptedError("Stopped.")
        rel = original_path(path, shift)
        if rel is None:
            outside += 1
            continue
        known = names.get(rel.lower())
        seen.add(known)
        if n % 20 == 1:
            progress(f"Comparing {rel} ({n}/{total or len(integrated)})",
                     100.0 * n / (total or len(integrated)))
        text = read()
        if text is None:
            unread += 1
            continue
        before = originals[known]() if known else None
        if known and before is None:
            unread += 1
            continue
        plan = plan_file(known or rel, before, text)
        if plan is None:
            same += 1
        else:
            plans.append(plan)
    missing = sorted(p for p in originals
                     if p not in seen and os.path.splitext(p)[1].lower() in C_EXTENSIONS)
    return plans, {"same": same, "unread": unread, "outside": outside, "missing": len(missing),
                   "strip": shift[0], "add": shift[1]}


# ---------------------------------------------------------------------------
# An import into a test project
# ---------------------------------------------------------------------------
META_KEY = "hook_import"          # + ":<test project id>": what the last import made
_MAX_OTHER = 4 * 1024 * 1024      # files that aren't C: configuration, not output
_VCS = {".git", ".svn", ".hg", "__pycache__", "node_modules"}
_BUILD_PRODUCTS = {
    ".o", ".obj", ".a", ".lib", ".elf", ".out", ".abs", ".axf", ".hex", ".s19", ".srec", ".mot",
    ".bin", ".map", ".lst", ".lis", ".d", ".dep", ".i", ".ii", ".pdb", ".ilk", ".exe", ".dll",
    ".so", ".log", ".tmp", ".bak", ".orig", ".dla", ".dnm", ".dbo", ".gcno", ".gcda", ".tlog",
    ".zip", ".7z", ".gz", ".arch", ".pyc"}


def scan(folder: str) -> Dict[str, int]:
    """``{path: size}`` of the files worth comparing. Build output is left out,
    no folder is: test code can be in one a source import skips."""
    out = {}
    for base, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _VCS)
        for name in names:
            ext = os.path.splitext(name)[1].lower()
            if ext in _BUILD_PRODUCTS:
                continue
            full = os.path.join(base, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if ext in C_EXTENSIONS or size <= _MAX_OTHER:
                out[os.path.relpath(full, folder).replace(os.sep, "/")] = size
    return out


def read_text(folder: str, rel_path: str) -> Optional[Text]:
    """The file as text. None for a binary file, and for one that is neither C
    nor UTF-8."""
    try:
        with open(os.path.join(folder, rel_path.replace("/", os.sep)), "rb") as f:
            data = f.read()
    except OSError:
        return None
    if b"\x00" in data[:8192]:
        return None
    text, codec = project_files.decode_any(data)
    if codec != "utf-8" and os.path.splitext(rel_path)[1].lower() not in C_EXTENSIONS:
        return None
    return Text.of(text, lossy=project_files.imported_text(data), utf8=codec == "utf-8", raw=data)


def _stored_text(stored: str, disk: Callable[[], Optional[Text]]) -> Text:
    """A file of a release's stored source, with the special characters from the
    disk if that is still the same file."""
    text = Text.of(stored)
    if not text.known:
        found = disk()
        if found is not None and found.lossy == text.lossy:
            return found
    return text


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "replace")).hexdigest()


def last_import(db, test_project_id: int) -> dict:
    """What the last import made and is still there: ``{folder, original_folder,
    hooks: {id: digest}, files: {path: digest}, edited: [labels]}``. ``edited``
    names what was changed in the app since."""
    try:
        kept = json.loads(db.get_meta(f"{META_KEY}:{test_project_id}") or "{}")
    except ValueError:
        kept = {}
    if not kept:
        return {}
    edited, hooks, files = [], {}, {}
    for h in db.list_injections(test_project_id):
        was = kept.get("hooks", {}).get(str(h["id"]))
        if was:
            hooks[str(h["id"])] = was
            if was != _hook_digest(h):
                edited.append(f"a hook in {h['src_file_path']}")
    for f in db.list_test_project_files(test_project_id):
        was = kept.get("files", {}).get(f["rel_path"])
        if was:
            files[f["rel_path"]] = was
            if was != _digest(db.read_test_project_file(test_project_id, f["rel_path"]) or ""):
                edited.append(f["rel_path"])
    return {"folder": kept.get("folder", ""), "original_folder": kept.get("original_folder", ""),
            "hooks": hooks, "files": files, "edited": edited}


def _hook_digest(h: dict) -> str:
    return _digest(h["src_file_path"], h["line_above_code"], h["line_below_code"], h["injected_code"])


@dataclass
class ImportPlan:
    plan_id: str
    test_project_id: int
    release_id: int
    folder: str
    original_folder: str
    plans: Dict[str, FilePlan]
    info: dict
    defaults: Dict[str, str]
    warnings: Dict[str, str]
    originals: Dict[str, Callable[[], Optional[str]]]
    base_hash: Dict[str, Optional[str]] = field(default_factory=dict)

    def summary(self) -> dict:
        return {"plan_id": self.plan_id, "folder": self.folder,
                "original_folder": self.original_folder, "info": self.info,
                "files": [{"rel_path": p.rel_path, "status": p.status, "modes": p.modes(),
                           "mode": self.defaults[p.rel_path], "hooks": len(p.hooks),
                           "added": p.added, "removed": p.removed, "note": p.note,
                           "warning": self.warnings.get(p.rel_path, "")}
                          for p in sorted(self.plans.values(), key=lambda p: p.rel_path.casefold())]}


def build(db, release_id: int, test_project_id: int, folder: str, original_folder: str = "",
          project_folder: str = "", progress=lambda m, p=None: None,
          cancelled=lambda: False) -> ImportPlan:
    """Compare ``folder`` with the originals: the release's imported source (with
    the project folder on disk for everything that isn't C), or, when given,
    ``original_folder``, for test code that was written into another version."""
    from .Logic_Source_Store import SKIP_DIRS, release_source_provider
    provider = release_source_provider(db, release_id)
    if provider is None:
        raise ValueError("Import the release's source first: hooks are placed in it.")
    release = {sf.rel_path for sf in provider.list_files()}
    # Windows doesn't tell Src/T.c from src/t.c, so the release's spelling counts.
    spelled = {p.lower(): p for p in release}

    progress("Reading the folders…")
    theirs = scan(folder)
    originals: Dict[str, Callable[[], Optional[str]]] = {}
    on_disk: Dict[str, Tuple[str, str]] = {}             # path -> (folder, path in it)
    if original_folder:
        found = scan(original_folder)
        shift = align(release, found)
        for p in found:
            rel = original_path(p, shift) or p
            on_disk[spelled.get(rel.lower(), rel)] = (original_folder, p)
    else:
        if project_folder and os.path.realpath(project_folder) != os.path.realpath(folder):
            on_disk = {spelled.get(p.lower(), p): (project_folder, p) for p in scan(project_folder)}
    for p, (root, rel) in on_disk.items():
        originals[p] = lambda root=root, rel=rel: read_text(root, rel)
    if not original_folder:
        for p in release:
            originals[p] = lambda p=p, disk=originals.get(p, lambda: None): _stored_text(
                provider.read_file(p) or "", disk)
    if not theirs or not originals:
        raise ValueError("The folder holds no files to compare." if not theirs
                         else "The folder with the originals holds no files.")

    found_plans, info = compare(originals, [(p, lambda p=p: read_text(folder, p)) for p in sorted(theirs)],
                                len(theirs), progress, cancelled)
    if not original_folder:
        info["missing"] = len(release) - len(
            {p.lower() for p in release} & {(original_path(t, (info["strip"], info["add"])) or "").lower()
                                            for t in theirs})
    shifted = (info["strip"], info["add"])
    theirs_at = {original_path(t, shifted): t for t in theirs}
    before = last_import(db, test_project_id)
    imported = {int(i) for i in before.get("hooks", {})}
    own_hooks: Dict[str, List[dict]] = {}
    for h in db.list_injections(test_project_id):
        if h["id"] not in imported:
            own_hooks.setdefault(h["src_file_path"], []).append(h)
    own = {f["rel_path"].lower() for f in db.list_test_project_files(test_project_id)
           if f["rel_path"] not in before.get("files", {})}
    plan = ImportPlan(uuid.uuid4().hex, test_project_id, release_id, folder, original_folder,
                      {p.rel_path: p for p in found_plans}, info, {}, {}, originals)

    def now_text(rel: str) -> Optional[Text]:
        """The file as the active release has it."""
        if rel in release:
            return Text.of(provider.read_file(rel) or "")
        return read_text(project_folder, rel) if project_folder else None

    for p in found_plans:
        rel = p.rel_path
        warn = []
        skipped_dir = any(part.lower() in SKIP_DIRS for part in rel.split("/")[:-1])
        if p.hooks and rel not in release:
            p.hooks, p.status = [], FILE
            warn.append("The release's source doesn't have this file, so hooks can't be placed in it.")
        lines = source_lines(_LINE_ENDS.sub("\n", provider.read_file(rel) or "")) if p.hooks else []
        if p.hooks and own_hooks.get(rel):
            twice = _drop_known(p, lines, own_hooks[rel])
            if twice:
                warn.append(f"{twice} hook(s) of this test project are already in the folder's file. "
                            "They stay as they are.")
            left = [h for h in own_hooks[rel] if len((h["injected_code"] or "").strip()) > 3
                    and any(h["injected_code"].strip() in x.code for x in p.hooks)]
            if left:
                warn.append(f"{len(left)} of your own hooks may come twice, because the folder's file "
                            "has the same code. Check them after the import.")
            if not p.hooks:
                del plan.plans[rel]
                info["same"] += 1
                continue
        plan.defaults[rel] = p.modes()[0]
        if p.status == NEW:
            if not p.is_code or skipped_dir:
                plan.defaults[rel] = SKIP
                warn.append("Left out unless you choose it: it may be a leftover of a build.")
            elif rel in release:
                warn.append("The release's source has a file here. It will be replaced.")
            if p.is_code and not getattr(read_text(folder, theirs_at.get(rel, rel)), "utf8", True):
                warn.append("This file isn't UTF-8. It's written as UTF-8, which changes texts in "
                            "quotes with special characters.")
        if rel.lower() in own:
            warn.append("This test project already has its own copy of the file. " + (
                "Hooks in it aren't applied." if p.hooks else "It will be replaced."))
        if p.status != NEW:
            # Without the file itself there's nothing to tell a later change by.
            plan.base_hash[rel] = None
            if rel in on_disk:
                try:
                    data = project_files.read_bytes(*on_disk[rel])
                    plan.base_hash[rel] = project_files.sha256_bytes(data) if data is not None else None
                except project_files.ProjectFileError:
                    pass                              # a link out of the folder
        if original_folder and p.status != NEW:
            current, old = now_text(rel), originals[rel]()
            if current is not None and old is not None and current.lossy != old.lossy:
                if p.status == FILE:
                    plan.defaults[rel] = SKIP
                    warn.append("This release has another version of the file. Taking the whole file "
                                "would put the older version back.")
                else:
                    p.note = (p.note + " As a whole file, it would put the older version back.").strip()
        if p.hooks and original_folder:
            found = [r["confidence"] for r in injection.resolve_all(lines, [
                {"id": n, "line_above_code": h.line_above, "line_below_code": h.line_below,
                 "injected_code": h.code, "function_name": h.function}
                for n, h in enumerate(p.hooks)])]
            lost = found.count(injection.CONFIDENCE_NONE)
            unsure = len(found) - lost - found.count(injection.CONFIDENCE_EXACT)
            if lost or unsure:
                warn.append("In this release, " + " and ".join(
                    ([f"{lost} of {len(found)} hooks don't find their place"] if lost else [])
                    + ([f"{unsure} of {len(found)} hooks may be in the wrong place"]
                       if unsure else [])) + ".")
        plan.warnings[rel] = " ".join(warn)
    info["last"] = {"hooks": len(before.get("hooks", {})), "files": len(before.get("files", {})),
                    "file_names": list(before.get("files", {})),
                    "edited": before.get("edited", [])}
    return plan


def _drop_known(plan: FilePlan, lines: List[str], own: List[dict]) -> int:
    """Take the hooks the user already has out of the plan. They're in the folder
    when it was exported from this app. Returns how many."""
    places = injection.resolve_all(lines, own)
    twice = 0

    def take_out(planned: Hook, code: List[str], only_at: Optional[int] = None) -> bool:
        has = source_lines(planned.code)
        # Next to other new lines, both are one addition. After a pair's end, too.
        for at in range(len(has) - len(code) + 1) if only_at is None else [only_at]:
            if [_key(x) for x in has[at:at + len(code)]] == code:
                planned.code = "\n".join(has[:at] + has[at + len(code):])
                if len(has) == len(code):
                    plan.hooks.remove(planned)
                return True
        return False

    def same_result(at: int, other: int, code: List[str]) -> bool:
        """Whether the code gives the same file at both places: a diff can't tell
        which of two equal lines was added."""
        lo, hi = min(at, other), max(at, other)
        between = [_key(x) for x in lines[lo:hi]]
        return hi - lo <= 200 and code + between == between + code

    for h, place in zip(own, places):
        code = [_key(x) for x in source_lines(h["injected_code"] or "")]
        at = place["index"]
        if at is None:
            continue
        for n, planned in enumerate(plan.hooks):
            if planned.code.startswith(OFF):
                # A hook above a changed line starts the new lines after '#endif'.
                if planned.index == at and take_out(plan.hooks[n + 1], code, 1):
                    twice += 1
                    break
                continue
            if planned.index == at or ([_key(x) for x in source_lines(planned.code)] == code
                                       and same_result(at, planned.index, code)):
                if take_out(planned, code):
                    twice += 1
                    break
    for n in range(len(plan.hooks) - 1, 0, -1):
        start, end = plan.hooks[n - 1], plan.hooks[n]
        if start.code.startswith(OFF) and end.code.startswith(ON + "\n") and [
                _key(x) for x in source_lines(end.code)[1:]] == [
                _key(x) for x in lines[start.index:end.index]]:
            del plan.hooks[n - 1:n + 1]
    if not plan.hooks:
        plan.status = FILE
    return twice


def apply(db, plan: ImportPlan, choices: Dict[str, str]) -> dict:
    """Store the plan in its test project, in place of what the last import made.
    Hooks and files the user made there stay."""
    hooks, files = [], []
    for rel, p in plan.plans.items():
        mode = choices.get(rel, plan.defaults[rel])
        if mode not in p.modes():
            raise ValueError(f"{rel} can't be taken over that way.")
        if mode == HOOKS:
            hooks += [{"src_file_path": rel, "function_name": h.function, "line_above_code": h.line_above,
                       "line_below_code": h.line_below, "injected_code": h.code} for h in p.hooks]
        elif mode in (FILE, NEW):
            files.append((rel, p.text, plan.base_hash.get(rel)))
    before = last_import(db, plan.test_project_id)
    ids = db.replace_test_project_import(
        plan.test_project_id, [int(i) for i in before.get("hooks", {})], list(before.get("files", {})),
        hooks, files, f"{META_KEY}:{plan.test_project_id}",
        lambda ids: json.dumps({
            "folder": plan.folder, "original_folder": plan.original_folder,
            "hooks": {str(i): _hook_digest(h) for i, h in zip(ids, hooks)},
            "files": {rel: _digest(text) for rel, text, _b in files}}))
    return {"hooks": len(ids), "files": len(files),
            "paths": sorted({rel for rel, _t, _b in files} | set(before.get("files", {})))}
