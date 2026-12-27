"""
Source-Level Test Code Injection — matching engine
==================================================
The injection feature splices test snippets into production C source without
storing brittle line *numbers* (which rot the moment anyone edits the file
upstream). Instead each hook records the *text* of the line immediately above
and below the splice point. This module re-finds that splice point as the source
shifts underneath, and shifts a hook up/down while keeping it inside the target
function's braces.

A hook's anchors hold up to ANCHOR_CONTEXT lines of code on each side, because a
single line such as ``{`` or ``}`` appears all over a file. Hooks saved before
that hold one line each and still resolve the same way.

Confidence is reported out of 4:
  * 4/4 — the lines on both sides match at one place in the file.
  * 3/4 — only one side matches, or several places match equally well, so the
    point is inferred. The UI shows this as fuzzy.
  * 0/4 — neither side matches → a *conflict*. The UI renders a "+line"
    placeholder the user can reposition by hand.

The DB row (``test_code_injections``) and ``Logic_Database`` own persistence;
this module is pure logic so it stays unit-testable without a project file.
"""
from __future__ import annotations

import hashlib
import re
from typing import List, Optional, Tuple

# Confidence scores (out of CONFIDENCE_MAX). The UI treats anything below
# CONFIDENCE_OK as a conflict.
CONFIDENCE_MAX = 4
CONFIDENCE_EXACT = 4   # both sides, at one place only
CONFIDENCE_SINGLE = 3  # one side only, or several equal places
CONFIDENCE_NONE = 0    # conflict

# Lines of code kept on each side of a hook. Blank and comment lines don't count.
ANCHOR_CONTEXT = 3

# A pair of hooks that replaces original lines: the first switches them off, the
# second, the next hook of that file, ends that and holds the new lines. The first
# carries a digest of the lines, so a release that changed them is noticed.
REPLACE_START = "#if 0 /* original, replaced for the test build"
REPLACE_END = "#endif"
_PAIR_DIGEST = re.compile(r"replaced for the test build, ([0-9a-f]{8}) \*/")

_BOM = "\ufeff"
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def source_lines(text: str) -> List[str]:
    """Splits text the way the editor does, so its line numbers match ours.
    ``str.splitlines`` also breaks on form feeds, which old C files can hold. A
    byte order mark isn't part of the first line."""
    return _LINE_BREAK.split(text.removeprefix(_BOM))


def clean_line(line: str) -> str:
    """Normalise a line for anchor comparison: drop trailing comments + whitespace.

    Removes ``/* ... */`` spans and anything after ``//`` (the common case of a
    comment a developer added/removed without meaning to move the hook), then
    collapses surrounding whitespace. Returns ``""`` for blank/comment-only lines.
    """
    if line is None:
        return ""
    s = _BLOCK_COMMENT.sub("", line.removeprefix(_BOM))
    idx = s.find("//")
    if idx != -1:
        s = s[:idx]
    return s.strip()


def anchor_context(file_lines: List[str], index: int,
                   context: int = ANCHOR_CONTEXT) -> Tuple[str, str]:
    """The ``(line_above_code, line_below_code)`` for a splice at ``index``, with
    ``context`` lines of code on each side."""
    def take(order) -> List[str]:
        picked, code = [], 0
        for i in order:
            picked.append(file_lines[i])
            code += 1 if clean_line(file_lines[i]) else 0
            if code == context:
                break
        return picked

    above = take(range(index - 1, -1, -1))
    below = take(range(index, len(file_lines)))
    return "\n".join(reversed(above)), "\n".join(below)


def _anchor_side(anchor: str, reverse: bool) -> Tuple[List[str], int]:
    """Cleaned code lines of an anchor, nearest the hook first, and how many blank
    or comment lines sit between the nearest of them and the hook."""
    cleaned = [clean_line(line) for line in source_lines(anchor or "")]
    if reverse:
        cleaned.reverse()
    code = [line for line in cleaned if line]
    gap = cleaned.index(code[0]) if code else 0
    return code, gap


