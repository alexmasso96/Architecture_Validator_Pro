"""
Hooks taken from sources that already have the test code in them: applying them
to the originals must give those sources back, and what can't be a hook must be
kept as a whole file instead.
"""
import os
import random
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath("src"))

from Application_Logic import Logic_Code_Injection as injection
from Application_Logic import Logic_Hook_Import as hi

ORIGINAL = """#include "a.h"

static int g_x;

void First(void)
{
    if (g_x) {
        g_x = 0;
    }
}

void Second(int a)
{
    g_x = a;
    if (a > 3) {
        g_x = 1;
    }
}
"""


def _apply(original, hooks):
    text, results = injection.apply_injections(original, [
        {"id": n, "line_above_code": h.line_above, "line_below_code": h.line_below,
         "injected_code": h.code} for n, h in enumerate(hooks)])
    assert all(r["applied"] and r["confidence"] == injection.CONFIDENCE_EXACT for r in results)
    return text


def test_added_code_becomes_hooks():
    integrated = ORIGINAL.replace('#include "a.h"\n', '#include "a.h"\n#include "test.h"\n').replace(
        "    g_x = a;\n", "    TEST_ENTER();\n    g_x = a;\n    TEST_LOG(a);\n    if (a == 7) { return; }\n")
    plan = hi.plan_file("a.c", ORIGINAL, integrated)
    assert plan.status == hi.HOOKS and plan.removed == 0 and plan.added == 4
    assert [(h.function, h.code) for h in plan.hooks] == [
        ("", '#include "test.h"'), ("Second", "    TEST_ENTER();"),
        ("Second", "    TEST_LOG(a);\n    if (a == 7) { return; }")]
    assert _apply(ORIGINAL, plan.hooks) == integrated


def test_an_added_function_is_taken_whole():
    """A plain diff would start it at the closing brace of the one before."""
    new = "void Test_Hook(void)\n{\n    g_x = 9;\n}\n\n"
    integrated = ORIGINAL.replace("void Second", new + "void Second")
    (hook,) = hi.plan_file("a.c", ORIGINAL, integrated).hooks
    assert hook.code.strip() == new.strip() and hook.function == ""
    assert _apply(ORIGINAL, [hook]) == integrated


def test_changed_lines_are_switched_off_and_replaced():
    integrated = ORIGINAL.replace("    if (a > 3) {\n", "    if (a > TEST_LIMIT) {\n").replace(
        "        g_x = 0;\n", "")
    plan = hi.plan_file("a.c", ORIGINAL, integrated)
    assert plan.status == hi.HOOKS and plan.removed == 2
    out = _apply(ORIGINAL, plan.hooks)
    off = [injection.replace_start([x]) for x in ("    if (a > 3) {", "        g_x = 0;")]
    assert off[0] != off[1] and all(x.startswith(hi.OFF) for x in off)
    assert (off[0] + "\n    if (a > 3) {\n#endif\n    if (a > TEST_LIMIT) {\n") in out
    assert (off[1] + "\n        g_x = 0;\n#endif\n    }") in out


def test_what_cant_be_switched_off_is_kept_whole():
    macro = "#define F(x) \\\n    do { \\\n        g(x); \\\n    } while (0)\nint a;\n"
    plan = hi.plan_file("m.h", macro, macro.replace("g(x)", "h(x)"))
    assert plan.status == hi.FILE and "macro or comment" in plan.note
    assert plan.modes() == [hi.FILE, hi.SKIP]
    guard = "#if A\nint a;\n#endif\nint b;\n"
    assert "across an #if" in hi.plan_file("g.c", guard, guard.replace("#if A", "#if B")).note
    assert hi.plan_file("Makefile", "CFLAGS = -O2\n", "CFLAGS = -O0\n").status == hi.FILE
    assert hi.plan_file("test.c", None, "int t;\n").status == hi.NEW


def test_the_same_code_in_many_places_is_still_found():
    block = "    if (x) {\n        y();\n    }\n    z();\n"
    original = "".join(f"void F{n}(void)\n{{\n{block * 3}}}\n" for n in range(5))
    lines = original.split("\n")
    at = 2 + 14 * 3 + 5                              # deep inside F3
    integrated = "\n".join(lines[:at] + ["    TEST();"] + lines[at:])
    plan = hi.plan_file("a.c", original, integrated)
    assert plan.status == hi.HOOKS and plan.hooks[0].function == "F3"
    assert _apply(original, plan.hooks) == integrated


