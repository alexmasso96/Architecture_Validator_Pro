import { getToken } from "./api/client";

// What happens in the window, for the app log (Preferences → Paths). Clicks by
// the text of what was clicked, messages, errors and freezes; never what is
// typed. Sent in batches, and only while a log folder is set.

interface Entry {
  kind: string;
  text: string;
  at: string;
}

let on = false;
let entries: Entry[] = [];
let timer: number | null = null;

export function uiLog(kind: string, text: string) {
  if (!on || !text) return;
  if (entries.length < 500) entries.push({ kind, text: text.slice(0, 3000), at: new Date().toTimeString().slice(0, 8) });
  if (timer == null) timer = window.setTimeout(() => void send(), 2000);
}

// Not through api/client: a failing log must not log itself.
// `last`: the window closes. Only then keepalive, which allows no more than 64 kB.
async function send(last = false) {
  timer = null;
  let size = 0;
  let n = 0;
  while (n < Math.min(entries.length, 200) && (size += entries[n].text.length * 2 + 60) < 50_000) n++;
  const batch = entries.splice(0, n);
  if (!batch.length) return;
  let pause = 2000;
  try {
    const r = await fetch("/api/log/ui", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${getToken()}` },
      body: JSON.stringify({ entries: batch }),
      keepalive: last,
    });
    if (!r.ok) throw new Error(String(r.status));
    on = (await r.json()).on;
  } catch {
    // The worker is busy or gone.
    entries = [...batch, ...entries].slice(0, 500);
    pause = 15_000;
  }
  if (entries.length && timer == null) timer = window.setTimeout(() => void send(), pause);
}

/** Asks the worker whether to log. Again after the folder was changed. */
export async function refreshUiLog() {
  try {
    const r = await fetch("/api/log/config", { headers: { Authorization: `Bearer ${getToken()}` } });
    on = r.ok && (await r.json()).on;
  } catch {
    on = false;
  }
}

function nameOf(el: Element): string {
  const own = el.getAttribute("aria-label") || el.getAttribute("title") || (el.textContent ?? "");
  return own.replace(/\s+/g, " ").trim().slice(0, 80);
}

export function startUiLog() {
  refreshUiLog().then(() => uiLog("window", `${window.innerWidth}x${window.innerHeight}, ${navigator.userAgent}`));
  document.addEventListener(
    "click",
    (e) => {
      const el = (e.target as Element | null)?.closest?.("button, a, [role=button], [role=tab], label, summary, select");
      if (!el || !on) return;
      const dialog = el.closest(".modal")?.querySelector(".modal-head")?.textContent?.trim().slice(0, 60);
      uiLog("click", `${nameOf(el)}${dialog ? ` (in "${dialog}")` : ""}`);
    },
    true,
  );
  document.addEventListener(
    "change",
    (e) => {
      const el = e.target;
      if (el instanceof HTMLSelectElement) uiLog("choose", el.selectedOptions[0]?.textContent ?? "");
      else if (el instanceof HTMLInputElement && ["checkbox", "radio"].includes(el.type))
        uiLog("tick", `${nameOf(el.closest("label") ?? el)}: ${el.checked ? "on" : "off"}`);
    },
    true,
  );
  window.addEventListener("error", (e) =>
    uiLog("error", `${e.message} at ${e.filename}:${e.lineno}\n${e.error?.stack ?? ""}`),
  );
  window.addEventListener("unhandledrejection", (e) =>
    uiLog("error", `not handled: ${e.reason?.stack ?? e.reason}`),
  );
  const consoleError = console.error;
  console.error = (...args: unknown[]) => {
    uiLog("error", args.map((a) => (a instanceof Error ? (a.stack ?? a.message) : String(a))).join(" "));
    consoleError(...args);
  };
  try {
    // The window doesn't react for this long.
    new PerformanceObserver((list) => {
      for (const t of list.getEntries()) if (t.duration >= 300) uiLog("freeze", `${Math.round(t.duration)} ms`);
    }).observe({ entryTypes: ["longtask"] });
  } catch {
    /* not in this browser */
  }
  window.addEventListener("pagehide", () => void send(true));
}
