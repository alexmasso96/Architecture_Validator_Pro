"""
Overnight queue: does the work of its entries.

The run is one background job (``ai_queue``), which also does the waiting for the
start time, so the computer is kept awake from the moment it's scheduled. While
it runs the project can't be closed or switched.

Nobody is watching, so the AI never gets to flash the ECU here, only approved
target tests are run, and the target is released after each entry.
"""
from __future__ import annotations

import datetime
import os
import threading
from typing import Callable, Dict

from Application_Logic import Logic_AI_Chat_History as history
from Application_Logic import Logic_AI_Queue as q
from Application_Logic import Logic_Target_Tests as tt

from .jobs import JobManager
from .state import AppState, ProjectError

UNATTENDED = """# NOBODY IS THERE
This runs overnight. Nobody can answer a question or continue the conversation, so don't ask and don't offer: decide yourself, say what you assumed, and finish the work. When something is missing or fails, do as much as is possible without it and say exactly what is missing."""


def queue_for(state: AppState) -> q.Queue:
    state.require_open()
    return q.Queue(history.project_key(state.shared_path))


def view(state: AppState) -> Dict:
    """The queue as it is. A run of this app is alive, whatever its heartbeat says:
    it's late right after the computer slept."""
    queue = queue_for(state)
    return queue.read() if state.queue_job else queue.view()


def make_handler(state: AppState, jobs: JobManager):
    def handler(params: dict, progress: Callable[..., None], cancel: threading.Event):
        from Application_Logic.Logic_Sleep_Guard import prevent_sleep

        def parse(name):
            return datetime.datetime.fromisoformat(params[name]) if params.get(name) else None
        # The project is held open by the router, before the job starts.
        try:
            queue = queue_for(state)
            stop = q.StopSignal(cancel, parse("stop_at"), params.get("max_credits"),
                                lambda: "" if state.db is not None and state.db.is_open
                                else "The project was closed.")
            with prevent_sleep("Architecture Validator Pro is running its overnight queue"):
                return q.run_queue(
                    queue, lambda item, s, log: WORK[item["kind"]](state, jobs, item, s, log),
                    stop, parse("start_at"), progress=progress,
                    changed=lambda: state.bus.publish("ai-queue", {}))
        finally:
            state.hold_open = state.queue_job = ""
            state.bus.publish("ai-queue", {"finished": True})
    return handler


def _usage_adder(usage: Dict, stop: q.StopSignal):
    def add(u: Dict) -> None:
        for k in ("input_tokens", "output_tokens", "cached_tokens", "credits"):
            if u.get(k):
                usage[k] = usage.get(k, 0) + u[k]
        stop.credits += u.get("credits") or 0
    return add


def _require_provider(item) -> None:
    from Application_Logic import Logic_AI_Providers as providers
    provider = providers.get_provider(item["params"]["provider_id"])
    if not provider.is_configured():
        raise ProjectError(f"{provider.label} isn't set up any more (Preferences → AI Settings).")


class _CopilotCost:
    """What an attempt cost when Copilot doesn't say so with each reply: the
    difference in the account's balance."""

    def __init__(self, item, usage: Dict, stop: q.StopSignal):
        self.on = item["params"]["provider_id"] == "copilot"
        self.usage, self.stop, self.told = usage, stop, usage.get("credits", 0)
        self.before = self._balance()

    def _balance(self):
        from .routers import ai
        return ai._quota_before("copilot") if self.on else None

    def settle(self, delta: Dict = None) -> None:
        """Count what was used since the last time."""
        if not self.on:
            return
        if self.usage.get("credits", 0) != self.told:
            self.on = False                           # each reply says it
            self.stop.note = ""
            return
        if delta is None:
            from .routers import ai
            try:
                balance = ai._fetch_quota("copilot")
                delta = ai._quota_delta(self.before, balance)
                self.before = balance or self.before
            except Exception:  # noqa: BLE001 — not knowing the cost must not cost the result
                delta = {}
        spent = sum(delta.values())
        if spent:
            self.usage["credits"] = self.told = self.usage.get("credits", 0) + spent
            self.stop.credits += spent
            self.stop.note = ""
        elif self.stop.max_credits and self.usage.get("input_tokens") and not self.told:
            self.stop.note = ("Copilot didn't say what this cost, so the limit of "
                              f"{self.stop.max_credits:g} credits couldn't be applied.")


def _free_target(stop: q.StopSignal, log, patience_s: float = 1800, take=lambda: None) -> None:
    """Wait until nobody uses the target: someone may still be working. ``take``
    then takes it, before someone else does."""
    from .target_session import free_target
    waited = 0
    while True:
        try:
            free_target()
            return take()
        except ProjectError as e:
            if waited >= patience_s:
                raise
            if not waited:
                log(f"{e} The queue goes on when it's free.")
            waited += 5
            if stop.wait(5):
                raise


