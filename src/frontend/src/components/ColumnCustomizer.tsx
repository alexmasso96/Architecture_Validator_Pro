import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { ReleasesResponse, TestColumnMeta } from "../api/types";
import { testMatchColumns, TEST_COLUMN_TYPE } from "../columns";

const SEARCH_TYPES = ["Port Search", "Function Search", "Variable Search"];
const DEP_SUFFIXES = [" (Match)", " (Init)", " (Cyclic)"];

function isDepName(name: string): boolean {
  return name === "Port State" || DEP_SUFFIXES.some((s) => name.endsWith(s));
}

interface TestBinding {
  release_id: number;
  match_col: string;
  strict: boolean;
}
interface Col {
  id: string; // stable: original name for existing cols, "__newN" for added ones
  name: string;
  type: string;
  visible: boolean | null; // null = Auto (Init/Cyclic only)
  width: number;
  // Call-tree Test column created in this session (sent with Apply).
  testBinding?: TestBinding;
  // An existing Test column whose mode was changed here (sent with Apply).
  strict?: boolean;
}
interface Group {
  leader: Col;
  deps: Col[];
}
interface EditorResponse {
  columns: { name: string; type: string; visible: boolean | null; width: number }[];
  locked: string[];
  addable_types: string[];
  test_columns?: TestColumnMeta[];
}

const isInitCyclic = (type: string) => type === "InitColumn" || type === "CyclicColumn";

// Group a flat ordered column list into leader+dependents blocks (Search col +
// its Match/Init/Cyclic; Review Status + Port State; everything else standalone).
// Real layouts keep dependents contiguous after their leader (Qt enforced it).
function group(cols: Col[]): Group[] {
  const groups: Group[] = [];
  let i = 0;
  while (i < cols.length) {
    const c = cols[i];
    const deps: Col[] = [];
    if (SEARCH_TYPES.includes(c.type)) {
      let j = i + 1;
      while (j < cols.length && isDepName(cols[j].name) && cols[j].name.startsWith(`${c.name} (`)) {
        deps.push(cols[j]);
        j++;
      }
      groups.push({ leader: c, deps });
      i = j;
    } else if (c.type === "Review Status") {
      if (i + 1 < cols.length && cols[i + 1].name === "Port State") deps.push(cols[i + 1]);
      groups.push({ leader: c, deps });
      i += 1 + deps.length;
    } else {
      groups.push({ leader: c, deps });
      i++;
    }
  }
  return groups;
}

const flatten = (groups: Group[]): Col[] => groups.flatMap((g) => [g.leader, ...g.deps]);