def resolve_injection(file_lines: List[str], line_above: str,
                      line_below: str) -> dict:
    """Locate the splice point for a hook; return ``{index, confidence, anchor}``.

    ``index`` is the 0-based position at which the injected block is inserted
    (the number of existing lines above it), or ``None`` on a conflict.
    ``confidence`` is out of :data:`CONFIDENCE_MAX`. ``anchor`` is one of
    ``"both" | "above" | "below" | "none"`` describing what matched.

    Every gap between two lines of code is scored by how many anchor lines match
    around it, so the two sides must meet at one place. Taking each side's first
    match on its own puts a hook after the file's first ``{``.
    """
    above, gap_above = _anchor_side(line_above, reverse=True)
    below, gap_below = _anchor_side(line_below, reverse=False)
    code = [(i, text) for i, text in enumerate(clean_line(l) for l in file_lines) if text]

    def matched(start: int, step: int, wanted: List[str]) -> int:
        count = 0
        for text in wanted:
            at = start + step * count
            if not 0 <= at < len(code) or code[at][1] != text:
                break
            count += 1
        return count

    best, ties, best_rank = None, 0, (0, False)
    for gap in range(len(code) + 1):
        up = matched(gap - 1, -1, above)
        down = matched(gap, 1, below)
        rank = (up + down, bool(up and down))
        if rank > best_rank:
            best, ties, best_rank = (gap, up, down), 1, rank
        elif rank == best_rank and best is not None:
            ties += 1
    if best is None:
        return {"index": None, "confidence": CONFIDENCE_NONE, "anchor": "none"}

    gap, up, down = best
    first = code[gap - 1][0] + 1 if gap > 0 else 0
    last = code[gap][0] if gap < len(code) else len(file_lines)
    if up:
        index = min(first + gap_above, last)
    else:
        index = max(last - gap_below, first)
    if up and down:
        anchor = "both"
    else:
        anchor = "above" if up else "below"
    exact = bool(up or not above) and bool(down or not below) and ties == 1
    if max(len(above), len(below)) > ANCHOR_CONTEXT:
        # The anchor was made longer because the nearest lines are in several
        # places. Then only all of it tells this place from the others.
        exact = exact and up == len(above) and down == len(below)
    return {"index": index, "anchor": anchor,
            "confidence": CONFIDENCE_EXACT if exact else CONFIDENCE_SINGLE}


def resolve_injection_index(file_lines: List[str], line_above: str,
                            line_below: str) -> Optional[int]:
    """The 0-based splice index for a hook, or ``None`` on a conflict.

    Thin wrapper over :func:`resolve_injection` for callers that only need the
    position (the spec's primary entry point).
    """
    return resolve_injection(file_lines, line_above, line_below)["index"]


def function_bounds(code_index, function_name: str) -> Optional[Tuple[int, int]]:
    """``(line_start, line_end)`` (1-based) for a function from a built
    ``Logic_Code_Index.CodeIndex``, or ``None`` if it isn't indexed."""
    if not code_index or not function_name:
        return None
    func = getattr(code_index, "functions", {}).get(function_name)
    if func is None:
        return None
    return (func.line_start, func.line_end)


def _within_function(index: int, func_bounds: Optional[Tuple[int, int]],
                     n_lines: int) -> bool:
    """True if a 0-based splice ``index`` stays inside the function body.

    ``func_bounds`` is 1-based ``(line_start, line_end)`` where ``line_start`` is
    the signature line and ``line_end`` the closing-brace line. The block must
    sit strictly below the signature (so below the opening brace) and at/above
    the closing brace.
    """
    if func_bounds is None:
        return 0 <= index <= n_lines
    start, end = func_bounds
    lo = start            # 0-based: first line of the body (after the signature)
    hi = end - 1          # 0-based index of the closing-brace line; insert before it
    return lo <= index <= hi


def shift_injection(file_lines: List[str], injection_id: int,
                    direction: str, db, code_index=None,
                    func_bounds: Optional[Tuple[int, int]] = None) -> dict:
    """Move a hook one line ``"up"`` or ``"down"`` and re-anchor it in the DB.

    Boundaries come from ``Logic_Code_Index`` (pass a built ``code_index`` or an
    explicit ``func_bounds``); a shift that would carry the block out of the
    target function's braces is refused. On success the new ``line_above_code`` /
    ``line_below_code`` anchors are written and ``offset_lines`` is nudged.

    Returns ``{"ok": bool, ...}``; on refusal ``ok`` is False with a ``reason``.
    """
    if direction not in ("up", "down"):
        return {"ok": False, "reason": f"Unknown direction: {direction}"}
    inj = db.get_injection(injection_id)
    if inj is None:
        return {"ok": False, "reason": f"No such injection: {injection_id}"}

    cur = resolve_injection(file_lines, inj["line_above_code"],
                            inj["line_below_code"])
    index = cur["index"]
    if index is None:
        return {"ok": False, "reason": "Anchor conflict — resolve the hook first."}

    if func_bounds is None and code_index is not None:
        func_bounds = function_bounds(code_index, inj["function_name"])

    new_index = index - 1 if direction == "up" else index + 1
    n = len(file_lines)
    if not _within_function(new_index, func_bounds, n):
        return {"ok": False,
                "reason": "Cannot move the block outside the function body."}

    new_above, new_below = anchor_context(file_lines, new_index)
    new_offset = int(inj.get("offset_lines") or 0) + (-1 if direction == "up" else 1)
    db.update_injection_anchors(injection_id, new_above, new_below,
                                offset_lines=new_offset)
    return {"ok": True, "index": new_index, "line_above_code": new_above,
            "line_below_code": new_below, "offset_lines": new_offset}


def in_function(lines: List[str], index: int, name: str) -> bool:
    """Whether the place is inside the function ``name``: the text before the
    brace that opens the code around it names it."""
    depth = 0
    for n in range(min(index, len(lines)) - 1, -1, -1):
        line = lines[n]
        for ch in reversed(clean_line(line)):
            if ch == "}":
                depth += 1
            elif ch == "{" and depth:
                depth -= 1
            elif ch == "{" and not line[:1].isspace():
                head = [clean_line(line)]
                for above in reversed(lines[max(0, n - 8):n]):
                    text = clean_line(above)
                    if text.endswith((";", "}")) or text.startswith("#"):
                        break
                    head.append(text)
                return re.search(rf"\b{re.escape(name)}\b", " ".join(head)) is not None
    return False