def test_no_difference_that_matters():
    assert hi.plan_file("a.c", ORIGINAL, ORIGINAL) is None
    assert hi.plan_file("a.c", ORIGINAL, ORIGINAL.replace("\n", "\r\n")) is None
    assert hi.plan_file("a.c", ORIGINAL, ORIGINAL.replace(";\n", ";  \n")) is None


def test_random_edits_always_rebuild_or_are_kept_whole():
    rng = random.Random(4)
    pool = ORIGINAL.split("\n") + ["{", "}", "", "    TEST();", "#if T", "#endif", "/* note */", "x = 1; \\"]
    as_hooks = 0
    for _ in range(400):
        b = ORIGINAL.split("\n")
        for _ in range(rng.randint(1, 4)):
            at, kind = rng.randrange(len(b)), rng.random()
            if kind < 0.6:
                b[at:at] = [rng.choice(pool) for _ in range(rng.randint(1, 4))]
            elif kind < 0.8:
                b[at] = rng.choice(pool)
            else:
                del b[at]
        plan = hi.plan_file("a.c", ORIGINAL, "\n".join(b))
        if plan and plan.hooks:
            as_hooks += 1
            assert hi._rebuilds(ORIGINAL, plan.hooks, b)
            if not plan.removed:
                assert [s.rstrip() for s in _apply(ORIGINAL, plan.hooks).split("\n")] == [s.rstrip() for s in b]
        elif plan:
            assert plan.note and plan.text == "\n".join(b)
    assert as_hooks > 200


def test_a_large_generated_file_is_quick():
    lines = [f"#define Rte_Var_{n} {n % 7}" if n % 3 else "" for n in range(120_000)]
    b = lines[:40_000] + ["TEST_A();"] + lines[40_000:90_000] + ["int t;", "int u;"] + lines[90_000:]
    began = time.monotonic()
    plan = hi.plan_file("Rte.c", "\n".join(lines), "\n".join(b))
    assert [h.code for h in plan.hooks] == ["TEST_A();", "int t;\nint u;"]
    assert time.monotonic() - began < 15


@pytest.mark.parametrize("ours,theirs,shift", [
    (["src/a.c", "src/b.c"], ["src/a.c", "src/b.c"], ("", "")),
    (["src/a.c", "src/b.c"], ["Proj/src/a.c", "Proj/src/b.c", "Proj/x/t.c"], ("Proj", "")),
    (["App/src/a.c", "App/src/b.c"], ["src/a.c", "src/b.c"], ("", "App")),
    (["App/a.c"], ["Copy/v2/a.c"], ("Copy/v2", "App")),
    (["a.c"], ["other.c"], ("", ""))])
def test_trees_with_different_roots(ours, theirs, shift):
    assert hi.align(ours, theirs) == shift


def test_two_trees():
    ours = {"src/a.c": ORIGINAL, "src/b.c": "int b;\n", "src/c.c": "int c;\n", "build.mk": "A=1\n"}
    theirs = {"P/src/A.c": "int t;\n" + ORIGINAL, "P/src/b.c": "int b;\n", "P/src/test.c": "int t;\n",
              "P/build.mk": "A=2\n", "P/src/huge.bin": None, "readme.txt": "x"}
    plans, info = hi.compare({p: (lambda t=t: t) for p, t in ours.items()},
                             [(p, lambda t=t: t) for p, t in theirs.items()])
    assert {p.rel_path: p.status for p in plans} == {
        "src/a.c": hi.HOOKS, "src/test.c": hi.NEW, "build.mk": hi.FILE}
    assert info == {"same": 1, "unread": 1, "outside": 1, "missing": 1, "strip": "P", "add": ""}


@pytest.mark.parametrize("name,head", [("macro.c", "WEIRD_MACRO(x) {{\n"), ("a.cpp", "")])
def test_listing_functions_never_goes_round_in_circles(name, head, monkeypatch):
    """The parser and the regex scan each handed a file the parser can't read to
    the other, about a thousand times."""
    from Application_Logic import Logic_Code_Index as ci
    from Application_Logic import Logic_Code_Index_TS as ts
    if not ts.available():
        pytest.skip("tree-sitter not installed")
    calls = []
    real = ts.file_function_list
    monkeypatch.setattr(ts, "file_function_list", lambda *a: calls.append(1) or real(*a))
    found = ci.file_function_list(head + "void Func(void)\n{\n    g();\n    h();\n}\n", name)
    assert [f.name for f in found] == ["Func"] and len(calls) == 1


