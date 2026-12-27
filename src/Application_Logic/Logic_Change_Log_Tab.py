"""
Change Log — diff engine and AI change-log generation (pure logic).

Phase 0 (pywebview migration): Qt-free. The Qt tab controller lives in
UI/tab_change_log.py and calls into these functions; after Phase 1 the
FastAPI `changelog` router does the same.
"""
import json
import logging

logger = logging.getLogger(__name__)

MAX_PROMPT_DIFF_LEN = 15000

GENERATE_BUTTON_LABEL = "Generate AI Change Log (requires AI Token)"


def parse_and_align_diff(diff_text: str):
    """Parses a unified diff string and aligns the old and new code side-by-side.

    Returns lists of tuples (line_content, line_type) for the old and new views.
    """
    if not diff_text or diff_text.strip().startswith("(diff omitted") or diff_text.strip().startswith("(diff truncated"):
        return [(diff_text, "header")], [(diff_text, "header")]

    lines = diff_text.splitlines()
    old_aligned = []
    new_aligned = []

    i = 0
    n = len(lines)

    deletes = []
    adds = []

    def flush_deletes_adds():
        m = max(len(deletes), len(adds))
        for idx in range(m):
            del_line = deletes[idx] if idx < len(deletes) else None
            add_line = adds[idx] if idx < len(adds) else None

            if del_line is not None and add_line is not None:
                old_aligned.append((del_line, "deleted"))
                new_aligned.append((add_line, "added"))
            elif del_line is not None:
                old_aligned.append((del_line, "deleted"))
                new_aligned.append(("", "empty"))
            elif add_line is not None:
                old_aligned.append(("", "empty"))
                new_aligned.append((add_line, "added"))
        deletes.clear()
        adds.clear()

    while i < n:
        line = lines[i]
        if line.startswith('---') or line.startswith('+++') or line.startswith('index '):
            flush_deletes_adds()
            old_aligned.append((line, "header"))
            new_aligned.append((line, "header"))
            i += 1
        elif line.startswith('@@'):
            flush_deletes_adds()
            old_aligned.append((line, "header"))
            new_aligned.append((line, "header"))
            i += 1
        elif line.startswith('-'):
            deletes.append(line[1:])
            i += 1
        elif line.startswith('+'):
            adds.append(line[1:])
            i += 1
        elif line.startswith(' '):
            flush_deletes_adds()
            old_aligned.append((line[1:], "unchanged"))
            new_aligned.append((line[1:], "unchanged"))
            i += 1
        else:
            flush_deletes_adds()
            old_aligned.append((line, "unchanged"))
            new_aligned.append((line, "unchanged"))
            i += 1

    flush_deletes_adds()
    return old_aligned, new_aligned


def run_release_diff(db_path, cur_rid, prev_rid, cipher=None):
    """Diff two releases' DB-stored source trees. Runs on a worker thread —
    opens its own (WAL-independent) connection. Returns (diff_hash, diffs).

    ``cipher`` is the session's per-block content cipher; it must be attached so
    the worker decrypts the release source it reads."""
    from Application_Logic.Logic_Database import ProjectDatabase
    from Application_Logic.Logic_Source_Store import DbReleaseSourceProvider
    from Application_Logic.Logic_AI_Context import diff_source_folders, compute_diff_hash
    wdb = ProjectDatabase()
    try:
        wdb.open(db_path, create_schema=False, apply_journal=False)
        wdb.set_block_cipher(cipher)
        cur_p = DbReleaseSourceProvider(wdb, cur_rid)
        prev_p = DbReleaseSourceProvider(wdb, prev_rid)
        diff_hash = compute_diff_hash(cur_p, prev_p)
        diffs = diff_source_folders(cur_p, prev_p)
        return diff_hash, diffs
    finally:
        try:
            wdb.close()
        except Exception:
            pass


META_CHANGE_LOGS = "ai_change_logs"      # {model id: {diff_hash, text, model, at}}

CHANGE_LOG_RULES = """You are a senior embedded software engineer writing the change log of a release for reviewers who work to ASPICE and ISO 26262.

- Describe what changed in behaviour, not line by line: functions added, removed or changed, conditions, limits, timing, data, and interfaces between modules.
- Name functions, variables and values exactly as the code has them. Never invent any, and never guess a reason the code doesn't show.
- Look up what you need to judge an effect, such as who calls a changed function. Say so when an effect can't be told from the code.

Answer in Markdown with these sections, leaving out an empty one:
## Summary (2 to 4 sentences)
## Changes (grouped by module, one bullet per change)
## Interfaces (changed signatures, shared variables and ports)
## Worth testing (what a reviewer should check, and why)"""


def _counts(diff: str):
    lines = [l for l in diff.splitlines() if not l.startswith(("+++", "---"))]
    return (sum(l.startswith("+") for l in lines), sum(l.startswith("-") for l in lines))


def build_changelog_prompt(diffs, active_model_name, max_diff_len=MAX_PROMPT_DIFF_LEN,
                           can_look_up=False, release=""):
    """The request for a change log. Every changed file is listed with its size;
    the diffs follow as far as they fit, the small ones first, because a big
    generated file would otherwise use up the room of all the others."""
    listed = []
    shown = {}
    left = max_diff_len
    for d in sorted(diffs, key=lambda d: len(d["unified_diff"] or "")):
        text = d["unified_diff"] or ""
        if len(text) <= left:
            shown[d["file_path"]] = text
            left -= len(text)
    for d in diffs:
        plus, minus = _counts(d["unified_diff"] or "")
        listed.append(f"- {d['file_path']} ({d['status']}, +{plus} -{minus})"
                      + ("" if d["file_path"] in shown else " — diff not included below"))
    missing = len(diffs) - len(shown)
    parts = [f"Write the change log for the architecture model '{active_model_name}'"
             + (f", release '{release}'." if release else "."),
             f"# CHANGED FILES ({len(diffs)})\n" + "\n".join(listed)]
    if missing:
        parts.append(f"{missing} file(s) are too large to include. " + (
            "Read them with get_diff before you write about them." if can_look_up else
            "Say in the summary that their content wasn't reviewed."))
    parts.append("# DIFFS\n" + "\n".join(f"--- {p} ---\n{shown[p]}"
                                        for p in (d["file_path"] for d in diffs) if p in shown))
    return "\n\n".join(parts)


def read_change_log(db, model_id, diff_hash) -> dict:
    """The AI change log of a model's current diff: ``{text, model, at}`` or {}.
    One that was written about another diff isn't shown."""
    try:
        entry = json.loads(db.get_meta(META_CHANGE_LOGS) or "{}").get(str(model_id)) or {}
    except ValueError:
        return {}
    return entry if entry.get("diff_hash") == diff_hash else {}


def save_change_log(db, model_id, diff_hash, text, model, at) -> None:
    try:
        logs = json.loads(db.get_meta(META_CHANGE_LOGS) or "{}")
    except ValueError:
        logs = {}
    logs[str(model_id)] = {"diff_hash": diff_hash, "text": text, "model": model, "at": at}
    db.set_meta(META_CHANGE_LOGS, json.dumps(logs))
