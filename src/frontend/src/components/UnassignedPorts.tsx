import { useCallback, useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import { useSSE } from "../api/useSSE";
import type { ModelInfo, ModelsResponse } from "../api/types";

/** The table had ports, but no release was open. */
export const keptMessage = (release: string) =>
  `The ports in the table belonged to no release. They're kept as “${release}”.`;

interface Unassigned {
  release_id: number;
  release: string;
  is_baseline: boolean;
  ports: number;
  examples: string[];
  /** The app's own choice, to be checked. Null: it couldn't tell. */
  model_id: number | null;
}

// Up to version 3.4 a release kept one list of ports without saying of which
// model. The app gives each list to the model it clearly fits
// (Logic_Release_Rows.py). This asks about the others, and shows what it chose:
// that version could also mix the models up, and only the user knows.
export function UnassignedPorts({ canEdit, toast }: { canEdit: boolean; toast: (m: string) => void }) {
  const [items, setItems] = useState<Unassigned[]>([]);
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [picked, setPicked] = useState<Record<number, string>>({});

  const load = useCallback(() => {
    api
      .get<{ releases: Unassigned[] }>("/releases/unassigned-ports")
      .then((r) => setItems(r.releases))
      .catch(() => setItems([]));
  }, []);
  useEffect(() => {
    load();
    api
      .get<ModelsResponse>("/models")
      .then((r) => setModels(r.models.filter((m) => !m.is_deleted)))
      .catch(() => {});
  }, [load]);
  useSSE(useCallback((e) => e.event === "db-changed" && load(), [load]));

  async function assign(item: Unassigned, modelId: number | null, replace = false) {
    try {
      const r = await api.post<{ releases: Unassigned[] }>(`/releases/${item.release_id}/assign-ports`, {
        model_id: modelId,
        replace,
      });
      setItems(r.releases);
    } catch (e) {
      const why = e instanceof ApiError ? e.detail : (e as Error).message;
      if (!replace && why.includes("already has ports")) {
        if (window.confirm(`${why}\n\nReplace them with this list?`)) await assign(item, modelId, true);
      } else toast(why);
    }
  }

  async function confirmAll(list: Unassigned[]) {
    for (const i of list) await assign(i, i.model_id);
  }

  if (items.length === 0) return null;
  const unclear = items.filter((i) => i.model_id == null);
  const chosen = items.filter((i) => i.model_id != null);
  return (
    <div className="unassigned-ports">
      {unclear.length > 0 && (
        <p>
          <b>Whose ports are these?</b> An older version of the app stored the ports of these releases without the
          model they belong to, and it isn't clear from the names. Nothing is lost: choose the model.
        </p>
      )}
      {unclear.map((i) => row(i))}
      {chosen.length > 0 && (
        <p>
          <b>Are these right?</b> The app chose the model by the port names. Change any that are wrong.{" "}
          <button className="scope-btn sm" disabled={!canEdit} onClick={() => confirmAll(chosen)}>
            All right
          </button>
        </p>
      )}
      {chosen.map((i) => row(i))}
    </div>
  );

  function row(i: Unassigned) {
    const value = picked[i.release_id] ?? (i.model_id == null ? "" : String(i.model_id));
    return (
      <div key={i.release_id} className="unassigned-row">
        <span>
          <b>{i.release}</b>: {i.ports} port{i.ports === 1 ? "" : "s"}
          <small>
            {i.examples.join(", ")}
            {i.ports > i.examples.length ? ", …" : ""}
          </small>
        </span>
        <select
          className="cl-release-select"
          value={value}
          disabled={!canEdit}
          onChange={(e) => setPicked((p) => ({ ...p, [i.release_id]: e.target.value }))}
        >
          <option value="">Choose the model…</option>
          {models.map((m) => (
            <option key={m.id} value={m.id}>
              {m.name}
            </option>
          ))}
        </select>
        <button className="scope-btn sm" disabled={!canEdit || !value} onClick={() => assign(i, Number(value))}>
          {i.model_id != null && value === String(i.model_id) ? "Right" : "Assign"}
        </button>
        {i.model_id == null && (
          <button
            className="scope-btn sm"
            disabled={!canEdit}
            title="Hides the question. The list stays in the project file."
            onClick={() => assign(i, null)}
          >
            Not needed
          </button>
        )}
      </div>
    );
  }
}
