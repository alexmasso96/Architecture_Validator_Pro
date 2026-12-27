"""
Test Builds (#15)
=================
A Test Build is a test project attached to one release, built for testing on a
real ECU. Saving its binaries per release is its only link to that release: it
never touches the release's symbols, Code Map, call graph or test results, and
it's never compared with Main. It's judged only on whether its build succeeded,
because the code in it may deliberately hang or violate the MPU.

This module holds the logic with no app state: the clean-release lock, hooked
file rendering, artifact capture, pre-flight checks, the source snapshot that
keeps one build's hooks out of the next, and the sequential run itself.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import Logic_Code_Injection as injection
from . import Logic_Project_Files as project_files
from .Logic_Binary_Store import BinaryStore, StoreError
from .Logic_Source_Store import release_source_provider

logger = logging.getLogger(__name__)

ROLE_SYMBOLS = "Symbols"
ROLE_FLASH = "Flash"
ROLE_SOURCE = "Source"
ROLE_OBJECTS = "Objects"
ROLES = (ROLE_SYMBOLS, ROLE_FLASH, ROLE_SOURCE, ROLE_OBJECTS)

# Source files are kept apart from build output in a capture's relative paths.
SOURCE_PREFIX = "source/"

CAPTURE_NONE = "none"
CAPTURE_COMPLETE = "complete"
CAPTURE_INCOMPLETE = "incomplete"

ITEM_PENDING = "pending"
ITEM_RUNNING = "running"
ITEM_PASSED = "passed"
ITEM_FAILED = "failed"
ITEM_INCOMPLETE = "incomplete"
ITEM_SKIPPED = "skipped"
ITEM_CANCELLED = "cancelled"

RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_CANCELLED = "cancelled"

SOURCE_JOURNAL = "source_journal.json"
# A run needs room for this many times the last build's size before it starts.
SPACE_MARGIN = 1.2

_STOP_POLL_SECONDS = 0.5
_KILL_WAIT_SECONDS = 10


# ----------------------------------------------------------------------
# Clean-release lock
# ----------------------------------------------------------------------
def clean_lock_status(db, release_id: int, release_name: str = "") -> dict:
    """Whether the release's clean source and .o files are imported.

    Architecture testing needs them from clean software, so they must exist
    before injected code does. Missing data is reported and the caller decides:
    the user can continue anyway, and importing later is never blocked.
    """
    missing = []
    if not db.has_release_source(release_id):
        missing.append("source")
    if not db.has_release_objects(release_id):
        missing.append(".o files")
    label = release_name or f"release {release_id}"
    message = ""
    if missing:
        message = (f"No {' or '.join(missing)} imported for {label}. "
                   "Import them before changing the code.")
    return {"ok": not missing, "missing": missing, "message": message,
            "release_id": release_id, "release_name": release_name}


# ----------------------------------------------------------------------
# Hooked source
# ----------------------------------------------------------------------
def render_hooked_files(db, provider, test_project_id: int,
                        mode: str = "modified", source_dir: str = "") -> tuple:
    """Returns ``({rel_path: text}, conflicts)`` for a test project on the
    release ``provider`` reads from. The release doesn't need to be active.

    An imported file that isn't UTF-8 lost its special characters. They're taken
    from the file in ``source_dir``; when that one is different, the file is
    listed as a conflict of the kind ``encoding``."""
    by_file: dict = {}
    for inj in db.list_injections(test_project_id):
        by_file.setdefault(inj["src_file_path"], []).append(inj)

    files: dict = {}
    conflicts: list = []

    def emit(rel_path: str) -> None:
        text = provider.read_file(rel_path) if provider is not None else None
        if text is None:
            conflicts.extend({"src_file_path": rel_path, "injection_id": h["id"]}
                             for h in by_file.get(rel_path, ()))
            return
        hooks = by_file.get(rel_path)
        exact = None
        if "\ufffd" in text:
            exact = project_files.exact_text(source_dir, rel_path, text)
            if exact is None:
                conflicts.append({"src_file_path": rel_path, "injection_id": None,
                                  "kind": "encoding"})
        if hooks:
            text, results = injection.apply_injections(text, hooks, exact)
            conflicts.extend(
                {"src_file_path": rel_path, "injection_id": r["injection_id"],
                 **({"reason": r["reason"]} if r["reason"] else {})}
                for r in results if not r["applied"])
        elif exact is not None:
            text = exact
        files[rel_path] = text

    if mode == "modified":
        for rel_path in by_file:
            emit(rel_path)
    else:
        for sf in provider.list_files():
            emit(sf.rel_path)

    for f in db.list_test_project_files(test_project_id):
        text = db.read_test_project_file(test_project_id, f["rel_path"])
        if text is not None:
            files[f["rel_path"]] = text
            conflicts = [c for c in conflicts if c.get("kind") != "encoding"
                         or c["src_file_path"] != f["rel_path"]]
            # The helper replaces the whole file, so that file's hooks are lost.
            conflicts.extend({"src_file_path": f["rel_path"], "injection_id": h["id"]}
                             for h in by_file.get(f["rel_path"], ()))
    return files, conflicts


def changed_originals(db, test_project_id: int, source_dir: str) -> list:
    """The test project's changed files whose original in ``source_dir`` is no
    longer the one they were made from. The build still replaces it; the user
    is told, the same way as for a hook that no longer fits."""
    return [{"src_file_path": f["rel_path"], "injection_id": None, "kind": "changed_file"}
            for f in db.list_test_project_files(test_project_id)
            if project_files.original_changed(source_dir, f["rel_path"], f["base_hash"])]


def write_source_file(out_dir: str, rel_path: str, text: str, source_dir: str = "") -> str:
    """Writes the text in the encoding of the file it stands for, which is the
    one in ``source_dir``."""
    target = os.path.join(out_dir, rel_path.replace("/", os.sep))
    try:
        original = project_files.read_bytes(source_dir, rel_path) if source_dir else None
    except project_files.ProjectFileError:
        original = None
    os.makedirs(os.path.dirname(target) or out_dir, exist_ok=True)
    with open(target, "wb") as f:
        f.write(project_files.encode_like(text, original))
    return target


class SourceSnapshot:
    """Keeps the originals of the files a build's hooks overwrite, on local disk.

    The journal is written before the source folder changes, so a process that
    stops mid-build can still put the folder back on the next start.
    """

    def __init__(self, work_dir: str) -> None:
        self.work_dir = work_dir
        self.journal_path = os.path.join(work_dir, SOURCE_JOURNAL)
        self.originals_dir = os.path.join(work_dir, "originals")

    @property
    def pending(self) -> bool:
        return os.path.exists(self.journal_path)

    def apply(self, source_dir: str, files: dict) -> None:
        """Saves the originals, then writes ``files`` into ``source_dir``."""
        self.restore()
        os.makedirs(self.originals_dir, exist_ok=True)
        entries = []
        for number, rel_path in enumerate(sorted(files)):
            target = os.path.join(source_dir, rel_path.replace("/", os.sep))
            saved = None
            if os.path.exists(target):
                saved = str(number)
                shutil.copyfile(target, os.path.join(self.originals_dir, saved))
            entries.append({"rel_path": rel_path, "saved": saved,
                            "new_dirs": _missing_parents(source_dir, rel_path)})
        temp = f"{self.journal_path}.tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump({"source_dir": source_dir, "entries": entries}, f)
        os.replace(temp, self.journal_path)
        for rel_path, text in files.items():
            write_source_file(source_dir, rel_path, text, source_dir)

    def restore(self) -> None:
        """Puts the source folder back. Safe to repeat after being interrupted."""
        if not self.pending:
            return
        with open(self.journal_path, encoding="utf-8") as f:
            journal = json.load(f)
        source_dir = journal["source_dir"]
        for entry in journal["entries"]:
            target = os.path.join(source_dir, entry["rel_path"].replace("/", os.sep))
            if entry["saved"] is not None:
                # A fresh modified time, so the next build recompiles this file.
                shutil.copyfile(os.path.join(self.originals_dir, entry["saved"]), target)
            elif os.path.exists(target):
                os.remove(target)
        for entry in journal["entries"]:
            for folder in sorted(entry["new_dirs"], key=len, reverse=True):
                try:
                    os.rmdir(os.path.join(source_dir, folder))
                except OSError:
                    pass
        os.remove(self.journal_path)
        shutil.rmtree(self.originals_dir, ignore_errors=True)


def _missing_parents(root: str, rel_path: str) -> list:
    """The parent folders of ``rel_path`` that don't exist yet under ``root``."""
    missing = []
    parent = os.path.dirname(rel_path.replace("/", os.sep))
    while parent:
        if not os.path.isdir(os.path.join(root, parent)):
            missing.append(parent)
        parent = os.path.dirname(parent)
    return missing


