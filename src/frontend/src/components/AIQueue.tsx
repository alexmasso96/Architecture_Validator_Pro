import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { api, ApiError } from "../api/client";
import { useSSE } from "../api/useSSE";
import type { QueueItem, QueueKind, QueueStatus, QueueView } from "../api/types";
import { renderMarkdown } from "../markdown";
import { creditText, tokenText } from "./AgentUsage";

// The overnight queue: AI work that runs one after another while nobody is
// there. Any view adds to it with addToQueue(); ☾ in the title bar opens it.

const START_PREFS = "ai-queue-start";

export async function addToQueue(kind: QueueKind, title: string, params: Record<string, unknown>) {
  const view = await api.post<QueueView>("/ai-queue/items", { kind, title, params });
  const waiting = view.items.filter((i) => i.status === "waiting").length;
  const active = view.run.status === "waiting" || view.run.status === "running";
  return active ? "Added to the overnight queue." : `Added to the overnight queue (${waiting} waiting). Start it with ☾ at the top.`;
}

const WORD: Record<QueueStatus, string> = {
  waiting: "Waiting",
  running: "Running",
  done: "Done",
  partly: "Partly done",
  failed: "Failed",
  stopped: "Stopped",
};
const KIND: Record<QueueKind, string> = {
  generate: "AI Generation",
  target: "Target Tests AI",
  target_run: "Target test run",
};

const clock = (iso?: string | null) => (iso ? iso.slice(11, 16) : "");
/** "at 22:00", or "tomorrow at 22:00". */
const when = (iso?: string | null) =>
  !iso ? "" : `${new Date(iso).toDateString() === new Date().toDateString() ? "" : "tomorrow "}at ${clock(iso)}`;
/** The same for a time that is about to be chosen. Just past it means now, as in
 * run_window() in Logic_AI_Queue.py. */
function startLabel(hhmm: string, stop: string): string {
  const day = 86_400_000;
  const today = (clockTime: string) => {
    const [h, m] = clockTime.split(":").map(Number);
    return new Date().setHours(h, m, 0, 0);
  };
  const now = Date.now();
  const start = today(hhmm);
  const passed = start <= now ? start : start - day; // the last time it was that late
  if (now - passed <= 3 * 3_600_000) {
    let stops = stop ? today(stop) - day : Infinity;
    while (stops <= passed) stops += day;
    if (stops > now) return "Start now";
  }
  return start > now ? `Start at ${hhmm}` : `Start tomorrow at ${hhmm}`;
}
const reason = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

function usageLine(u: QueueItem["usage"]): string {
  if (!u?.input_tokens) return "";
  const credits = u.credits ? creditText({ ai_credits: u.credits }) : "";
  const { input_tokens, output_tokens, cached_tokens } = u;
  return `${credits ? `${credits} · ` : ""}${tokenText({ input_tokens, output_tokens, cached_tokens })}`;
}

/** The title bar's button for the queue, kept up to date, and its window. */
export function AIQueue({ toast, showLabel }: { toast: (m: string) => void; showLabel: boolean }) {
  const [view, setView] = useState<QueueView | null>(null);
  const [open, setOpen] = useState(false);

  const load = useCallback(() => {
    api.get<QueueView>("/ai-queue").then(setView).catch(() => setView(null));
  }, []);
  useEffect(() => {
    load();
  }, [load]);
  useSSE(useCallback((e) => e.event === "ai-queue" && load(), [load]));

  const items = view?.items ?? [];
  const finished = items.filter((i) => i.status !== "waiting" && i.status !== "running").length;
  const state = view?.run.status;
  const about =
    state === "running"
      ? `Working on ${finished + 1} of ${items.length}`
      : state === "waiting"
        ? `Starts ${when(view?.run.start_at)}`
        : items.length
          ? `${finished} finished, ${items.length - finished} waiting`
          : "AI work to do while you're away";

  return (
    <>
      <button
        className="tb-icon ai-queue-button"
        title={`Overnight queue\n${about}`}
        onClick={() => {
          load();
          setOpen(true);
        }}
      >
        <span className={"tb-glyph" + (state === "running" ? " ai-queue-busy" : "")}>☾</span>
        {items.length > 0 && <span className="ai-queue-badge">{items.length}</span>}
        {showLabel && <span className="tb-label">Queue</span>}
      </button>
      {open &&
        view &&
        // The title bar's blur would otherwise confine the window to it.
        createPortal(
          <QueueDialog view={view} setView={setView} toast={toast} onClose={() => setOpen(false)} />,
          document.body,
        )}
    </>
  );
}