def test_half_a_replacement_is_never_applied():
    """In a release where one end of it has no place, '#if 0' alone would switch
    off the rest of the file."""
    integrated = ORIGINAL.replace("    if (a > 3) {\n", "    if (a > 4) {\n")
    hooks = [{"id": n, "line_above_code": h.line_above, "line_below_code": h.line_below,
              "injected_code": h.code}
             for n, h in enumerate(hi.plan_file("a.c", ORIGINAL, integrated).hooks)]
    hooks[1].update(line_above_code="gone();", line_below_code="gone_too();")
    text, results = injection.apply_injections(ORIGINAL, hooks)
    assert text == ORIGINAL and [r["applied"] for r in results] == [False, False]


def test_a_hook_next_to_a_replacement_stays_outside_it():
    integrated = ORIGINAL.replace("    if (a > 3) {\n", "    if (a > 4) {\n")
    pair = [{"id": n + 2, "line_above_code": h.line_above, "line_below_code": h.line_below,
             "injected_code": h.code}
            for n, h in enumerate(hi.plan_file("a.c", ORIGINAL, integrated).hooks)]
    lines = ORIGINAL.split("\n")
    at = lines.index("    if (a > 3) {")

    def mine(i, index):
        above, below = injection.anchor_context(lines, index)
        return {"id": i, "line_above_code": above, "line_below_code": below, "injected_code": f"mine{i}();"}
    text, results = injection.apply_injections(ORIGINAL, [mine(1, at), *pair, mine(9, at + 1)])
    assert all(r["applied"] for r in results)
    block = text[text.index("mine1();"):text.index("        g_x = 1;")]
    assert block == ("mine1();\n" + pair[0]["injected_code"] + "\n    if (a > 3) {\n#endif\n    if (a > 4) {\nmine9();\n")


def _hooks(plan, first=1):
    return [{"id": n, "line_above_code": h.line_above, "line_below_code": h.line_below, "injected_code": h.code,
             "function_name": h.function}
            for n, h in enumerate(plan.hooks, first)]


def test_a_replacement_isnt_applied_over_code_a_release_changed():
    old = "void F(void)\n{\n" + "".join(f"    old{n}();\n" for n in range(10)) + "    last();\n}\n"
    plan = hi.plan_file("a.c", old, "void F(void)\n{\n    stub();\n    last();\n}\n")
    newer = old.replace("    old5();\n", "    old5(1);\n    critical_fix();\n")
    text, results = injection.apply_injections(newer, _hooks(plan))
    assert text == newer and [r["reason"] for r in results] == ["changed", "changed"]
    # Comments and blank lines are no change.
    same = old.replace("    old5();\n", "\n    old5(); // now with a comment\n")
    assert all(r["applied"] for r in injection.apply_injections(same, _hooks(plan))[1])


def test_a_hook_in_the_middle_of_replaced_lines_is_a_conflict():
    plan = hi.plan_file("a.c", ORIGINAL, ORIGINAL.replace("    g_x = a;\n    if (a > 3) {\n", "    x();\n"))
    lines = ORIGINAL.split("\n")
    above, below = injection.anchor_context(lines, lines.index("    if (a > 3) {"))
    mine = {"id": 9, "line_above_code": above, "line_below_code": below, "injected_code": "mine();"}
    text, results = injection.apply_injections(ORIGINAL, _hooks(plan) + [mine])
    assert [r["reason"] for r in results] == ["", "", "inside"] and "mine();" not in text


@pytest.mark.parametrize("old,new", [
    # The tester commented a block out, and changed a line with a comment in it.
    ("void F(void)\n{\n    b = 2;\n    a = 1; /* set a */\n    c = 3;\n}\n",
     "void F(void)\n{\n/* off\n    b = 2;\n    a = 1; // set a\n    c = 3;\n*/\n}\n"),
    ("/*/////\n text one\n*/\nint a;\n", "/*/////\n text two\n*/\nint a;\n"),
    ('char *s = "a \\\n  b";\nint a;\n', 'char *s = "a \\\n  c";\nint a;\n')])
def test_no_replacement_inside_a_comment_or_string(old, new):
    plan = hi.plan_file("a.c", old, new)
    assert plan.status == hi.FILE and plan.note


def _file(tmp_path, name, text, codec="cp1252"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode(codec))
    return hi.read_text(str(tmp_path), name)