# ----------------------------------------------------------------------
# Tracked artifacts and capture
# ----------------------------------------------------------------------
def _split_patterns(patterns: str) -> list:
    return [p.strip().replace("\\", "/") for p in re.split(r"[;,\n]", patterns or "")
            if p.strip()]


def _pattern_regex(pattern: str):
    parts, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        else:
            j = i
            while j < len(pattern) and not pattern.startswith("**", j):
                j += 1
            # fnmatch's '*' crosses '/', which is only right for '**'.
            parts.append(fnmatch.translate(pattern[i:j])[4:-3].replace(".*", "[^/]*"))
            i = j
    return re.compile("".join(parts) + r"\Z", re.IGNORECASE)


def matches_patterns(rel_path: str, include: str, exclude: str) -> bool:
    """Whether a path relative to a tracked folder passes its patterns. A name
    without a '/' matches at any depth, so ``*.hex`` finds nested files too."""
    def hit(pattern: str) -> bool:
        regex = _pattern_regex(pattern if "/" in pattern else f"**/{pattern}")
        return regex.match(rel_path) is not None
    includes = _split_patterns(include)
    if includes and not any(hit(p) for p in includes):
        return False
    return not any(hit(p) for p in _split_patterns(exclude))


def _rel_under(path: str, root: str) -> str:
    try:
        rel = os.path.relpath(path, root) if root else os.path.basename(path)
    except ValueError:
        # Windows: the path is on another drive than the root.
        rel = os.path.basename(path)
    if rel.startswith(".."):
        rel = os.path.basename(path)
    return rel.replace(os.sep, "/")


