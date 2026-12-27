"""
Object files (.o) of a release: the calls and data references the compiler
really made, read from a build-output folder.

`read_objects` parses the folder, `match_with_code_map` says how much of it fits
the release's Code Map, and `report` explains the result in plain text. The
report exists because the usual failure is silent: the files parse, but the
names or sections of a toolchain don't line up and no link shows up anywhere.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

Pair = Tuple[str, str]
REPORT_KEY = "object_import_report"        # project_meta, + ":<release id>"
VERSION_KEY = "object_import_version"      # the same: how the links were read
# 2: a function whose address is taken isn't a call, and shared names are told apart.
VERSION = "2"


def object_links(db, release_id) -> tuple:
    """``(calls, address references, outdated)`` of a release's object files.
    Links an older version of the app read include some that aren't calls, so they
    only confirm calls the source shows."""
    calls = db.get_release_object_edges(release_id)
    calls = calls | {(i["caller"], i["name"]) for i in db.get_release_inlined_functions(release_id)}
    refs = db.get_release_object_data_refs(release_id)
    if db.get_meta(f"{VERSION_KEY}:{release_id}") == VERSION:
        return calls, refs, False
    return set(), refs | calls, True

_MACHINES = {3: "x86", 8: "MIPS", 20: "PowerPC", 36: "V850/RH850 (V800)", 40: "ARM",
             44: "TriCore", 62: "x86-64", 87: "V850/RH850", 183: "AArch64", 243: "RISC-V",
             0x9080: "V850/RH850 (old number)"}


class ObjectImport:
    """Everything read from one folder, before it is stored."""

    def __init__(self) -> None:
        self.objects: List[tuple] = []      # (rel path, source file, content hash, status)
        self.edges: List[tuple] = []        # (caller, callee, rel path)
        self.data_refs: List[tuple] = []    # (function, variable, rel path)
        self.inlined: List[tuple] = []      # (name, caller, rel path)
        self.prefix_stripped = False
        self.machines: Counter = Counter()
        self.producers: Counter = Counter()
        self.sections: Dict[str, Counter] = {}
        self.totals: Counter = Counter()
        self.functions = 0
        self.ambiguous: List[str] = []      # names several functions share

    @property
    def dataset_hash(self) -> str:
        """Order-independent over the files' hashes: tells a re-import of the
        same build without parsing it."""
        lines = sorted(f"{o[0]}:{o[2]}" for o in self.objects)
        return hashlib.md5("\n".join(lines).encode()).hexdigest()

    def pairs(self) -> Set[Pair]:
        return {(e[0], e[1]) for e in self.edges} | {(i[1], i[0]) for i in self.inlined}


DEFAULT_PATTERN = "**/*.o"


def find_objects(root: Path, include_glob: str = "", exclude_globs: str = "") -> List[Path]:
    """The folder's object files. Matched without regard to case: build tools on
    Windows also write .O. Without a pattern of your own, ``.obj`` files count
    too, as Renesas CC-RH writes them."""
    excludes = [g.strip() for g in (exclude_globs or "").split(",") if g.strip()]
    patterns = [include_glob] if include_glob and include_glob != DEFAULT_PATTERN \
        else [DEFAULT_PATTERN, "**/*.obj"]
    found = {p for pattern in patterns for p in root.glob(pattern, case_sensitive=False)
             if p.is_file()}
    return sorted(p for p in found
                  if not any(fnmatch.fnmatch(str(p.relative_to(root)), g) for g in excludes))


def read_objects(root: Path, paths: Iterable[Path], known_functions: Iterable[str] = (),
                 progress: Callable[[str], None] = lambda msg: None,
                 cancelled: Callable[[], bool] = lambda: False) -> ObjectImport:
    """Parse the object files. ``known_functions``: the names of the release's
    symbol file, which settle whether this toolchain puts a "_" before every
    name. One file is too small to tell: many hold a single function, and those
    kept their "_" and matched nothing."""
    import rust_elf_parser
    from core import elf_parser as ep

    out = ObjectImport()
    defined: List[str] = []
    definers: Dict[str, set] = {}           # function -> files that define it
    stand_ins: Dict[str, set] = {}          # the same for weak ones
    shared: Set[str] = set()
    paths = list(paths)
    for n, path in enumerate(paths, 1):
        if cancelled():
            raise InterruptedError("Import cancelled.")
        rel = str(path.relative_to(root))
        progress(f"Parsing {rel} ({n}/{len(paths)})")
        # One read per file (EDR-friendly): hash the bytes we read and hand the
        # parser the same path right after (its mmap is the last file access).
        try:
            content_hash = hashlib.md5(path.read_bytes()).hexdigest()
            data = json.loads(rust_elf_parser.parse_elf(str(path)))
        except ValueError as e:
            status = "lto" if "LTO object" in str(e) else f"error: {str(e)[:200]}"
            out.objects.append((rel, "", "", status))
            continue
        except Exception as e:  # noqa: BLE001 — one bad file must not sink the import
            out.objects.append((rel, "", "", f"error: {str(e)[:200]}"))
            continue
        out.objects.append((rel, (data.get("cu_files") or [""])[0], content_hash, "ok"))
        defined += ep.defined_functions(data)
        out.edges += [(e["from"], e["to"], rel) for e in data.get("call_edges") or []]
        out.data_refs += [(r["from"], r["to"], rel) for r in data.get("data_refs") or []]
        out.inlined += [(i["name"], i["caller"], rel) for i in data.get("inlined_functions") or []]
        info = data.get("reference_info") or {}
        out.machines[info.get("machine", 0)] += 1
        if data.get("producer"):
            out.producers[data["producer"][:120]] += 1
        for sec in info.get("code_sections") or []:
            c = out.sections.setdefault(sec["name"], Counter())
            c.update(files=1, functions=sec["functions"], relocations=sec["relocations"],
                     size=sec["size"])
        out.totals.update({k: info.get(k, 0) for k in
                           ("from_relocations", "from_instructions", "outside_functions",
                            "unresolved_targets")})

        # A weak function is a stand-in: where there's another one, that one counts.
        weak = set(info.get("weak") or ())
        for name in ep.defined_functions(data):
            (stand_ins if name in weak else definers).setdefault(name, set()).add(rel)
        shared.update(info.get("ambiguous") or ())

    # `static process()` in a.c and in b.c are two functions, and so are the Init()
    # of the bootloader and of the application, but the map has one place for the
    # name. Only what all of them do is certain for it.
    several = {name: files for name, files in definers.items() if len(files) > 1}
    replaced = {(name, rel) for name, files in stand_ins.items() if name in definers for rel in files}
    out.edges = _certain([e for e in out.edges if (e[0], e[2]) not in replaced], several)
    out.data_refs = _certain([r for r in out.data_refs if (r[0], r[2]) not in replaced], several)
    out.ambiguous = sorted(shared | set(several))
    out.functions = len(defined)
    if ep.has_symbol_prefix(defined, known_functions):
        out.prefix_stripped = True
        plain = ep.strip_leading_underscore
        # Inlined functions come from the debug info, which has the plain names.
        out.edges = [(plain(a), plain(b), rel) for a, b, rel in out.edges]
        out.data_refs = [(plain(a), plain(b), rel) for a, b, rel in out.data_refs]
        out.ambiguous = [plain(n) for n in out.ambiguous]
        several = {plain(n): files for n, files in several.items()}
        shared = {plain(n) for n in shared}
        replaced = {(plain(n), rel) for n, rel in replaced}
    # The debug info names the function something is inlined into, and no more.
    inlined = _certain([(i[1], i[0], i[2]) for i in out.inlined
                        if i[1] not in shared and (i[1], i[2]) not in replaced], several)
    out.inlined = [(name, caller, rel) for caller, name, rel in inlined]
    return out


def _certain(pairs: List[tuple], several: Dict[str, set]) -> List[tuple]:
    """Without the pairs of a shared name that not every function of it has."""
    has: Dict[Pair, set] = {}
    for a, b, rel in pairs:
        if a in several:
            has.setdefault((a, b), set()).add(rel)
    return [(a, b, rel) for a, b, rel in pairs
            if a not in several or has[(a, b)] >= several[a]]


def match_with_code_map(pairs: Set[Pair], code_map: Optional[dict]) -> dict:
    """How the links fit the Code Map: a link shows only when it knows both ends."""
    from Application_Logic.Logic_Code_Map import _by_caller, map_name
    functions = (code_map or {}).get("functions") or {}
    variables = (code_map or {}).get("global_variables") or {}
    # Under the map's names: those of C++ functions are mangled in the objects.
    pairs = {p for p in pairs if p[1] in functions or p[1] not in variables}
    both = {(a, b) for a, found in _by_caller(pairs, functions).items() for b in found}
    in_source = {p for p in both if p[1] in (functions[p[0]].get("calls") or ())}
    known = {}

    def unknown(name: str) -> bool:
        if name not in known:
            known[name] = map_name(name, functions) is not None
        return not known[name]
    callers = Counter(a for a, _b in pairs if unknown(a))
    callees = Counter(b for _a, b in pairs if unknown(b) and b not in variables)
    calls = sum(len(f.get("calls") or ()) for f in functions.values())
    return {"links": len(pairs), "matched": len(both), "confirmed": len(in_source),
            "new": len(both) - len(in_source), "map_functions": len(functions),
            "map_calls": calls,
            "unknown_callers": [n for n, _c in callers.most_common(10)],
            "unknown_callees": [n for n, _c in callees.most_common(10)]}


def advice(imp: ObjectImport, match: dict) -> List[str]:
    """What to do about a result that looks wrong; [] when it looks right."""
    ok = sum(1 for o in imp.objects if o[3] == "ok")
    out = []
    if not ok:
        return ["No object file could be read. Check that the folder holds the compiler's .o or .obj files."]
    if imp.objects and all(o[3] == "lto" for o in imp.objects if o[3] != "ok") \
            and any(o[3] == "lto" for o in imp.objects):
        out.append("Some files are link-time-optimization objects, which hold no machine code. "
                   "Build without LTO to read them.")
    if not imp.functions:
        out.append("The files define no functions. The folder may hold data-only or stripped "
                   "objects.")
    elif not match["links"]:
        out.append("The files define functions, but no call was found in them. See the code "
                   "sections and relocation counts below.")
    elif not match["map_functions"]:
        out.append("This release has no Code Map yet. Build it to see the links.")
    elif match["matched"] < match["links"] * 0.2:
        out.append("Most links name functions the Code Map doesn't have. Compare the names "
                   "below with the Code Map's: the objects may be from another build, or this "
                   "compiler changes the names.")
    return out


def report(root: str, imp: ObjectImport, match: dict, image_calls: Optional[int] = None) -> str:
    """The import explained, to read or to send to someone who can help."""
    ok = [o for o in imp.objects if o[3] == "ok"]
    bad = Counter(o[3] for o in imp.objects if o[3] != "ok")
    t = imp.totals
    lines = ["OBJECT IMPORT REPORT", ""]
    for a in advice(imp, match):
        lines += [f"! {a}", ""]
    lines += [f"Folder: {root}",
              f"Files read: {len(ok)} of {len(imp.objects)}"]
    lines += [f"  not read, {n}×: {why}" for why, n in bad.most_common(8)]
    lines.append("Processor: " + (", ".join(
        f"{_MACHINES.get(m, f'machine {m}')} ({n} files)" for m, n in imp.machines.most_common(4))
        or "unknown"))
    lines.append("Compiler: " + (", ".join(p for p, _n in imp.producers.most_common(3))
                                 or "not recorded (no debug info in the objects)"))
    lines.append("Names: " + ("every symbol starts with \"_\", which was removed"
                              if imp.prefix_stripped else "used as they are"))
    lines += ["", f"Functions defined: {imp.functions}",
              f"References named by a relocation: {t['from_relocations']}",
              f"Calls read from the instructions (RH850): {t['from_instructions']}",
              f"Relocations outside any function: {t['outside_functions']}",
              f"Relocations without a usable target: {t['unresolved_targets']}",
              f"Functions inlined into others: {len({(i[0], i[1]) for i in imp.inlined})}"]
    if image_calls is not None:
        lines.append(f"Calls read from the release's linked image: {image_calls}")
    if imp.ambiguous:
        lines.append(f"Names several functions share: {len(imp.ambiguous)}. Only the calls all of "
                     "them make are used: " + ", ".join(imp.ambiguous[:15])
                     + (", …" if len(imp.ambiguous) > 15 else ""))
    lines += ["", "Code sections (name: files, functions, relocations, bytes)"]
    lines += [f"  {name or '(no name)'}: {c['files']}, {c['functions']}, {c['relocations']}, {c['size']}"
              for name, c in sorted(imp.sections.items(), key=lambda kv: -kv[1]["size"])[:20]]
    if len(imp.sections) > 20:
        lines.append(f"  (+{len(imp.sections) - 20} more)")
    lines += ["", f"Links: {match['links']}",
              f"  both ends in the Code Map: {match['matched']}",
              f"  of these, also called in the source: {match['confirmed']}",
              f"  of these, seen only in the objects (macros, generated code): {match['new']}",
              f"Code Map: {match['map_functions']} functions, {match['map_calls']} calls"]
    if match["unknown_callers"]:
        lines.append("Callers the Code Map doesn't have: " + ", ".join(match["unknown_callers"]))
    if match["unknown_callees"]:
        lines.append("Called names the Code Map doesn't have: " + ", ".join(match["unknown_callees"]))
    return "\n".join(lines) + "\n"
