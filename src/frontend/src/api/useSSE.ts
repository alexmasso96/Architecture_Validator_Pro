import { useEffect, useRef } from "react";
import { eventsUrl } from "./client";
import type { BusEvent } from "./types";

// One shared SSE subscription (plan §4.1). The worker fans every event
// (db-changed, lock, job progress) over a single /api/events stream. Each event
// arrives as a named SSE event with a JSON data payload.
//
// Every subscriber shares ONE EventSource. The views stay mounted when you
// switch tabs, and the browser allows only six connections to the worker:
// one stream per view would use them all up and every other request would
// hang. The stream is opened by the first subscriber and closed after the last.

type Listener = (e: BusEvent) => void;

const EVENT_NAMES = [
  "db-changed",
  "lock",
  "lock_lost",
  "job",
  "build",
  "sync",
  "target-test",
  "target-debug",
  "ai-queue",
];

const listeners = new Set<Listener>();
let source: EventSource | null = null;
let closeTimer: number | null = null;

function dispatch(type: string, ev: MessageEvent) {
  let data: Record<string, unknown> = {};
  try {
    data = ev.data ? JSON.parse(ev.data) : {};
  } catch {
    /* keep empty */
  }
  const event = { event: type, data };
  // A copy: a listener may unsubscribe while we deliver.
  for (const l of Array.from(listeners)) {
    try {
      l(event);
    } catch (err) {
      console.error("SSE listener failed", err);
    }
  }
}

function open() {
  if (closeTimer !== null) {
    window.clearTimeout(closeTimer);
    closeTimer = null;
  }
  if (source) return;
  const es = new EventSource(eventsUrl());
  for (const name of EVENT_NAMES) {
    es.addEventListener(name, ((ev: MessageEvent) => dispatch(name, ev)) as EventListener);
  }
  // Fallback for unnamed messages.
  es.onmessage = (ev) => dispatch("message", ev);
  source = es;
}

function release() {
  if (listeners.size > 0 || closeTimer !== null) return;
  // Not right away: a view that re-subscribes (new callback, re-mount) would
  // otherwise drop the stream and miss the events sent while it reconnects.
  closeTimer = window.setTimeout(() => {
    closeTimer = null;
    if (listeners.size === 0 && source) {
      source.close();
      source = null;
    }
  }, 1000);
}

export function useSSE(onEvent: (e: BusEvent) => void, enabled = true) {
  const cb = useRef(onEvent);
  cb.current = onEvent;

  useEffect(() => {
    if (!enabled) return;
    const listener: Listener = (e) => cb.current(e);
    listeners.add(listener);
    open();
    return () => {
      listeners.delete(listener);
      release();
    };
  }, [enabled]);
}