def _is_under(path: str, root: str) -> bool:
    if not root:
        return False
    try:
        return not os.path.relpath(path, root).startswith("..")
    except ValueError:
        return False


def needs_root(artifact: dict) -> bool:
    """Whether a tracked entry is stored relative to its folder (the build output
    folder, or the source folder for Source files) rather than by its full path."""
    return not os.path.isabs(artifact.get("path") or "")


def expand_artifacts(artifacts: list, output_dir: str, source_dir: str = "") -> tuple:
    """Resolves a tracked list to files on disk.

    Returns ``(files, missing)``: ``files`` holds dicts with ``path``, ``rel_path``
    and ``role``, and ``missing`` the tracked entries that found nothing.
    """
    files, missing = [], []
    seen = set()

    def add(path: str, rel_path: str, role: str) -> None:
        if role == ROLE_SOURCE:
            rel_path = SOURCE_PREFIX + rel_path
        if rel_path not in seen:
            seen.add(rel_path)
            files.append({"path": path, "rel_path": rel_path, "role": role})

    for artifact in artifacts:
        role = artifact.get("role", ROLE_FLASH)
        root = source_dir if role == ROLE_SOURCE else output_dir
        path = os.path.join(root, artifact["path"]) if root else artifact["path"]
        found = False
        if artifact.get("is_folder"):
            # A folder outside the root (tracked by its full path) keeps its own
            # name and layout, so two files of the same name don't collide.
            under = _is_under(path, root)
            top = os.path.basename(os.path.normpath(path))
            for folder, _dirs, names in os.walk(path):
                for name in names:
                    full = os.path.join(folder, name)
                    within = _rel_under(full, path)
                    if matches_patterns(within, artifact.get("include_patterns", ""),
                                        artifact.get("exclude_patterns", "")):
                        add(full, _rel_under(full, root) if under else f"{top}/{within}",
                            role)
                        found = True
        elif os.path.isfile(path):
            add(path, _rel_under(path, root), role)
            found = True
        if not found:
            missing.append(artifact["path"])
    return files, missing


def source_artifacts_for(db, build: dict) -> list:
    """The default Source role: the files the hooks modify, plus helper files."""
    if not build.get("test_project_id"):
        return []
    tpid = build["test_project_id"]
    paths = {h["src_file_path"] for h in db.list_injections(tpid)}
    paths |= {f["rel_path"] for f in db.list_test_project_files(tpid)}
    return [{"path": p, "role": ROLE_SOURCE} for p in sorted(paths)]