function QueueDialog({
  view,
  setView,
  toast,
  onClose,
}: {
  view: QueueView;
  setView: (v: QueueView) => void;
  toast: (m: string) => void;
  onClose: () => void;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const [plan, setPlan] = useState<{ later: boolean; start: string; stop: string; credits: string }>(() => {
    const usual = { later: true, start: "22:00", stop: "07:00", credits: "" };
    try {
      return { ...usual, ...JSON.parse(localStorage.getItem(START_PREFS) || "{}") };
    } catch {
      return usual;
    }
  });
  const [busy, setBusy] = useState(false);
  useEffect(() => localStorage.setItem(START_PREFS, JSON.stringify(plan)), [plan]);

  const { items, run } = view;
  const active = run.status === "waiting" || run.status === "running";
  const waiting = items.filter((i) => i.status === "waiting").length;
  const finished = items.filter((i) => i.status !== "waiting" && i.status !== "running");
  const item = items.find((i) => i.id === selected) ?? items.find((i) => i.status === "running") ?? items[0];
  const usesCopilot = items.some((i) => i.status === "waiting" && i.params.provider_id === "copilot");

  async function act(call: () => Promise<QueueView>) {
    setBusy(true);
    try {
      setView(await call());
    } catch (e) {
      toast(reason(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="modal-overlay confirm-overlay" onClick={onClose}>
      <div className="modal ai-queue" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">Overnight queue</div>
        {items.length === 0 ? (
          <div className="confirm-body">
            Nothing is queued. Add work with <b>Add to queue</b> in AI Generation, or with <b>☾</b> next to
            Send and <b>Queue approved</b> in Target Tests. It runs one after another, now or at a time you
            choose, and the answers are here in the morning.
          </div>
        ) : (
          <div className="ai-queue-body">
            <div className="ai-queue-list">
              {items.map((i) => (
                <button
                  key={i.id}
                  className={"ai-queue-item" + (i.id === item?.id ? " sel" : "")}
                  onClick={() => setSelected(i.id)}
                >
                  <b>{i.title}</b>
                  <span>
                    <span className={`ai-queue-state ${i.status}`}>{WORD[i.status]}</span> · {KIND[i.kind]}
                  </span>
                </button>
              ))}
            </div>
            {item && (
              <div className="ai-queue-detail">
                <div className="ai-queue-detail-head">
                  <span>
                    {[
                      item.params.model as string | undefined,
                      item.started_at &&
                        (item.finished_at
                          ? `${clock(item.started_at)}–${clock(item.finished_at)}`
                          : `since ${clock(item.started_at)}`),
                      usageLine(item.usage),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                  <span className="spacer" />
                  {item.status !== "waiting" && item.status !== "running" && (
                    <button
                      className="tci-mini-btn"
                      disabled={busy}
                      onClick={() => act(() => api.post(`/ai-queue/items/${item.id}/again`, {}))}
                    >
                      Queue again
                    </button>
                  )}
                  {item.status !== "running" && (
                    <button
                      className="tci-mini-btn danger"
                      disabled={busy}
                      onClick={() => act(() => api.del(`/ai-queue/items/${item.id}`))}
                    >
                      Remove
                    </button>
                  )}
                </div>
                {item.error && <div className="ai-queue-error">{item.error}</div>}
                {item.kind === "target" && item.params.allow_target_writes === true && (
                  <div className="ai-queue-error">The AI may change variables on the target for this one.</div>
                )}
                {(item.tests ?? []).map((t) => (
                  <div key={t.id}>
                    <b>{t.key}</b> {t.title}: {t.what}
                  </div>
                ))}
                {item.result && <div className="md" dangerouslySetInnerHTML={{ __html: renderMarkdown(item.result) }} />}
                {item.answer && <div className="md" dangerouslySetInnerHTML={{ __html: renderMarkdown(item.answer) }} />}
                {item.kind === "target" && !item.answer && (
                  <div className="ai-queue-prompt">{String(item.params.prompt)}</div>
                )}
                {item.log.length > 0 && (
                  <details open={item.status !== "done"}>
                    <summary>What it did ({item.log.length} lines)</summary>
                    <pre>{item.log.join("\n")}</pre>
                  </details>
                )}
              </div>
            )}
          </div>
        )}
        <div className="ai-queue-run">
          {active ? (
            <span>
              {run.status === "waiting" ? `Starts ${when(run.start_at)}` : `Running since ${clock(run.began_at)}`}
              {run.stop_at && `, stops ${when(run.stop_at)} at the latest`}. Keep the app and this project open;
              the computer is kept awake.
            </span>
          ) : (
            <>
              {run.note && <div className="ai-queue-error">{run.note}</div>}
              {waiting > 0 && (
                <div className="ai-queue-when">
                  <label>
                    <input type="radio" checked={!plan.later} onChange={() => setPlan({ ...plan, later: false })} /> Start
                    now
                  </label>
                  <label>
                    <input type="radio" checked={plan.later} onChange={() => setPlan({ ...plan, later: true })} /> Start at{" "}
                    <input
                      type="time"
                      className="tci-input"
                      value={plan.start}
                      disabled={!plan.later}
                      onChange={(e) => setPlan({ ...plan, start: e.target.value })}
                    />
                  </label>
                  <label title="Leave empty to let it finish. What is done by then is kept.">
                    Stop at the latest at{" "}
                    <input
                      type="time"
                      className="tci-input"
                      value={plan.stop}
                      onChange={(e) => setPlan({ ...plan, stop: e.target.value })}
                    />
                  </label>
                  {usesCopilot && (
                    <label title="Leave empty for no limit. Checked after every request, so it can go over by one.">
                      Stop after{" "}
                      <input
                        type="number"
                        min="0"
                        className="tci-input ai-queue-credits"
                        placeholder="no limit"
                        value={plan.credits}
                        onChange={(e) => setPlan({ ...plan, credits: e.target.value })}
                      />{" "}
                      credits
                    </label>
                  )}
                </div>
              )}
            </>
          )}
        </div>
        <div className="confirm-foot">
          {finished.length > 0 && (
            <>
              <button
                className="confirm-cancel"
                onClick={() =>
                  api
                    .post<{ path: string }>("/ai-queue/report", {})
                    .then((r) => toast(`Saved ${r.path}`))
                    .catch((e) => toast(reason(e)))
                }
              >
                Save as .md
              </button>
              <button className="confirm-cancel" disabled={busy} onClick={() => act(() => api.post("/ai-queue/clear", {}))}>
                Remove finished
              </button>
            </>
          )}
          <button className="confirm-cancel" onClick={onClose}>
            Close
          </button>
          {active ? (
            <button className="confirm-ok danger" disabled={busy} onClick={() => act(() => api.post("/ai-queue/stop", {}))}>
              Stop the queue
            </button>
          ) : (
            <button
              className="confirm-ok primary"
              disabled={busy || waiting === 0 || (plan.later && !plan.start)}
              onClick={() =>
                act(() =>
                  api.post("/ai-queue/start", {
                    start_at: plan.later ? plan.start : null,
                    stop_at: plan.stop || null,
                    max_credits: usesCopilot && Number(plan.credits) > 0 ? Number(plan.credits) : null,
                  }),
                )
              }
            >
              {plan.later && plan.start ? startLabel(plan.start, plan.stop) : "Start now"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