def test_special_characters_survive(tmp_path):
    from Application_Logic import Logic_Project_Files as pf
    old = 'const char unit[] = "\xb0C";\r\nint a;\r\nint b; /* gr\xf6\xdfe */\r\n'
    new = old.replace("int a;", 'int a;\r\nconst char mu[] = "\xb5";')
    original, integrated = _file(tmp_path, "o/a.c", old), _file(tmp_path, "n/a.c", new)
    plan = hi.plan_file("a.c", original, integrated)
    assert [h.code for h in plan.hooks] == ['const char mu[] = "\xb5";'] and not plan.note
    imported = pf.imported_text((tmp_path / "o" / "a.c").read_bytes())
    assert "\ufffd" in imported
    exact = pf.exact_text(str(tmp_path / "o"), "a.c", imported)
    text, _ = injection.apply_injections(imported, _hooks(plan), exact)
    built = pf.encode_like(text, (tmp_path / "o" / "a.c").read_bytes())
    assert built == new.replace("\r\n", "\n").encode("cp1252")


def test_a_change_of_one_special_character_is_seen(tmp_path):
    original = _file(tmp_path, "o/a.c", 'char u[] = "\xb0";\nint a;\n')
    integrated = _file(tmp_path, "n/a.c", 'char u[] = "\xb5";\nint a;\n')
    plan = hi.plan_file("a.c", original, integrated)
    assert plan.status == hi.HOOKS and plan.removed == 1
    # Only the imported text is left of the original: nothing to compare with.
    assert hi.plan_file("a.c", original.lossy, integrated) is None
    plan = hi.plan_file("a.c", original.lossy, _file(tmp_path, "n/a.c", 'char u[] = "\xb5";\nint a;\nT();\n'))
    assert [h.code for h in plan.hooks] == ["T();"] and "can't be seen" in plan.note


def test_scripts_keep_their_line_ends(tmp_path):
    text = _file(tmp_path, "make.bat", "@echo off\r\ngoto end\r\n:end\r\n")
    assert hi.plan_file("make.bat", None, text).text.count("\r\n") == 3
    assert hi.plan_file("make.bat", "@echo off\ngoto end\n:end\n", text) is None


BODY = "{\n    if (g_on) {\n        limit(3);\n    }\n    done();\n}\n"
TWINS = "int Brake(void)\n" + BODY + "int Wiper(void)\n" + BODY


def test_a_replacement_never_moves_to_another_function():
    def change(fn, n):
        head, tail = TWINS.split(f"int {fn}(void)\n")
        return head + f"int {fn}(void)\n" + tail.replace("limit(3)", f"limit({n})", 1)
    wiper = _hooks(hi.plan_file("a.c", TWINS, change("Wiper", 99)), 1)
    brake = _hooks(hi.plan_file("a.c", TWINS, change("Brake", 50)), 3)
    text, results = injection.apply_injections(TWINS, wiper + brake)
    assert all(r["applied"] for r in results) and text.index("limit(50)") < text.index("limit(99)")
    only_brake = TWINS.split("int Wiper")[0]
    text, results = injection.apply_injections(only_brake, wiper)
    assert text == only_brake and {r["reason"] for r in results} == {"unsure"}


def test_every_byte_of_the_code_page_survives():
    from Application_Logic import Logic_Project_Files as pf
    data = bytes(range(256))
    text, codec = pf.decode_any(data)
    assert codec == "cp1252" and pf.encode_like(text, data) == data
    # A character that isn't in the code page changes nothing else.
    assert pf.encode_like("\xb0C // \u2265 5", b"\xb0C") == b"\xb0C // \xe2\x89\xa5 5"


def test_one_ansi_line_in_a_utf8_file(tmp_path):
    from Application_Logic import Logic_Project_Files as pf
    old = 'char d[] = "\xb0C";\nint a;\n'.encode("utf-8")
    new = old + b"int b; // \xb5s\n"
    for name, data in (("o/a.c", old), ("n/a.c", new)):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)
    plan = hi.plan_file("a.c", hi.read_text(str(tmp_path), "o/a.c"), hi.read_text(str(tmp_path), "n/a.c"))
    assert [h.code for h in plan.hooks] == ["int b; // \xb5s"] and "isn't UTF-8" in plan.note
    assert plan.text.startswith('char d[] = "\xb0C";')
    text, _ = injection.apply_injections(old.decode(), _hooks(plan))
    assert pf.encode_like(text, old).startswith(old)