def capture_build(db, store: BinaryStore, build: dict, captured_at: str,
                  output_dir: Optional[str] = None) -> dict:
    """Saves a build's tracked files and writes its manifest.

    Anything missing marks the capture Incomplete, rather than quietly saving a
    partial set. Objects are kept for Main only, so a late .o import can use
    clean output.
    """
    build = effective_build(db, build)
    artifacts = [a for a in db.tracked_artifacts_for_build(build["id"])
                 if build["is_main"] or a.get("role") != ROLE_OBJECTS]
    if not any(a.get("role") == ROLE_SOURCE for a in artifacts):
        artifacts = artifacts + source_artifacts_for(db, build)
    files, missing = expand_artifacts(
        artifacts, output_dir or build["output_dir"], build["source_dir"])
    entries = []
    for f in files:
        saved = store.put_file(f["path"])
        entries.append({"rel_path": f["rel_path"], "role": f["role"], **saved})
    status = CAPTURE_INCOMPLETE if missing or not entries else CAPTURE_COMPLETE
    db.replace_build_manifest(build["id"], entries, status, captured_at)
    return {"status": status, "files": len(entries), "missing": missing,
            "size": sum(e["size"] for e in entries)}


# ----------------------------------------------------------------------
# Pre-flight
# ----------------------------------------------------------------------
def plan_run(db, build_ids: list, release_names: Optional[dict] = None,
             main_releases=()) -> list:
    """Orders a run: each release's Main when it was asked for, then its test builds.

    Main is built only for the releases in ``main_releases`` (or when its own row
    is in ``build_ids``): a run of test builds doesn't need a new clean build, and
    Main takes as long to build as any other. A new Main row takes its build
    settings from the release's first test build.
    """
    builds = [b for b in (db.get_test_build(i) for i in build_ids) if b is not None]
    releases: dict = {}
    for b in builds:
        releases.setdefault(b["release_id"], []).append(b)
    for release_id in main_releases or ():
        releases.setdefault(int(release_id), [])
    wanted_mains = {int(r) for r in (main_releases or ())}
    items = []
    for release_id, members in releases.items():
        tests = [b for b in members if not b["is_main"]]
        if release_id in wanted_mains or any(b["is_main"] for b in members):
            main = db.get_main_build(release_id)
            items.append({"test_build_id": main["id"] if main else None,
                          "build_name": "Main", "release_id": release_id,
                          "is_main": True,
                          "template": tests[0] if tests else None})
        items.extend({"test_build_id": b["id"], "build_name": b["name"],
                      "release_id": release_id, "is_main": False} for b in tests)
    return items


def main_seed(db, template: Optional[dict]) -> dict:
    """What Main stores from the test build it's planned with: only the settings
    the project doesn't set. Main otherwise follows the project's settings, not
    one test build's own choices."""
    if not template:
        return {}
    project = project_build_settings(db)
    return {k: template[k] for k in BUILD_SETTINGS
            if k != "terminal" and not project[k].strip()
            and str(template.get(k) or "").strip()}


def ensure_main_build(db, release_id: int, template: Optional[dict]) -> dict:
    """The release's Main row. Settings the project doesn't set come from ``template``."""
    settings = main_seed(db, template)
    main = db.get_main_build(release_id)
    if main is None:
        db.create_test_build(release_id, "Main", is_main=True, **settings)
    else:
        empty = {k: v for k, v in settings.items() if not main.get(k)}
        if empty:
            db.update_test_build(main["id"], **empty)
    return db.get_main_build(release_id)


