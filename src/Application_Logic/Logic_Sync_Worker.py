"""
Sync Worker (#16)
=================
A separate background applet that keeps each tracked project's local copy and
shared copy in step, whether or not the app is running. The user can add it to
their startup apps. It polls only the small manifest, opens a database only when
something changed, and needs no password.

Because it's always there, it also watches each project's lock, so a stopped
session's lock is known to be stale before anyone tries to open the project, and
it's where the change log is read, so the app stays clean.

The app and the worker talk through small files in ``<app data>/sync/<uuid>/``,
so it needs no port and works with the app closed:

    status.json    worker → app   the state shown in the UI
    hold.json      worker → app   a pull is about to start, so reads must stop
    hold.ack       app → worker   reads have stopped
    session.json   app → worker   the project is open here, and how
    push.request   app → worker   Save was pressed, or the session is closing
    lock_watch.json  worker → app   when the lock's current bytes were first seen
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from . import Logic_Sync_Engine as engine
from .Logic_File_Locking import FileLockManager

logger = logging.getLogger(__name__)

TRACKED_FILE = "tracked.json"
PID_FILE = "worker.pid"
FORMAT_FILE = "worker.format"      # which project format the worker knows
CLAIM_FILE = "worker.claim"
STATUS_FILE = "status.json"
HOLD_FILE = "hold.json"
HOLD_ACK = "hold.ack"
SESSION_FILE = "session.json"
PUSH_REQUEST = "push.request"
LOCK_WATCH = "lock_watch.json"
SYNC_NOW = "sync.now"
# Written by the updater: finish this pass, then exit so the app can be replaced.
QUIT_REQUEST = "quit.request"

POLL_SECONDS = 30
LOOP_SECONDS = 2
HOLD_WAIT_SECONDS = 5
# "Sync now" looks busy at least this long, so the user sees that it checked.
MIN_CHECK_SECONDS = 2.5

STATE_SYNCED = "synced"
STATE_PULLING = "pulling"
STATE_PUSHING = "pushing"
STATE_COPYING = "copying"
STATE_CHECKING = "checking"
BUSY_STATES = (STATE_PULLING, STATE_PUSHING, STATE_COPYING, STATE_CHECKING)
STATE_OFFLINE = "offline"
STATE_CONFLICT = "conflict"
STATE_BLOCKED = "blocked"

NO_CHANGES = "No new changes"
SYNCED_NOW = "Changes synced"


# ----------------------------------------------------------------------
# Small files
# ----------------------------------------------------------------------
def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(temp, path)


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ----------------------------------------------------------------------
# The tracked list
# ----------------------------------------------------------------------
class SyncStore:
    """The worker's folder: which projects are tracked, and each one's files."""

    def __init__(self, root: str) -> None:
        self.root = root

    def tracked(self) -> list:
        return read_json(os.path.join(self.root, TRACKED_FILE), []) or []

    def _save(self, entries: list) -> None:
        write_json(os.path.join(self.root, TRACKED_FILE), entries)

    def find(self, remote: str) -> Optional[dict]:
        wanted = os.path.normcase(os.path.abspath(remote))
        return next((e for e in self.tracked()
                     if os.path.normcase(os.path.abspath(e["remote"])) == wanted), None)

    def project_dir(self, project_uuid: str) -> str:
        return os.path.join(self.root, project_uuid)

    def control(self, entry: dict, name: str) -> str:
        return os.path.join(self.project_dir(entry["project_uuid"]), name)

    def add(self, remote: str, username: str, progress=None) -> dict:
        """Tracks a shared database, preparing it if it was copied there by hand."""
        existing = self.find(remote)
        if existing:
            return existing
        if not os.path.isfile(remote):
            raise engine.SyncError(f"No such file: {remote}")
        if engine.read_manifest(remote) is None:
            engine.adopt_remote(remote, username, progress)
        project_uuid = engine.project_uuid_of(remote)
        if not project_uuid:
            raise engine.SyncBlocked("This file isn't a project database.")
        entry = {"project_uuid": project_uuid, "remote": remote,
                 "name": os.path.basename(remote),
                 "local": os.path.join(self.project_dir(project_uuid),
                                       os.path.basename(remote))}
        self._save([*self.tracked(), entry])
        return entry

    def remove(self, project_uuid: str) -> None:
        """Stops tracking. Both copies stay where they are."""
        self._save([e for e in self.tracked() if e["project_uuid"] != project_uuid])

    def status(self, entry: dict) -> dict:
        return read_json(self.control(entry, STATUS_FILE), {}) or {}

    def session(self, entry: dict) -> Optional[dict]:
        session = read_json(self.control(entry, SESSION_FILE))
        if session and _alive(session.get("pid", 0)):
            return session
        return None


def _alive(pid: int) -> bool:
    return FileLockManager.is_process_alive(pid, socket.gethostname())


# ----------------------------------------------------------------------
# The worker
# ----------------------------------------------------------------------
class SyncWorker:
    def __init__(self, store: SyncStore, username: str, poll_seconds: float = POLL_SECONDS,
                 hold_wait: float = HOLD_WAIT_SECONDS,
                 min_check: float = MIN_CHECK_SECONDS) -> None:
        self.store = store
        self.username = username
        self.poll_seconds = poll_seconds
        self.hold_wait = hold_wait
        self.min_check = min_check
        self._next_poll: dict = {}
        self._blocked: set = set()
        self._kept: dict = {}        # per project: its files' state, and the conflict copy
        self._active = 0
        self._wake = threading.Event()
        # During "Sync now", the synced statuses wait until it has looked busy
        # long enough. Keyed by project, with what each one moved.
        self._held: Optional[dict] = None
        self._moved: set = set()
        # Told the result of a "Sync now", such as NO_CHANGES. The tray shows it.
        self.on_checked = None

    @property
    def active(self) -> bool:
        """Whether data is moving right now. The tray animates while it is."""
        return self._active > 0

    @contextmanager
    def _working(self, entry: Optional[dict] = None):
        self._active += 1
        if entry is not None:
            self._moved.add(entry["project_uuid"])
        try:
            yield
        finally:
            self._active -= 1

    def wake(self) -> None:
        """Starts the next pass now instead of at the end of the loop's wait."""
        self._wake.set()

    def wait(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def tick(self, force: bool = False) -> None:
        """One pass over every tracked project. Problems stay with their project."""
        requested = os.path.join(self.store.root, SYNC_NOW)
        if os.path.exists(requested):
            # "Sync now" is also how a blocked project gets another try.
            remove_file(requested)
            self._blocked.clear()
            self._sync_now()
            return
        for entry in self.store.tracked():
            self._tick_entry(entry, force)

    def _sync_now(self) -> None:
        """A pass the user asked for. It always shows that it looked: every
        project says it's checking and the tray turns for a moment, then each
        says what it found, and ``on_checked`` hears the overall result."""
        tracked = self.store.tracked()
        started = time.monotonic()
        before = {e["project_uuid"]: self.store.status(e) for e in tracked}
        with self._working():
            for entry in tracked:
                self._set_status(entry, STATE_CHECKING, "Checking for changes")
            self._held, self._moved = {}, set()
            try:
                for entry in tracked:
                    self._tick_entry(entry, force=True)
                rest = self.min_check - (time.monotonic() - started)
                if rest > 0:
                    time.sleep(rest)
            finally:
                held, self._held = self._held, None
            for project, (entry, extra) in held.items():
                self._set_status(entry, STATE_SYNCED,
                                 SYNCED_NOW if project in self._moved else NO_CHANGES, **extra)
            for entry in tracked:
                # A project the pass couldn't look at says what it said before.
                if self.store.status(entry).get("state") == STATE_CHECKING:
                    write_json(self.store.control(entry, STATUS_FILE),
                               before[entry["project_uuid"]])
        if tracked and self.on_checked is not None and len(held) == len(tracked):
            self.on_checked(SYNCED_NOW if self._moved else NO_CHANGES)

    def _tick_entry(self, entry: dict, force: bool) -> None:
        try:
            self._tick_project(entry, force)
        except engine.SyncBlocked as e:
            self._blocked.add(entry["project_uuid"])
            self._set_status(entry, STATE_BLOCKED, str(e))
        except engine.SyncError as e:
            self._set_status(entry, STATE_OFFLINE, str(e))
        except (OSError, sqlite3.Error) as e:
            logger.warning("Sync of %s failed", entry["name"], exc_info=True)
            self._set_status(entry, STATE_OFFLINE, str(e))

    def _set_status(self, entry: dict, state: str, message: str = "", **extra) -> None:
        if self._held is not None:
            if state == STATE_SYNCED:
                self._held[entry["project_uuid"]] = (entry, extra)
                return
            self._held.pop(entry["project_uuid"], None)    # a later problem wins
        current = self.store.status(entry)
        status = {"state": state, "message": message,
                  "last_synced": current.get("last_synced", ""),
                  "revision": current.get("revision", 0), **extra}
        if state == STATE_SYNCED:
            status["last_synced"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if status != current:
            write_json(self.store.control(entry, STATUS_FILE), status)

    def _tick_project(self, entry: dict, force: bool) -> None:
        project = entry["project_uuid"]
        if project in self._blocked:
            return
        request = read_json(self.store.control(entry, PUSH_REQUEST))
        if request is not None:
            self._push(entry, request)
            return
        now = time.monotonic()
        if not force and now < self._next_poll.get(project, 0):
            return
        self._next_poll[project] = now + self.poll_seconds
        self._poll(entry)

    def _watch_lock(self, entry: dict) -> None:
        """Notes when the lock's current bytes were first seen. A live owner
        rewrites them every minute, so the same bytes later are proof of silence,
        on this PC's clock alone. Only different valid contents restart the watch:
        reads over a share can fail or come back empty for a moment, and those
        prove nothing. A released lock needs no clean-up, because a new lock has
        a new timestamp."""
        path = self.store.control(entry, LOCK_WATCH)
        try:
            with open(FileLockManager.get_lock_file_path(entry["remote"]), "r") as f:
                contents = f.read()
            json.loads(contents)
        except (OSError, ValueError):
            return
        watch = read_json(path) or {}
        if watch.get("contents") != contents:
            write_json(path, {"contents": contents, "since": time.time()})

    def _poll(self, entry: dict) -> None:
        manifest = engine.read_manifest(entry["remote"])
        if manifest is None:
            return
        self._watch_lock(entry)
        if manifest.get("writing"):
            if FileLockManager.check_lock(entry["remote"])["status"] != "unlocked":
                return    # Being published. The next poll picks it up.
            engine.clear_interrupted_write(entry["remote"])
            manifest = engine.read_manifest(entry["remote"])
        if not os.path.exists(entry["local"]):
            # Nobody has to open a project for it to stay current.
            self._first_copy(entry)
        state = engine.local_state(entry["local"])
        if (state["pending"] and manifest["revision"] > state["base"]
                and FileLockManager.check_lock(entry["remote"])["status"] == "unlocked"):
            engine.settle(entry["local"], entry["remote"], self.username)
            state = engine.local_state(entry["local"])
        session = self.store.session(entry)
        editing = bool(session) and session.get("mode") == "exclusive"
        if manifest["revision"] > state["base"] and not editing:
            if state["dirty"]:
                self._keep_conflict(entry, f"{manifest.get('username', 'Someone')} published "
                                           "first.")
            else:
                self._pull(entry, manifest)
            return
        self._set_status(entry, STATE_SYNCED, revision=state["base"])

    def _first_copy(self, entry: dict) -> None:
        def progress(percent: int) -> None:
            self._set_status(entry, STATE_COPYING, "Making your local copy",
                             percent=percent)

        with self._working(entry):
            progress(0)
            engine.clone(entry["remote"], entry["local"], only_if_missing=True,
                         progress=progress)

    def _pull(self, entry: dict, manifest: dict) -> None:
        with self._working(entry):
            self._apply_pull(entry, manifest)

    def _apply_pull(self, entry: dict, manifest: dict) -> None:
        by = manifest.get("username", "")
        self._set_status(entry, STATE_PULLING, f"Syncing changes from {by}", by=by)
        session = self.store.session(entry)
        hold = self.store.control(entry, HOLD_FILE)
        ack = self.store.control(entry, HOLD_ACK)
        remove_file(ack)
        if session:
            write_json(hold, {"by": by})
            deadline = time.monotonic() + self.hold_wait
            while not os.path.exists(ack) and time.monotonic() < deadline:
                time.sleep(0.05)
        try:
            report = engine.pull(entry["local"], entry["remote"])
        finally:
            remove_file(hold)
            remove_file(ack)
        self._set_status(entry, STATE_SYNCED, revision=report["revision"])

    def _push(self, entry: dict, request: dict) -> None:
        with self._working(entry):
            self._publish(entry, request)

    def _publish(self, entry: dict, request: dict) -> None:
        token = request.get("token")
        remote = entry["remote"]
        request_path = self.store.control(entry, PUSH_REQUEST)
        closing = bool(request.get("release_lock"))
        if closing:
            # The app has gone, so the lock's heartbeat is ours until we finish.
            FileLockManager.write_heartbeat(remote, token)

        def still_ours() -> bool:
            return FileLockManager.check_lock(remote, token)["status"] == "locked_by_me"

        self._set_status(entry, STATE_PUSHING, "Publishing your changes")
        try:
            report = engine.push(entry["local"], remote, self.username, still_ours)
        except engine.SyncConflict as e:
            remove_file(request_path)
            self._keep_conflict(entry, str(e))
            return
        except engine.SyncError as e:
            if os.path.isfile(remote) and not engine.remote_is_healthy(remote):
                raise engine.SyncBlocked(
                    "The shared copy is damaged. Republish it from this copy.") from e
            engine.restore_dirty_flags(entry["local"])
            raise engine.SyncError(f"Edits aren't published yet: {e}") from e
        remove_file(request_path)
        if closing:
            FileLockManager.release_lock(remote, token)
        self._set_status(entry, STATE_SYNCED, revision=report["revision"])

    def _keep_conflict(self, entry: dict, reason: str) -> None:
        """Saves work that can't be published, then returns to the shared copy once
        no session has the local copy open. Nothing is ever merged."""
        # Once is enough for the same work, however long the project stays open.
        now, last = _file_state(entry["local"]), self._kept.get(entry["project_uuid"])
        if last and last[0] == now and os.path.exists(last[1]):
            copy = last[1]
        else:
            copy = engine.save_conflict_copy(entry["local"], entry["remote"], self.username)
            self._kept[entry["project_uuid"]] = (_file_state(entry["local"]), copy)
        self._set_status(entry, STATE_CONFLICT,
                         f"{reason} Your work was saved as {os.path.basename(copy)}.",
                         conflict_copy=copy)
        if self.store.session(entry) is None:
            engine.clone(entry["remote"], entry["local"])


def _file_state(path: str) -> tuple:
    """Changes whenever something is written to the database."""
    state = []
    for name in (path, path + "-wal"):
        try:
            info = os.stat(name)
            state.append((info.st_size, info.st_mtime_ns) if info.st_size else None)
        except OSError:
            state.append(None)
    return tuple(state)


_claims: dict = {}


def _hold_claim(store: SyncStore) -> bool:
    """Takes an OS lock that lasts as long as this process. Two workers started
    at the same moment could both find no PID file, but only one gets this."""
    path = os.path.join(store.root, CLAIM_FILE)
    if path in _claims:
        return True
    os.makedirs(store.root, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _claims[path] = handle
    return True


def claim_worker(store: SyncStore) -> bool:
    """Makes this process the user's one worker, unless another already is."""
    pid_path = os.path.join(store.root, PID_FILE)
    running = read_json(pid_path)
    if running and running != os.getpid() and _alive(running):
        return False
    if not _hold_claim(store):
        return False
    write_json(os.path.join(store.root, FORMAT_FILE),
               {"pid": os.getpid(), "format": engine.DB_SCHEMA_VERSION})
    write_json(pid_path, os.getpid())
    return True


def run_until(worker: SyncWorker, stop: threading.Event) -> None:
    """The worker's loop. A tick that fails is tried again on the next one.

    A quit request is honoured after a pass, so a push the closing app asked for
    is published before the worker exits."""
    quit_path = os.path.join(worker.store.root, QUIT_REQUEST)
    while not stop.is_set():
        try:
            worker.tick()
        except Exception:  # noqa: BLE001 — the applet outlives any one failure
            logger.exception("Sync pass failed")
        if os.path.exists(quit_path):
            remove_file(quit_path)
            logger.info("Quitting: asked to by the updater")
            stop.set()
            break
        worker.wait(LOOP_SECONDS)


def worker_running(store: SyncStore) -> bool:
    pid = read_json(os.path.join(store.root, PID_FILE))
    return bool(pid) and _alive(pid)


def worker_outdated(store: SyncStore) -> bool:
    """Whether the running worker is from an app with an older project format. It
    would publish a project without what it doesn't know."""
    pid = worker_pid(store)
    if pid is None:
        return False
    says = read_json(os.path.join(store.root, FORMAT_FILE)) or {}
    return says.get("pid") != pid or says.get("format", 0) < engine.DB_SCHEMA_VERSION


def replace_outdated(store: SyncStore, wait: float = 20) -> bool:
    """Has an outdated worker finish and exit. False if it's still there."""
    if not worker_outdated(store):
        return True
    request_quit(store)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not worker_running(store):
            return True
        time.sleep(0.1)
    remove_file(os.path.join(store.root, QUIT_REQUEST))
    return not worker_outdated(store)


def request_sync_now(store: SyncStore) -> None:
    write_json(os.path.join(store.root, SYNC_NOW), True)


def worker_pid(store: SyncStore) -> Optional[int]:
    """The running worker's process id, or None when none is running."""
    pid = read_json(os.path.join(store.root, PID_FILE))
    return pid if pid and _alive(pid) else None


def request_quit(store: SyncStore) -> None:
    """Asks the running worker to exit after its current pass."""
    write_json(os.path.join(store.root, QUIT_REQUEST), True)


# ----------------------------------------------------------------------
# What the applet shows
# ----------------------------------------------------------------------
def lock_age_seconds(store: SyncStore, entry: dict, contents: str) -> Optional[float]:
    """How long the lock has been these exact bytes, if the worker saw them."""
    watch = read_json(store.control(entry, LOCK_WATCH)) or {}
    if watch.get("contents") != contents:
        return None
    return max(time.time() - watch.get("since", time.time()), 0.0)


def lock_summary(store: SyncStore, entry: dict) -> Optional[dict]:
    """Who holds a project's lock and how long it's been silent, if it's held."""
    try:
        with open(FileLockManager.get_lock_file_path(entry["remote"]), "r") as f:
            contents = f.read()
        data = json.loads(contents)
    except (OSError, ValueError):
        return None
    return {"user": data.get("user", "unknown"), "hostname": data.get("hostname", "unknown"),
            "silent_seconds": lock_age_seconds(store, entry, contents) or 0.0}


def read_change_log(local: str, limit: int = 500) -> list:
    """The project's changes, newest first, from its local copy."""
    if not os.path.exists(local):
        return []
    conn = sqlite3.connect(f"{Path(local).as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT revision, timestamp, username, hostname, release_name, model_id, "
            "section, rows_changed FROM sync_log ORDER BY id DESC LIMIT ?", (limit,))
        return [{"revision": r[0], "timestamp": r[1], "username": r[2], "hostname": r[3],
                 "release_name": r[4], "model_id": r[5], "section": r[6],
                 "rows_changed": r[7]} for r in rows.fetchall()]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def summarize(store: SyncStore) -> dict:
    """One line for the tray, and whether anything needs the user."""
    tracked = store.tracked()
    statuses = [store.status(e) for e in tracked]
    states = [s.get("state") for s in statuses]
    trouble = sum(1 for s in states if s in (STATE_CONFLICT, STATE_BLOCKED))
    offline = sum(1 for s in states if s == STATE_OFFLINE)
    busy = next((s for s in statuses if s.get("state") in BUSY_STATES), None)
    if not tracked:
        title = "No shared projects"
    elif busy:
        percent = busy.get("percent")
        title = busy.get("message", "Syncing") + (f" {percent}%" if percent is not None else "")
    elif trouble:
        title = (f"{trouble} shared project needs attention" if trouble == 1
                 else f"{trouble} shared projects need attention")
    elif offline:
        title = "Shared folder can't be reached"
    else:
        title = f"{len(tracked)} shared project{'' if len(tracked) == 1 else 's'} in sync"
    return {"title": title, "attention": bool(trouble or offline)}