def test_a_byte_order_mark_stays_at_the_start():
    old, new = "#include \"a.h\"\nint a;\n", "#include \"t.h\"\n#include \"a.h\"\nint a;\n"
    assert hi.plan_file("a.c", old, "\ufeff" + old) is None
    for mark in ("", "\ufeff"):
        plan = hi.plan_file("a.c", mark + old, "\ufeff" + new)
        assert [h.code for h in plan.hooks] == ['#include "t.h"']
        assert injection.apply_injections(mark + old, _hooks(plan))[0] == mark + new


@pytest.mark.parametrize("name,codec", [("a.c", "cp1252"), ("a.c", "utf-8")])
def test_random_files_come_back_byte_for_byte(tmp_path, name, codec):
    from Application_Logic import Logic_Project_Files as pf
    rng = random.Random(11)
    pool = ["int a;", 'char u[] = "\xb0C";', "    f(); // gr\xf6\xdfe", "{", "}", "", "    x = 1;", "    g(\"\xe4\");",
            "/* \xfc */"]
    done = 0
    for n in range(250):
        old = [rng.choice(pool) + (f" // {i}" if rng.random() < .6 else "") for i in range(rng.randint(3, 25))]
        new = list(old)
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(new) + 1)
            new[at:at + rng.randint(0, 1)] = [rng.choice(pool) for _ in range(rng.randint(0, 2))]
        a, b = ("\n".join(x).encode(codec) for x in (old, new))
        (tmp_path / "o").mkdir(exist_ok=True)
        (tmp_path / "n").mkdir(exist_ok=True)
        (tmp_path / "o" / name).write_bytes(a)
        (tmp_path / "n" / name).write_bytes(b)
        plan = hi.plan_file(name, hi.read_text(str(tmp_path / "o"), name), hi.read_text(str(tmp_path / "n"), name))
        if not plan or not plan.hooks:
            continue
        if a.isascii() and not b.isascii():
            assert codec == "utf-8" or "UTF-8" in plan.note      # nothing tells its encoding
            continue
        done += 1
        imported = pf.imported_text(a)
        text, results = injection.apply_injections(imported, _hooks(plan), pf.exact_text(str(tmp_path / "o"), name, imported))
        assert all(r["applied"] for r in results)
        assert pf.encode_like(hi.without_exported_pairs(text), a).split(b"\n") == b.split(b"\n"), n
    assert done > 120


@pytest.mark.parametrize("lines", [1, 2, 3, 4, 6, 9])
@pytest.mark.parametrize("brace", ["\n{\n", " {\n"])
def test_twins_of_any_length(lines, brace):
    body = "".join(f"    s{n}();\n" for n in range(lines // 2)) + "    limit(3);\n" + "".join(
        f"    e{n}();\n" for n in range(lines - lines // 2 - 1)) + "}\n\n"
    fn = lambda name: f"FUNC(void, CODE) {name}(void)" + brace + body
    old = fn("Brake") + fn("Wiper") + fn("Z").replace("limit", "z")
    new = old.replace(fn("Wiper"), fn("Wiper").replace("limit(3)", "limit(99)"))
    hooks = _hooks(hi.plan_file("a.c", old, new))
    assert {h["function_name"] for h in hooks} == {"Wiper"}
    assert all(r["confidence"] == 4 for r in injection.apply_injections(old, hooks)[1])
    without = old.replace(fn("Wiper"), "")
    text, results = injection.apply_injections(without, hooks)
    assert text == without and {r["reason"] for r in results} == {"unsure"}


def test_a_change_elsewhere_in_the_function_is_no_doubt():
    old = "int Only(void)\n{\n    a();\n    b();\n    c();\n    limit(3);\n    d();\n}\n"
    hooks = _hooks(hi.plan_file("a.c", old, old.replace("limit(3)", "limit(9)")))
    longer = old.replace("{\n", "{\n    new1();\n    new2();\n").replace("    a();\n", "")
    text, results = injection.apply_injections(longer, hooks)
    assert all(r["applied"] and r["confidence"] == 4 for r in results) and "limit(9)" in text


def test_an_added_line_in_the_wrong_function_is_marked():
    plan = hi.plan_file("a.c", TWINS, TWINS.replace("int Wiper(void)\n{\n", "int Wiper(void)\n{\n    T();\n"))
    only_brake = TWINS.split("int Wiper")[0]
    assert all(r["confidence"] < 4 for r in injection.apply_injections(only_brake, _hooks(plan))[1])
