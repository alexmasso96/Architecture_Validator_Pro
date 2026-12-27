import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import { useSSE } from "../api/useSSE";
import type { HookImportMode, HookImportPlan } from "../api/types";
import { FolderPicker } from "./FolderPicker";
import { TextDiff } from "./TextDiff";

const MODE_LABEL: Record<HookImportMode, string> = {
  hooks: "Hooks",
  file: "Whole file",
  new: "New file",
  skip: "Leave out",
};

const reason = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

// Takes the test code out of a copy of the project someone wrote it into: the
// copy is compared with the originals, the user reviews what each file becomes,
// and the result is stored in the test project.
export function HookImport({
  projectId,
  theme,
  unsaved,
  onClose,
  onImported,
}: {
  projectId: number;
  unsaved: string[]; // files of the test project with changes that aren't saved
  theme: "vs" | "vs-dark";
  onClose: () => void;
  onImported: (message: string, paths: string[]) => void;
}) {
  const [folder, setFolder] = useState("");
  const [originalFolder, setOriginalFolder] = useState("");
  const [otherVersion, setOtherVersion] = useState(false);
  const [picking, setPicking] = useState<"folder" | "original" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [progress, setProgress] = useState<string | null>(null); // set while comparing
  const [plan, setPlan] = useState<HookImportPlan | null>(null);
  const [choices, setChoices] = useState<Record<string, HookImportMode>>({});
  const [shown, setShown] = useState<{ path: string; original: string; integrated: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const job = useRef<string | null>(null);

  useEffect(() => {
    api
      .get<{ folder: string; original_folder: string }>(`/injection/projects/${projectId}/integrated`)
      .then((r) => {
        setFolder((f) => f || r.folder);
        setOriginalFolder((f) => f || r.original_folder);
        if (r.original_folder) setOtherVersion(true);
      })
      .catch(() => {});
  }, [projectId]);

  // A comparison still running when the dialog closes has nobody to show it to.
  useEffect(
    () => () => {
      if (job.current) api.post(`/jobs/${job.current}/cancel`, {}).catch(() => {});
    },
    [],
  );

  const settle = useCallback(
    (d: { status?: string; error?: string | null; message?: string; result?: unknown }) => {
      if (d.status === "running") setProgress(d.message || "Comparing…");
      if (d.status !== "done" && d.status !== "failed" && d.status !== "cancelled") return;
      job.current = null;
      setProgress(null);
      if (d.status === "done") {
        const p = d.result as HookImportPlan;
        setPlan(p);
        setChoices(Object.fromEntries(p.files.map((f) => [f.rel_path, f.mode])));
      } else setError(d.error || "The comparison was stopped.");
    },
    [],
  );

  useSSE(
    useCallback(
      (e) => {
        if (e.event === "job" && e.data?.job_id === job.current && job.current)
          settle(e.data as Parameters<typeof settle>[0]);
      },
      [settle],
    ),
  );

  async function compare() {
    setError(null);
    setProgress("Comparing…");
    try {
      const r = await api.post<{ job_id: string }>(`/injection/projects/${projectId}/integrated/compare`, {
        folder: folder.trim(),
        original_folder: otherVersion ? originalFolder.trim() : "",
      });
      job.current = r.job_id;
      // A small project can be done before its id was known here.
      settle(await api.get(`/jobs/${r.job_id}`));
    } catch (e) {
      setProgress(null);
      setError(reason(e));
    }
  }

  async function show(path: string) {
    if (!plan) return;
    try {
      const r = await api.get<{ original: string; integrated: string }>(
        `/injection/projects/${projectId}/integrated/${plan.plan_id}/file?rel_path=${encodeURIComponent(path)}`,
      );
      setShown({ path, ...r });
    } catch (e) {
      setError(reason(e));
    }
  }

  async function apply() {
    if (!plan) return;
    const written = new Set([
      ...plan.info.last.file_names,
      ...plan.files.map((f) => f.rel_path).filter((p) => ["file", "new"].includes(choices[p])),
    ]);
    const lost = unsaved.filter((p) => written.has(p));
    if (lost.length && !window.confirm(`Your unsaved changes to these files will be lost:\n${lost.join("\n")}\n\nImport anyway?`))
      return;
    setSaving(true);
    setError(null);
    try {
      const r = await api.post<{ hooks: number; files: number; paths: string[] }>(
        `/injection/projects/${projectId}/integrated/${plan.plan_id}/apply`,
        { choices },
      );
      onImported(`Imported ${r.hooks} hook(s) and ${r.files} file(s)`, r.paths);
    } catch (e) {
      setSaving(false);
      setError(reason(e));
    }
  }

  const count = (m: HookImportMode) =>
    plan?.files.filter((f) => choices[f.rel_path] === m).length ?? 0;
  const hooks = plan?.files.reduce((n, f) => n + (choices[f.rel_path] === "hooks" ? f.hooks : 0), 0) ?? 0;
  const files = count("file") + count("new");
  const last = plan?.info.last;

  if (picking)
    return (
      <FolderPicker
        mode="folder"
        title={
          picking === "folder"
            ? "The folder that has the test code in it"
            : "The version the test code was written into"
        }
        onCancel={() => setPicking(null)}
        onConfirm={(path) => {
          (picking === "folder" ? setFolder : setOriginalFolder)(path);
          setPicking(null);
        }}
      />
    );

  return (
    <div className="modal-overlay confirm-overlay">
      <div className={"modal hook-import" + (plan ? " wide" : "")}>
        <div className="modal-head">Hooks from integrated sources</div>
        {!plan ? (
          <div className="confirm-body">
            <p>
              For test code that was written outside the app, into a copy of the project. The copy is
              compared with the originals, and what was added becomes hooks. Neither folder is changed.
            </p>
            <label className="tci-dest">
              <span>Folder with the test code in it</span>
              <span className="hook-import-pick">
                <input className="tci-input grow" value={folder} onChange={(e) => setFolder(e.target.value)} />
                <button className="tci-mini-btn" onClick={() => setPicking("folder")}>
                  Choose…
                </button>
              </span>
            </label>
            <fieldset className="hook-import-base" disabled={progress != null}>
              <legend>Compare with</legend>
              <label>
                <input type="radio" checked={!otherVersion} onChange={() => setOtherVersion(false)} /> The
                active release's source
              </label>
              <label>
                <input type="radio" checked={otherVersion} onChange={() => setOtherVersion(true)} /> Another
                folder, if the test code was written into a different version
              </label>
              {otherVersion && (
                <span className="hook-import-pick">
                  <input
                    className="tci-input grow"
                    value={originalFolder}
                    placeholder="The same version, without the test code"
                    onChange={(e) => setOriginalFolder(e.target.value)}
                  />
                  <button className="tci-mini-btn" onClick={() => setPicking("original")}>
                    Choose…
                  </button>
                </span>
              )}
            </fieldset>
            {progress && <div className="tci-empty">{progress}</div>}
            {error && <div className="tci-empty err">{error}</div>}
          </div>
        ) : (
          <div className="hook-import-review">
            <div className="hook-import-list">
              {plan.files.length === 0 && (
                <div className="tci-empty">
                  Nothing differs: {plan.info.same} file(s) are the same. If that's unexpected, the
                  release's source may have been imported with the test code already in it.
                </div>
              )}
              {plan.files.map((f) => (
                <div
                  key={f.rel_path}
                  className={"hook-import-row" + (shown?.path === f.rel_path ? " sel" : "")}
                >
                  <button className="hook-import-file" title={f.rel_path} onClick={() => show(f.rel_path)}>
                    <b>{f.rel_path.split("/").pop()}</b>
                    <span>{f.rel_path.split("/").slice(0, -1).join("/")}</span>
                  </button>
                  <span className="hook-import-count">
                    <span className="add">+{f.added}</span>
                    {f.removed > 0 && <span className="del"> −{f.removed}</span>}
                  </span>
                  <select
                    className="tci-select"
                    value={choices[f.rel_path]}
                    onChange={(e) =>
                      setChoices((c) => ({ ...c, [f.rel_path]: e.target.value as HookImportMode }))
                    }
                  >
                    {f.modes.map((m) => (
                      <option key={m} value={m}>
                        {m === "hooks" ? `${f.hooks} hook${f.hooks === 1 ? "" : "s"}` : MODE_LABEL[m]}
                      </option>
                    ))}
                  </select>
                  {(f.note || f.warning) && (
                    <div className={"hook-import-note" + (f.warning ? " warn" : "")}>
                      {[f.warning, f.note].filter(Boolean).join(" ")}
                    </div>
                  )}
                </div>
              ))}
            </div>
            <div className="hook-import-diff">
              {shown ? (
                <TextDiff
                  language="c"
                  theme={theme}
                  original={shown.original}
                  modified={shown.integrated}
                  options={{ renderSideBySide: false, hideUnchangedRegions: { enabled: true } }}
                />
              ) : (
                <div className="tci-empty">Click a file to see what was changed in it.</div>
              )}
            </div>
            <div className="hook-import-info">
              {plan.info.same} file(s) are the same.
              {plan.info.missing > 0 &&
                ` ${plan.info.missing} original(s) aren't in the folder, and stay as they are.`}
              {plan.info.unread > 0 && ` ${plan.info.unread} couldn't be compared (binary, or not UTF-8 text).`}
              {plan.info.outside > 0 && ` ${plan.info.outside} are outside the source folder and were left out.`}
              {last && last.hooks + last.files > 0 && (
                <div>
                  This replaces the last import ({last.hooks} hook(s), {last.files} file(s)). Hooks and
                  files you made here stay.
                </div>
              )}
              {last && last.edited.length > 0 && (
                <div className="err">
                  You changed these since the last import, and those changes will be lost:{" "}
                  {last.edited.slice(0, 5).join(", ")}
                  {last.edited.length > 5 && ` and ${last.edited.length - 5} more`}
                </div>
              )}
              {error && <div className="err">{error}</div>}
            </div>
          </div>
        )}
        <div className="confirm-foot">
          {plan && (
            <button
              className="confirm-cancel"
              disabled={saving}
              onClick={() => {
                setPlan(null);
                setShown(null);
                setError(null);
              }}
            >
              Back
            </button>
          )}
          <button className="confirm-cancel" disabled={saving} onClick={onClose}>
            Cancel
          </button>
          {plan ? (
            <button
              className="confirm-ok primary"
              disabled={saving || hooks + files === 0}
              onClick={apply}
            >
              Import {hooks} hook(s) and {files} file(s)
            </button>
          ) : (
            <button
              className="confirm-ok primary"
              disabled={progress != null || !folder.trim() || (otherVersion && !originalFolder.trim())}
              onClick={compare}
            >
              {progress != null ? "Comparing…" : "Compare"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