// The ▦ column customizer (parity §7): add / remove / reorder / rename / hide,
// TC. ID pinned first, dependents follow their leader, reviewed/locked columns
// protected. Renames migrate cell data server-side via PUT /columns {renames}.
export function ColumnCustomizer({
  canEdit,
  onClose,
  onChanged,
  toast,
}: {
  canEdit: boolean;
  onClose: () => void;
  onChanged: () => void;
  toast: (msg: string) => void;
}) {
  const [cols, setCols] = useState<Col[]>([]);
  const [locked, setLocked] = useState<Set<string>>(new Set());
  const [types, setTypes] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [newName, setNewName] = useState("");
  const [newType, setNewType] = useState("Static Text");
  const [renaming, setRenaming] = useState<string | null>(null); // col id
  const [draft, setDraft] = useState("");
  const [dragIdx, setDragIdx] = useState<number | null>(null); // group being dragged
  const [dropIdx, setDropIdx] = useState<number | null>(null); // hovered drop target
  const [justMovedId, setJustMovedId] = useState<string | null>(null); // brief flash
  const newId = useRef(0);
  // Call-tree Test columns: existing bindings (by original name) + the add form.
  const [testMeta, setTestMeta] = useState<Record<string, TestColumnMeta>>({});
  const [releases, setReleases] = useState<{ id: number; name: string }[]>([]);
  const [testFormOpen, setTestFormOpen] = useState(false);
  const [testRelease, setTestRelease] = useState<number | null>(null);
  const [testMatch, setTestMatch] = useState("");
  const [testStrict, setTestStrict] = useState(false);
  const renameRef = useRef<HTMLInputElement>(null);
  // FLIP animation: remember each group row's screen position before a reorder
  // so we can slide rows smoothly to their new spots after React re-renders.
  const groupRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const prevTops = useRef<Map<string, number>>(new Map());

  useEffect(() => {
    (async () => {
      try {
        const r = await api.get<EditorResponse>("/columns/editor");
        setCols(r.columns.map((c) => ({ id: c.name, ...c })));
        setLocked(new Set(r.locked));
        setTestMeta(Object.fromEntries((r.test_columns ?? []).map((t) => [t.name, t])));
        const rel = await api.get<ReleasesResponse>("/releases");
        const usable = rel.releases.filter((x) => x.selectable !== false);
        setReleases(usable.map((x) => ({ id: x.id, name: x.name })));
        setTestRelease(rel.active_release_id ?? usable[0]?.id ?? null);
        setTypes(r.addable_types);
        if (r.addable_types.length) setNewType(r.addable_types[0]);
      } catch (e) {
        toast(`Load columns failed: ${(e as Error).message}`);
      } finally {
        setLoading(false);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && renaming === null) onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose, renaming]);

  useEffect(() => {
    if (renaming !== null) {
      renameRef.current?.focus();
      renameRef.current?.select();
    }
  }, [renaming]);

  // FLIP: after the column order changes, play each moved row from its old
  // position to its new one. We captured the old tops just before setCols().
  useLayoutEffect(() => {
    const prev = prevTops.current;
    if (prev.size === 0) return;
    groupRefs.current.forEach((el, id) => {
      const oldTop = prev.get(id);
      if (oldTop == null) return;
      const delta = oldTop - el.getBoundingClientRect().top;
      if (Math.abs(delta) < 1) return;
      el.style.transition = "none";
      el.style.transform = `translateY(${delta}px)`;
      requestAnimationFrame(() => {
        el.style.transition = "transform 260ms cubic-bezier(0.2, 0.8, 0.2, 1)";
        el.style.transform = "";
      });
    });
    prevTops.current = new Map();
  }, [cols]);

  // Clear the "just moved" highlight once its flash animation has finished.
  useEffect(() => {
    if (justMovedId === null) return;
    const t = setTimeout(() => setJustMovedId(null), 520);
    return () => clearTimeout(t);
  }, [justMovedId]);

  const groups = group(cols);
  const nameTaken = (name: string, exceptId?: string) =>
    cols.some((c) => c.name === name && c.id !== exceptId);

  function uniqueName(base: string): string {
    if (!nameTaken(base)) return base;
    let n = 1;
    while (nameTaken(`${base} (${n})`)) n++;
    return `${base} (${n})`;
  }

  // Binary columns toggle Show/Hide. Init/Cyclic cycle Auto → Show → Hide → Auto.
  function toggleVisible(id: string) {
    setCols((cs) =>
      cs.map((c) => {
        if (c.id !== id) return c;
        if (isInitCyclic(c.type)) {
          const next = c.visible === null ? true : c.visible === true ? false : null;
          return { ...c, visible: next };
        }
        return { ...c, visible: !c.visible };
      }),
    );
  }

  // Snapshot every group row's screen position so the FLIP effect can animate
  // the reorder. Call this immediately before changing the column order.
  function capturePositions() {
    const m = new Map<string, number>();
    groupRefs.current.forEach((el, id) => m.set(id, el.getBoundingClientRect().top));
    prevTops.current = m;
  }

  // Drag-and-drop reorder of whole groups (TC. ID stays pinned at index 0).
  function moveGroupTo(from: number, to: number) {
    if (from <= 0 || to <= 0 || from === to) return;
    capturePositions();
    const g = [...groups];
    const [moved] = g.splice(from, 1);
    const insertAt = Math.max(1, Math.min(from < to ? to - 1 : to, g.length));
    g.splice(insertAt, 0, moved);
    setJustMovedId(moved.leader.id);
    setCols(flatten(g));
  }

  // Step a group one position up (-1) or down (+1) via the arrow buttons.
  function moveGroup(from: number, dir: -1 | 1) {
    const to = from + dir;
    if (from <= 0 || to <= 0 || to >= groups.length) return;
    capturePositions();
    const g = [...groups];
    const [moved] = g.splice(from, 1);
    g.splice(to, 0, moved);
    setJustMovedId(moved.leader.id);
    setCols(flatten(g));
  }

  function commitRename() {
    const id = renaming;
    const next = draft.trim();
    setRenaming(null);
    if (id === null || !next) return;
    const target = cols.find((c) => c.id === id);
    if (!target || next === target.name) return;
    if (next.includes("|")) return toast("Column names cannot contain '|'.");
    const unique = uniqueName(next);
    const old = target.name;
    setCols((cs) =>
      cs.map((c) => {
        if (c.id === id) return { ...c, name: unique };
        // rename dependents that belong to this leader
        if (c.name.startsWith(`${old} (`) && isDepName(c.name)) {
          return { ...c, name: `${unique}${c.name.slice(old.length)}` };
        }
        return c;
      }),
    );
  }

  function deleteGroup(g: Group) {
    const all = [g.leader, ...g.deps];
    if (all.some((c) => locked.has(c.name))) {
      toast("This column is locked (reviewed data) and can't be deleted.");
      return;
    }
    const ids = new Set(all.map((c) => c.id));
    setCols((cs) => cs.filter((c) => !ids.has(c.id)));
  }

  function addColumn() {
    const base = newName.trim();
    if (!base) return;
    if (base.includes("|")) return toast("Column names cannot contain '|'.");
    if (types.includes(newType) === false) return;
    const name = uniqueName(base);
    const mk = (n: string, t: string): Col => ({
      id: `__new${newId.current++}`,
      name: n,
      type: t,
      visible: isInitCyclic(t) ? null : true, // Init/Cyclic default to Auto
      width: 120,
    });
    const added: Col[] = [mk(name, newType)];
    if (SEARCH_TYPES.includes(newType)) {
      added.push(mk(`${name} (Match)`, "Static Text"));
      if (newType === "Port Search" || newType === "Function Search") {
        added.push(mk(`${name} (Init)`, "InitColumn"));
        added.push(mk(`${name} (Cyclic)`, "CyclicColumn"));
      }
    }
    setCols((cs) => [...cs, ...added]);
    setNewName("");
  }

  const matchOptions = testMatchColumns(cols);

  // Changes which calls a Test column counts: all calls, or only the calls the
  // release's object files confirm. Applies to new and existing columns.
  function setTestMode(id: string, strict: boolean) {
    setCols((cs) =>
      cs.map((c) =>
        c.id !== id
          ? c
          : c.testBinding
            ? { ...c, testBinding: { ...c.testBinding, strict } }
            : { ...c, strict },
      ),
    );
  }

  function addTestColumn() {
    if (testRelease === null || !testMatch) return;
    const rel = releases.find((r) => r.id === testRelease);
    if (!rel) return;
    const dup = cols.some(
      (c) =>
        c.type === TEST_COLUMN_TYPE &&
        ((c.testBinding &&
          c.testBinding.release_id === testRelease &&
          c.testBinding.match_col === testMatch) ||
          (testMeta[c.id] &&
            testMeta[c.id].release_id === testRelease &&
            testMeta[c.id].match_col === testMatch)),
    );
    if (dup) return toast(`'${testMatch}' already has a Test column for ${rel.name}.`);
    const base = testMatch.replace(/ \(Match\)$/, "");
    const name = uniqueName(`Test ${rel.name} · ${base}`);
    setCols((cs) => [
      ...cs,
      {
        id: `__new${newId.current++}`,
        name,
        type: TEST_COLUMN_TYPE,
        visible: true,
        width: 130,
        testBinding: { release_id: testRelease, match_col: testMatch, strict: testStrict },
      },
    ]);
    setTestFormOpen(false);
  }

  async function apply() {
    setSaving(true);
    try {
      const renames: Record<string, string> = {};
      for (const c of cols) {
        // existing columns have id === original name; a changed name is a rename
        if (!c.id.startsWith("__new") && c.id !== c.name) renames[c.id] = c.name;
      }
      await api.put("/columns", {
        columns: cols.map((c) => ({
          name: c.name,
          type: c.type,
          visible: c.visible,
          width: c.width,
          ...(c.testBinding
            ? { test_binding: c.testBinding }
            : c.strict !== undefined
              ? { test_binding: { strict: c.strict } }
              : {}),
        })),
        renames,
      });
      const remodeled = cols.filter(
        (c) => c.strict !== undefined && testMeta[c.id] && c.strict !== testMeta[c.id].strict,
      );
      if (remodeled.length) {
        toast(
          `Run ${remodeled.length === 1 ? `"${remodeled[0].name}"` : "those Test columns"} ` +
            "again to update the results with the new mode.",
        );
      }
      onChanged();
      onClose();
    } catch (e) {
      toast(`Save columns failed: ${(e as Error).message}`);
      setSaving(false);
    }
  }

  // Suppress a row drag when the gesture starts on an interactive control
  // (rename / delete buttons) so clicking them never picks up the column.
  const stopDrag = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
  };

  function renderCol(c: Col, isLeader: boolean, g: Group | null, gi = -1) {
    const dep = isDepName(c.name);
    const isLocked = locked.has(c.name);
    const isTcid = c.name === "TC. ID";
    const canRename = canEdit && isLeader && !dep && !isLocked && !isTcid && c.type !== "Review Status";
    const triState = isInitCyclic(c.type);
    // The whole leader row is the drag handle (TC. ID stays pinned at the top).
    const draghandle = isLeader && canEdit && !isTcid && gi > 0 && renaming !== c.id;
    return (
      <div
        className={"cc-col" + (dep ? " dep" : "") + (draghandle ? " cc-draghandle" : "")}
        key={c.id}
        draggable={draghandle || undefined}
        onDragStart={
          draghandle
            ? (e) => {
                setDragIdx(gi);
                e.dataTransfer.effectAllowed = "move";
              }
            : undefined
        }
        onDragEnd={
          draghandle
            ? () => {
                setDragIdx(null);
                setDropIdx(null);
              }
            : undefined
        }
      >
        {triState ? (
          <button
            className={
              "cc-tri " +
              (c.visible === null ? "auto" : c.visible ? "show" : "hide")
            }
            disabled={!canEdit}
            title="Auto = shown only when a row has a value"
            onClick={() => toggleVisible(c.id)}
          >
            {c.visible === null ? "Auto" : c.visible ? "Show" : "Hide"}
          </button>
        ) : (
          <label className="cc-vis">
            <input
              type="checkbox"
              checked={c.visible === true}
              disabled={!canEdit || isTcid}
              onChange={() => toggleVisible(c.id)}
            />
          </label>
        )}
        {renaming === c.id ? (
          <input
            ref={renameRef}
            className="cc-rename"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={commitRename}
            onKeyDown={(e) => {
              if (e.key === "Enter") commitRename();
              if (e.key === "Escape") setRenaming(null);
            }}
          />
        ) : (
          <span className="cc-name" onDoubleClick={() => canRename && (setRenaming(c.id), setDraft(c.name))}>
            {c.name}
          </span>
        )}
        <span className="cc-type">
          {c.type === TEST_COLUMN_TYPE ? "Call-tree Test" : c.type}
        </span>
        {c.type === TEST_COLUMN_TYPE && (
          <span className="cc-testbind" title="Release and Match column this test checks">
            {(() => {
              const b = c.testBinding ?? testMeta[c.id];
              if (!b) return "";
              const relName =
                "release_name" in b
                  ? (b as TestColumnMeta).release_name
                  : releases.find((r) => r.id === b.release_id)?.name ?? "?";
              return `${relName} · ${b.match_col}`;
            })()}
          </span>
        )}
        {c.type === TEST_COLUMN_TYPE && (c.testBinding || testMeta[c.id]) && (() => {
          const meta = testMeta[c.id];
          const strict = c.testBinding?.strict ?? c.strict ?? meta?.strict ?? false;
          // A baselined release can't be tested again, so its results would no
          // longer match the mode shown.
          const frozen = !c.testBinding && !!meta?.is_baselined;
          return (
            <select
              className="cc-testmode"
              value={strict ? "verified" : "all"}
              disabled={!canEdit || frozen}
              draggable={false}
              onDragStart={stopDrag}
              title={
                frozen
                  ? "The release is baselined, so this test can't be run again."
                  : "Which calls count. Verified calls only: only calls confirmed by the " +
                    "release's imported .o files. Run the test again after changing it."
              }
              onChange={(e) => setTestMode(c.id, e.target.value === "verified")}
            >
              <option value="all">All calls</option>
              <option value="verified">Verified calls only</option>
            </select>
          );
        })()}
        {isLocked && <span className="cc-lock" title="Locked — reviewed data">🔒</span>}
        {isLeader && g && !isTcid && (
          <span className="cc-actions">
            {canRename && (
              <button
                className="cc-act"
                title="Rename"
                draggable={false}
                onDragStart={stopDrag}
                onClick={() => (setRenaming(c.id), setDraft(c.name))}
              >
                ✎
              </button>
            )}
            {canEdit && (
              <button
                className="cc-act danger"
                title="Delete column"
                draggable={false}
                onDragStart={stopDrag}
                onClick={() => deleteGroup(g)}
              >
                ✕
              </button>
            )}
          </span>
        )}
      </div>
    );
  }

  return (
    <div className="modal-overlay" onMouseDown={onClose}>
      <div className="modal colcust" onMouseDown={(e) => e.stopPropagation()}>
        <div className="modal-head">Customize Columns</div>

        <div className="cc-body">
          {loading ? (
            <div className="cc-empty">
              <span className="spin" />
              &nbsp;Loading…
            </div>
          ) : (
            groups.map((g, gi) => {
              const pinned = gi === 0; // TC. ID
              return (
                <div
                  className={
                    "cc-group" +
                    (dragIdx === gi ? " dragging" : "") +
                    (dropIdx === gi && dragIdx !== null && dragIdx !== gi ? " dropbefore" : "") +
                    (justMovedId === g.leader.id ? " moved" : "")
                  }
                  key={g.leader.id}
                  ref={(el) => {
                    if (el) groupRefs.current.set(g.leader.id, el);
                    else groupRefs.current.delete(g.leader.id);
                  }}
                  onDragOver={(e) => {
                    if (dragIdx === null || pinned) return;
                    e.preventDefault();
                    if (dropIdx !== gi) setDropIdx(gi);
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    if (dragIdx !== null) moveGroupTo(dragIdx, gi);
                    setDragIdx(null);
                    setDropIdx(null);
                  }}
                >
                  <div className="cc-move">
                    {!pinned && canEdit && (
                      <>
                        <button
                          className="cc-move-btn"
                          title="Move up"
                          disabled={gi <= 1}
                          onClick={() => moveGroup(gi, -1)}
                        >
                          ▲
                        </button>
                        <button
                          className="cc-move-btn"
                          title="Move down"
                          disabled={gi >= groups.length - 1}
                          onClick={() => moveGroup(gi, 1)}
                        >
                          ▼
                        </button>
                      </>
                    )}
                  </div>
                  <div className="cc-cols">
                    {renderCol(g.leader, true, g, gi)}
                    {g.deps.map((d) => renderCol(d, false, null))}
                  </div>
                </div>
              );
            })
          )}
        </div>

        {canEdit && (
          <div className="cc-add">
            <input
              placeholder="New column name…"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && addColumn()}
            />
            <select value={newType} onChange={(e) => setNewType(e.target.value)}>
              {types.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
            <button className="cc-addbtn" onClick={addColumn} disabled={!newName.trim()}>
              ＋ Add
            </button>
            <button
              className="cc-addbtn"
              onClick={() => {
                setTestFormOpen((o) => !o);
                if (!testMatch && matchOptions.length) setTestMatch(matchOptions[0]);
              }}
              title="Add a per-release call-tree test bound to a Match column"
            >
              ＋ Test column…
            </button>
          </div>
        )}
        {canEdit && testFormOpen && (
          <div className="cc-add cc-testform">
            <span className="cc-testlbl">Test</span>
            <select
              value={testMatch}
              onChange={(e) => setTestMatch(e.target.value)}
              title="Match column to test. For a variable column, put required or provided in its title to set the direction."
            >
              {matchOptions.length === 0 && <option value="">No Match columns</option>}
              {matchOptions.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            <span className="cc-testlbl">in release</span>
            <select
              value={testRelease ?? ""}
              onChange={(e) => setTestRelease(e.target.value ? Number(e.target.value) : null)}
            >
              {releases.map((r) => (
                <option key={r.id} value={r.id}>
                  {r.name}
                </option>
              ))}
            </select>
            <label
              className="cc-testlbl"
              title="Count only calls confirmed by the release's imported .o files"
            >
              <input
                type="checkbox"
                checked={testStrict}
                onChange={(e) => setTestStrict(e.target.checked)}
              />{" "}
              verified calls only
            </label>
            <button
              className="cc-addbtn"
              onClick={addTestColumn}
              disabled={!testMatch || testRelease === null}
            >
              Add
            </button>
          </div>
        )}

        <div className="cc-foot">
          {!canEdit && <span className="cc-vo">View-only — open for editing to change columns.</span>}
          <div className="spacer" />
          <button className="scope-btn" onClick={onClose} disabled={saving}>
            Cancel
          </button>
          <button className="save-btn" onClick={apply} disabled={!canEdit || saving || loading}>
            {saving ? "Saving…" : "Apply"}
          </button>
        </div>
      </div>
    </div>
  );
}
