"""
Object files of an RH850 toolchain (Green Hills, Renesas CC-RH): the calls must
come out whatever sections, relocations and symbol names the compiler uses, and
reach the Code Map and the "verified calls only" test.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))
sys.path.insert(0, os.path.dirname(__file__))

import elf_builder as eb
from Application_Logic import Logic_Object_Import as oi
from Application_Logic.Logic_CallTree_Test import CallIndex, Reach, evaluate
from Application_Logic.Logic_Code_Map import verify_calls
from core import elf_parser as ep

pytestmark = pytest.mark.skipif(not ep.RUST_PARSER_AVAILABLE,
                                reason="rust_elf_parser not installed")


def _parse(path):
    d = json.loads(ep.rust_elf_parser.parse_elf(path))
    return {(e["from"], e["to"]) for e in d["call_edges"]}, d


@pytest.mark.parametrize("machine", [eb.EM_V850, eb.EM_V800, eb.EM_CYGNUS_V850])
def test_code_in_a_section_the_project_named(tmp_path, machine):
    """`#pragma ghs section text=".os_code"`: only .text was looked at before."""
    e = eb.Elf(machine)
    code = e.section(".os_code", eb.jarl22(0) + eb.RET)
    e.symbol("_Os_Task", code, 0, 6)
    e.reloc(code, 0, e.symbol("_Com_Main", kind=eb.NOTYPE))
    edges, d = _parse(e.write(tmp_path / "a.o"))
    assert edges == {("_Os_Task", "_Com_Main")}
    assert d["reference_info"]["code_sections"] == [
        {"name": ".os_code", "size": 6, "functions": 1, "relocations": 1}]


def test_calls_without_a_relocation(tmp_path):
    """Inside one section the assembler fills the distance in: no relocation."""
    # Main: 0..14, Leaf: 14..18, Far: 18..20
    main = eb.ADD + eb.jarl22(12) + eb.jarl32(12) + eb.RET
    assert len(main) == 14
    e = eb.Elf()
    t = e.section(".text", main + eb.ADD + eb.RET + eb.RET)
    e.symbol("Main", t, 0, 14)
    e.symbol("Leaf", t, 14, 4, bind=eb.LOCAL)
    e.symbol("Far", t, 18, 2)
    edges, d = _parse(e.write(tmp_path / "a.o"))
    assert edges == {("Main", "Leaf"), ("Main", "Far")}
    assert d["reference_info"]["from_instructions"] == 2


def test_a_jump_to_another_function_is_a_call(tmp_path):
    e = eb.Elf()
    t = e.section(".text", eb.ADD + eb.jarl22(4, reg2=0) + eb.RET)
    e.symbol("Wrapper", t, 0, 6)
    e.symbol("Target", t, 6, 2)
    assert _parse(e.write(tmp_path / "a.o"))[0] == {("Wrapper", "Target")}


def test_bytes_that_only_look_like_calls(tmp_path):
    """Loads share the opcode, immediates can hold anything, and a branch into the
    middle of a function is a loop: none of them is a call."""
    lookalike = int.from_bytes(eb.jarl22(20), "little")
    body = (eb.LD_BU + eb.LD_W + eb.PREPARE_IMM32 + eb.mov32(lookalike)
            + eb.jarl22(-6, reg2=0) + eb.jarl22(6) + eb.RET)
    e = eb.Elf()
    t = e.section(".text", body + eb.ADD * 8)
    e.symbol("F", t, 0, len(body))
    # Everything a misread instruction could point at is a function start, except
    # where the real branches go.
    real = {len(body) - 2 - 8 - 6 + 0, len(body) - 2 - 4 + 6}
    for at in range(len(body), len(body) + 16, 2):
        if at not in real:
            e.symbol(f"G{at}", t, at, 2)
    assert _parse(e.write(tmp_path / "a.o"))[0] == set()


def test_a_static_function_named_by_its_section(tmp_path):
    e = eb.Elf()
    t = e.section(".text", eb.jarl22(0) + eb.jarl22(0) + eb.RET + eb.RET + eb.RET)
    sec = e.symbol("", t, 0, 0, eb.SECTION, eb.LOCAL)
    e.symbol("Main", t, 0, 10)
    e.symbol("helper", t, 10, 4, bind=eb.LOCAL)
    e.reloc(t, 0, sec, addend=10)
    e.reloc(t, 4, sec, addend=12)                   # inside helper: a jump table, not a call
    edges, d = _parse(e.write(tmp_path / "a.o"))
    assert edges == {("Main", "helper")}
    assert d["reference_info"]["unresolved_targets"] == 1


def test_assembly_routines_without_a_type(tmp_path):
    e = eb.Elf()
    t = e.section(".text", eb.jarl22(0) + eb.RET)
    e.symbol("__start", t, 0, 0, eb.NOTYPE)
    e.reloc(t, 0, e.symbol("_main", kind=eb.NOTYPE))
    assert _parse(e.write(tmp_path / "startup.o"))[0] == {("__start", "_main")}


def _image(path):
    e = eb.Elf(relocatable=False)
    a = e.section(".text", eb.jarl32(0x1000) + eb.RET, addr=0x10000)
    b = e.section(".os_code", eb.jarl22(6) + eb.RET + eb.RET, addr=0x11000)
    e.symbol("_Main", a, 0x10000, 8)
    e.symbol("_Task", b, 0x11000, 6)
    e.symbol("_Run", b, 0x11006, 2, bind=eb.LOCAL)
    return e.write(path)


def test_calls_of_a_linked_image(tmp_path):
    path = _image(tmp_path / "app.out")
    assert ep.image_calls(path) == {("Main", "Task"), ("Task", "Run")}
    assert ep.image_calls(tmp_path / "missing.out") is None
    assert ep.image_calls(path, "of another build") is None
    assert ep.image_calls(os.path.join(os.path.dirname(__file__), "Resources", "sample.elf")) == set()


# ---------------------------------------------------------------------------
# A folder of objects
# ---------------------------------------------------------------------------
def _objects(folder):
    """One function per file, as AUTOSAR code often is, every name with a "_"."""
    folder.mkdir(parents=True, exist_ok=True)
    for caller, callee, name in (("_Main", "_Task", "main.o"), ("_Task", "_Run", "sub/task.O")):
        e = eb.Elf()
        t = e.section(".rte_code", eb.jarl22(0) + eb.RET)
        e.symbol(caller, t, 0, 6)
        e.reloc(t, 0, e.symbol(callee, kind=eb.NOTYPE))
        (folder / name).parent.mkdir(exist_ok=True)
        e.write(folder / name)
    return folder


CODE_MAP = {"functions": {
    "Main": {"calls": ["Task", "Ghost"]}, "Task": {"calls": ["Rte_Call_Run"]},
    "Run": {"calls": []}, "Ghost": {"calls": []}}}


def test_the_underscore_is_decided_for_the_whole_folder(tmp_path):
    """Each file has too few functions to tell, and used to keep its "_"."""
    root = _objects(tmp_path / "obj")
    paths = oi.find_objects(root)
    assert len(paths) == 2                                    # .O too
    imp = oi.read_objects(root, paths, known_functions={"Main", "Task", "Run"})
    assert imp.prefix_stripped and imp.pairs() == {("Main", "Task"), ("Task", "Run")}
    # Without the release's names two functions are too few to be sure.
    assert not oi.read_objects(root, paths).prefix_stripped
    # A release that really has such names keeps them.
    assert not oi.read_objects(root, paths, {"_Main", "_Task", "_Run"}).prefix_stripped


def test_links_reach_a_map_that_is_already_built(tmp_path):
    cm = json.loads(json.dumps(CODE_MAP))
    verify_calls(cm, {("Main", "Task"), ("Task", "Run"), ("Main", "Unknown")})
    f = cm["functions"]
    assert cm["edge_verification"] and f["Main"]["verified_calls"] == ["Task"]
    # The source only shows the macro; the object shows what it calls.
    assert f["Task"]["calls"] == ["Rte_Call_Run", "Run"] and f["Task"]["verified_calls"] == ["Run"]
    # Another import starts from the source's calls again.
    verify_calls(cm, {("Main", "Ghost")})
    assert f["Task"]["calls"] == ["Rte_Call_Run"] and f["Main"]["verified_calls"] == ["Ghost"]
    verify_calls(cm, None)
    assert not cm["edge_verification"] and f["Main"]["verified_calls"] == []


def test_verified_calls_only_reaches_the_ports_function():
    cm = json.loads(json.dumps(CODE_MAP))
    pairs = {("Main", "Task"), ("Task", "Run")}
    verify_calls(cm, pairs)
    index = CallIndex(cm, pairs)
    assert evaluate("Run", index, strict=True)["verdict"] == "Passed"
    assert Reach(index, ["Main"], strict=True).path("Run") == ["Main", "Task", "Run"]
    assert Reach(index, ["Main"], strict=True).path("Ghost") == []
    # The image alone is evidence too.
    cm = json.loads(json.dumps(CODE_MAP))
    cm["functions"]["Main"]["image_calls"] = ["Task"]
    verify_calls(cm, None)
    index = CallIndex(cm)
    assert index.has_objects and Reach(index, ["Main"], strict=True).path("Task") == ["Main", "Task"]


def test_the_report_says_what_is_wrong(tmp_path):
    root = _objects(tmp_path / "obj")
    (root / "broken.o").write_bytes(b"nonsense")
    imp = oi.read_objects(root, oi.find_objects(root), {"Main", "Task", "Run"})
    good = oi.match_with_code_map(imp.pairs(), CODE_MAP)
    assert good["matched"] == 2 and good["confirmed"] == 1 and good["new"] == 1
    assert oi.advice(imp, good) == []
    text = oi.report(str(root), imp, good)
    for part in ("Files read: 2 of 3", "V850/RH850 (2 files)", ".rte_code: 2, 2, 2, 12",
                 'every symbol starts with "_"', "both ends in the Code Map: 2"):
        assert part in text, text
    other = oi.match_with_code_map(imp.pairs(), {"functions": {"Foo": {"calls": []}}})
    assert "another build" in oi.advice(imp, other)[0]
    assert "Callers the Code Map doesn't have: " in oi.report(str(root), imp, other)
    assert "no Code Map yet" in oi.advice(imp, oi.match_with_code_map(imp.pairs(), None))[0]


def test_import_job_updates_the_map_and_the_graph(tmp_path):
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from Application_Logic.Logic_Database import ProjectDatabase

    auth = {"Authorization": "Bearer t"}
    root = _objects(tmp_path / "obj")
    elf = _image(tmp_path / "app.out")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.c").write_text("void Run(void)\n{\n}\nvoid Task(void)\n{\n    RUN();\n}\n"
                             "void Main(void)\n{\n    Task();\n}\n")

    def job(c, r):
        assert r.status_code < 300, r.text
        jid, deadline = r.json()["job_id"], time.time() + 20
        while time.time() < deadline:
            b = c.get(f"/api/jobs/{jid}", headers=auth).json()
            if b["status"] in ("done", "failed", "cancelled"):
                assert b["status"] == "done", b
                return b["result"]
            time.sleep(0.05)
        raise AssertionError("job didn't finish")

    with TestClient(create_app(token="t")) as c:
        path = str(tmp_path / "p.arch")
        c.post("/api/project/new", json={"path": path}, headers=auth)
        rid = c.post("/api/releases", json={"name": "R1"}, headers=auth).json()["id"]
        c.post(f"/api/releases/{rid}/activate", headers=auth)
        job(c, c.post("/api/jobs/import_symbols", json={"file_path": elf, "release_id": rid}, headers=auth))
        c.post("/api/models", json={"name": "M"}, headers=auth)

        def build():
            job(c, c.post("/api/jobs/build_code_map", headers=auth, json={
                "release_id": rid, "elf_path": elf, "source_dir": str(src)}))

        def edges():
            g = c.get("/api/codemap/graph", params={"fn": "Main", "fwd": 5}, headers=auth).json()
            return {(e["source"], e["target"], e["verified"]) for e in g["edges"]}
        build()
        # The image alone confirms the calls, and shows the one the macro hid.
        assert edges() == {("Main", "Task", True), ("Task", "Run", True), ("Task", "RUN", False)}
        r = job(c, c.post(f"/api/releases/{rid}/objects", json={"obj_dir": str(root)}, headers=auth))
        assert r["objects"] == 2 and r["matched"] == 2 and r["advice"] == []
        assert "OBJECT IMPORT REPORT" in c.get(f"/api/releases/{rid}/objects", headers=auth).json()["report"]
        c.delete(f"/api/releases/{rid}/objects", headers=auth)
        assert c.get(f"/api/releases/{rid}/objects", headers=auth).json()["report"] == ""
        assert ("Main", "Task", True) in edges()               # still in the image


# ---------------------------------------------------------------------------
# Found by review: a false "verified" link is worse than a missing one
# ---------------------------------------------------------------------------
def _hw(*v):
    return eb._hw(*v)


JMP_R10, JARL_R10 = _hw(0x0060 | 10), _hw(0xC7E0 | 10, (31 << 11) | 0x0160)


ST_W, LD_W = _hw((10 << 11) | 0x0760 | 4, 1), _hw((10 << 11) | 0x0720 | 4, 1)


def _refs(d):
    return {(e["from"], e["to"]) for e in d["data_refs"]}


@pytest.mark.parametrize("code,offset,call", [
    (eb.mov32(0) + eb.ADD + eb.RET, 2, False),                       # registers a callback
    (eb.mov32(0) + eb.NOP + JARL_R10 + eb.RET, 2, True),             # a far call
    (eb.mov32(0) + eb.ADD + JARL_R10 + eb.RET, 2, False),            # another address
    (eb.mov32(0) + JMP_R10, 2, True),
    (eb.mov32(0) + eb.mov32(5) + JARL_R10 + eb.RET, 2, False),       # calls something else
    (_hw((10 << 11) | 0x0640, 0) + _hw((10 << 11) | 0x0620 | 10, 0) + JARL_R10 + eb.RET, 2, True),
    (_hw((10 << 11) | 0x0640, 0) + _hw((10 << 11) | 0x0620 | 10, 0) + JARL_R10 + eb.RET, 6, True),
    (_hw(0x02E0 | 31, 0, 0) + eb.RET, 2, True),                      # jarl disp32
    (_hw(0x07E2, 1) + eb.RET, 0, True),                              # a conditional jump
    # The register gets another value, or a call may change it, before it's called.
    (eb.mov32(0) + ST_W + LD_W + JARL_R10 + eb.RET, 2, False),
    (eb.mov32(0, 6) + eb.jarl22(100) + _hw((6 << 11) | 0x0720 | 4, 1) + _hw(0xC7E0 | 6, 0xF960) + eb.RET, 2, False),
    (eb.mov32(0) + eb.jarl22(100) + JARL_R10 + eb.RET, 2, False),
    (eb.mov32(0) + _hw((10 << 11) | 7) + JARL_R10 + eb.RET, 2, False),     # mov r7, r10
    (eb.mov32(0) + ST_W + eb.RET + JMP_R10, 2, False),                     # after the return
    # if (!g_cb) g_cb = Cb; else g_cb();  The else branch comes after a br.
    (eb.mov32(0) + ST_W + _hw(0x0585) + JARL_R10 + eb.RET, 2, False),
    (eb.mov32(0) + _hw(0x07E5, 1) + JARL_R10 + eb.RET, 2, False),           # br disp17
    (eb.mov32(0) + _hw(0x06E0 | 7, 0, 0) + JARL_R10, 2, False),             # jmp disp32[r7]
    (eb.mov32(0) + _hw(0x0040 | 7, 0x006A) + eb.RET, 2, False),             # a switch table
    (eb.mov32(0) + _hw(0x0780 | 4, (10 << 11) | 0x9, 0) + JARL_R10 + eb.RET, 2, False),   # ld.w disp23
    (eb.mov32(0) + _hw(0x07A0 | 4, (10 << 11) | 0x7, 0) + JARL_R10 + eb.RET, 2, False),   # ld.hu disp23
    # Real calls in less common shapes.
    (_hw(0x06E0, 0, 0), 2, True),                                          # jmp f[r0]
    (eb.mov32(0) + _hw(0x0640, (0 << 5) | 10), 2, True),                   # dispose …, [r10]
    (eb.mov32(0, 29) + eb.jarl22(100) + eb.ADD * 30 + _hw(0xC7E0 | 29, 0xF960) + eb.RET, 2, True),
    (eb.mov32(0) + _hw((29 << 11) | 10) + eb.jarl22(100) + _hw(0xC7E0 | 29, 0xF960) + eb.RET, 2, True),
    (eb.mov32(0) + _hw((2 << 11) | 0x07E0 | 10, 0x0020) + _hw(0x07E0, 0x014A), 2, True)])   # feret
def test_taking_an_address_is_no_call(tmp_path, code, offset, call):
    e = eb.Elf()
    t = e.section(".text", code)
    e.symbol("Init", t, 0, len(code))
    e.reloc(t, offset, e.symbol("Alarm_Cb", kind=eb.NOTYPE), kind=eb.R_ABS32)
    edges, d = _parse(e.write(tmp_path / "a.o"))
    assert (edges, _refs(d)) == (({("Init", "Alarm_Cb")}, set()) if call else (set(), {("Init", "Alarm_Cb")}))


def test_an_address_confirms_only_what_the_source_calls():
    cm = {"functions": {"Init": {"calls": ["Cb"]}, "Cb": {"calls": []}, "Other": {"calls": []}}}
    verify_calls(cm, set(), address_refs={("Init", "Cb"), ("Init", "Other")})
    assert cm["functions"]["Init"]["calls"] == ["Cb"] == cm["functions"]["Init"]["verified_calls"]


@pytest.mark.parametrize("bind", [eb.LOCAL, eb.GLOBAL])         # static, or bootloader and application
def test_functions_with_one_name(tmp_path, bind):
    folder = tmp_path / "obj"
    folder.mkdir()
    for file, main, out in (("a.o", "A_Main", "A_Out"), ("b.o", "B_Main", "B_Out")):
        e = eb.Elf()        # `process` is static in both
        t = e.section(".text", eb.jarl22(0) + eb.RET + eb.jarl22(0) + eb.jarl22(0) + eb.RET)
        p = e.symbol("process", t, 6, 10, bind=bind)
        e.symbol(main, t, 0, 6)
        e.reloc(t, 0, p)
        e.reloc(t, 6, e.symbol(out, kind=eb.NOTYPE))
        e.reloc(t, 10, e.symbol("Both", kind=eb.NOTYPE))
        e.write(folder / file)
    imp = oi.read_objects(folder, oi.find_objects(folder))
    assert imp.pairs() == {("A_Main", "process"), ("B_Main", "process"), ("process", "Both")}
    assert imp.ambiguous == ["process"]
    assert "Names several functions share: 1" in oi.report("x", imp, oi.match_with_code_map(imp.pairs(), None))


def test_static_functions_with_one_name_in_an_image(tmp_path):
    e = eb.Elf(relocatable=False)
    # process(1) calls OutA; process(2) calls OutB
    t = e.section(".text", eb.jarl22(12) + eb.RET + eb.jarl22(8) + eb.RET + eb.RET + eb.RET, addr=0x1000)
    e.symbol("process", t, 0x1000, 6, bind=eb.LOCAL)
    e.symbol("process", t, 0x1006, 6, bind=eb.LOCAL)
    e.symbol("OutA", t, 0x100C, 2)
    e.symbol("OutB", t, 0x100E, 2)
    path = e.write(tmp_path / "a.out")
    assert ep.image_calls(path) == set()
    assert _parse(path)[1]["reference_info"]["ambiguous"] == ["process"]


def test_a_switch_table_isnt_code(tmp_path):
    # switch r10; three entries, one reads as a jr and one as a 6-byte mov
    table = _hw(3, 0x0780, 0x0620)
    code = _hw(0x0040 | 10) + table + eb.jarl22(6) + eb.RET
    e = eb.Elf()
    t = e.section(".text", code + eb.RET)
    e.symbol("Dispatch", t, 0, len(code))
    e.symbol("Real", t, len(code), 2)
    assert _parse(e.write(tmp_path / "a.o"))[0] == {("Dispatch", "Real")}


def test_constants_after_an_assembly_routine_arent_code(tmp_path):
    e = eb.Elf()
    t = e.section(".text", eb.RET + eb.jarl22(4) + eb.RET)
    e.symbol("_asm", t, 0, 0, eb.NOTYPE)
    e.symbol("table", t, 2, 4, eb.OBJECT, eb.LOCAL)
    e.symbol("Victim", t, 6, 2)
    assert _parse(e.write(tmp_path / "a.o"))[0] == set()


@pytest.mark.parametrize("names", [("Real", "Alias"), ("Alias", "Real")])
def test_an_alias_doesnt_hide_the_function(tmp_path, names):
    for relocatable in (True, False):
        e = eb.Elf(relocatable=relocatable)
        t = e.section(".text", eb.jarl22(6) + eb.RET + eb.RET, addr=0 if relocatable else 0x1000)
        base = 0 if relocatable else 0x1000
        e.symbol("Main", t, base, 6)
        for n in names:
            e.symbol(n, t, base + 6, 2)
        assert _parse(e.write(tmp_path / "a.o"))[0] == {("Main", "Real"), ("Main", "Alias")}


def test_sections_at_one_address(tmp_path):
    """Code each core has in its own RAM, at the same address."""
    for _ in range(6):
        e = eb.Elf(relocatable=False)
        for n in (1, 2):
            t = e.section(f".ram{n}", eb.jarl22(6) + eb.RET + eb.RET, addr=0x1000)
            e.symbol(f"Main{n}", t, 0x1000, 6)
            e.symbol(f"Leaf{n}", t, 0x1006, 2)
        far = e.section(".text", eb.jarl32(0x1006 - 0x5000) + eb.RET, addr=0x5000)
        e.symbol("Far", far, 0x5000, 8)
        assert _parse(e.write(tmp_path / "a.out"))[0] == {("Main1", "Leaf1"), ("Main2", "Leaf2")}


def test_extern_variables_are_no_lost_links(tmp_path):
    e = eb.Elf()
    code = eb.jarl22(0) + eb.mov32(0) * 6 + eb.RET
    t = e.section(".text", code)
    e.symbol("F", t, 0, len(code))
    e.reloc(t, 0, e.symbol("G", kind=eb.NOTYPE))
    for n in range(6):
        e.reloc(t, 4 + 6 * n + 2, e.symbol(f"g_{n}", kind=eb.NOTYPE), kind=eb.R_ABS32)
    folder = tmp_path / "o"
    folder.mkdir()
    e.write(folder / "a.OBJ")                                  # as CC-RH names them
    imp = oi.read_objects(folder, oi.find_objects(folder))
    m = oi.match_with_code_map(imp.pairs(), {"functions": {"F": {"calls": ["G"]}, "G": {"calls": []}},
                                             "global_variables": {f"g_{n}": "int" for n in range(6)}})
    assert (m["links"], m["matched"]) == (1, 1) and oi.advice(imp, m) == []


def test_a_rebuilt_or_missing_image_keeps_the_release_right(tmp_path, monkeypatch):
    """The Code Map is built again after the build folder moved on."""
    import hashlib
    from Application_Logic import Logic_Code_Map_Tab as tab
    from Application_Logic.Logic_Database import ProjectDatabase
    from Tests.test_helpers import make_project_db
    elf = _image(tmp_path / "app.out")
    with open(elf, "rb") as f:
        digest = hashlib.md5(f.read()).hexdigest()
    path = str(tmp_path / "p.arch")
    db = make_project_db(path, layout=[("TC. ID", "Static Text", True)],
                         models=[{"name": "A", "status": "In Work", "rows": []}], releases=[{"name": "R1"}])
    rid = db.get_all_releases()[0]["id"]
    db.save_release_source_files(rid, [("a.c", "void Run(void)\n{\n    ;\n}\nvoid Task(void)\n{\n    Run();\n}\n"
                                               "void Main(void)\n{\n    Task();\n}\n")])
    db.commit()
    db.close()

    def build():
        said = []
        cm = tab.build_code_map_job(path, digest, elf, "", None, release_id=rid, progress_cb=said.append)
        return {n: f["verified_calls"] for n, f in cm["functions"].items() if f["verified_calls"]}, " ".join(said)
    good = {"Main": ["Task"], "Task": ["Run"]}
    assert build()[0] == good
    e = eb.Elf(relocatable=False)                                # another build, at the same place
    t = e.section(".text", eb.jarl22(6) + eb.RET + eb.RET, addr=0x1000)
    e.symbol("_Main", t, 0x1000, 6)
    e.symbol("_Run", t, 0x1006, 2)
    e.write(elf)
    links, said = build()
    assert links == good and "kept from the last Code Map" in said
    os.remove(elf)
    assert build()[0] == good
    wdb = ProjectDatabase()
    wdb.open(path)
    wdb.save_release_code_map("{}", release_id=rid)
    wdb.commit()
    wdb.close()
    e.write(elf)
    links, said = build()
    assert links == {} and "isn't the one that was imported" in said


def test_objects_imported_while_the_map_is_built_are_kept(tmp_path, monkeypatch):
    from Application_Logic import Logic_Code_Map as cmod
    from Application_Logic import Logic_Code_Map_Tab as tab
    from Application_Logic.Logic_Database import ProjectDatabase
    from Tests.test_helpers import make_project_db
    path = str(tmp_path / "p.arch")
    db = make_project_db(path, layout=[("TC. ID", "Static Text", True)],
                         models=[{"name": "A", "status": "In Work", "rows": []}], releases=[{"name": "R1"}])
    rid = db.get_all_releases()[0]["id"]
    db.save_release_source_files(rid, [("a.c", "void Task(void)\n{\n    ;\n}\nvoid Main(void)\n{\n    Task();\n}\n")])
    db.commit()
    db.close()
    real = cmod.build_code_map

    def slow(*a, **k):
        out = real(*a, **k)
        other = ProjectDatabase()
        other.open(path)
        other.save_release_object_config(rid, "x", "**/*.o", "")
        other.replace_release_objects(rid, [("a.o", "", "h", "ok")], [("Main", "Task", "a.o")], [], "d", [])
        other.set_meta(f"{oi.VERSION_KEY}:{rid}", oi.VERSION)
        other.commit()
        other.close()
        return out
    monkeypatch.setattr(cmod, "build_code_map", slow)
    cm = tab.build_code_map_job(path, None, None, "", None, release_id=rid)
    assert cm["functions"]["Main"]["verified_calls"] == ["Task"]


def test_far_calls_in_a_linked_image(tmp_path):
    e = eb.Elf(relocatable=False)
    leaf = 0x12F000                                             # its low half counts as negative
    code = (eb.mov32(leaf) + JARL_R10
            + _hw((11 << 11) | 0x0640, 0x0013) + _hw((12 << 11) | 0x0620 | 11, 0xF010) + _hw(0xC7E0 | 12, 0xF960)
            + eb.mov32(leaf + 0x20) + eb.RET)                   # only the address
    t = e.section(".text", code, addr=0x1000)
    far = e.section(".far", eb.RET * 32, addr=leaf)
    e.symbol("Main", t, 0x1000, len(code))
    for n, name in enumerate(("Far", "Split", "Callback")):
        e.symbol(name, far, leaf + 0x10 * n, 2)
    assert ep.image_calls(e.write(tmp_path / "a.out")) == {("Main", "Far"), ("Main", "Split")}


def test_an_image_that_kept_its_relocations(tmp_path):
    e = eb.Elf(relocatable=False)
    t = e.section(".text", eb.jarl22(6) + eb.RET + eb.RET, addr=0x1000)
    e.symbol("Main", t, 0x1000, 6)
    leaf = e.symbol("Leaf", t, 0x1006, 2)
    e.reloc(t, 0x1000, leaf)
    assert ep.image_calls(e.write(tmp_path / "a.out")) == {("Main", "Leaf")}


def test_the_default_case_between_a_switch_table_and_its_cases(tmp_path):
    # cmp 1, r10; bh default; switch r10; two entries; default: jarl Err; jmp [lp]; the cases
    cmp1 = _hw((10 << 11) | 0x0260 | 1)
    code = cmp1 + _hw(0x058B) + _hw(0x0040 | 10) + _hw(5, 6) + eb.jarl22(10) + eb.RET + eb.RET + eb.RET
    e = eb.Elf()
    t = e.section(".text", code + eb.RET)
    e.symbol("Dispatch", t, 0, len(code))
    e.symbol("Err", t, len(code), 2)
    assert _parse(e.write(tmp_path / "a.o"))[0] == {("Dispatch", "Err")}


def _project(tmp_path, source):
    from Tests.test_helpers import make_project_db
    path = str(tmp_path / "p.arch")
    db = make_project_db(path, layout=[("TC. ID", "Static Text", True)],
                         models=[{"name": "A", "status": "In Work", "rows": []}], releases=[{"name": "R1"}])
    rid = db.get_all_releases()[0]["id"]
    db.save_release_source_files(rid, [("a.c", source)])
    db.commit()
    return path, db, rid


def test_objects_an_older_version_read_only_confirm(tmp_path):
    from Application_Logic import Logic_Code_Map_Tab as tab
    path, db, rid = _project(tmp_path, "void Reg(void *f)\n{\n    ;\n}\nvoid Cb(void)\n{\n    ;\n}\n"
                                       "void Init(void)\n{\n    Reg(&Cb);\n}\n")
    db.save_release_object_config(rid, "x", "**/*.o", "")
    db.replace_release_objects(rid, [("a.o", "", "h", "ok")],
                               [("Init", "Cb", "a.o"), ("Init", "Reg", "a.o")], [], "d", [])
    db.commit()
    said = []
    f = tab.build_code_map_job(path, None, None, "", None, release_id=rid, progress_cb=said.append)["functions"]
    assert f["Init"]["verified_calls"] == ["Reg"] == f["Init"]["calls"] and "again" in " ".join(said)
    db.set_meta(f"{oi.VERSION_KEY}:{rid}", oi.VERSION)
    f = tab.build_code_map_job(path, None, None, "", None, release_id=rid)["functions"]
    assert sorted(f["Init"]["verified_calls"]) == ["Cb", "Reg"]
    db.close()


def test_the_map_the_ai_builds_has_the_links_too(tmp_path):
    from Application_Logic import Logic_AI_Chat as chat
    from Application_Logic.Logic_Source_Store import release_source_provider
    path, db, rid = _project(tmp_path, "void T(void)\n{\n    ;\n}\nvoid M(void)\n{\n    T();\n}\n")
    db.save_release_object_config(rid, "x", "**/*.o", "")
    db.replace_release_objects(rid, [("a.o", "", "h", "ok")], [("M", "T", "a.o")], [], "d", [])
    db.set_meta(f"{oi.VERSION_KEY}:{rid}", oi.VERSION)
    db.commit()
    cm = chat._release_code_map(db, rid, release_source_provider(db, rid), lambda m: None)
    assert cm["functions"]["M"]["verified_calls"] == ["T"] and cm["built_at"]
    db.close()


def test_objects_removed_while_the_map_is_built(tmp_path, monkeypatch):
    from Application_Logic import Logic_Code_Map as cmod
    from Application_Logic import Logic_Code_Map_Tab as tab
    path, db, rid = _project(tmp_path, "void T(void)\n{\n    ;\n}\nvoid M(void)\n{\n    T();\n}\n")
    db.save_release_object_config(rid, "x", "**/*.o", "")
    db.replace_release_objects(rid, [("a.o", "", "h", "ok")], [("M", "T", "a.o")], [], "d", [])
    db.set_meta(f"{oi.VERSION_KEY}:{rid}", oi.VERSION)
    db.commit()
    real = cmod.build_code_map

    def slow(*a, **k):
        out = real(*a, **k)
        db.delete_release_objects(rid)
        db.commit()
        return out
    monkeypatch.setattr(cmod, "build_code_map", slow)
    cm = tab.build_code_map_job(path, None, None, "", None, release_id=rid)
    assert cm["functions"]["M"]["verified_calls"] == [] and not cm["edge_verification"]
    db.close()