def preflight(db, store: BinaryStore, build_ids: list, overridden_releases: tuple = (),
              release_names: Optional[dict] = None, main_releases=()) -> dict:
    """Checks everything that can be known before a run starts.

    Returns ``problems`` per build name and release, ``warnings`` that don't stop
    a build, and the planned items. The user can drop the builds with problems
    and start the rest.
    """
    names = release_names or {}
    items = plan_run(db, build_ids, main_releases=main_releases)
    problems, warnings = [], []
    reachable = store.is_reachable()
    needed = 0
    locks = {}
    project = project_build_settings(db)

    def problem(item: dict, text: str) -> None:
        problems.append({"test_build_id": item["test_build_id"],
                         "build_name": item["build_name"],
                         "release_id": item["release_id"], "problem": text})

    for item in items:
        release_id = item["release_id"]
        if release_id not in locks:
            locks[release_id] = clean_lock_status(db, release_id, names.get(release_id, ""))
        lock = locks[release_id]
        build = db.get_test_build(item["test_build_id"]) if item["test_build_id"] else None
        if build is None:
            # Main isn't recorded yet: it'll follow the project's settings.
            build = {"is_main": True, "test_project_id": None,
                     **{k: "" for k in BUILD_SETTINGS}, **main_seed(db, item.get("template"))}
        build = effective_build(db, build, project)
        if not lock["ok"] and release_id not in overridden_releases:
            problem(item, lock["message"])
        if not build["build_command"].strip():
            problem(item, "No build command is set. Set it in Preferences → Paths.")
        if not build["build_cwd"].strip():
            problem(item, "No build folder is set. Set it in Preferences → Paths.")
        elif build["terminal"] != "wsl" and not os.path.isdir(build["build_cwd"]):
            problem(item, f"The build folder can't be found: {build['build_cwd']}")
        if not (item["is_main"] or build["source_dir"].strip()):
            problem(item, "No source folder is set. Set it in Preferences → Paths.")
        if not item["is_main"] and not any(
                i["is_main"] and i["release_id"] == release_id for i in items):
            main = db.get_main_build(release_id)
            if (main is None or main["capture_status"] != CAPTURE_COMPLETE) and not any(
                    w.get("no_main") == release_id for w in warnings):
                warnings.append({"build_name": "Main", "no_main": release_id,
                                 "warning": "There's no complete clean capture of "
                                            f"{names.get(release_id) or 'this release'} "
                                            "to switch back to. Tick Main to build it "
                                            "too, or use Capture from folder."})
        if not build["clean_command"].strip():
            warnings.append({"build_name": item["build_name"],
                             "warning": "No clean command is set, so stale objects "
                                        "can end up in this build."})
        scope_id = build.get("id")
        tracked = (db.tracked_artifacts_for_build(scope_id) if scope_id
                   else db.list_tracked_artifacts(None))
        if not tracked:
            problem(item, "No tracked artifacts are defined.")
        # Only the tracked files are saved, so the build output folder is needed
        # only to find tracked files kept relative to it. Files tracked by their
        # full path are found without it.
        for role_root, label in ((False, "build output folder"), (True, "source folder")):
            folder = build["source_dir"] if role_root else build["output_dir"]
            # A test build without a source folder is already reported above.
            if folder.strip() or (role_root and not item["is_main"]):
                continue
            relative = [a["path"] for a in tracked
                        if (a.get("role") == ROLE_SOURCE) == role_root and needs_root(a)
                        and (item["is_main"] or a.get("role") != ROLE_OBJECTS)]
            if relative:
                shown = ", ".join(relative[:3]) + (", …" if len(relative) > 3 else "")
                problem(item, f"These tracked files are kept relative to the {label}, "
                              f"which isn't set: {shown}. Set it in Preferences → Paths, "
                              "or track them by their full path.")
        if not item["is_main"]:
            provider = release_source_provider(db, release_id)
            hooks = db.list_injections(build["test_project_id"]) if build.get(
                "test_project_id") else []
            if hooks and provider is None:
                problem(item, "Hooks can't be applied without the release's source.")
            elif hooks:
                _, conflicts = render_hooked_files(db, provider, build["test_project_id"],
                                                   source_dir=build["source_dir"])
                lost = [c for c in conflicts if c.get("kind") == "encoding"]
                conflicts = [c for c in conflicts if c.get("kind") != "encoding"]
                if conflicts:
                    changed = sum(c.get("reason") == "changed" for c in conflicts) // 2
                    problem(item, f"{len(conflicts)} hook(s) don't resolve on this release."
                            + (f" {changed} of them replace lines that this release changed: "
                               "delete those, or import the integrated sources again."
                               if changed else ""))
                if lost:
                    listed = ", ".join(c["src_file_path"] for c in lost[:5])
                    warnings.append({"build_name": item["build_name"],
                                     "warning": "These files hold special characters that aren't "
                                                f"UTF-8, and they'd be lost: {listed}. The files in "
                                                "the source folder aren't the ones imported into "
                                                "the release. Import its source again."})
            stale = changed_originals(db, build["test_project_id"], build["source_dir"]) \
                if build.get("test_project_id") else []
            if stale:
                listed = ", ".join(c["src_file_path"] for c in stale)
                warnings.append({"build_name": item["build_name"],
                                 "warning": "The original changed since these files were "
                                            f"changed for the test project: {listed}. The "
                                            "build replaces it with the test project's copy."})
        if scope_id:
            needed += db.get_build_manifest_size(scope_id)

    if not reachable:
        problems.append({"test_build_id": None, "build_name": "", "release_id": None,
                         "problem": "The binary store can't be reached."})
    else:
        free = store.free_bytes()
        if free is not None and free < needed * SPACE_MARGIN:
            problems.append({"test_build_id": None, "build_name": "", "release_id": None,
                             "problem": "The binary store doesn't have enough free "
                                        "space, based on the last build size."})
    return {"items": [{k: v for k, v in it.items() if k != "template"} for it in items],
            "problems": problems, "warnings": warnings,
            "locks": list(locks.values())}


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
def default_terminal() -> str:
    return "cmd" if sys.platform == "win32" else "bash"