def _generate(state, jobs, item, stop, log) -> Dict:
    _require_provider(item)
    # "_…" keys live as long as the entry runs: an attempt adds to the one before.
    usage: Dict = item.setdefault("_usage", {})
    written = item.setdefault("_written", [0])
    cost = _CopilotCost(item, usage, stop)
    params = {**item["params"], "usage_cb": _usage_adder(usage, stop),
              "case_over_cb": lambda: cost.settle() if stop.max_credits else None}
    try:
        r = jobs.handler("generate_tests")(params, lambda msg, percent=None: log(msg), stop)
    except Exception as e:
        cost.settle()
        e.queue_fields = {"usage": usage}
        raise
    cost.settle()
    written[0] += r["cases"]
    item["_path"] = r["output_path"] or item.get("_path")
    done = set(r["done_ids"])
    # Against what was asked for: the design file may have been edited since.
    asked = item["params"]["test_case_ids"]
    gone = item.setdefault("_gone", [])
    gone += [i for i in asked if i not in r["found_ids"]]
    rest = [i for i in asked if i not in done and i not in gone]
    out = {"usage": usage, "error": "",
           "status": q.DONE if not rest and not gone else q.PARTLY if written[0] else q.FAILED,
           "result": (f"{written[0]} test design(s) written to `{item['_path']}`"
                      if item["_path"] else "")}
    if rest:
        out["error"] = f"{len(rest)} test case(s) are missing" + (
            ": " + "; ".join(f"{f['title']}: {f['error']}" for f in r["failed"][:5]) if r["failed"] else "")
        out.update(retry=bool(r["failed"]), retry_params={"test_case_ids": rest})
    if gone:
        out["error"] = " ".join(filter(None, [
            out["error"], f"{len(gone)} test case(s) are no longer in the design file: "
            + ", ".join(str(i).partition(":")[2] for i in gone[:5])]))
    return out


def _target(state, jobs, item, stop, log) -> Dict:
    from .routers import ai
    from .target_session import LEASE, QUEUE_SESSION
    _require_provider(item)
    db = state.require_open()
    usage: Dict = item.setdefault("_usage", {})
    add = _usage_adder(usage, stop)
    changed: Dict[int, str] = item.setdefault("_changed", {})
    before = {t["id"] for t in db.list_target_tests()}

    def emit(kind, payload):
        if kind == "usage":
            add(payload)
        elif kind == "credits":
            cost.settle(payload.get("delta") or {})
        elif kind == "tool":
            args = payload.get("args")
            values = args.values() if isinstance(args, dict) else []
            log(f"{payload['name']} {', '.join(str(v) for v in values)}"[:200].replace("\n", " "))
        elif kind == "tool_result" and payload.get("error"):
            log(f"  {payload['preview'][:200]}")

    body = ai.ChatBody(**{**item["params"], "live_target": True, "allow_target_flash": False,
                          "messages": [{"role": "user", "content": item["params"]["prompt"]}]})
    cost = _CopilotCost(item, usage, stop)
    # The target is this entry's from the start. The AI reads the code first, and
    # someone else could take it meanwhile.
    with QUEUE_SESSION.turn(stop.is_set):
        try:
            _free_target(stop, log, take=lambda: LEASE.acquire(QUEUE_SESSION.who))
            answer = ai.run_turn(state, body, emit, stop.is_set, extra_system=UNATTENDED,
                                 session=QUEUE_SESSION,
                                 on_test_change=lambda tid: changed.setdefault(
                                     tid, "change proposed" if tid in before else "new draft"))
        except Exception as e:
            e.queue_fields = {"usage": usage, "tests": _tests(db, changed)}
            raise
        finally:
            QUEUE_SESSION.close()
    return {"status": q.DONE, "answer": answer, "usage": usage, "tests": _tests(db, changed), "error": ""}


def _tests(db, changed: Dict[int, str]) -> list:
    out = []
    for tid, what in changed.items():
        t = db.get_target_test(tid)
        if t:
            out.append({"id": tid, "key": t.get("test_key") or str(tid), "title": t.get("title") or "",
                        "what": what})
    return out


def _target_run(state, jobs, item, stop, log) -> Dict:
    db = state.require_edit()
    ids, left = [], []
    for tid in item["params"]["test_ids"]:
        t = db.get_target_test(tid)
        if t is not None and tt.status_of(t) == tt.STATUS_APPROVED:
            ids.append(tid)
        else:
            left.append(t["test_key"] or str(tid) if t else str(tid))
    if left:
        log(f"Not run, because not approved any more: {', '.join(left)}")
    if not ids:
        raise ProjectError("None of the tests is approved any more.")
    _free_target(stop, log)
    r = jobs.handler("target_test_run")(
        {"test_ids": ids, "release_id": item["params"].get("release_id")},
        lambda msg, percent=None: log(msg), stop)
    rows = []
    for x in r["results"]:
        t = db.get_target_test(x["test_id"])
        rows.append({"id": x["test_id"], "key": t["test_key"] or str(t["id"]), "title": t["title"],
                     "what": x["verdict"] + (f" ({x['message']})" if x["message"] else "")})
    missing = len(left) + len(r["not_run"])
    return {"status": q.PARTLY if missing else q.DONE, "tests": rows,
            "error": f"{missing} test(s) weren't run." if missing else ""}


WORK = {q.GENERATE: _generate, q.TARGET: _target, q.TARGET_RUN: _target_run}


def save_report(state: AppState) -> str:
    """The results as a Markdown file next to the generated designs."""
    from Application_Logic import Logic_AI_Context as ctx
    path = state.shared_path or state.project_path
    folder = ctx.hlt_output_dir(path)
    os.makedirs(folder, exist_ok=True)
    data = view(state)
    day = ((data["run"] or {}).get("began_at") or q.iso(q.now()))[:16].replace("T", " ").replace(":", "-")
    target = os.path.join(folder, f"Overnight results {day}.md")
    with open(target, "w", encoding="utf-8") as f:
        f.write(q.report(data, os.path.splitext(os.path.basename(path))[0]))
    return target