def lines_digest(lines: List[str]) -> str:
    """Of the code in the lines: blanks and comments don't count."""
    code = "\n".join(filter(None, (clean_line(line) for line in lines)))
    return hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()[:8]


def replace_start(lines: List[str]) -> str:
    """The code of the hook that switches ``lines`` off."""
    return f"{REPLACE_START}, {lines_digest(lines)} */"


def pairs(injections: List[dict]) -> List[Tuple[int, int]]:
    """Positions of the two halves of each replacement in one file's hooks."""
    ordered = sorted(range(len(injections)), key=lambda n: injections[n].get("id") or 0)
    return [(a, b) for a, b in zip(ordered, ordered[1:])
            if (injections[a].get("injected_code") or "").startswith(REPLACE_START)
            and (injections[b].get("injected_code") or "").startswith(REPLACE_END)]


def resolve_all(file_lines: List[str], injections: List[dict]) -> List[dict]:
    """:func:`resolve_injection` for all hooks of one file, which can rule each
    other out. ``reason`` says why a hook was turned into a conflict here:

    * ``unsure``: the place of a replacement isn't certain. Switching code off in
      another function would be worse than leaving it out.
    * ``pair``: the other half of the replacement has no place. '#if 0' alone
      would switch off the rest of the file.
    * ``changed``: this release has other code where the replaced lines were.
      Switching that off would hide the change.
    * ``inside``: the hook is in the middle of lines that are switched off.
    """
    found = [dict(resolve_injection(file_lines, i.get("line_above_code", ""),
                                    i.get("line_below_code", "")), reason="", order=1)
             for i in injections]
    for i, r in zip(injections, found):
        # Two functions can hold the same code, and only one be left in a release.
        if (r["index"] is not None and i.get("function_name")
                and not in_function(file_lines, r["index"], i["function_name"])):
            r["confidence"] = min(r["confidence"], CONFIDENCE_SINGLE)

    def conflict(n: int, reason: str) -> None:
        found[n].update(index=None, confidence=CONFIDENCE_NONE, anchor="none", reason=reason)

    in_pairs = pairs(injections)
    for a, b in in_pairs:
        found[a]["order"], found[b]["order"] = 2, 0
        start, end = found[a]["index"], found[b]["index"]
        if start is None or end is None or start >= end:
            reason = "pair"
        elif min(found[a]["confidence"], found[b]["confidence"]) < CONFIDENCE_EXACT:
            reason = "unsure"
        else:
            digest = _PAIR_DIGEST.search(injections[a]["injected_code"])
            changed = digest and digest[1] != lines_digest(file_lines[start:end])
            reason = "changed" if changed else ""
        if reason:
            conflict(a, reason)
            conflict(b, reason)
    placed = [(a, b) for a, b in in_pairs if found[a]["index"] is not None]
    meet = {n for a, b in placed for c, d in placed if a != c
            and found[a]["index"] < found[d]["index"] and found[c]["index"] < found[b]["index"]
            for n in (a, b, c, d)}
    for n in meet:
        conflict(n, "unsure")
    halves = {n for pair in in_pairs for n in pair}
    for a, b in in_pairs:
        if found[a]["index"] is None:
            continue
        for n, other in enumerate(found):
            if (n not in halves and other["index"] is not None
                    and found[a]["index"] < other["index"] < found[b]["index"]):
                conflict(n, "inside")
    return found


def apply_injections(file_text: str, injections: List[dict],
                     into: Optional[str] = None) -> Tuple[str, List[dict]]:
    """Splice every resolvable hook in ``injections`` into ``file_text``.

    Returns ``(new_text, results)`` where each result is ``{injection_id, index,
    confidence, applied, reason}``. Conflicts are skipped and reported. ``into``
    is the same text, line for line, with characters ``file_text`` lost.
    """
    lines = source_lines(file_text)
    resolved = resolve_all(lines, injections)
    if into is not None:
        lines = source_lines(into)
    # From the end, so earlier places stay right. At one place, a replacement's
    # end comes first and the start of one last: a hook there stays outside it.
    for n in sorted((n for n, r in enumerate(resolved) if r["index"] is not None), reverse=True,
                    key=lambda n: (resolved[n]["index"], resolved[n]["order"],
                                   injections[n].get("id") or 0, n)):
        at = resolved[n]["index"]
        lines[at:at] = source_lines(injections[n].get("injected_code") or "")
    mark = _BOM if (file_text if into is None else into).startswith(_BOM) else ""
    return mark + "\n".join(lines), [
        {"injection_id": i.get("id"), "index": r["index"], "confidence": r["confidence"],
         "applied": r["index"] is not None, "reason": r["reason"]}
        for i, r in zip(injections, resolved)]