def build_folder(path: str) -> str:
    """Where a build runs. A make script's path means the folder it's in, the
    place a user would open a terminal to run it."""
    return os.path.dirname(path) if os.path.isfile(path) else path


def stored_build_folder(db) -> str:
    """The project's build folder. Older projects hold a make script's path in
    ``inject_make_script`` instead."""
    path = db.get_meta("inject_build_cwd", "") or ""
    if not path:
        path = os.path.dirname(db.get_meta("inject_make_script", "") or "")
    return build_folder(path)


BUILD_SETTINGS = ("build_command", "build_cwd", "clean_command", "terminal", "wsl_distro",
                  "source_dir", "output_dir")


def project_build_settings(db) -> dict:
    """The project's build settings (Preferences → Paths), in a build's field names.

    Every build uses them for each setting it leaves empty, so changing them in
    Preferences changes every build that doesn't set its own.
    """
    return {
        "build_command": db.get_meta("inject_build_command", "") or "",
        "build_cwd": stored_build_folder(db),
        "clean_command": db.get_meta("inject_clean_command", "") or "",
        "terminal": db.get_meta("inject_terminal", "") or default_terminal(),
        "wsl_distro": db.get_meta("inject_wsl_distro", "") or "",
        "source_dir": db.get_meta("inject_source_path", "") or "",
        "output_dir": db.get_meta("inject_output_path", "") or "",
    }


def effective_build(db, build: dict, project: Optional[dict] = None) -> dict:
    """``build`` with each empty setting taken from the project's settings."""
    project = project_build_settings(db) if project is None else project
    out = dict(build)
    for key in BUILD_SETTINGS:
        if not str(build.get(key) or "").strip():
            out[key] = project[key]
    out["build_cwd"] = build_folder(out["build_cwd"]) if out["build_cwd"] else ""
    return out


SHARED_SETTINGS_FLAG = "test_builds_use_project_settings"


def adopt_project_settings(db) -> int:
    """Once per project: empties each build setting that only repeats the project's.

    Builds made before builds followed the project's settings hold a copy of
    them, which would stop them following later changes. A ``bash`` terminal on
    a build with nothing else set is the column's default, not a choice.
    Returns how many builds changed.
    """
    if db.get_meta(SHARED_SETTINGS_FLAG, "") == "1":
        return 0
    project = project_build_settings(db)
    changed = 0
    for build in db.list_test_builds():
        cleared = {}
        for key in BUILD_SETTINGS:
            own = str(build.get(key) or "").strip()
            if own and (own == project[key].strip()
                        or (key == "build_cwd" and build_folder(own) == project[key])):
                cleared[key] = ""
        rest = {k: build.get(k) for k in BUILD_SETTINGS
                if k != "terminal" and k not in cleared}
        if build.get("terminal") == "bash" and not any(
                str(v or "").strip() for v in rest.values()):
            cleared["terminal"] = ""
        if cleared:
            db.update_test_build(build["id"], **cleared)
            changed += 1
    db.set_meta(SHARED_SETTINGS_FLAG, "1")
    return changed


def build_argv(terminal: str, command: str, cwd: str, distro: str) -> list:
    """Construct the platform/terminal-appropriate argv for ``command``."""
    if terminal == "cmd":
        return ["cmd.exe", "/c", command]
    if terminal == "powershell":
        return ["powershell.exe", "-NoProfile", "-Command", command]
    if terminal == "wsl":
        inner = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
        argv = ["wsl.exe"]
        if distro:
            argv += ["-d", distro]
        argv += ["--", "sh", "-c", inner]
        return argv
    # bash (default)
    return ["bash", "-lc", command]


def terminal_window_argv(terminal: str, cwd: str, distro: str) -> list:
    """Opens an empty terminal window for the user to type in, unlike
    :func:`build_argv`, which runs one command and captures its output."""
    if sys.platform == "darwin":
        return ["open", "-a", "Terminal", cwd]
    if sys.platform != "win32":
        return ["x-terminal-emulator"]
    if terminal == "powershell":
        return ["powershell.exe", "-NoExit"]
    if terminal == "bash":
        return ["bash.exe"]
    if terminal == "wsl":
        return ["wsl.exe", *(["-d", distro] if distro else []), "--cd", cwd]
    return ["cmd.exe"]


def popen_args(argv: list):
    """What to hand ``Popen``. cmd.exe reads its command line itself, so a command
    with quotes in it must reach it as written: list quoting would turn them into
    ``\\"``, which cmd.exe doesn't understand."""
    if sys.platform == "win32" and argv[0] == "cmd.exe":
        return f'cmd.exe /s /c "{argv[2]}"'
    return argv


def no_console_kwargs() -> dict:
    """Popen arguments that keep a command from opening a console window.

    The desktop app has no console of its own, so on Windows every console
    program it starts (cmd.exe, powershell.exe, wsl.exe, taskkill) would open an
    empty black window next to the app. The output is read through pipes, so the
    window is never needed. Does nothing on other platforms."""
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _terminate_tree(proc: subprocess.Popen) -> None:
    """Stops a build and the compiler processes under its shell."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, check=False, **no_console_kwargs())
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass


def run_command(argv: list, cwd: Optional[str], terminal: str,
                on_line: Callable[[str], None], stop: threading.Event) -> int:
    """Runs a command to the end or until ``stop`` is set, returning its exit code."""
    popen_cwd = None if (terminal == "wsl" or not cwd) else cwd
    kwargs = no_console_kwargs() if sys.platform == "win32" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(
            popen_args(argv), cwd=popen_cwd, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, **kwargs)
    except (OSError, ValueError) as e:
        on_line(f"Failed to launch: {e}")
        return -1

    finished = threading.Event()

    def watch() -> None:
        while not finished.wait(_STOP_POLL_SECONDS):
            if stop.is_set():
                _terminate_tree(proc)
                return

    threading.Thread(target=watch, name="build-stop", daemon=True).start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            on_line(line.rstrip("\n"))
        return proc.wait()
    finally:
        finished.set()


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------
@dataclass
class RunContext:
    db: object
    store: BinaryStore
    work_dir: str
    now: Callable[[], str]
    on_line: Callable[[dict, str], None] = lambda _item, _line: None
    progress: Callable[..., None] = lambda *_a, **_k: None
    cancel: threading.Event = field(default_factory=threading.Event)
    # True once the session has lost the edit lock: nothing more may be written.
    lock_lost: Callable[[], bool] = lambda: False
    command_runner: Callable = run_command


def start_run(db, username: str, items: list) -> int:
    """Records a planned run, creating any Main rows it needs."""
    rows = []
    for item in items:
        build_id = item["test_build_id"]
        if item["is_main"]:
            build_id = ensure_main_build(db, item["release_id"], item.get("template"))["id"]
        rows.append({"test_build_id": build_id, "build_name": item["build_name"],
                     "release_id": item["release_id"]})
    return db.create_build_run(username, rows)


def _run_step(ctx: RunContext, item: dict, build: dict, command: str,
              log: list) -> int:
    def on_line(line: str) -> None:
        log.append(line)
        ctx.on_line(item, line)
    argv = build_argv(build["terminal"], command, build["build_cwd"], build["wsl_distro"])
    return ctx.command_runner(argv, build["build_cwd"], build["terminal"], on_line, ctx.cancel)


def _build_one(ctx: RunContext, item: dict, snapshot: SourceSnapshot) -> None:
    db = ctx.db
    build = db.get_test_build(item["test_build_id"])
    if build is None:
        db.update_build_run_item(item["id"], status=ITEM_SKIPPED,
                                 message="This build was deleted.", ended_at=ctx.now())
        return
    build = effective_build(db, build)
    # A failed Main doesn't stop the release's test builds: each is judged on
    # its own build, and Main can be built again on its own.

    db.update_build_run_item(item["id"], status=ITEM_RUNNING, started_at=ctx.now())
    conflicts: list = []
    log: list = []

    def finish(status: str, message: str = "", returncode=None) -> None:
        db.update_build_run_item(
            item["id"], status=status, message=message, returncode=returncode,
            conflicts=json.dumps(conflicts), log="\n".join(log).encode("utf-8"),
            ended_at=ctx.now())

    if not build["is_main"] and build["test_project_id"]:
        provider = release_source_provider(db, build["release_id"])
        hooks = db.list_injections(build["test_project_id"])
        if hooks and provider is None:
            finish(ITEM_SKIPPED, "The release's source isn't imported, so its hooks "
                                 "can't be applied.")
            return
        files, conflicts = render_hooked_files(db, provider, build["test_project_id"],
                                               source_dir=build["source_dir"])
        # Before the files are written: afterwards the folder holds the copies.
        conflicts += changed_originals(db, build["test_project_id"], build["source_dir"])
        snapshot.apply(build["source_dir"], files)

    returncode = 0
    def announce(command: str) -> None:
        # In the live console too, so it shows which command each build runs.
        line = f"$ {command}   (in {build['build_cwd'] or 'the app folder'})"
        log.append(line)
        ctx.on_line(item, line)

    if build["clean_command"].strip():
        announce(build["clean_command"])
        returncode = _run_step(ctx, item, build, build["clean_command"], log)
    if returncode == 0 and not ctx.cancel.is_set():
        announce(build["build_command"])
        returncode = _run_step(ctx, item, build, build["build_command"], log)

    if ctx.cancel.is_set():
        finish(ITEM_CANCELLED, "Cancelled.", returncode)
    elif returncode != 0:
        finish(ITEM_FAILED, f"The build ended with exit code {returncode}.", returncode)
    elif ctx.lock_lost():
        # Another session owns the project now. The item stays open for a resume.
        return
    else:
        try:
            result = capture_build(db, ctx.store, build, ctx.now())
        except (StoreError, OSError) as e:
            finish(ITEM_INCOMPLETE, f"The binaries couldn't be saved: {e}", returncode)
            return
        if result["status"] == CAPTURE_COMPLETE:
            count = result["files"]
            finish(ITEM_PASSED, f"Saved {count} file{'' if count == 1 else 's'}.", returncode)
        else:
            listed = ", ".join(result["missing"]) or "no tracked files were found"
            finish(ITEM_INCOMPLETE, f"Missing: {listed}", returncode)


def execute_run(ctx: RunContext, run_id: int) -> dict:
    """Runs a recorded run's open items in order. Also used to resume one.

    A failed build doesn't stop the series. The source folder is put back before
    the first build, after each build, and however the run ends.
    """
    db = ctx.db
    os.makedirs(ctx.work_dir, exist_ok=True)
    snapshot = SourceSnapshot(ctx.work_dir)
    snapshot.restore()

    run = db.get_build_run(run_id)
    for item in run["items"]:
        if item["status"] == ITEM_RUNNING:
            db.update_build_run_item(item["id"], status=ITEM_PENDING)
    items = [i for i in db.get_build_run(run_id)["items"] if i["status"] == ITEM_PENDING]
    total = len(items) or 1
    for done, item in enumerate(items):
        if ctx.lock_lost():
            snapshot.restore()
            return {"run_id": run_id, "stopped": "lock_lost"}
        if ctx.cancel.is_set():
            db.update_build_run_item(item["id"], status=ITEM_CANCELLED,
                                     message="Cancelled.", ended_at=ctx.now())
            continue
        ctx.progress(f"Building {item['build_name']} ({done + 1} of {len(items)})",
                     100.0 * done / total)
        try:
            _build_one(ctx, item, snapshot)
        finally:
            snapshot.restore()
    if ctx.lock_lost():
        return {"run_id": run_id, "stopped": "lock_lost"}
    db.finish_build_run(run_id, RUN_CANCELLED if ctx.cancel.is_set() else RUN_DONE)
    shutil.rmtree(ctx.work_dir, ignore_errors=True)
    return {"run_id": run_id, **_summary(db.get_build_run(run_id))}


def _summary(run: dict) -> dict:
    counts: dict = {}
    for item in run["items"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"status": run["status"], "counts": counts}
