"""
Project Database
================
SQLite-backed storage for a single .arch project file.
All project state lives here: layout, models, releases, ELF data, history.
"""
import sqlite3
import os
import sys
import json
import gzip
import hashlib
import hmac
import base64
import datetime
import threading
import time
import logging
import uuid
from contextlib import contextmanager
from typing import Optional

from Application_Logic import Logic_App_Log as app_log

# Override via environment: ARCH_SQLITE_JOURNAL_MODE=DELETE for network shares
_JOURNAL_MODE = os.environ.get("ARCH_SQLITE_JOURNAL_MODE", "WAL").upper()


def _decode_visible(v):
    """Column visibility: 2→None (Auto), 1→True (Show), 0→False (Hide)."""
    if v == 2:
        return None
    return bool(v)

# Set ARCH_PERF_LOG=1 to enable timing logs for hot DB paths
_PERF_LOG = os.environ.get("ARCH_PERF_LOG", "0") == "1"
_perf_logger = logging.getLogger("arch.perf")

# Module logger (used by open()/_apply_journal_mode — these messages surface in the
# New-Project loading window). Was previously referenced but never defined; the
# branches that used it (network-drive fallbacks) just never ran in dev/tests.
logger = logging.getLogger(__name__)


@contextmanager
def _timed(label: str, **extra):
    if not _PERF_LOG:
        yield
        return
    t0 = time.perf_counter()
    yield
    ms = (time.perf_counter() - t0) * 1000
    detail = " ".join(f"{k}={v}" for k, v in extra.items())
    _perf_logger.info("[PERF] %-45s %6.1f ms  %s", label, ms, detail)

# 6: a release keeps the ports of every model (release_model_rows). Before, it had
# one list, of whichever model was open.
DB_SCHEMA_VERSION = 6
# The last version whose apps don't check for a newer project themselves.
_UNCHECKED_VERSION = 5
# Column renames since a project was converted, for its old lists of ports.
OLD_ROWS_RENAMES = "release_rows_renames"
_TOO_NEW = ("This project was saved by a newer version of Architecture Validator Pro. "
            "Update the app to open it.")


class NewerProjectError(RuntimeError):
    """The project's format is newer than this app knows."""

    def __init__(self):
        super().__init__(_TOO_NEW)

# Component name given to a release's symbol file when none is chosen — and to
# the single ELF of a project created before releases had several files.
DEFAULT_SYMBOL_COMPONENT = "Main"


def elf_hash_list(elf_hash) -> list:
    """One hash or an iterable of hashes → a de-duplicated list (order kept,
    empties dropped). Lets the ELF-data readers serve one file or the union
    of a release's component files with the same call."""
    if not elf_hash:
        return []
    items = [elf_hash] if isinstance(elf_hash, str) else list(elf_hash)
    out = []
    for h in items:
        if h and h not in out:
            out.append(h)
    return out


def _in_params(hashes: list) -> str:
    return "(" + ",".join("?" * len(hashes)) + ")"


class _TxnSerializedConnection:
    """Thin sqlite3.Connection proxy that serializes `with conn:` transaction
    blocks across threads.

    The main project connection is shared by every FastAPI threadpool thread
    (check_same_thread=False). `cached_statements=0` already prevents the
    SQLITE_MISUSE crash from shared prepared statements, but two threads
    entering `with self._conn:` simultaneously still interleave: thread A's
    commit-on-exit also commits thread B's half-finished writes (and a rollback
    does the reverse). Holding an RLock for the duration of the `with` block
    makes each transaction atomic again. RLock (not Lock) so the pre-existing
    same-thread nesting semantics of sqlite3's context manager are unchanged.

    Plain `execute()` reads outside a `with` block deliberately do NOT take the
    lock — SQLite's serialized mode already makes individual statements safe,
    and blocking every read behind a writer would serialize the whole API.

    Bare `commit()`/`rollback()`/`close()` DO take the lock: they mutate
    transaction state, so letting one run unlocked while another thread sits
    inside a `with` block would commit (or discard, or kill) that thread's
    half-finished transaction — the very interleaving this proxy exists to
    prevent. RLock keeps same-thread calls inside a `with` block re-entrant.
    Everything else (execute/executemany/cursor/…) delegates untouched.

    Invariant this relies on (verified 2026-08-16): every runtime DML write
    goes through a `with conn:` block — the only bare DML executes are in
    `_create_schema` and the Logic_Block_Crypto migrations, both single-
    threaded at open time. A future bare `execute("INSERT/UPDATE/…")` on the
    shared connection would open an implicit transaction OUTSIDE the lock,
    which this proxy cannot protect; put new writes in a `with` block.
    """

    def __init__(self, conn: sqlite3.Connection):
        self._raw = conn
        self._txn_lock = threading.RLock()
        self._began = 0.0

    # Slow database work goes into the app log: on a share, or with a virus
    # scanner looking on, it's what makes the app wait.
    def _timed_call(self, fn, sql, *args):
        began = time.monotonic()
        try:
            return fn(sql, *args)
        finally:
            took = time.monotonic() - began
            if took >= app_log.SLOW_DB:
                app_log.write("DB", f"{took:.2f} s: {' '.join(str(sql).split())[:300]}")

    def execute(self, sql, *args):
        return self._timed_call(self._raw.execute, sql, *args)

    def executemany(self, sql, *args):
        return self._timed_call(self._raw.executemany, sql, *args)

    def __enter__(self):
        waited = time.monotonic()
        self._txn_lock.acquire()
        self._began = time.monotonic()
        if self._began - waited >= app_log.SLOW_DB:
            app_log.write("DB", f"waited {self._began - waited:.2f} s for another transaction")
        try:
            self._raw.__enter__()
        except BaseException:
            self._txn_lock.release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            return self._raw.__exit__(exc_type, exc, tb)
        finally:
            took = time.monotonic() - self._began
            self._txn_lock.release()
            if took >= app_log.SLOW_DB:
                app_log.write("DB", f"a transaction took {took:.2f} s")

    def commit(self):
        with self._txn_lock:
            return self._raw.commit()

    def rollback(self):
        with self._txn_lock:
            return self._raw.rollback()

    def close(self):
        with self._txn_lock:
            return self._raw.close()

    def __getattr__(self, name):
        return getattr(self._raw, name)

# Category-E project_meta keys (free-text settings, never queried by value) that
# are encrypted at rest when a block cipher is attached. Structural / pre-cipher
# keys (schema_version, enc_*, master_password_hash, activity_status) are
# deliberately excluded — they must be readable before the cipher exists.
ENCRYPTED_META_KEYS = frozenset({
    "ai_prompt", "ai_rules_md", "mind_map_prompt", "mind_map_rules",
    "chat_rules", "ai_requirements_context", "ai_change_logs",
    "inject_build_command", "inject_build_cwd", "inject_clean_command",
})

# --- Finding F: WAL vs DELETE journal mode -------------------------------
# WAL corrupts on network filesystems (its shared-memory index can't work over
# SMB/NFS). Use DELETE (rollback journal) on network/UNC drives, WAL locally.
_LINUX_NET_FS_MAGIC = {
    0x6969,        # NFS
    0x517B,        # SMB (old smbfs)
    0xFF534D42,    # CIFS
    0xFE534D42,    # SMB2
    0x5346414F,    # AFS
    0x564C,        # NCP
    0x73757245,    # CODA
    0x01161970,    # GFS
    0x47504653,    # GFS2
}
_MAC_NET_FSTYPES = {"smbfs", "nfs", "afpfs", "webdav", "cifs", "ftp"}


def _is_network_path_windows(db_path: str) -> bool:
    p = os.path.abspath(db_path)
    if p.startswith("\\\\") or p.startswith("//"):
        return True  # UNC path
    try:
        import ctypes
        drive = os.path.splitdrive(p)[0]
        if drive:
            DRIVE_REMOTE = 4
            return ctypes.windll.kernel32.GetDriveTypeW(
                ctypes.c_wchar_p(drive + "\\")) == DRIVE_REMOTE
    except Exception:
        pass
    return False


def is_network_path(db_path: str) -> bool:
    """Whether a project path is on a network share, as far as this OS can tell."""
    if sys.platform == "win32":
        return _is_network_path_windows(db_path)
    return _is_network_fs_posix(db_path)


def _is_network_fs_posix(db_path: str) -> bool:
    """Best-effort: True if db_path is on a known network filesystem. Uses statfs
    via ctypes (works regardless of packaging, incl. flatpak — no /proc/mounts).
    Returns False on any error (treated as local)."""
    import ctypes
    target = os.path.dirname(os.path.abspath(db_path)) or "."
    try:
        if sys.platform == "darwin":
            class _statfs(ctypes.Structure):
                _fields_ = [
                    ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
                    ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64),
                    ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
                    ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2),
                    ("f_owner", ctypes.c_uint32), ("f_type", ctypes.c_uint32),
                    ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
                    ("f_fstypename", ctypes.c_char * 16),
                    ("f_mntonname", ctypes.c_char * 1024),
                    ("f_mntfromname", ctypes.c_char * 1024),
                    ("f_reserved", ctypes.c_uint32 * 8),
                ]
            libc = ctypes.CDLL("libc.dylib", use_errno=True)
            buf = _statfs()
            if libc.statfs(os.fsencode(target), ctypes.byref(buf)) != 0:
                return False
            return buf.f_fstypename.decode("ascii", "ignore").lower() in _MAC_NET_FSTYPES
        if sys.platform.startswith("linux"):
            class _statfs(ctypes.Structure):
                _fields_ = [("f_type", ctypes.c_long), ("_pad", ctypes.c_byte * 112)]
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            buf = _statfs()
            if libc.statfs(os.fsencode(target), ctypes.byref(buf)) != 0:
                return False
            return (buf.f_type & 0xFFFFFFFF) in _LINUX_NET_FS_MAGIC
    except Exception:
        return False
    return False


class ReleaseChangedError(Exception):
    """The table shows another release than the one the ports were read from."""


class BaselineLockedError(Exception):
    """Raised when a write is attempted against a frozen (is_baseline=1) release.
    Unfreeze the baseline (master-password gated) to make it editable."""


# --- Change-history protection (NC-3) -------------------------------------
# The change history is excluded from the project content digest (it is appended
# outside an explicit save and would balloon the per-save hash cost under the
# target's EDR I/O limits). To still deter tampering by a normal user we
# (1) OBFUSCATE the description at rest and (2) maintain an append-only HMAC
# hash-chain so any edit / deletion / reordering of rows is detectable. The key
# is app-embedded (obfuscation-grade, by design — the threat model is a normal
# user with a SQLite browser, not a determined attacker with the app source).
_HISTORY_SECRET = b"ArchValidatorPro::history-integrity::v1"
_HISTORY_HMAC_KEY = hashlib.sha256(_HISTORY_SECRET + b"::hmac").digest()

try:
    from cryptography.fernet import Fernet, InvalidToken
    _HISTORY_FERNET = Fernet(base64.urlsafe_b64encode(
        hashlib.sha256(_HISTORY_SECRET + b"::obf").digest()))
except Exception:  # pragma: no cover - cryptography always present in this app
    _HISTORY_FERNET = None
    InvalidToken = Exception


def _obfuscate_history(text: str) -> str:
    if not text or _HISTORY_FERNET is None:
        return text
    try:
        return "enc:" + _HISTORY_FERNET.encrypt(text.encode("utf-8")).decode("ascii")
    except Exception:
        return text


def _deobfuscate_history(stored: str) -> str:
    if not stored or _HISTORY_FERNET is None or not stored.startswith("enc:"):
        return stored                      # legacy plaintext rows pass through
    try:
        return _HISTORY_FERNET.decrypt(stored[4:].encode("ascii")).decode("utf-8")
    except Exception:
        return stored


def _history_row_hmac(prev_head: str, timestamp: str, username: str,
                      model_name: str, stored_description: str,
                      release_id, model_id=None) -> str:
    fields = [prev_head or "", timestamp or "", username or "", model_name or "",
              stored_description or "", release_id]
    # model_id joined the chain later; rows written without one keep the
    # original payload so pre-existing chains still verify.
    if model_id is not None:
        fields.append(model_id)
    payload = json.dumps(
        fields, ensure_ascii=False, sort_keys=True, default=str,
    ).encode("utf-8")
    return hmac.new(_HISTORY_HMAC_KEY, payload, hashlib.sha256).hexdigest()


class ProjectDatabase:

    def __init__(self):
        self.db_path: Optional[str] = None
        self._conn: Optional[sqlite3.Connection] = None
        # View-Only sessions set this; a hard SQLite-level backstop (PRAGMA
        # query_only) plus skip-guards on the KV writers so a viewer can never
        # mutate the shared file even via an un-gated code path.
        self.read_only: bool = False
        # Per-block content cipher (Logic_Block_Crypto.BlockCipher) or None.
        # None ⇒ plaintext project / test-bypass / the unit-test suite, where the
        # _enc/_dec helpers are identity. Set via set_block_cipher() right after
        # open(), BEFORE anything reads encrypted columns (registry loads, workers).
        self._cipher = None

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def open(self, db_path: str, create_schema: bool = True, apply_journal: bool = True,
             upgrade: bool = True):
        """Open the project DB.

        ``upgrade`` False leaves an older project's format as it is, for opening
        one to view: older apps can't open it once it's upgraded.

        `create_schema`/`apply_journal` default True for the primary connection.
        A secondary connection to an already-open file (e.g. the Code Map worker's
        own connection) passes both False: the journal mode is a persistent property
        of the file and the schema already exists, so re-running them would only take
        an unnecessary write lock and contend with the primary connection."""
        if self._conn:
            self._conn.close()
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False, cached_statements=0)
        conn.row_factory = sqlite3.Row
        # Wrap AFTER configuring the raw connection: the proxy delegates reads
        # via __getattr__, but attribute WRITES on the proxy would not reach the
        # underlying connection.
        self._conn = _TxnSerializedConnection(conn)
        if apply_journal:
            self.journal_mode = self._apply_journal_mode(db_path)
            logger.info(f"Journal mode: {self.journal_mode}")
        else:
            try:
                self.journal_mode = (self._conn.execute("PRAGMA journal_mode").fetchone()[0] or "").upper()
            except Exception:
                self.journal_mode = ""
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        if create_schema:
            logger.info("Creating/validating project database schema…")
            self._create_schema(upgrade)

    def _apply_journal_mode(self, db_path: str) -> str:
        """Finding F: pick a safe SQLite journal mode for the project's location.
        WAL on local disks; DELETE on network/UNC drives (WAL corrupts there).
        Honors the ARCH_SQLITE_JOURNAL_MODE override."""
        logger.info("Testing WAL/journal mode for this storage location…")
        override = os.environ.get("ARCH_SQLITE_JOURNAL_MODE")
        if override:
            mode = override.upper()
            self._conn.execute(f"PRAGMA journal_mode={mode}")
            return mode
        # Windows: decide from the path before engaging WAL.
        if sys.platform == "win32":
            if _is_network_path_windows(db_path):
                self._conn.execute("PRAGMA journal_mode=DELETE")
                logger.info("Network/UNC drive detected -> journal_mode=DELETE")
                return "DELETE"
            self._conn.execute("PRAGMA journal_mode=WAL")
            return "WAL"
        # POSIX: silent WAL test — if WAL won't engage, the FS can't support it.
        try:
            cur = self._conn.execute("PRAGMA journal_mode=WAL")
            actual = (cur.fetchone()[0] or "").upper()
        except Exception:
            actual = ""
        if actual != "WAL":
            self._conn.execute("PRAGMA journal_mode=DELETE")
            logger.info("WAL did not engage -> journal_mode=DELETE (network FS?)")
            return "DELETE"
        # WAL engaged; double-check it isn't a known network FS (permissive shares
        # accept WAL but still corrupt). On inconclusive statfs, trust the WAL test.
        try:
            if _is_network_fs_posix(db_path):
                self._conn.execute("PRAGMA journal_mode=DELETE")
                logger.info("Network filesystem detected -> journal_mode=DELETE")
                return "DELETE"
        except Exception:
            pass
        return "WAL"

    def close(self):
        if self._conn:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def commit(self):
        if self._conn:
            self._conn.commit()

    def set_read_only(self, flag: bool):
        """Toggle the View-Only backstop. `PRAGMA query_only=ON` makes the SQLite
        connection refuse every write at the engine level — a hard guarantee that a
        viewer can't corrupt the shared file regardless of which code path runs. The
        `read_only` flag also lets the lightweight KV writers skip silently so normal
        read-only navigation doesn't raise."""
        self.read_only = bool(flag)
        if self._conn is not None:
            try:
                self._conn.execute("PRAGMA query_only=%s" % ("ON" if flag else "OFF"))
            except Exception:
                pass

    def execute(self, sql: str, params=()):
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, params):
        return self._conn.executemany(sql, params)

    # ------------------------------------------------------------------
    # Per-block content encryption (see Logic_Block_Crypto)
    # ------------------------------------------------------------------
    def set_block_cipher(self, cipher) -> None:
        """Attach (or clear, with None) the per-category content cipher. Must be
        called before any read of an encrypted column. Plaintext/test projects
        leave this None → the _enc/_dec helpers below are pure identity."""
        self._cipher = cipher

    def _enc_blob(self, category: str, b):
        return self._cipher.encrypt(category, b) if (self._cipher and b) else b

    def _dec_blob(self, category: str, b):
        return self._cipher.decrypt(category, b) if (self._cipher and b) else b

    def _enc_text(self, category: str, s):
        return self._cipher.encrypt_text(category, s) if (self._cipher and s) else s

    def _dec_text(self, category: str, s):
        return self._cipher.decrypt_text(category, s) if (self._cipher and s) else s

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def stored_schema_version(self) -> int:
        try:
            row = self._conn.execute(
                "SELECT value FROM project_meta WHERE key='schema_version'").fetchone()
        except sqlite3.OperationalError:             # a new, empty file
            return 0
        return int(row[0]) if row else 0

    def _create_schema(self, upgrade: bool = True):
        if self.stored_schema_version() > DB_SCHEMA_VERSION:
            raise NewerProjectError()
        self._conn.execute("BEGIN IMMEDIATE TRANSACTION;")
        try:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS project_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS column_layout (
                    sort_order  INTEGER NOT NULL,
                    col_name    TEXT    NOT NULL,
                    col_type    TEXT    NOT NULL,
                    col_visible INTEGER NOT NULL DEFAULT 1,
                    col_width   INTEGER NOT NULL DEFAULT 100
                );

                CREATE TABLE IF NOT EXISTS test_case_design (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS ui_state (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS architecture_models (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT    NOT NULL UNIQUE,
                    status     TEXT    NOT NULL DEFAULT 'In Work',
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS architecture_rows (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_id  INTEGER NOT NULL REFERENCES architecture_models(id) ON DELETE CASCADE,
                    row_index INTEGER NOT NULL,
                    row_data  TEXT    NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_arch_rows ON architecture_rows(model_id, row_index);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_arch_rows_unique
                    ON architecture_rows(model_id, row_index);

                CREATE TABLE IF NOT EXISTS model_metadata (
                    model_id INTEGER NOT NULL REFERENCES architecture_models(id) ON DELETE CASCADE,
                    key      TEXT    NOT NULL,
                    value    TEXT,
                    PRIMARY KEY (model_id, key)
                );

                CREATE TABLE IF NOT EXISTS releases (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    name                 TEXT    NOT NULL,
                    is_baseline          INTEGER NOT NULL DEFAULT 0,
                    parent_release_name  TEXT,
                    description          TEXT    NOT NULL DEFAULT '',
                    timestamp            TEXT    NOT NULL DEFAULT '',
                    elf_path             TEXT,
                    elf_hash             TEXT,
                    is_deleted           INTEGER NOT NULL DEFAULT 0,
                    deletion_comment     TEXT    NOT NULL DEFAULT '',
                    is_active            INTEGER NOT NULL DEFAULT 0,
                    sort_order           INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS release_rows (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    row_index  INTEGER NOT NULL,
                    row_data   TEXT    NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_release_rows_unique
                    ON release_rows(release_id, row_index);
                -- Since version 6 every model's ports are kept per release.
                -- release_models says which models a release has ports of, so an
                -- empty model differs from one nothing is known about.
                -- release_rows stays as older versions left it.
                CREATE TABLE IF NOT EXISTS release_models (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    model_id   INTEGER NOT NULL
                               REFERENCES architecture_models(id) ON DELETE CASCADE,
                    PRIMARY KEY (release_id, model_id)
                );
                CREATE TABLE IF NOT EXISTS release_model_rows (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    model_id   INTEGER NOT NULL
                               REFERENCES architecture_models(id) ON DELETE CASCADE,
                    row_index  INTEGER NOT NULL,
                    row_data   TEXT    NOT NULL,
                    PRIMARY KEY (release_id, model_id, row_index)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_releases_unique_name
                    ON releases(name) WHERE is_deleted = 0;

                CREATE TABLE IF NOT EXISTS release_column_metadata (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    col_name   TEXT    NOT NULL,
                    metadata   TEXT    NOT NULL DEFAULT '{}',
                    PRIMARY KEY (release_id, col_name)
                );

                CREATE TABLE IF NOT EXISTS release_results (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    col_name   TEXT    NOT NULL,
                    results    TEXT    NOT NULL DEFAULT '[]',
                    PRIMARY KEY (release_id, col_name)
                );

                -- #2E: source code imported INTO the project, keyed by release.
                -- content_gzip = gzip(utf-8 bytes); read lazily one file at a time.
                -- Excluded from the integrity digest (large, recomputable cache).
                CREATE TABLE IF NOT EXISTS release_source_files (
                    release_id   INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    rel_path     TEXT    NOT NULL,
                    content_gzip BLOB    NOT NULL,
                    size         INTEGER NOT NULL DEFAULT 0,
                    content_hash TEXT    NOT NULL DEFAULT '',
                    ext          TEXT,
                    PRIMARY KEY (release_id, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_release_source_files
                    ON release_source_files(release_id);

                -- #6: .o enrichment layer, keyed by release (mirrors the #2E
                -- source pattern). Names are queried by value, so these
                -- columns stay plaintext like elf_symbols.name.
                CREATE TABLE IF NOT EXISTS release_object_config (
                    release_id    INTEGER PRIMARY KEY REFERENCES releases(id) ON DELETE CASCADE,
                    obj_dir       TEXT    NOT NULL DEFAULT '',
                    include_glob  TEXT    NOT NULL DEFAULT '**/*.o',
                    exclude_globs TEXT    NOT NULL DEFAULT '',
                    dataset_hash  TEXT    NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS release_objects (
                    release_id   INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    rel_path     TEXT    NOT NULL,
                    cu_file      TEXT    NOT NULL DEFAULT '',
                    content_hash TEXT    NOT NULL DEFAULT '',
                    status       TEXT    NOT NULL DEFAULT 'ok',
                    PRIMARY KEY (release_id, rel_path)
                );
                CREATE TABLE IF NOT EXISTS release_object_edges (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    caller     TEXT    NOT NULL,
                    callee     TEXT    NOT NULL,
                    rel_path   TEXT    NOT NULL DEFAULT '',
                    PRIMARY KEY (release_id, caller, callee, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_release_object_edges
                    ON release_object_edges(release_id);
                CREATE TABLE IF NOT EXISTS release_object_data_refs (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    function   TEXT    NOT NULL,
                    symbol     TEXT    NOT NULL,
                    rel_path   TEXT    NOT NULL DEFAULT '',
                    PRIMARY KEY (release_id, function, symbol, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_release_object_data_refs
                    ON release_object_data_refs(release_id);
                CREATE TABLE IF NOT EXISTS release_inlined_functions (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    name       TEXT    NOT NULL,
                    caller     TEXT    NOT NULL,
                    rel_path   TEXT    NOT NULL DEFAULT '',
                    PRIMARY KEY (release_id, name, caller, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_release_inlined_functions
                    ON release_inlined_functions(release_id);

                -- Several symbol files (ELF/.out/JSON caches) per release, one
                -- per component (e.g. FBL + APP). The ELF data itself stays
                -- keyed by elf_hash; releases.elf_hash/elf_path mirror the
                -- first component (the "primary") for older readers.
                CREATE TABLE IF NOT EXISTS release_symbol_files (
                    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
                    component  TEXT    NOT NULL,
                    elf_hash   TEXT    NOT NULL,
                    elf_path   TEXT    NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    added_at   TEXT    NOT NULL DEFAULT '',
                    PRIMARY KEY (release_id, component)
                );

                CREATE TABLE IF NOT EXISTS elf_index (
                    elf_hash         TEXT PRIMARY KEY,
                    elf_path         TEXT NOT NULL DEFAULT '',
                    import_timestamp TEXT NOT NULL DEFAULT ''
                );

                -- #6D: DWARF inlined-subroutine records from the import —
                -- functions whose bodies were pasted into callers by the
                -- optimizer (often no symtab entry at all). Lets the match
                -- picker offer "exists, inlined — no address" instead of the
                -- function silently vanishing.
                CREATE TABLE IF NOT EXISTS elf_inlined_functions (
                    elf_hash TEXT NOT NULL,
                    name     TEXT NOT NULL,
                    caller   TEXT NOT NULL,
                    PRIMARY KEY (elf_hash, name, caller)
                );
                CREATE INDEX IF NOT EXISTS idx_elf_inlined_functions
                    ON elf_inlined_functions(elf_hash);

                CREATE TABLE IF NOT EXISTS elf_symbols (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    elf_hash TEXT    NOT NULL,
                    name     TEXT    NOT NULL DEFAULT '',
                    address  INTEGER NOT NULL DEFAULT 0,
                    size     INTEGER NOT NULL DEFAULT 0,
                    sym_type TEXT    NOT NULL DEFAULT '',
                    binding  TEXT    NOT NULL DEFAULT '',
                    section  TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_elf_sym_hash ON elf_symbols(elf_hash);
                CREATE INDEX IF NOT EXISTS idx_elf_sym_name ON elf_symbols(elf_hash, name);
                CREATE INDEX IF NOT EXISTS idx_elf_sym_addr ON elf_symbols(elf_hash, address);

                CREATE TABLE IF NOT EXISTS elf_functions (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    elf_hash    TEXT    NOT NULL,
                    name        TEXT    NOT NULL DEFAULT '',
                    address     INTEGER NOT NULL DEFAULT 0,
                    size        INTEGER NOT NULL DEFAULT 0,
                    parameters  TEXT    NOT NULL DEFAULT '[]',
                    return_type TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_elf_func_hash ON elf_functions(elf_hash);
                CREATE INDEX IF NOT EXISTS idx_elf_func_name ON elf_functions(elf_hash, name);
                CREATE INDEX IF NOT EXISTS idx_elf_func_addr ON elf_functions(elf_hash, address);

                CREATE TABLE IF NOT EXISTS elf_structures (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    elf_hash TEXT NOT NULL,
                    name     TEXT NOT NULL DEFAULT '',
                    fields   TEXT NOT NULL DEFAULT '[]'
                );
                CREATE INDEX IF NOT EXISTS idx_elf_struct_hash ON elf_structures(elf_hash);

                CREATE TABLE IF NOT EXISTS elf_global_vars (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    elf_hash TEXT NOT NULL,
                    name     TEXT NOT NULL DEFAULT '',
                    var_type TEXT NOT NULL DEFAULT 'unknown'
                );
                CREATE INDEX IF NOT EXISTS idx_elf_gvar_hash ON elf_global_vars(elf_hash);
                CREATE INDEX IF NOT EXISTS idx_elf_gvar_name ON elf_global_vars(elf_hash, name);

                CREATE TABLE IF NOT EXISTS history (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp   TEXT NOT NULL,
                    username    TEXT NOT NULL DEFAULT '',
                    model_name  TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL,
                    release_id  INTEGER REFERENCES releases(id) ON DELETE CASCADE,
                    model_id    INTEGER
                );

                -- AI Part 2: per-architecture-model "mind map" index (derived
                -- cache; recomputable from source, excluded from integrity).
                CREATE TABLE IF NOT EXISTS ai_model_mindmaps (
                    model_id        INTEGER PRIMARY KEY
                                        REFERENCES architecture_models(id) ON DELETE CASCADE,
                    mindmap_json    TEXT NOT NULL,
                    source_hash     TEXT,
                    diff_hash       TEXT,
                    builder_version TEXT,
                    char_count      INTEGER DEFAULT 0,
                    updated_at      TEXT
                );

                -- AI Part 2: per-file unified diffs between a current and a
                -- previous source folder. model_id = -1 means project-wide.
                -- (Non-null sentinel so UNIQUE dedups; not declared FK so -1 is
                -- allowed — model-scoped cleanup is explicit in delete_model_mindmap.)
                CREATE TABLE IF NOT EXISTS ai_code_diffs (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_id     INTEGER NOT NULL DEFAULT -1,
                    diff_hash    TEXT NOT NULL,
                    file_path    TEXT NOT NULL,
                    status       TEXT NOT NULL,
                    unified_diff TEXT,
                    UNIQUE(model_id, diff_hash, file_path)
                );
                CREATE INDEX IF NOT EXISTS idx_ai_code_diffs_lookup
                    ON ai_code_diffs(model_id, diff_hash);

                -- #2E Phase 2: per-(model, release) mind maps + code maps so each
                -- release keeps its own (supports intermediary releases). release_id
                -- 0 = "no specific release" (project without releases / pre-release
                -- initial map). Derived cache → excluded from the integrity digest.
                -- model_id FK CASCADEs on model delete; release deletes are cleaned
                -- explicitly in delete_release_record (release_id 0 has no FK row).
                CREATE TABLE IF NOT EXISTS ai_release_maps (
                    model_id        INTEGER NOT NULL
                                        REFERENCES architecture_models(id) ON DELETE CASCADE,
                    release_id      INTEGER NOT NULL DEFAULT 0,
                    mindmap_json    TEXT,
                    code_map_json   TEXT,
                    source_hash     TEXT,
                    diff_hash       TEXT,
                    builder_version TEXT,
                    char_count      INTEGER DEFAULT 0,
                    updated_at      TEXT,
                    PRIMARY KEY (model_id, release_id)
                );

                -- The Code Map of a release (ELF + release source + .o data).
                -- It doesn't depend on the architecture model, so it is keyed
                -- by release alone (release_id 0 = no release). Maps built
                -- before this table existed live per model in ai_release_maps
                -- and are adopted on first read (get_release_code_map).
                -- Derived cache → excluded from the integrity digest.
                CREATE TABLE IF NOT EXISTS release_code_maps (
                    release_id    INTEGER PRIMARY KEY,
                    code_map_json TEXT    NOT NULL,
                    updated_at    TEXT    NOT NULL DEFAULT ''
                );

                -- Source-Level Test Code Injection -----------------------
                -- A test project bundles imported helper files plus a set of
                -- injection hooks that splice snippets into production source.
                CREATE TABLE IF NOT EXISTS test_projects (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT    NOT NULL,
                    created_at TEXT    NOT NULL DEFAULT ''
                );

                -- A test project's own files: imported helpers and the project
                -- files the user changed (gzip-compressed; read lazily).
                CREATE TABLE IF NOT EXISTS test_project_files (
                    test_project_id INTEGER NOT NULL
                                        REFERENCES test_projects(id) ON DELETE CASCADE,
                    rel_path        TEXT    NOT NULL,
                    content_gzip    BLOB    NOT NULL,
                    size            INTEGER NOT NULL DEFAULT 0,
                    ext             TEXT,
                    PRIMARY KEY (test_project_id, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_test_project_files
                    ON test_project_files(test_project_id);

                -- Injection hooks: anchor lines locate the splice point, the
                -- fuzzy resolver re-finds it as the source shifts underneath.
                CREATE TABLE IF NOT EXISTS test_code_injections (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_project_id INTEGER NOT NULL
                                        REFERENCES test_projects(id) ON DELETE CASCADE,
                    src_file_path   TEXT    NOT NULL,
                    function_name   TEXT    NOT NULL DEFAULT '',
                    line_above_code TEXT    NOT NULL DEFAULT '',
                    line_below_code TEXT    NOT NULL DEFAULT '',
                    injected_code   TEXT    NOT NULL DEFAULT '',
                    offset_lines    INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_test_code_injections
                    ON test_code_injections(test_project_id);

                -- Test Builds (#15): real-ECU builds saved per release. The Main
                -- capture is the row with is_main=1 and no test project. Binaries
                -- live in Project.arch.binaries/; build_manifests lists them.
                CREATE TABLE IF NOT EXISTS test_builds (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    release_id      INTEGER NOT NULL
                                        REFERENCES releases(id) ON DELETE CASCADE,
                    test_project_id INTEGER
                                        REFERENCES test_projects(id) ON DELETE CASCADE,
                    name            TEXT    NOT NULL,
                    is_main         INTEGER NOT NULL DEFAULT 0,
                    build_command   TEXT    NOT NULL DEFAULT '',
                    build_cwd       TEXT    NOT NULL DEFAULT '',
                    clean_command   TEXT    NOT NULL DEFAULT '',
                    terminal        TEXT    NOT NULL DEFAULT 'bash',
                    wsl_distro      TEXT    NOT NULL DEFAULT '',
                    source_dir      TEXT    NOT NULL DEFAULT '',
                    output_dir      TEXT    NOT NULL DEFAULT '',
                    capture_status  TEXT    NOT NULL DEFAULT 'none',
                    captured_at     TEXT    NOT NULL DEFAULT '',
                    created_at      TEXT    NOT NULL DEFAULT ''
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_test_builds_name
                    ON test_builds(release_id, name);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_test_builds_main
                    ON test_builds(release_id) WHERE is_main=1;

                -- What a capture saves. test_build_id NULL is the project-wide
                -- list; a build with rows of its own uses only those.
                CREATE TABLE IF NOT EXISTS tracked_artifacts (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_build_id    INTEGER
                                         REFERENCES test_builds(id) ON DELETE CASCADE,
                    path             TEXT    NOT NULL,
                    is_folder        INTEGER NOT NULL DEFAULT 0,
                    include_patterns TEXT    NOT NULL DEFAULT '',
                    exclude_patterns TEXT    NOT NULL DEFAULT '',
                    role             TEXT    NOT NULL DEFAULT 'Flash'
                );
                CREATE INDEX IF NOT EXISTS idx_tracked_artifacts
                    ON tracked_artifacts(test_build_id);

                CREATE TABLE IF NOT EXISTS build_runs (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT    NOT NULL DEFAULT '',
                    ended_at   TEXT    NOT NULL DEFAULT '',
                    username   TEXT    NOT NULL DEFAULT '',
                    status     TEXT    NOT NULL DEFAULT 'running'
                );

                CREATE TABLE IF NOT EXISTS build_run_items (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id        INTEGER NOT NULL
                                      REFERENCES build_runs(id) ON DELETE CASCADE,
                    test_build_id INTEGER
                                      REFERENCES test_builds(id) ON DELETE SET NULL,
                    build_name    TEXT    NOT NULL DEFAULT '',
                    release_id    INTEGER,
                    position      INTEGER NOT NULL DEFAULT 0,
                    status        TEXT    NOT NULL DEFAULT 'pending',
                    returncode    INTEGER,
                    message       TEXT    NOT NULL DEFAULT '',
                    log_gzip      BLOB,
                    conflicts     TEXT    NOT NULL DEFAULT '[]',
                    started_at    TEXT    NOT NULL DEFAULT '',
                    ended_at      TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_build_run_items
                    ON build_run_items(run_id);

                CREATE TABLE IF NOT EXISTS build_manifests (
                    test_build_id INTEGER NOT NULL
                                      REFERENCES test_builds(id) ON DELETE CASCADE,
                    rel_path      TEXT    NOT NULL,
                    role          TEXT    NOT NULL DEFAULT 'Flash',
                    size          INTEGER NOT NULL DEFAULT 0,
                    sha256        TEXT    NOT NULL,
                    PRIMARY KEY (test_build_id, rel_path)
                );

                -- Sync (#16): one row per section per push, and what each
                -- section's state is. Triggers that set `dirty` are added when
                -- a project is tracked (Logic_Sync_Sections).
                CREATE TABLE IF NOT EXISTS sync_sections (
                    scope    TEXT    NOT NULL,
                    section  TEXT    NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    dirty    INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (scope, section)
                );
                CREATE TABLE IF NOT EXISTS sync_log (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision     INTEGER NOT NULL,
                    timestamp    TEXT    NOT NULL DEFAULT '',
                    username     TEXT    NOT NULL DEFAULT '',
                    hostname     TEXT    NOT NULL DEFAULT '',
                    release_id   INTEGER,
                    release_name TEXT    NOT NULL DEFAULT '',
                    model_id     INTEGER,
                    section      TEXT    NOT NULL DEFAULT '',
                    action       TEXT    NOT NULL DEFAULT '',
                    rows_changed INTEGER NOT NULL DEFAULT 0
                );

                -- Target Tests: architecture tests on the real ECU. The code
                -- of each version is kept; approved_version names the version
                -- that counts. pending_* is an AI proposal not yet accepted.
                CREATE TABLE IF NOT EXISTS target_tests (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_key          TEXT    NOT NULL DEFAULT '',
                    title             TEXT    NOT NULL DEFAULT '',
                    port              TEXT    NOT NULL DEFAULT '',
                    requirement       TEXT    NOT NULL DEFAULT '',
                    model_id          INTEGER,
                    release_id        INTEGER,
                    rationale         TEXT    NOT NULL DEFAULT '',
                    approved_version  INTEGER,
                    approved_by       TEXT    NOT NULL DEFAULT '',
                    approved_at       TEXT    NOT NULL DEFAULT '',
                    pending_code      TEXT    NOT NULL DEFAULT '',
                    pending_rationale TEXT    NOT NULL DEFAULT '',
                    created_at        TEXT    NOT NULL DEFAULT '',
                    updated_at        TEXT    NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS target_test_versions (
                    test_id    INTEGER NOT NULL
                                   REFERENCES target_tests(id) ON DELETE CASCADE,
                    version    INTEGER NOT NULL,
                    code       TEXT    NOT NULL DEFAULT '',
                    origin     TEXT    NOT NULL DEFAULT 'user',
                    author     TEXT    NOT NULL DEFAULT '',
                    note       TEXT    NOT NULL DEFAULT '',
                    created_at TEXT    NOT NULL DEFAULT '',
                    PRIMARY KEY (test_id, version)
                );
                CREATE TABLE IF NOT EXISTS target_test_results (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_id     INTEGER NOT NULL
                                    REFERENCES target_tests(id) ON DELETE CASCADE,
                    version     INTEGER NOT NULL DEFAULT 0,
                    approved    INTEGER NOT NULL DEFAULT 0,
                    release_id  INTEGER,
                    verdict     TEXT    NOT NULL DEFAULT '',
                    message     TEXT    NOT NULL DEFAULT '',
                    started_at  TEXT    NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    username    TEXT    NOT NULL DEFAULT '',
                    target_info TEXT    NOT NULL DEFAULT '{}',
                    evidence    TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_target_test_results
                    ON target_test_results(test_id);

                -- "Continue anyway" answers to the clean-release lock.
                CREATE TABLE IF NOT EXISTS clean_lock_overrides (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    release_id INTEGER REFERENCES releases(id) ON DELETE CASCADE,
                    missing    TEXT    NOT NULL DEFAULT '',
                    reason     TEXT    NOT NULL DEFAULT '',
                    username   TEXT    NOT NULL DEFAULT '',
                    created_at TEXT    NOT NULL DEFAULT ''
                );
            """)

            # test_project_files.base_hash: the original a changed file was made from.
            try:
                self._conn.execute("ALTER TABLE test_project_files ADD COLUMN base_hash TEXT")
            except sqlite3.OperationalError:
                pass

            # Add parser_backend column to elf_index if missing (Phase 13 migration)
            try:
                self._conn.execute("ALTER TABLE elf_index ADD COLUMN parser_backend TEXT")
            except sqlite3.OperationalError:
                pass

            # Add code_map_json column to ai_model_mindmaps if missing (Phase 15 migration)
            try:
                self._conn.execute("ALTER TABLE ai_model_mindmaps ADD COLUMN code_map_json TEXT")
            except sqlite3.OperationalError:
                pass

            # Add release_id column to history if missing (Phase 16.5 migration)
            try:
                self._conn.execute("ALTER TABLE history ADD COLUMN release_id INTEGER REFERENCES releases(id) ON DELETE CASCADE")
            except sqlite3.OperationalError:
                pass

            # Add entry_hmac column to history if missing (NC-3: tamper-evidence chain)
            try:
                self._conn.execute("ALTER TABLE history ADD COLUMN entry_hmac TEXT")
            except sqlite3.OperationalError:
                pass

            # Add model_id column to history if missing: entries are attributed to
            # the model's stable id so a rename doesn't orphan its history. No FK —
            # the log must outlive a hard-deleted model.
            try:
                self._conn.execute("ALTER TABLE history ADD COLUMN model_id INTEGER")
            except sqlite3.OperationalError:
                pass

            # #2E Phase 2: migrate legacy per-model maps (ai_model_mindmaps) into the
            # per-(model, release) table, keyed to the currently-active release (or 0
            # when the project has no active release). Idempotent: only runs when the
            # new table is still empty, so re-opening never double-migrates.
            try:
                has_new = self._conn.execute(
                    "SELECT COUNT(*) FROM ai_release_maps").fetchone()[0]
                old_rows = self._conn.execute(
                    "SELECT model_id, mindmap_json, source_hash, diff_hash, "
                    "builder_version, char_count, updated_at, code_map_json "
                    "FROM ai_model_mindmaps").fetchall()
                if has_new == 0 and old_rows:
                    arow = self._conn.execute(
                        "SELECT id FROM releases WHERE is_active=1 LIMIT 1").fetchone()
                    active_rid = arow[0] if arow else 0
                    for r in old_rows:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO ai_release_maps "
                            "(model_id, release_id, mindmap_json, code_map_json, "
                            " source_hash, diff_hash, builder_version, char_count, updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (r[0], active_rid, r[1], r[7], r[2], r[3], r[4], r[5], r[6]))
            except sqlite3.OperationalError:
                pass

            # Multi-symbol-file releases: a release imported before components
            # existed becomes one DEFAULT_SYMBOL_COMPONENT entry. Idempotent —
            # only releases with an ELF and no component rows are touched, and
            # removing a release's last component clears releases.elf_hash, so
            # the entry never comes back.
            self._conn.execute(
                "INSERT INTO release_symbol_files "
                "(release_id, component, elf_hash, elf_path, sort_order, added_at) "
                "SELECT r.id, ?, r.elf_hash, COALESCE(r.elf_path, ''), 0, r.timestamp "
                "FROM releases r WHERE COALESCE(r.elf_hash, '') != '' AND NOT EXISTS "
                " (SELECT 1 FROM release_symbol_files s WHERE s.release_id = r.id)",
                (DEFAULT_SYMBOL_COMPONENT,))

            # A project keeps this identity when it's moved or copied.
            # Not INSERT OR IGNORE: the guard below stops exactly that.
            self._conn.execute(
                "INSERT INTO project_meta (key, value) SELECT 'project_uuid', ? "
                "WHERE NOT EXISTS (SELECT 1 FROM project_meta WHERE key='project_uuid')",
                (uuid.uuid4().hex,))

            # Record / upgrade the schema version on the SAME connection+transaction
            # (must NOT call set_meta here — it opens its own `with self._conn`).
            cur = self._conn.execute(
                "SELECT value FROM project_meta WHERE key='schema_version'"
            )
            row = cur.fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO project_meta (key, value) VALUES ('schema_version', ?)",
                    (str(DB_SCHEMA_VERSION),)
                )
            elif int(row[0]) < (DB_SCHEMA_VERSION if upgrade else _UNCHECKED_VERSION):
                # Everything new was created above. What version 6 does with the
                # ports of older projects needs the password: Logic_Release_Rows.
                # Not written when it's the same: in a shared project that would
                # count as an edit, also of someone who only looks.
                self._conn.execute(
                    "UPDATE project_meta SET value=? WHERE key='schema_version'",
                    (str(DB_SCHEMA_VERSION if upgrade else _UNCHECKED_VERSION),)
                )
            if row is None or upgrade:
                # An older app would mix the models' ports up again. It doesn't
                # look at the version, but every time it opens a project it tries
                # to give it an identity, and this is what it then says.
                self._conn.execute(
                    "CREATE TRIGGER IF NOT EXISTS guard_older_app BEFORE INSERT ON project_meta "
                    "WHEN NEW.key = 'project_uuid' AND EXISTS (SELECT 1 FROM project_meta "
                    "WHERE key = 'project_uuid' AND value IS NOT NEW.value) "
                    f"BEGIN SELECT RAISE(ABORT, '{_TOO_NEW}'); END")
                # Up to 3.1.1 there was no identity. Every older app creates this
                # index when it opens a project, and can't when a view has its name.
                self._conn.execute("DROP INDEX IF EXISTS idx_release_rows")
                self._conn.execute("CREATE VIEW IF NOT EXISTS idx_release_rows AS "
                                   f"SELECT '{_TOO_NEW}' AS note")
            self._conn.commit()
            # A shared project's local copy notes changed sections with triggers.
            # Tables that are new since it was made need theirs.
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                                  "AND name LIKE 'sync\\_%' ESCAPE '\\' LIMIT 1").fetchone():
                from .Logic_Sync_Sections import install_triggers
                install_triggers(self._conn)
        except Exception as e:
            self._conn.rollback()
            raise e

    # ------------------------------------------------------------------
    # Project meta
    # ------------------------------------------------------------------

    def get_meta(self, key: str, default=None):
        cur = self._conn.execute("SELECT value FROM project_meta WHERE key=?", (key,))
        row = cur.fetchone()
        if not row:
            return default
        if key in ENCRYPTED_META_KEYS:
            return self._dec_text("E", row[0])
        return row[0]

    def set_meta(self, key: str, value):
        if self.read_only:
            return  # View-Only: silently ignore incidental metadata writes.
        stored = str(value) if value is not None else None
        if stored is not None and key in ENCRYPTED_META_KEYS:
            stored = self._enc_text("E", stored)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO project_meta (key, value) VALUES (?, ?)",
                (key, stored)
            )

    def get_all_meta(self) -> dict:
        cur = self._conn.execute("SELECT key, value FROM project_meta")
        return {r[0]: (self._dec_text("E", r[1]) if r[0] in ENCRYPTED_META_KEYS else r[1])
                for r in cur.fetchall()}

    # ------------------------------------------------------------------
    # Multi-user activity broadcast (editor writes; View-Only sessions poll)
    # ------------------------------------------------------------------
    _ACTIVITY_KEY = "activity_status"

    def set_activity(self, op: str, state: str, detail: str = ""):
        """Editor broadcasts a long-running AI op ('mindmap'/'codemap'/'diff'/…)
        so other sessions can surface it. state is 'in_progress' or 'idle'. Goes
        through set_meta (skipped for read-only viewers, which never generate)."""
        import json, datetime
        from Application_Logic.Logic_File_Locking import FileLockManager
        payload = {
            "op": op, "state": state, "detail": detail,
            "user": FileLockManager.get_username(),
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        }
        self.set_meta(self._ACTIVITY_KEY, json.dumps(payload))

    def get_activity(self):
        """Returns the current activity dict (fresh read so a poller sees the
        latest committed value), or None."""
        import json
        raw = self.get_meta(self._ACTIVITY_KEY)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # AI Part 2 — mind map (per architecture model)
    # ------------------------------------------------------------------

    def _resolve_release_id(self, release_id) -> int:
        """#2E: map None → the active release id, falling back to 0 ('no specific
        release') for projects without an active release. Explicit ids pass through
        so background workers can pin a stable release."""
        if release_id is not None:
            return release_id
        rid = self.get_active_release_id()
        return rid if rid is not None else 0

    def get_model_mindmap(self, model_id: int, release_id=None) -> Optional[dict]:
        """Return the parsed CompactMindMap dict for a model+release, or None."""
        rid = self._resolve_release_id(release_id)
        cur = self._conn.execute(
            "SELECT mindmap_json FROM ai_release_maps WHERE model_id=? AND release_id=?",
            (model_id, rid))
        row = cur.fetchone()
        if not row or not row[0]:
            return None
        try:
            return json.loads(self._dec_text("C", row[0]))
        except (ValueError, TypeError):
            return None

    def get_model_ids_with_mindmap(self, release_id=None) -> set:
        """model_ids that have a non-empty mind map for the given (or active)
        release — a cheap existence check for the indexed ✓/○ markers."""
        rid = self._resolve_release_id(release_id)
        cur = self._conn.execute(
            "SELECT model_id FROM ai_release_maps "
            "WHERE release_id=? AND mindmap_json IS NOT NULL AND mindmap_json != ''",
            (rid,))
        return {r[0] for r in cur.fetchall()}

    def get_model_mindmap_meta(self, model_id: int, release_id=None) -> Optional[dict]:
        """Return provenance (source_hash/diff_hash/builder_version/char_count/
        updated_at) WITHOUT loading the large mindmap_json blob, or None."""
        rid = self._resolve_release_id(release_id)
        cur = self._conn.execute(
            "SELECT source_hash, diff_hash, builder_version, char_count, updated_at "
            "FROM ai_release_maps WHERE model_id=? AND release_id=?", (model_id, rid))
        row = cur.fetchone()
        if not row:
            return None
        return {
            "source_hash": row[0], "diff_hash": row[1],
            "builder_version": row[2], "char_count": row[3], "updated_at": row[4],
        }

    def save_model_mindmap(self, model_id: int, mindmap_json: str,
                           source_hash: str = "", diff_hash: str = "",
                           builder_version: str = "", char_count: int = 0,
                           updated_at: str = "", code_map_json: Optional[str] = None,
                           release_id=None) -> None:
        """Insert or replace the mind map row for a model+release. Preserves any
        existing code_map_json when the caller doesn't supply one (and vice-versa)."""
        rid = self._resolve_release_id(release_id)
        with self._conn:
            existing = self._conn.execute(
                "SELECT code_map_json FROM ai_release_maps "
                "WHERE model_id=? AND release_id=?", (model_id, rid)).fetchone()
            # Decrypt the preserved existing value so the single _enc_text below
            # encrypts exactly once (never double-encrypts retained ciphertext).
            existing_cm = self._dec_text("C", existing[0]) if existing else None
            cm = code_map_json if code_map_json is not None else existing_cm
            self._conn.execute(
                "INSERT OR REPLACE INTO ai_release_maps "
                "(model_id, release_id, mindmap_json, source_hash, diff_hash, "
                " builder_version, char_count, updated_at, code_map_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (model_id, rid, self._enc_text("C", mindmap_json), source_hash,
                 diff_hash, builder_version, int(char_count or 0), updated_at,
                 self._enc_text("C", cm)))

    def get_release_code_map(self, release_id=None) -> Optional[dict]:
        """The parsed Code Map of a release (None → the active release), or
        None when it has never been built.

        Projects saved before Code Maps were per release keep them per model
        in ai_release_maps: the most recently built of those is adopted as
        the release's map (and stored, unless the project is read-only)."""
        rid = self._resolve_release_id(release_id)
        row = self._conn.execute(
            "SELECT code_map_json FROM release_code_maps WHERE release_id=?",
            (rid,)).fetchone()
        if row and row[0]:
            try:
                return json.loads(self._dec_text("C", row[0]))
            except (ValueError, TypeError):
                return None
        best, best_raw = None, None
        for (raw,) in self._conn.execute(
                "SELECT code_map_json FROM ai_release_maps WHERE release_id=?"
                " AND code_map_json IS NOT NULL AND code_map_json != ''", (rid,)):
            try:
                text = self._dec_text("C", raw)
                cm = json.loads(text)
            except (ValueError, TypeError):
                continue
            if best is None or (cm.get("built_at") or "") > (best.get("built_at") or ""):
                best, best_raw = cm, text
        if best is not None and not self.read_only:
            self.save_release_code_map(best_raw, release_id=rid)
        return best

    def save_release_code_map(self, code_map_json: str, release_id=None) -> None:
        """Store (replace) the Code Map JSON of a release."""
        rid = self._resolve_release_id(release_id)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO release_code_maps"
                " (release_id, code_map_json, updated_at) VALUES (?, ?, ?)",
                (rid, self._enc_text("C", code_map_json),
                 datetime.datetime.now().isoformat(timespec="seconds")))

    def get_project_map(self, release_id=None) -> Optional[dict]:
        """The release's project-wide map (Logic_Project_Map). It's kept inside
        the release's Code Map, so it's encrypted and synced with it and needs no
        table of its own; rebuilding the Code Map drops it, as it's then stale."""
        pm = (self.get_release_code_map(release_id) or {}).get("project_map")
        return pm if isinstance(pm, dict) else None

    def save_project_map(self, project_map: dict, release_id=None) -> None:
        code_map = self.get_release_code_map(release_id)
        if code_map is None:
            return
        code_map["project_map"] = project_map
        self.save_release_code_map(json.dumps(code_map), release_id=release_id)

    def has_release_code_map(self, release_id=None) -> bool:
        return self.get_release_code_map(release_id) is not None

    def get_model_code_map(self, model_id: int, release_id=None) -> Optional[dict]:
        """The Code Map seen from a model: the release's map. Kept with its
        model argument for its many callers — the map is the same for every
        model of a release."""
        return self.get_release_code_map(release_id)

    def save_model_code_map(self, model_id: int, code_map_json: str,
                            release_id=None) -> None:
        """Save the release's Code Map (``model_id`` is ignored — see
        get_model_code_map)."""
        self.save_release_code_map(code_map_json, release_id=release_id)

    def delete_model_mindmap(self, model_id: int, release_id=None) -> None:
        """Remove a model's map row(s) AND its code-diff rows (the diff table is not
        an FK, so its cascade is explicit). With release_id=None this clears ALL
        releases for the model (used on regenerate/model reset); pass a release_id to
        drop just that release's map."""
        with self._conn:
            if release_id is None:
                self._conn.execute(
                    "DELETE FROM ai_release_maps WHERE model_id=?", (model_id,))
            else:
                self._conn.execute(
                    "DELETE FROM ai_release_maps WHERE model_id=? AND release_id=?",
                    (model_id, release_id))
            self._conn.execute(
                "DELETE FROM ai_code_diffs WHERE model_id=?", (model_id,))

    def has_model_mindmap(self, model_id: int, release_id=None) -> bool:
        rid = self._resolve_release_id(release_id)
        cur = self._conn.execute(
            "SELECT 1 FROM ai_release_maps WHERE model_id=? AND release_id=? LIMIT 1",
            (model_id, rid))
        return cur.fetchone() is not None

    def set_model_diff_hash(self, model_id: int, diff_hash: str, release_id=None) -> None:
        """Record the latest computed diff hash for a model+release (used by the
        Change Log to find its diff rows) without disturbing the mind/code map."""
        rid = self._resolve_release_id(release_id)
        with self._conn:
            cur = self._conn.execute(
                "SELECT 1 FROM ai_release_maps WHERE model_id=? AND release_id=?",
                (model_id, rid))
            if cur.fetchone():
                self._conn.execute(
                    "UPDATE ai_release_maps SET diff_hash=? WHERE model_id=? AND release_id=?",
                    (diff_hash, model_id, rid))
            else:
                ts = datetime.datetime.now().isoformat()
                self._conn.execute(
                    "INSERT INTO ai_release_maps (model_id, release_id, diff_hash, updated_at) "
                    "VALUES (?, ?, ?, ?)", (model_id, rid, diff_hash, ts))

    # ------------------------------------------------------------------
    # AI Part 2 — per-file code diffs (current vs previous source)
    # ------------------------------------------------------------------

    def save_code_diffs(self, model_id: int, diff_hash: str,
                        diffs: list) -> None:
        """Clear prior rows for (model_id, diff_hash) then batch-insert. diffs is
        a list of {'file_path','status','unified_diff'} dicts. model_id=-1 for
        project-wide/inception diffs. Clear-then-executemany keeps it batch-
        friendly (EDR per-syscall I/O constraint)."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM ai_code_diffs WHERE model_id=? AND diff_hash=?",
                (model_id, diff_hash))
            self._conn.executemany(
                "INSERT OR REPLACE INTO ai_code_diffs "
                "(model_id, diff_hash, file_path, status, unified_diff) "
                "VALUES (?, ?, ?, ?, ?)",
                [(model_id, diff_hash, d.get("file_path", ""),
                  d.get("status", ""), self._enc_text("C", d.get("unified_diff", "")))
                 for d in diffs],
            )

    def get_code_diffs(self, model_id: int, diff_hash: str) -> list:
        cur = self._conn.execute(
            "SELECT file_path, status, unified_diff FROM ai_code_diffs "
            "WHERE model_id=? AND diff_hash=? ORDER BY file_path",
            (model_id, diff_hash))
        return [{"file_path": r[0], "status": r[1],
                 "unified_diff": self._dec_text("C", r[2])}
                for r in cur.fetchall()]

    def has_code_diff(self, model_id: int, diff_hash: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM ai_code_diffs WHERE model_id=? AND diff_hash=? LIMIT 1",
            (model_id, diff_hash))
        return cur.fetchone() is not None

    def list_diff_files(self, model_id: int, diff_hash: str) -> list:
        cur = self._conn.execute(
            "SELECT file_path FROM ai_code_diffs WHERE model_id=? AND diff_hash=? "
            "ORDER BY file_path", (model_id, diff_hash))
        return [r[0] for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Column layout
    # ------------------------------------------------------------------

    def migrate_columns(self, layout: list, renames: dict, removed) -> None:
        """Save a changed layout. The cells follow a renamed column in every release
        and baseline, not only in the open one. A deleted column's cells go too,
        except in a baseline, which keeps what it recorded."""
        from .Logic_Column_Layout import migrate_rows

        def moved(text: str, gone) -> Optional[str]:
            plain = self._dec_text("A", text)
            if not any(json.dumps(n) in plain for n in (*renames, *gone)):
                return None
            return self._enc_text("A", json.dumps(migrate_rows([json.loads(plain)], renames, gone)[0]))

        with self._conn:
            if renames or removed:
                for table, frozen in (("architecture_rows", "0"), ("release_model_rows",
                                      "(SELECT is_baseline FROM releases WHERE id = release_id)")):
                    rows = self._conn.execute(f"SELECT rowid, row_data, {frozen} FROM {table}").fetchall()
                    changed = [(new, r[0]) for r in rows
                               if (new := moved(r[1], () if r[2] else removed)) is not None]
                    self._conn.executemany(f"UPDATE {table} SET row_data=? WHERE rowid=?", changed)
            if renames:
                for key, value in self._conn.execute(
                        "SELECT key, value FROM project_meta WHERE key LIKE 'baseline\\_layout\\_%' "
                        "ESCAPE '\\'").fetchall():
                    data = json.loads(value)
                    data["layout"] = [[renames.get(c[0], c[0]), *c[1:]] for c in data.get("layout") or []]
                    self._conn.execute("UPDATE project_meta SET value=? WHERE key=?",
                                       (json.dumps(data), key))
                # The lists of older versions stay as they are. This is applied on reading them.
                log = json.loads(self.get_meta(OLD_ROWS_RENAMES) or "[]") + [renames]
                self._conn.execute("INSERT OR REPLACE INTO project_meta (key, value) VALUES (?,?)",
                                   (OLD_ROWS_RENAMES, json.dumps(log)))
            self._write_column_layout(layout)

    def save_column_layout(self, layout: list):
        with self._conn:
            self._write_column_layout(layout)

    def _write_column_layout(self, layout: list) -> None:
        # Visibility is tri-state: True=Show (1), False=Hide (0), None=Auto (2).
        # "Auto" is used by Init/Cyclic columns whose effective visibility is
        # computed from row content at render time.
        self._conn.execute("DELETE FROM column_layout")
        rows = []
        for i, col in enumerate(layout):
            name = col[0]
            col_type = col[1]
            vis = col[2] if len(col) > 2 else True
            visible = 2 if vis is None else (1 if vis else 0)
            width = int(col[3]) if len(col) > 3 and col[3] is not None else 100
            rows.append((i, name, col_type, visible, width))
        self._conn.executemany(
            "INSERT INTO column_layout (sort_order, col_name, col_type, col_visible, col_width)"
            " VALUES (?,?,?,?,?)",
            rows
        )

    def load_column_layout(self) -> list:
        cur = self._conn.execute(
            "SELECT col_name, col_type, col_visible, col_width"
            " FROM column_layout ORDER BY sort_order"
        )
        return [(r[0], r[1], _decode_visible(r[2]), r[3]) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Test-case design
    # ------------------------------------------------------------------

    def get_test_case_design(self) -> dict:
        cur = self._conn.execute("SELECT key, value FROM test_case_design")
        return {r[0]: r[1] for r in cur.fetchall()}

    def set_test_case_design(self, data: dict):
        with self._conn:
            self._conn.execute("DELETE FROM test_case_design")
            self._conn.executemany(
                "INSERT INTO test_case_design (key, value) VALUES (?, ?)",
                [(k, str(v) if v is not None else None) for k, v in data.items()]
            )

    # ------------------------------------------------------------------
    # UI state
    # ------------------------------------------------------------------

    def get_ui_state(self, key: str, default=None):
        cur = self._conn.execute("SELECT value FROM ui_state WHERE key=?", (key,))
        row = cur.fetchone()
        return row[0] if row else default

    def set_ui_state(self, key: str, value):
        if self.read_only:
            return  # View-Only: silently ignore incidental UI-state writes.
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO ui_state (key, value) VALUES (?, ?)",
                (key, str(value) if value is not None else None)
            )

    # ------------------------------------------------------------------
    # Architecture models
    # ------------------------------------------------------------------

    def get_all_models(self) -> list:
        cur = self._conn.execute(
            "SELECT id, name, status, is_deleted, sort_order"
            " FROM architecture_models ORDER BY sort_order, id"
        )
        return [dict(r) for r in cur.fetchall()]

    def create_model(self, name: str, status: str = "In Work", sort_order: int = 0) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO architecture_models (name, status, sort_order) VALUES (?, ?, ?)",
                (name, status, sort_order)
            )
            return cur.lastrowid

    def delete_model(self, model_id: int):
        """Permanently remove a model and (via ON DELETE CASCADE) all of its
        rows, metadata, mind maps and release maps. Used for hard-deleting
        empty models; soft delete just flips is_deleted via update_model."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM architecture_models WHERE id=?", (model_id,)
            )

    def update_model(self, model_id: int, **kwargs):
        allowed = {"name", "status", "is_deleted", "sort_order"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return
        set_clause = ", ".join(f"{k}=?" for k in fields)
        with self._conn:
            self._conn.execute(
                f"UPDATE architecture_models SET {set_clause} WHERE id=?",
                list(fields.values()) + [model_id]
            )

    def get_model_rows(self, model_id: int) -> list:
        with _timed("get_model_rows", model_id=model_id):
            cur = self._conn.execute(
                "SELECT row_data FROM architecture_rows"
                " WHERE model_id=? ORDER BY row_index",
                (model_id,)
            )
            return [json.loads(self._dec_text("A", r[0])) for r in cur.fetchall()]

    def get_row_count(self, model_id: int) -> int:
        """Row count for a model without deserialising any row payloads."""
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM architecture_rows WHERE model_id=?", (model_id,)
        )
        return int(cur.fetchone()[0])

    def get_model_row(self, model_id: int, row_index: int) -> dict:
        cur = self._conn.execute(
            "SELECT row_data FROM architecture_rows"
            " WHERE model_id=? AND row_index=?",
            (model_id, row_index)
        )
        row = cur.fetchone()
        return json.loads(self._dec_text("A", row[0])) if row else {}

    def save_model_rows(self, model_id: int, rows: list, for_release: Optional[int] = None):
        """``for_release``: the release the rows were read from, for work that takes a
        while. If another one is open by now, nothing is saved: the table holds the
        other release's ports."""
        with _timed("save_model_rows", model_id=model_id, rows=len(rows)):
            with self._conn:
                self._conn.execute(
                    "DELETE FROM architecture_rows WHERE model_id=?", (model_id,)
                )
                # After the first write, so that nobody can switch in between.
                if for_release is not None and self.get_active_release_id() != for_release:
                    raise ReleaseChangedError("Another release was opened meanwhile, so nothing was "
                                              "changed in it. Open the release and start again.")
                self._conn.executemany(
                    "INSERT INTO architecture_rows (model_id, row_index, row_data) VALUES (?,?,?)",
                    [(model_id, i, self._enc_text("A", json.dumps(row)))
                     for i, row in enumerate(rows)]
                )

    def upsert_model_row(self, model_id: int, row_index: int, row_data: dict):
        """Insert or update a single row — used by dirty-row incremental saves."""
        with _timed("upsert_model_row", model_id=model_id, row_index=row_index):
            with self._conn:
                self._conn.execute(
                    "INSERT INTO architecture_rows (model_id, row_index, row_data)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(model_id, row_index)"
                    " DO UPDATE SET row_data=excluded.row_data",
                    (model_id, row_index, self._enc_text("A", json.dumps(row_data)))
                )

    def upsert_model_rows_batch(self, model_id: int, rows: dict):
        """Upsert a batch of {row_index: row_data} — used by dirty-row saves."""
        with _timed("upsert_model_rows_batch", model_id=model_id, rows=len(rows)):
            with self._conn:
                self._conn.executemany(
                    "INSERT INTO architecture_rows (model_id, row_index, row_data)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(model_id, row_index)"
                    " DO UPDATE SET row_data=excluded.row_data",
                    [(model_id, idx, self._enc_text("A", json.dumps(data)))
                     for idx, data in rows.items()]
                )

    def delete_model_row(self, model_id: int, row_index: int):
        with self._conn:
            self._conn.execute(
                "DELETE FROM architecture_rows WHERE model_id=? AND row_index=?",
                (model_id, row_index)
            )

    def copy_model_rows(self, src_model_id: int, dst_model_id: int):
        rows = self.get_model_rows(src_model_id)
        self.save_model_rows(dst_model_id, rows)

    def get_model_metadata(self, model_id: int) -> dict:
        cur = self._conn.execute(
            "SELECT key, value FROM model_metadata WHERE model_id=?",
            (model_id,)
        )
        return {r[0]: json.loads(self._dec_text("A", r[1])) if r[1] else None
                for r in cur.fetchall()}

    def save_model_metadata(self, model_id: int, metadata: dict):
        with self._conn:
            self._conn.execute("DELETE FROM model_metadata WHERE model_id=?", (model_id,))
            if metadata:
                self._conn.executemany(
                    "INSERT INTO model_metadata (model_id, key, value) VALUES (?,?,?)",
                    [(model_id, k, self._enc_text("A", json.dumps(v)))
                     for k, v in metadata.items()]
                )

    def copy_model_metadata(self, src_model_id: int, dst_model_id: int):
        meta = self.get_model_metadata(src_model_id)
        self.save_model_metadata(dst_model_id, meta)

    # ------------------------------------------------------------------
    # Releases
    # ------------------------------------------------------------------

    def get_all_releases(self) -> list:
        cur = self._conn.execute(
            "SELECT id, name, is_baseline, parent_release_name, description, timestamp,"
            "       elf_path, elf_hash, is_deleted, deletion_comment, is_active, sort_order"
            " FROM releases ORDER BY sort_order, id"
        )
        return [dict(r) for r in cur.fetchall()]

    def create_release(self, name: str, is_baseline: int = 0,
                       parent_release_name=None, description: str = "",
                       timestamp: str = "", elf_path=None,
                       elf_hash=None, sort_order: int = 0) -> int:
        ts = timestamp or datetime.datetime.now().isoformat()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO releases (name, is_baseline, parent_release_name, description,"
                " timestamp, elf_path, elf_hash, sort_order)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (name, is_baseline, parent_release_name, description,
                 ts, elf_path, elf_hash, sort_order)
            )
            rid = cur.lastrowid
            if elf_hash:
                # A release created with an ELF starts with it as its one
                # (default) component; branch/baseline then copy the source's
                # full component set over it.
                self._conn.execute(
                    "INSERT INTO release_symbol_files"
                    " (release_id, component, elf_hash, elf_path, sort_order, added_at)"
                    " VALUES (?,?,?,?,0,?)",
                    (rid, DEFAULT_SYMBOL_COMPONENT, elf_hash, elf_path or "", ts))
            return rid

    def update_release(self, release_id: int, **kwargs):
        allowed = {"name", "is_baseline", "parent_release_name", "description",
                   "timestamp", "elf_path", "elf_hash",
                   "is_deleted", "deletion_comment", "is_active", "sort_order"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return
        set_clause = ", ".join(f"{k}=?" for k in fields)
        with self._conn:
            self._conn.execute(
                f"UPDATE releases SET {set_clause} WHERE id=?",
                list(fields.values()) + [release_id]
            )
            if "elf_hash" in fields:
                self._apply_primary_elf(release_id, fields["elf_hash"],
                                        fields.get("elf_path"))

    def _apply_primary_elf(self, release_id: int, elf_hash, elf_path) -> None:
        """Legacy single-ELF writes (update_release(elf_hash=…)) set the
        PRIMARY component's file; the component table stays the source of
        truth, so a None from a caller's stale in-memory copy never drops
        component files. Call inside a transaction."""
        if elf_hash:
            row = self._conn.execute(
                "SELECT component, elf_hash FROM release_symbol_files"
                " WHERE release_id=? ORDER BY sort_order, rowid LIMIT 1",
                (release_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO release_symbol_files"
                    " (release_id, component, elf_hash, elf_path, sort_order, added_at)"
                    " VALUES (?,?,?,?,0,?)",
                    (release_id, DEFAULT_SYMBOL_COMPONENT, elf_hash, elf_path or "",
                     datetime.datetime.now().isoformat(timespec="seconds")))
            elif row[1] != elf_hash or elf_path:
                self._conn.execute(
                    "UPDATE release_symbol_files SET elf_hash=?,"
                    " elf_path=COALESCE(NULLIF(?, ''), elf_path)"
                    " WHERE release_id=? AND component=?",
                    (elf_hash, elf_path or "", release_id, row[0]))
        self._sync_release_primary_elf(release_id)

    def set_active_release(self, release_id: Optional[int]):
        with self._conn:
            self._conn.execute("UPDATE releases SET is_active=0")
            if release_id is not None:
                self._conn.execute(
                    "UPDATE releases SET is_active=1 WHERE id=?", (release_id,)
                )

    def get_active_release_id(self) -> Optional[int]:
        cur = self._conn.execute("SELECT id FROM releases WHERE is_active=1 AND is_deleted=0")
        row = cur.fetchone()
        return row[0] if row else None

    def delete_release_record(self, release_id: int):
        with self._conn:
            # #2E: ai_release_maps has no FK on release_id (the 0 sentinel has no
            # matching row), so clean its per-release maps explicitly. Source blobs
            # and release_rows cascade via their FKs.
            self._conn.execute(
                "DELETE FROM ai_release_maps WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_code_maps WHERE release_id=?", (release_id,))
            self._conn.execute("DELETE FROM releases WHERE id=?", (release_id,))

    # ------------------------------------------------------------------
    # Release symbol files — one per component (FBL, APP, …)
    # ------------------------------------------------------------------

    def get_release_symbol_files(self, release_id: int) -> list:
        """[{component, elf_hash, elf_path, sort_order, added_at}] in priority
        order (the first entry is the release's primary file)."""
        cur = self._conn.execute(
            "SELECT component, elf_hash, elf_path, sort_order, added_at"
            " FROM release_symbol_files WHERE release_id=?"
            " ORDER BY sort_order, rowid", (release_id,))
        return [dict(r) for r in cur.fetchall()]

    def get_release_elf_hashes(self, release_id: Optional[int]) -> list:
        if release_id is None:
            return []
        return elf_hash_list(f["elf_hash"]
                             for f in self.get_release_symbol_files(release_id))

    def set_release_symbol_file(self, release_id: int, component: str,
                                elf_hash: str, elf_path: str = "",
                                _allow_frozen: bool = False) -> str:
        """Attach (or replace) the symbol file of one component. Returns
        'added' or 'replaced'. A component keeps its position on replace."""
        component = (component or "").strip()
        if not component:
            raise ValueError("Component name cannot be empty.")
        if not elf_hash:
            raise ValueError("Symbol file has no hash (import failed?).")
        self._guard_release_writable(release_id, _allow_frozen)
        files = self.get_release_symbol_files(release_id)
        clash = next((f for f in files if f["elf_hash"] == elf_hash
                      and f["component"] != component), None)
        if clash:
            raise ValueError(f"That file is already attached to this release "
                             f"as component '{clash['component']}'.")
        existing = next((f for f in files if f["component"] == component), None)
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        with self._conn:
            if existing:
                self._conn.execute(
                    "UPDATE release_symbol_files SET elf_hash=?, elf_path=?, added_at=?"
                    " WHERE release_id=? AND component=?",
                    (elf_hash, elf_path or "", ts, release_id, component))
            else:
                order = max((f["sort_order"] for f in files), default=-1) + 1
                self._conn.execute(
                    "INSERT INTO release_symbol_files"
                    " (release_id, component, elf_hash, elf_path, sort_order, added_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (release_id, component, elf_hash, elf_path or "", order, ts))
            self._sync_release_primary_elf(release_id)
        return "replaced" if existing else "added"

    def remove_release_symbol_file(self, release_id: int,
                                   component: str) -> Optional[dict]:
        """Detach one component's file; returns the removed entry (or None)."""
        self._guard_release_writable(release_id, False)
        existing = next((f for f in self.get_release_symbol_files(release_id)
                         if f["component"] == component), None)
        if existing is None:
            return None
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_symbol_files WHERE release_id=? AND component=?",
                (release_id, component))
            self._sync_release_primary_elf(release_id)
        return existing

    def rename_release_symbol_file(self, release_id: int, old: str, new: str) -> None:
        new = (new or "").strip()
        if not new:
            raise ValueError("Component name cannot be empty.")
        self._guard_release_writable(release_id, False)
        names = {f["component"] for f in self.get_release_symbol_files(release_id)}
        if old not in names:
            raise ValueError(f"No component '{old}' in this release.")
        if new != old and new in names:
            raise ValueError(f"Component '{new}' already exists in this release.")
        with self._conn:
            self._conn.execute(
                "UPDATE release_symbol_files SET component=?"
                " WHERE release_id=? AND component=?", (new, release_id, old))

    def copy_release_symbol_files(self, src_id: int, dst_id: int) -> None:
        """Give ``dst`` exactly ``src``'s component files (branch / baseline).
        The ELF data is shared by hash, so nothing is duplicated."""
        files = self.get_release_symbol_files(src_id)
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_symbol_files WHERE release_id=?", (dst_id,))
            self._conn.executemany(
                "INSERT INTO release_symbol_files"
                " (release_id, component, elf_hash, elf_path, sort_order, added_at)"
                " VALUES (?,?,?,?,?,?)",
                [(dst_id, f["component"], f["elf_hash"], f["elf_path"],
                  f["sort_order"], f["added_at"]) for f in files])
            self._sync_release_primary_elf(dst_id)

    def _sync_release_primary_elf(self, release_id: int) -> None:
        """Mirror the first component into releases.elf_hash/elf_path (None
        when the release has no symbol file left). Call inside a transaction."""
        row = self._conn.execute(
            "SELECT elf_hash, elf_path FROM release_symbol_files WHERE release_id=?"
            " ORDER BY sort_order, rowid LIMIT 1", (release_id,)).fetchone()
        self._conn.execute(
            "UPDATE releases SET elf_hash=?, elf_path=? WHERE id=?",
            (row[0] if row else None, (row[1] or None) if row else None, release_id))

    def is_elf_referenced(self, elf_hash: str) -> bool:
        """True while any release (or baseline) still uses this ELF's data."""
        return self._conn.execute(
            "SELECT 1 FROM release_symbol_files WHERE elf_hash=?"
            " UNION SELECT 1 FROM releases WHERE elf_hash=? LIMIT 1",
            (elf_hash, elf_hash)).fetchone() is not None

    def drop_elf_if_unreferenced(self, elf_hash: str) -> bool:
        """Delete an ELF's symbol data once no release uses it any more (a
        removed or replaced component file). Returns True if dropped."""
        if not elf_hash or self.is_elf_referenced(elf_hash):
            return False
        self.delete_elf(elf_hash)
        return True

    def get_symbol_components(self, files: list, names) -> dict:
        """{name: [components defining it]} for ``names`` (functions or global
        variables), components in the release's priority order."""
        names = [n for n in dict.fromkeys(names) if n]
        if not files or not names:
            return {}
        comp_of = {}
        for f in files:
            comp_of.setdefault(f["elf_hash"], []).append(f["component"])
        hashes = list(comp_of)
        order = {f["component"]: i for i, f in enumerate(files)}
        out: dict = {}
        for table in ("elf_functions", "elf_global_vars", "elf_inlined_functions"):
            cur = self._conn.execute(
                f"SELECT DISTINCT elf_hash, name FROM {table}"
                f" WHERE elf_hash IN {_in_params(hashes)} AND name IN {_in_params(names)}",
                hashes + names)
            for h, n in cur.fetchall():
                for comp in comp_of.get(h, []):
                    lst = out.setdefault(n, [])
                    if comp not in lst:
                        lst.append(comp)
        for lst in out.values():
            lst.sort(key=lambda c: order.get(c, 0))
        return out

    # ------------------------------------------------------------------
    # #2E — release-keyed source code store (gzip blobs, lazy reads)
    # ------------------------------------------------------------------

    def save_release_source_files(self, release_id: int, files, progress=None,
                                  batch: int = 200) -> int:
        """Replace the stored source for a release with ``files``.

        ``files`` is an iterable of ``(rel_path, text)`` pairs. Each file is
        gzip-compressed and inserted in batches so peak RAM stays at ~one batch.
        ``progress(rel_path, idx, total_or_None)`` is called per file for the
        loading window's per-file log. Returns the number of files stored.
        """
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_source_files WHERE release_id=?", (release_id,))
            rows = []
            count = 0
            for rel_path, text in files:
                data = (text or "").encode("utf-8", errors="replace")
                blob = self._enc_blob("B", gzip.compress(data))
                content_hash = hashlib.sha256(data).hexdigest()
                ext = os.path.splitext(rel_path)[1].lower()
                rows.append((release_id, rel_path, blob, len(data), content_hash, ext))
                count += 1
                if progress is not None:
                    progress(rel_path, count, None)
                if len(rows) >= batch:
                    self._conn.executemany(
                        "INSERT OR REPLACE INTO release_source_files "
                        "(release_id, rel_path, content_gzip, size, content_hash, ext) "
                        "VALUES (?,?,?,?,?,?)", rows)
                    rows = []
            if rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO release_source_files "
                    "(release_id, rel_path, content_gzip, size, content_hash, ext) "
                    "VALUES (?,?,?,?,?,?)", rows)
        return count

    def list_release_source_files(self, release_id: int) -> list:
        """Return [{rel_path, size, content_hash, ext}] WITHOUT decompressing —
        a cheap listing for build_index / diff stat-gating."""
        cur = self._conn.execute(
            "SELECT rel_path, size, content_hash, ext FROM release_source_files "
            "WHERE release_id=? ORDER BY rel_path", (release_id,))
        return [{"rel_path": r[0], "size": r[1], "content_hash": r[2], "ext": r[3]}
                for r in cur.fetchall()]

    def read_release_source_file(self, release_id: int, rel_path: str) -> Optional[str]:
        """Decompress and return a SINGLE stored file's text, or None if absent."""
        cur = self._conn.execute(
            "SELECT content_gzip FROM release_source_files "
            "WHERE release_id=? AND rel_path=?", (release_id, rel_path))
        row = cur.fetchone()
        if not row or row[0] is None:
            return None
        try:
            return gzip.decompress(self._dec_blob("B", row[0])).decode("utf-8", errors="replace")
        except (OSError, EOFError):
            return None

    def has_release_source(self, release_id: int) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM release_source_files WHERE release_id=? LIMIT 1", (release_id,))
        return cur.fetchone() is not None

    def get_release_source_total_size(self, release_id: int) -> int:
        """Sum of uncompressed sizes (for the UI's stored-size display)."""
        cur = self._conn.execute(
            "SELECT COALESCE(SUM(size), 0), COUNT(*) FROM release_source_files "
            "WHERE release_id=?", (release_id,))
        row = cur.fetchone()
        return int(row[0] or 0)

    def get_release_ids_with_source(self) -> set:
        """release_ids that have at least one stored source file (for ✓/○ markers)."""
        cur = self._conn.execute(
            "SELECT DISTINCT release_id FROM release_source_files")
        return {r[0] for r in cur.fetchall()}

    def delete_release_source(self, release_id: int) -> None:
        """#2E Unload: drop ONLY the source blobs for a release; mind/code maps stay."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_source_files WHERE release_id=?", (release_id,))

    # ------------------------------------------------------------------
    # #6: .o enrichment layer (release-scoped, mirrors the #2E source pattern)
    # ------------------------------------------------------------------

    def save_release_object_config(self, release_id: int, obj_dir: str,
                                   include_glob: str = "**/*.o",
                                   exclude_globs: str = "") -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO release_object_config "
                "(release_id, obj_dir, include_glob, exclude_globs, dataset_hash) "
                "VALUES (?,?,?,?, COALESCE((SELECT dataset_hash FROM "
                "release_object_config WHERE release_id=?), ''))",
                (release_id, obj_dir, include_glob or "**/*.o",
                 exclude_globs or "", release_id))

    def get_release_object_config(self, release_id: int) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT obj_dir, include_glob, exclude_globs, dataset_hash "
            "FROM release_object_config WHERE release_id=?", (release_id,)
        ).fetchone()
        if not row:
            return None
        return {"obj_dir": row[0], "include_glob": row[1],
                "exclude_globs": row[2], "dataset_hash": row[3]}

    def replace_release_objects(self, release_id: int, objects, edges,
                                inlined, dataset_hash: str, data_refs=()) -> None:
        """Atomically replace a release's whole object dataset.

        objects: iterable of (rel_path, cu_file, content_hash, status)
        edges:   iterable of (caller, callee, rel_path)
        inlined: iterable of (name, caller, rel_path)
        data_refs: iterable of (function, symbol, rel_path)
        """
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_objects WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_object_edges WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_object_data_refs WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_inlined_functions WHERE release_id=?",
                (release_id,))
            self._conn.executemany(
                "INSERT OR REPLACE INTO release_objects "
                "(release_id, rel_path, cu_file, content_hash, status) "
                "VALUES (?,?,?,?,?)",
                [(release_id, *o) for o in objects])
            self._conn.executemany(
                "INSERT OR REPLACE INTO release_object_edges "
                "(release_id, caller, callee, rel_path) VALUES (?,?,?,?)",
                [(release_id, *e) for e in edges])
            self._conn.executemany(
                "INSERT OR REPLACE INTO release_object_data_refs "
                "(release_id, function, symbol, rel_path) VALUES (?,?,?,?)",
                [(release_id, *r) for r in data_refs])
            self._conn.executemany(
                "INSERT OR REPLACE INTO release_inlined_functions "
                "(release_id, name, caller, rel_path) VALUES (?,?,?,?)",
                [(release_id, *i) for i in inlined])
            self._conn.execute(
                "UPDATE release_object_config SET dataset_hash=? WHERE release_id=?",
                (dataset_hash, release_id))

    def get_release_object_edges(self, release_id: int) -> set:
        """Unique (caller, callee) pairs across all of the release's objects."""
        cur = self._conn.execute(
            "SELECT DISTINCT caller, callee FROM release_object_edges "
            "WHERE release_id=?", (release_id,))
        return {(r[0], r[1]) for r in cur.fetchall()}

    def get_release_object_data_refs(self, release_id: int) -> set:
        """Unique (function, data symbol) pairs across the release's objects."""
        cur = self._conn.execute(
            "SELECT DISTINCT function, symbol FROM release_object_data_refs "
            "WHERE release_id=?", (release_id,))
        return {(r[0], r[1]) for r in cur.fetchall()}

    def get_release_inlined_functions(self, release_id: int) -> list:
        cur = self._conn.execute(
            "SELECT name, caller, rel_path FROM release_inlined_functions "
            "WHERE release_id=? ORDER BY name, caller", (release_id,))
        return [{"name": r[0], "caller": r[1], "rel_path": r[2]}
                for r in cur.fetchall()]

    def has_release_objects(self, release_id: int) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM release_objects WHERE release_id=? LIMIT 1",
            (release_id,))
        return cur.fetchone() is not None

    def get_release_object_summary(self, release_id: int) -> dict:
        n_obj, n_err = self._conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) "
            "FROM release_objects WHERE release_id=?", (release_id,)).fetchone()
        n_edges = self._conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT caller, callee "
            "FROM release_object_edges WHERE release_id=?)",
            (release_id,)).fetchone()[0]
        n_refs = self._conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT function, symbol "
            "FROM release_object_data_refs WHERE release_id=?)",
            (release_id,)).fetchone()[0]
        n_inl = self._conn.execute(
            "SELECT COUNT(*) FROM release_inlined_functions WHERE release_id=?",
            (release_id,)).fetchone()[0]
        errors = [
            {"rel_path": r[0], "status": r[1]}
            for r in self._conn.execute(
                "SELECT rel_path, status FROM release_objects "
                "WHERE release_id=? AND status != 'ok' ORDER BY rel_path",
                (release_id,)).fetchall()]
        return {"objects": int(n_obj or 0), "failed": int(n_err or 0),
                "edges": int(n_edges or 0), "data_refs": int(n_refs or 0),
                "inlined": int(n_inl or 0),
                "errors": errors}

    def delete_release_objects(self, release_id: int) -> None:
        """Drop a release's object dataset (config row stays for re-import)."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_objects WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_object_edges WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_object_data_refs WHERE release_id=?", (release_id,))
            self._conn.execute(
                "DELETE FROM release_inlined_functions WHERE release_id=?",
                (release_id,))
            self._conn.execute(
                "UPDATE release_object_config SET dataset_hash='' WHERE release_id=?",
                (release_id,))

    # ------------------------------------------------------------------
    # Source-Level Test Code Injection — test projects, helper files, hooks
    # ------------------------------------------------------------------

    @staticmethod
    def _now_iso() -> str:
        return datetime.datetime.now().isoformat(timespec="seconds")

    # -- test projects --------------------------------------------------
    def create_test_project(self, name: str) -> int:
        """Create a new test project and return its id."""
        ts = self._now_iso()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO test_projects (name, created_at) VALUES (?, ?)",
                (name, ts))
            return int(cur.lastrowid)

    def list_test_projects(self) -> list:
        """All test projects (newest first) with their file/injection counts."""
        cur = self._conn.execute(
            "SELECT p.id, p.name, p.created_at, "
            "  (SELECT COUNT(*) FROM test_project_files f WHERE f.test_project_id=p.id), "
            "  (SELECT COUNT(*) FROM test_code_injections i WHERE i.test_project_id=p.id) "
            "FROM test_projects p ORDER BY p.id DESC")
        return [{"id": r[0], "name": r[1], "created_at": r[2],
                 "file_count": r[3], "injection_count": r[4]}
                for r in cur.fetchall()]

    def rename_test_project(self, test_project_id: int, name: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE test_projects SET name=? WHERE id=?", (name, test_project_id))

    def delete_test_project(self, test_project_id: int) -> None:
        """Delete a test project; ON DELETE CASCADE drops its files + injections."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM test_projects WHERE id=?", (test_project_id,))

    # -- test helper files (gzip blobs) ---------------------------------
    def import_test_project_files(self, test_project_id: int, files,
                                  progress=None, batch: int = 200) -> int:
        """Import ``(rel_path, text)`` helper files, gzip-compressing each.

        Inserts/replaces in batches so peak RAM stays at ~one batch. Returns the
        number of files stored. Existing files with the same rel_path are
        overwritten (re-import).
        """
        rows = []
        count = 0
        with self._conn:
            for rel_path, text in files:
                data = (text or "").encode("utf-8", errors="replace")
                blob = self._enc_blob("D", gzip.compress(data))
                ext = os.path.splitext(rel_path)[1].lower()
                rows.append((test_project_id, rel_path, blob, len(data), ext))
                count += 1
                if progress is not None:
                    progress(rel_path, count, None)
                if len(rows) >= batch:
                    self._conn.executemany(
                        "INSERT OR REPLACE INTO test_project_files "
                        "(test_project_id, rel_path, content_gzip, size, ext) "
                        "VALUES (?,?,?,?,?)", rows)
                    rows = []
            if rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO test_project_files "
                    "(test_project_id, rel_path, content_gzip, size, ext) "
                    "VALUES (?,?,?,?,?)", rows)
        return count

    def list_test_project_files(self, test_project_id: int) -> list:
        """[{rel_path, size, ext, base_hash}] WITHOUT decompressing (cheap listing)."""
        cur = self._conn.execute(
            "SELECT rel_path, size, ext, base_hash FROM test_project_files "
            "WHERE test_project_id=? ORDER BY rel_path", (test_project_id,))
        return [{"rel_path": r[0], "size": r[1], "ext": r[2], "base_hash": r[3]}
                for r in cur.fetchall()]

    def save_test_project_file(self, test_project_id: int, rel_path: str, text: str,
                               base_hash: Optional[str] = None) -> None:
        """Store one file's text. ``base_hash`` (the original it was made from)
        is set when the file is new and kept when it's saved again."""
        data = (text or "").encode("utf-8")
        blob = self._enc_blob("D", gzip.compress(data))
        ext = os.path.splitext(rel_path)[1].lower()
        with self._conn:
            cur = self._conn.execute(
                "UPDATE test_project_files SET content_gzip=?, size=?, ext=? "
                "WHERE test_project_id=? AND rel_path=?",
                (blob, len(data), ext, test_project_id, rel_path))
            if cur.rowcount == 0:
                self._conn.execute(
                    "INSERT INTO test_project_files "
                    "(test_project_id, rel_path, content_gzip, size, ext, base_hash) "
                    "VALUES (?,?,?,?,?,?)",
                    (test_project_id, rel_path, blob, len(data), ext, base_hash))

    def read_test_project_file(self, test_project_id: int,
                               rel_path: str) -> Optional[str]:
        """Decompress and return a single helper file's text, or None."""
        cur = self._conn.execute(
            "SELECT content_gzip FROM test_project_files "
            "WHERE test_project_id=? AND rel_path=?", (test_project_id, rel_path))
        row = cur.fetchone()
        if not row or row[0] is None:
            return None
        try:
            return gzip.decompress(self._dec_blob("D", row[0])).decode("utf-8", errors="replace")
        except (OSError, EOFError):
            return None

    def delete_test_project_file(self, test_project_id: int, rel_path: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM test_project_files "
                "WHERE test_project_id=? AND rel_path=?", (test_project_id, rel_path))

    # -- injection hooks ------------------------------------------------
    # ------------------------------------------------------------------
    # Test Builds (#15)
    # ------------------------------------------------------------------
    _TEST_BUILD_TEXT = ("build_command", "build_cwd", "clean_command")
    _TEST_BUILD_PLAIN = ("name", "terminal", "wsl_distro", "source_dir", "output_dir",
                         "capture_status", "captured_at")

    def _test_build_row(self, r) -> dict:
        return {"id": r[0], "release_id": r[1], "test_project_id": r[2], "name": r[3],
                "is_main": bool(r[4]), "build_command": self._dec_text("E", r[5]),
                "build_cwd": self._dec_text("E", r[6]),
                "clean_command": self._dec_text("E", r[7]), "terminal": r[8],
                "wsl_distro": r[9], "source_dir": r[10], "output_dir": r[11],
                "capture_status": r[12], "captured_at": r[13], "created_at": r[14]}

    _TEST_BUILD_SELECT = (
        "SELECT id, release_id, test_project_id, name, is_main, build_command, "
        "build_cwd, clean_command, terminal, wsl_distro, source_dir, output_dir, "
        "capture_status, captured_at, created_at FROM test_builds ")

    def create_test_build(self, release_id: int, name: str, test_project_id=None,
                          is_main: bool = False, **fields) -> int:
        with self._conn:
            cur = self._conn.execute(
                # An empty terminal follows the project's, like every other setting.
                "INSERT INTO test_builds (release_id, test_project_id, name, is_main, "
                "terminal, created_at) VALUES (?, ?, ?, ?, '', ?)",
                (release_id, test_project_id, name, 1 if is_main else 0,
                 self._now_iso()))
            build_id = cur.lastrowid
        if fields:
            self.update_test_build(build_id, **fields)
        return build_id

    def update_test_build(self, build_id: int, **fields) -> None:
        sets, params = [], []
        for key, value in fields.items():
            if key in self._TEST_BUILD_TEXT:
                value = self._enc_text("E", value)
            elif key not in self._TEST_BUILD_PLAIN:
                raise ValueError(f"Unknown test build field: {key}")
            sets.append(f"{key}=?")
            params.append(value)
        if not sets:
            return
        with self._conn:
            self._conn.execute(
                f"UPDATE test_builds SET {', '.join(sets)} WHERE id=?",
                (*params, build_id))

    def get_test_build(self, build_id: int):
        row = self._conn.execute(
            self._TEST_BUILD_SELECT + "WHERE id=?", (build_id,)).fetchone()
        return self._test_build_row(row) if row else None

    def list_test_builds(self, release_id: int = None) -> list:
        """The release's builds with Main first, or every build if no release."""
        where, params = "", ()
        if release_id is not None:
            where, params = "WHERE release_id=? ", (release_id,)
        rows = self._conn.execute(
            self._TEST_BUILD_SELECT + where + "ORDER BY is_main DESC, name", params)
        return [self._test_build_row(r) for r in rows.fetchall()]

    def get_main_build(self, release_id: int):
        row = self._conn.execute(
            self._TEST_BUILD_SELECT + "WHERE release_id=? AND is_main=1",
            (release_id,)).fetchone()
        return self._test_build_row(row) if row else None

    def delete_test_build(self, build_id: int) -> None:
        """Removes the build and its manifest. Blobs stay until a store cleanup."""
        with self._conn:
            self._conn.execute("DELETE FROM test_builds WHERE id=?", (build_id,))

    def _artifact_rows(self, where: str, params: tuple) -> list:
        rows = self._conn.execute(
            "SELECT id, test_build_id, path, is_folder, include_patterns, "
            f"exclude_patterns, role FROM tracked_artifacts WHERE {where} ORDER BY id",
            params)
        return [{"id": r[0], "test_build_id": r[1], "path": r[2], "is_folder": bool(r[3]),
                 "include_patterns": r[4], "exclude_patterns": r[5], "role": r[6]}
                for r in rows.fetchall()]

    def list_tracked_artifacts(self, test_build_id: int = None) -> list:
        """The list stored for exactly this scope (None = the project-wide list)."""
        if test_build_id is None:
            return self._artifact_rows("test_build_id IS NULL", ())
        return self._artifact_rows("test_build_id=?", (test_build_id,))

    def count_tracked_artifacts(self) -> dict:
        """Entries per list: ``{"project": n, "<build id>": n}``."""
        rows = self._conn.execute(
            "SELECT test_build_id, COUNT(*) FROM tracked_artifacts GROUP BY test_build_id")
        return {("project" if r[0] is None else str(r[0])): r[1] for r in rows.fetchall()}

    def tracked_artifacts_for_build(self, test_build_id: int) -> list:
        return (self.list_tracked_artifacts(test_build_id)
                or self.list_tracked_artifacts(None))

    def replace_tracked_artifacts(self, test_build_id, artifacts: list) -> None:
        """Replaces one scope's list (test_build_id None = project-wide)."""
        with self._conn:
            if test_build_id is None:
                self._conn.execute(
                    "DELETE FROM tracked_artifacts WHERE test_build_id IS NULL")
            else:
                self._conn.execute(
                    "DELETE FROM tracked_artifacts WHERE test_build_id=?", (test_build_id,))
            self._conn.executemany(
                "INSERT INTO tracked_artifacts (test_build_id, path, is_folder, "
                "include_patterns, exclude_patterns, role) VALUES (?, ?, ?, ?, ?, ?)",
                [(test_build_id, a["path"], 1 if a.get("is_folder") else 0,
                  a.get("include_patterns", ""), a.get("exclude_patterns", ""),
                  a.get("role", "Flash")) for a in artifacts])

    def get_build_manifest(self, build_id: int) -> list:
        rows = self._conn.execute(
            "SELECT rel_path, role, size, sha256 FROM build_manifests "
            "WHERE test_build_id=? ORDER BY rel_path", (build_id,))
        return [{"rel_path": r[0], "role": r[1], "size": r[2], "sha256": r[3]}
                for r in rows.fetchall()]

    def replace_build_manifest(self, build_id: int, entries: list, status: str,
                               captured_at: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM build_manifests WHERE test_build_id=?", (build_id,))
            self._conn.executemany(
                "INSERT INTO build_manifests (test_build_id, rel_path, role, size, sha256) "
                "VALUES (?, ?, ?, ?, ?)",
                [(build_id, e["rel_path"], e["role"], e["size"], e["sha256"])
                 for e in entries])
            self._conn.execute(
                "UPDATE test_builds SET capture_status=?, captured_at=? WHERE id=?",
                (status, captured_at, build_id))

    def get_referenced_blob_hashes(self) -> set:
        rows = self._conn.execute("SELECT DISTINCT sha256 FROM build_manifests")
        return {r[0] for r in rows.fetchall()}

    def get_build_manifest_size(self, build_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(size), 0) FROM build_manifests WHERE test_build_id=?",
            (build_id,)).fetchone()
        return int(row[0] or 0)

    def create_build_run(self, username: str, items: list) -> int:
        """``items`` holds dicts with test_build_id, build_name and release_id, in run order."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO build_runs (started_at, username, status) "
                "VALUES (?, ?, 'running')",
                (self._now_iso(), username))
            run_id = cur.lastrowid
            self._conn.executemany(
                "INSERT INTO build_run_items (run_id, test_build_id, build_name, "
                "release_id, position) VALUES (?, ?, ?, ?, ?)",
                [(run_id, it["test_build_id"], it["build_name"], it["release_id"], i)
                 for i, it in enumerate(items)])
        return run_id

    def finish_build_run(self, run_id: int, status: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE build_runs SET status=?, ended_at=? WHERE id=?",
                (status, self._now_iso(), run_id))

    def set_build_run_status(self, run_id: int, status: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE build_runs SET status=? WHERE id=?", (status, run_id))

    def update_build_run_item(self, item_id: int, **fields) -> None:
        allowed = {"status", "returncode", "message", "conflicts", "started_at", "ended_at"}
        unknown = set(fields) - allowed - {"log"}
        if unknown:
            raise ValueError(f"Unknown build run item fields: {sorted(unknown)}")
        sets, params = [], []
        log = fields.pop("log", None)
        if log is not None:
            sets.append("log_gzip=?")
            params.append(self._enc_blob("D", gzip.compress(log)))
        for key, value in fields.items():
            sets.append(f"{key}=?")
            params.append(value)
        with self._conn:
            self._conn.execute(
                f"UPDATE build_run_items SET {', '.join(sets)} WHERE id=?",
                (*params, item_id))

    def get_build_run(self, run_id: int):
        row = self._conn.execute(
            "SELECT id, started_at, ended_at, username, status FROM build_runs WHERE id=?",
            (run_id,)).fetchone()
        if not row:
            return None
        items = self._conn.execute(
            "SELECT id, test_build_id, build_name, release_id, position, status, "
            "returncode, message, conflicts, started_at, ended_at, log_gzip IS NOT NULL "
            "FROM build_run_items WHERE run_id=? ORDER BY position", (run_id,))
        return {"id": row[0], "started_at": row[1], "ended_at": row[2], "username": row[3],
                "status": row[4],
                "items": [{"id": r[0], "test_build_id": r[1], "build_name": r[2],
                           "release_id": r[3], "position": r[4], "status": r[5],
                           "returncode": r[6], "message": r[7],
                           "conflicts": json.loads(r[8] or "[]"), "started_at": r[9],
                           "ended_at": r[10], "has_log": bool(r[11])}
                          for r in items.fetchall()]}

    def list_build_runs(self, limit: int = 20) -> list:
        rows = self._conn.execute(
            "SELECT id FROM build_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self.get_build_run(r[0]) for r in rows]

    def get_unfinished_build_run(self):
        row = self._conn.execute(
            "SELECT id FROM build_runs WHERE status='running' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return self.get_build_run(row[0]) if row else None

    def read_build_run_log(self, item_id: int):
        row = self._conn.execute(
            "SELECT log_gzip FROM build_run_items WHERE id=?", (item_id,)).fetchone()
        if not row or row[0] is None:
            return None
        return gzip.decompress(self._dec_blob("D", row[0])).decode("utf-8", errors="replace")

    def add_clean_lock_override(self, release_id: int, missing: list, reason: str,
                                username: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO clean_lock_overrides (release_id, missing, reason, "
                "username, created_at) VALUES (?, ?, ?, ?, ?)",
                (release_id, ", ".join(missing), reason, username,
                 self._now_iso()))

    def list_clean_lock_overrides(self, release_id: int) -> list:
        rows = self._conn.execute(
            "SELECT missing, reason, username, created_at FROM clean_lock_overrides "
            "WHERE release_id=? ORDER BY id DESC", (release_id,))
        return [{"missing": r[0], "reason": r[1], "username": r[2], "created_at": r[3]}
                for r in rows.fetchall()]

    def add_injection(self, test_project_id: int, src_file_path: str,
                      function_name: str = "", line_above_code: str = "",
                      line_below_code: str = "", injected_code: str = "",
                      offset_lines: int = 0) -> int:
        """Insert a new injection hook and return its id."""
        ts = self._now_iso()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO test_code_injections "
                "(test_project_id, src_file_path, function_name, line_above_code, "
                " line_below_code, injected_code, offset_lines, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (test_project_id, src_file_path, function_name,
                 self._enc_text("D", line_above_code),
                 self._enc_text("D", line_below_code),
                 self._enc_text("D", injected_code), int(offset_lines), ts))
            return int(cur.lastrowid)

    def replace_test_project_import(self, test_project_id: int, old_hooks: list, old_files: list,
                                    hooks: list, files: list, meta_key: str, meta) -> list:
        """Swap what an earlier import of integrated sources made for a new one,
        as one step. ``files`` are ``(rel_path, text, base_hash)``; ``meta(ids)``
        gives the text to remember the import by. Returns the new hooks' ids."""
        ts = self._now_iso()
        ids = []
        with self._conn:
            self._conn.executemany(
                "DELETE FROM test_code_injections WHERE id=? AND test_project_id=?",
                [(i, test_project_id) for i in old_hooks])
            self._conn.executemany(
                "DELETE FROM test_project_files WHERE test_project_id=? AND rel_path=?",
                [(test_project_id, p) for p in old_files])
            for h in hooks:
                cur = self._conn.execute(
                    "INSERT INTO test_code_injections "
                    "(test_project_id, src_file_path, function_name, line_above_code, "
                    " line_below_code, injected_code, offset_lines, created_at) "
                    "VALUES (?,?,?,?,?,?,0,?)",
                    (test_project_id, h["src_file_path"], h["function_name"],
                     self._enc_text("D", h["line_above_code"]),
                     self._enc_text("D", h["line_below_code"]),
                     self._enc_text("D", h["injected_code"]), ts))
                ids.append(int(cur.lastrowid))
            for rel_path, text, base_hash in files:
                data = text.encode("utf-8", errors="replace")
                self._conn.execute(
                    "INSERT OR REPLACE INTO test_project_files "
                    "(test_project_id, rel_path, content_gzip, size, ext, base_hash) "
                    "VALUES (?,?,?,?,?,?)",
                    (test_project_id, rel_path, self._enc_blob("D", gzip.compress(data)),
                     len(data), os.path.splitext(rel_path)[1].lower(), base_hash))
            self._conn.execute(
                "INSERT OR REPLACE INTO project_meta (key, value) VALUES (?, ?)",
                (meta_key, meta(ids)))
        return ids

    def update_injection(self, injection_id: int, **fields) -> None:
        """Update any subset of {function_name, src_file_path, line_above_code,
        line_below_code, injected_code, offset_lines} on an injection row."""
        allowed = {"function_name", "src_file_path", "line_above_code",
                   "line_below_code", "injected_code", "offset_lines"}
        encrypted = {"line_above_code", "line_below_code", "injected_code"}
        sets, params = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                if k == "offset_lines":
                    params.append(int(v))
                elif k in encrypted:
                    params.append(self._enc_text("D", v))
                else:
                    params.append(v)
        if not sets:
            return
        params.append(injection_id)
        with self._conn:
            self._conn.execute(
                f"UPDATE test_code_injections SET {', '.join(sets)} WHERE id=?",
                params)

    def update_injection_anchors(self, injection_id: int, line_above_code: str,
                                 line_below_code: str,
                                 offset_lines: Optional[int] = None) -> None:
        """Re-anchor an injection after the surrounding code shifted."""
        above = self._enc_text("D", line_above_code)
        below = self._enc_text("D", line_below_code)
        if offset_lines is None:
            with self._conn:
                self._conn.execute(
                    "UPDATE test_code_injections "
                    "SET line_above_code=?, line_below_code=? WHERE id=?",
                    (above, below, injection_id))
        else:
            with self._conn:
                self._conn.execute(
                    "UPDATE test_code_injections "
                    "SET line_above_code=?, line_below_code=?, offset_lines=? "
                    "WHERE id=?",
                    (above, below, int(offset_lines), injection_id))

    def remove_injection(self, injection_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM test_code_injections WHERE id=?", (injection_id,))

    def get_injection(self, injection_id: int) -> Optional[dict]:
        cur = self._conn.execute(
            "SELECT id, test_project_id, src_file_path, function_name, "
            "line_above_code, line_below_code, injected_code, offset_lines, created_at "
            "FROM test_code_injections WHERE id=?", (injection_id,))
        row = cur.fetchone()
        return self._injection_dict(row) if row else None

    def list_injections(self, test_project_id: int,
                        src_file_path: Optional[str] = None) -> list:
        """All injection hooks for a test project, optionally filtered to one file."""
        if src_file_path is None:
            cur = self._conn.execute(
                "SELECT id, test_project_id, src_file_path, function_name, "
                "line_above_code, line_below_code, injected_code, offset_lines, created_at "
                "FROM test_code_injections WHERE test_project_id=? ORDER BY id",
                (test_project_id,))
        else:
            cur = self._conn.execute(
                "SELECT id, test_project_id, src_file_path, function_name, "
                "line_above_code, line_below_code, injected_code, offset_lines, created_at "
                "FROM test_code_injections WHERE test_project_id=? AND src_file_path=? "
                "ORDER BY id", (test_project_id, src_file_path))
        return [self._injection_dict(r) for r in cur.fetchall()]

    def _injection_dict(self, row) -> dict:
        return {
            "id": row[0],
            "test_project_id": row[1],
            "src_file_path": row[2],
            "function_name": row[3],
            "line_above_code": self._dec_text("D", row[4]),
            "line_below_code": self._dec_text("D", row[5]),
            "injected_code": self._dec_text("D", row[6]),
            "offset_lines": row[7],
            "created_at": row[8],
        }

    def is_release_frozen(self, release_id: int) -> bool:
        """True if the release exists and is a frozen baseline (is_baseline=1)."""
        cur = self._conn.execute(
            "SELECT is_baseline FROM releases WHERE id=?", (release_id,)
        )
        row = cur.fetchone()
        return bool(row and row[0])

    def _guard_release_writable(self, release_id: int, allow_frozen: bool):
        """NC-5: reject data writes to a frozen baseline at the DB layer. The
        baseline-creation/clone path passes allow_frozen=True to populate the
        snapshot once; normal edits must first unfreeze (master-password gated)."""
        if not allow_frozen and self.is_release_frozen(release_id):
            raise BaselineLockedError(
                f"Release {release_id} is a frozen baseline; unfreeze it to edit."
            )

    # -- every model's ports, per release -------------------------------
    # The ACTIVE release's ports are the ones in architecture_rows. A release
    # that isn't active, and every baseline, has its own copy here.

    def release_has_model(self, release_id: int, model_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM release_models WHERE release_id=? AND model_id=?",
            (release_id, model_id)).fetchone() is not None

    def get_release_model_rows(self, release_id: int, model_id: int) -> Optional[list]:
        """A model's ports as the release has them; None when it doesn't say."""
        if not self.release_has_model(release_id, model_id):
            return None
        return [json.loads(self._dec_text("A", r[0])) for r in self._conn.execute(
            "SELECT row_data FROM release_model_rows WHERE release_id=? AND model_id=?"
            " ORDER BY row_index", (release_id, model_id))]

    def save_release_model_rows(self, release_id: int, model_id: int, rows: list,
                                _allow_frozen: bool = False) -> None:
        self._guard_release_writable(release_id, _allow_frozen)
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO release_models VALUES (?,?)",
                               (release_id, model_id))
            self._conn.execute(
                "DELETE FROM release_model_rows WHERE release_id=? AND model_id=?",
                (release_id, model_id))
            self._conn.executemany(
                "INSERT INTO release_model_rows (release_id, model_id, row_index, row_data)"
                " VALUES (?,?,?,?)",
                [(release_id, model_id, i, self._enc_text("A", json.dumps(row)))
                 for i, row in enumerate(rows)])

    def _snapshot(self, release_id: int) -> None:
        """All models' current ports into the release. Inside a transaction."""
        for table in ("release_model_rows", "release_models"):
            self._conn.execute(f"DELETE FROM {table} WHERE release_id=?", (release_id,))
        self._conn.execute("INSERT INTO release_models (release_id, model_id)"
                           " SELECT ?, id FROM architecture_models", (release_id,))
        self._conn.execute(
            "INSERT INTO release_model_rows (release_id, model_id, row_index, row_data)"
            " SELECT ?, model_id, row_index, row_data FROM architecture_rows", (release_id,))

    def snapshot_release(self, release_id: int, _allow_frozen: bool = False) -> None:
        """Keep every model's current ports as the release's."""
        self._guard_release_writable(release_id, _allow_frozen)
        with self._conn:
            self._snapshot(release_id)

    def copy_release_models(self, src_id: int, dst_id: int, _allow_frozen: bool = False) -> int:
        """One release's ports into another. Returns how many models it had."""
        self._guard_release_writable(dst_id, _allow_frozen)
        with self._conn:
            for table, columns in (("release_model_rows", "model_id, row_index, row_data"),
                                   ("release_models", "model_id")):
                self._conn.execute(f"DELETE FROM {table} WHERE release_id=?", (dst_id,))
                count = self._conn.execute(
                    f"INSERT INTO {table} (release_id, {columns})"
                    f" SELECT ?, {columns} FROM {table} WHERE release_id=?",
                    (dst_id, src_id)).rowcount
        return count

    def drop_release_model(self, release_id: int, model_id: int) -> None:
        """The release doesn't say anything about the model any more."""
        with self._conn:
            for table in ("release_model_rows", "release_models"):
                self._conn.execute(f"DELETE FROM {table} WHERE release_id=? AND model_id=?",
                                   (release_id, model_id))

    def _table_mark(self) -> str:
        """The same as long as no port in the table is changed."""
        mark = hashlib.sha256()
        for row in self._conn.execute("SELECT model_id, row_index, row_data FROM architecture_rows"
                                      " ORDER BY model_id, row_index"):
            mark.update(repr(tuple(row)).encode("utf-8"))
        return mark.hexdigest()

    def note_deleted_table(self) -> None:
        """The open release was deleted. Its ports stay in the table until another is
        opened, and aren't kept then, unless they're changed."""
        self.set_meta("release_rows_deleted", self._table_mark())

    def table_would_be_lost(self, target_id: int) -> bool:
        """With no release open: whether opening one would throw ports away that no
        release has."""
        if not self._conn.execute("SELECT 1 FROM architecture_rows LIMIT 1").fetchone():
            return False
        if self.get_meta("release_rows_deleted") != self._table_mark():
            return True
        return self.is_release_frozen(target_id) and self._conn.execute(
            "SELECT 1 FROM architecture_rows WHERE model_id NOT IN "
            "(SELECT model_id FROM release_models WHERE release_id=?) LIMIT 1",
            (target_id,)).fetchone() is not None

    def fill_from_last(self, release_id: int) -> None:
        """A baseline that is open becomes a release: models it says nothing about
        get the ports of the release that was left for it, instead of none."""
        last = self.get_meta("release_rows_last")
        if not last:
            return
        with self._conn:
            for (model_id,) in self._conn.execute("SELECT id FROM architecture_models").fetchall():
                if (not self.release_has_model(release_id, model_id)
                        and self.release_has_model(int(last), model_id)):
                    self._conn.execute("DELETE FROM architecture_rows WHERE model_id=?", (model_id,))
                    self._conn.execute(
                        "INSERT INTO architecture_rows (model_id, row_index, row_data)"
                        " SELECT model_id, row_index, row_data FROM release_model_rows"
                        " WHERE release_id=? AND model_id=?", (int(last), model_id))

    def switch_release(self, previous_id: Optional[int], target_id: int) -> None:
        """Make a release the active one: keep every model's ports for the one that
        is left, and put the target's in the table. All of it or nothing.

        A model the target says nothing about keeps its current ports in a
        release, because it was added later or comes from an older project. A
        baseline must not show what isn't in it, so there it's empty."""
        last_key = "release_rows_last"        # the release that was left for a baseline
        with self._conn:
            previous_frozen = previous_id is not None and self.is_release_frozen(previous_id)
            if previous_id is not None and not previous_frozen:
                self._snapshot(previous_id)
                self._conn.execute(
                    "INSERT OR REPLACE INTO project_meta (key, value) VALUES (?,?)",
                    (last_key, str(previous_id)))
            last = self.get_meta(last_key)
            for (model_id,) in self._conn.execute("SELECT id FROM architecture_models").fetchall():
                source: Optional[int] = target_id
                if not self.release_has_model(target_id, model_id):
                    if self.is_release_frozen(target_id):
                        source = None
                    elif previous_frozen and last and self.release_has_model(int(last), model_id):
                        # The table holds the baseline's ports now, not a release's.
                        source = int(last)
                    else:
                        continue
                self._conn.execute("DELETE FROM architecture_rows WHERE model_id=?", (model_id,))
                if source is not None:
                    self._conn.execute(
                        "INSERT INTO architecture_rows (model_id, row_index, row_data)"
                        " SELECT model_id, row_index, row_data FROM release_model_rows"
                        " WHERE release_id=? AND model_id=?", (source, model_id))
            self._conn.execute("UPDATE releases SET is_active=0")
            self._conn.execute("UPDATE releases SET is_active=1 WHERE id=?", (target_id,))

    def count_release_ports(self, release_id: int) -> int:
        """Ports of all models that aren't deleted, as the release has them."""
        table, where, params = "release_model_rows", "AND r.release_id=?", (release_id,)
        if self.get_active_release_id() == release_id:
            table, where, params = "architecture_rows", "", ()
        return self._conn.execute(
            f"SELECT COUNT(*) FROM {table} r JOIN architecture_models m ON m.id = r.model_id"
            f" WHERE m.is_deleted = 0 {where}", params).fetchone()[0]

    def releases_with_ports_of(self, model_id: int) -> list:
        """Names of the releases and baselines that hold ports of the model."""
        return [r[0] for r in self._conn.execute(
            "SELECT DISTINCT l.name FROM release_model_rows r JOIN releases l ON l.id = r.release_id"
            " WHERE r.model_id=? AND l.is_active = 0 ORDER BY l.name", (model_id,))]

    # The one list per release of older projects. Read when a project is
    # converted, and kept.
    def get_release_rows(self, release_id: int) -> list:
        cur = self._conn.execute(
            "SELECT row_data FROM release_rows"
            " WHERE release_id=? ORDER BY row_index",
            (release_id,)
        )
        return [json.loads(self._dec_text("A", r[0])) for r in cur.fetchall()]

    def get_release_column_metadata(self, release_id: int) -> dict:
        cur = self._conn.execute(
            "SELECT col_name, metadata FROM release_column_metadata WHERE release_id=?",
            (release_id,)
        )
        return {r[0]: json.loads(self._dec_text("A", r[1])) for r in cur.fetchall()}

    def save_release_column_metadata(self, release_id: int, metadata: dict,
                                     _allow_frozen: bool = False):
        self._guard_release_writable(release_id, _allow_frozen)
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_column_metadata WHERE release_id=?", (release_id,)
            )
            self._conn.executemany(
                "INSERT INTO release_column_metadata (release_id, col_name, metadata)"
                " VALUES (?,?,?)",
                [(release_id, k, self._enc_text("A", json.dumps(v)))
                 for k, v in metadata.items()]
            )

    def get_release_results(self, release_id: int) -> dict:
        cur = self._conn.execute(
            "SELECT col_name, results FROM release_results WHERE release_id=?",
            (release_id,)
        )
        return {r[0]: json.loads(self._dec_text("A", r[1])) for r in cur.fetchall()}

    def save_release_results(self, release_id: int, results: dict,
                             _allow_frozen: bool = False):
        self._guard_release_writable(release_id, _allow_frozen)
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_results WHERE release_id=?", (release_id,)
            )
            self._conn.executemany(
                "INSERT INTO release_results (release_id, col_name, results) VALUES (?,?,?)",
                [(release_id, k, self._enc_text("A", json.dumps(v)))
                 for k, v in results.items()]
            )

    def get_release_linked_column(self, release_id: int) -> Optional[str]:
        cur = self._conn.execute(
            "SELECT metadata FROM release_column_metadata"
            " WHERE release_id=? AND col_name='__linked_release_column__'",
            (release_id,)
        )
        row = cur.fetchone()
        if row:
            return json.loads(self._dec_text("A", row[0])).get("value")
        return None

    def save_release_linked_column(self, release_id: int, col_name: Optional[str]):
        with self._conn:
            self._conn.execute(
                "DELETE FROM release_column_metadata"
                " WHERE release_id=? AND col_name='__linked_release_column__'",
                (release_id,)
            )
            if col_name is not None:
                self._conn.execute(
                    "INSERT INTO release_column_metadata (release_id, col_name, metadata)"
                    " VALUES (?,?,?)",
                    (release_id, "__linked_release_column__",
                     self._enc_text("A", json.dumps({"value": col_name})))
                )

    # ------------------------------------------------------------------
    # ELF data
    # ------------------------------------------------------------------

    def has_elf(self, elf_hash: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM elf_index WHERE elf_hash=?", (elf_hash,)
        )
        return cur.fetchone() is not None

    def delete_elf(self, elf_hash: str):
        with self._conn:
            self._conn.execute("DELETE FROM elf_index WHERE elf_hash=?", (elf_hash,))
            self._conn.execute("DELETE FROM elf_symbols WHERE elf_hash=?", (elf_hash,))
            self._conn.execute("DELETE FROM elf_functions WHERE elf_hash=?", (elf_hash,))
            self._conn.execute("DELETE FROM elf_structures WHERE elf_hash=?", (elf_hash,))
            self._conn.execute("DELETE FROM elf_global_vars WHERE elf_hash=?", (elf_hash,))
            self._conn.execute("DELETE FROM elf_inlined_functions WHERE elf_hash=?", (elf_hash,))

    def register_elf(self, elf_hash: str, elf_path: str, parser_backend: Optional[str] = None):
        ts = datetime.datetime.now().isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO elf_index (elf_hash, elf_path, import_timestamp, parser_backend)"
                " VALUES (?,?,?,?)",
                (elf_hash, elf_path or "", ts, parser_backend)
            )

    def get_parser_backend(self, elf_hash: str) -> Optional[str]:
        """Which ELF backend produced this import (KI-02 provenance).

        Lightweight companion to get_elf_stats: one indexed lookup, no COUNTs,
        suitable for per-release list payloads. plain (unencrypted) meta column.
        """
        if not elf_hash:
            return None
        row = self._conn.execute(
            "SELECT parser_backend FROM elf_index WHERE elf_hash=?", (elf_hash,)
        ).fetchone()
        return row[0] if row and row[0] else None

    def bulk_insert_symbols(self, elf_hash: str, symbols):
        BATCH = 2000
        with self._conn:
            batch = []
            for symbol in symbols:
                batch.append(symbol)
                if len(batch) < BATCH:
                    continue
                self._conn.executemany(
                    "INSERT INTO elf_symbols"
                    " (elf_hash, name, address, size, sym_type, binding, section)"
                    " VALUES (?,?,?,?,?,?,?)",
                    [(elf_hash,
                      s.get("name", "") if isinstance(s, dict) else s.name,
                      s.get("address", 0) if isinstance(s, dict) else s.address,
                      s.get("size", 0) if isinstance(s, dict) else s.size,
                      s.get("symbol_type", "") if isinstance(s, dict) else s.symbol_type,
                      s.get("binding", "") if isinstance(s, dict) else s.binding,
                      s.get("section", "") if isinstance(s, dict) else s.section)
                     for s in batch]
                )
                batch.clear()
            if batch:
                self._conn.executemany(
                    "INSERT INTO elf_symbols"
                    " (elf_hash, name, address, size, sym_type, binding, section)"
                    " VALUES (?,?,?,?,?,?,?)",
                    [(elf_hash,
                      s.get("name", "") if isinstance(s, dict) else s.name,
                      s.get("address", 0) if isinstance(s, dict) else s.address,
                      s.get("size", 0) if isinstance(s, dict) else s.size,
                      s.get("symbol_type", "") if isinstance(s, dict) else s.symbol_type,
                      s.get("binding", "") if isinstance(s, dict) else s.binding,
                      s.get("section", "") if isinstance(s, dict) else s.section)
                     for s in batch]
                )

    def bulk_insert_functions(self, elf_hash: str, functions):
        # Drop compiler-internal / assembler-label symbols (.L*, _*, __*) at the
        # single DB-insert chokepoint so the elf_functions table — what the Code Map
        # reads — is clean regardless of which parser backend or path produced it.
        from core.elf_parser import keep_function_name
        BATCH = 2000
        with self._conn:
            batch = []
            for function in functions:
                name = function.get("name", "") if isinstance(function, dict) else getattr(function, "name", "")
                if not keep_function_name(name):
                    continue
                batch.append(function)
                if len(batch) < BATCH:
                    continue
                self._conn.executemany(
                    "INSERT INTO elf_functions"
                    " (elf_hash, name, address, size, parameters, return_type)"
                    " VALUES (?,?,?,?,?,?)",
                    [(elf_hash,
                      f.get("name", "") if isinstance(f, dict) else f.name,
                      f.get("address", 0) if isinstance(f, dict) else f.address,
                      f.get("size", 0) if isinstance(f, dict) else f.size,
                      self._enc_text("A", json.dumps(f.get("parameters", []) if isinstance(f, dict) else f.parameters)),
                      self._enc_text("A", f.get("return_type") if isinstance(f, dict) else f.return_type))
                     for f in batch]
                )
                batch.clear()
            if batch:
                self._conn.executemany(
                    "INSERT INTO elf_functions"
                    " (elf_hash, name, address, size, parameters, return_type)"
                    " VALUES (?,?,?,?,?,?)",
                    [(elf_hash,
                      f.get("name", "") if isinstance(f, dict) else f.name,
                      f.get("address", 0) if isinstance(f, dict) else f.address,
                      f.get("size", 0) if isinstance(f, dict) else f.size,
                      self._enc_text("A", json.dumps(f.get("parameters", []) if isinstance(f, dict) else f.parameters)),
                      self._enc_text("A", f.get("return_type") if isinstance(f, dict) else f.return_type))
                     for f in batch]
                )

    def bulk_insert_structures(self, elf_hash: str, structures: dict):
        BATCH = 500
        items = list(structures.items())
        with self._conn:
            for i in range(0, len(items), BATCH):
                batch = items[i:i + BATCH]
                self._conn.executemany(
                    "INSERT INTO elf_structures (elf_hash, name, fields) VALUES (?,?,?)",
                    [(elf_hash, name, self._enc_text("A", json.dumps(fields)))
                     for name, fields in batch]
                )

    def bulk_insert_global_vars(self, elf_hash: str, global_vars: dict):
        BATCH = 2000
        items = list(global_vars.items())
        with self._conn:
            for i in range(0, len(items), BATCH):
                batch = items[i:i + BATCH]
                self._conn.executemany(
                    "INSERT INTO elf_global_vars (elf_hash, name, var_type) VALUES (?,?,?)",
                    [(elf_hash, name, self._enc_text("A", var_type))
                     for name, var_type in batch]
                )

    def update_function_params(self, elf_hash: str, name: str,
                               parameters: list, return_type=None):
        with self._conn:
            self._conn.execute(
                "UPDATE elf_functions SET parameters=?, return_type=?"
                " WHERE elf_hash=? AND name=?",
                (self._enc_text("A", json.dumps(parameters)),
                 self._enc_text("A", return_type), elf_hash, name)
            )

    def get_function_names(self, elf_hash) -> list:
        """Function names of one ELF — or, given several hashes (a release's
        component files), their union with duplicates listed once."""
        return self._names_in("elf_functions", elf_hash)

    def get_variable_names(self, elf_hash) -> list:
        return self._names_in("elf_global_vars", elf_hash)

    def _names_in(self, table: str, elf_hash) -> list:
        hashes = elf_hash_list(elf_hash)
        if len(hashes) == 1:
            cur = self._conn.execute(
                f"SELECT name FROM {table} WHERE elf_hash=?", (hashes[0],))
            return [r[0] for r in cur.fetchall()]
        # One query per component file, in priority order (deterministic).
        out, seen = [], set()
        for h in hashes:
            for (name,) in self._conn.execute(
                    f"SELECT name FROM {table} WHERE elf_hash=?", (h,)).fetchall():
                if name not in seen:
                    seen.add(name)
                    out.append(name)
        return out

    def bulk_insert_inlined_functions(self, elf_hash: str, inlined) -> None:
        """#6D: store DWARF inlined-subroutine records ({name, caller} dicts)."""
        rows = [(elf_hash,
                 i.get("name", "") if isinstance(i, dict) else i[0],
                 i.get("caller", "") if isinstance(i, dict) else i[1])
                for i in inlined]
        rows = [r for r in rows if r[1]]
        if not rows:
            return
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO elf_inlined_functions"
                " (elf_hash, name, caller) VALUES (?,?,?)", rows)

    def get_inlined_only_function_names(self, elf_hash) -> list:
        """Functions that exist only as inline expansions — no standalone
        elf_functions row (the optimizer removed their symbol). These are the
        entries the match picker must offer as 'inlined — no address'.
        Several hashes: inlined-only in every one of them (a function with an
        address in any component file has an address)."""
        hashes = elf_hash_list(elf_hash)
        if not hashes:
            return []
        inn = _in_params(hashes)
        cur = self._conn.execute(
            "SELECT DISTINCT i.name FROM elf_inlined_functions i "
            f"WHERE i.elf_hash IN {inn} AND NOT EXISTS "
            " (SELECT 1 FROM elf_functions f "
            f"  WHERE f.elf_hash IN {inn} AND f.name=i.name) "
            "ORDER BY i.name", hashes + hashes)
        return [r[0] for r in cur.fetchall()]

    def get_inlined_function_callers(self, elf_hash: str, name: str) -> list:
        cur = self._conn.execute(
            "SELECT caller FROM elf_inlined_functions "
            "WHERE elf_hash=? AND name=? ORDER BY caller", (elf_hash, name))
        return [r[0] for r in cur.fetchall()]

    def get_symbol_by_address(self, elf_hash: str, address: int):
        cur = self._conn.execute(
            "SELECT name, address, size, sym_type, binding, section"
            " FROM elf_symbols WHERE elf_hash=? AND address=? LIMIT 1",
            (elf_hash, address)
        )
        return cur.fetchone()

    def get_functions_for_address_map(self, elf_hash: str):
        return self._conn.execute(
            "SELECT name, address, size FROM elf_functions WHERE elf_hash=?",
            (elf_hash,)
        )

    def search_functions(self, elf_hash: str, name: str,
                         exact: bool = False) -> list:
        if exact:
            cur = self._conn.execute(
                "SELECT name, address, size, parameters, return_type"
                " FROM elf_functions WHERE elf_hash=? AND name=?",
                (elf_hash, name)
            )
        else:
            cur = self._conn.execute(
                "SELECT name, address, size, parameters, return_type"
                " FROM elf_functions"
                " WHERE elf_hash=? AND name LIKE ?"
                "   AND name NOT LIKE '%_EXIT_%'"
                "   AND name NOT LIKE '%_function_end'",
                (elf_hash, f"%{name}%")
            )
        results = []
        for r in cur.fetchall():
            dec_params = self._dec_text("A", r[3])
            results.append({
                "name": r[0], "address": r[1], "size": r[2],
                "parameters": json.loads(dec_params) if dec_params else [],
                "return_type": self._dec_text("A", r[4])
            })
        results.sort(key=lambda f: f["name"] != name)
        return results

    def get_all_structures(self, elf_hash: str) -> dict:
        cur = self._conn.execute(
            "SELECT name, fields FROM elf_structures WHERE elf_hash=?", (elf_hash,)
        )
        return {r[0]: json.loads(self._dec_text("A", r[1])) for r in cur.fetchall()}

    def get_all_global_vars(self, elf_hash: str) -> dict:
        cur = self._conn.execute(
            "SELECT name, var_type FROM elf_global_vars WHERE elf_hash=?", (elf_hash,)
        )
        return {r[0]: self._dec_text("A", r[1]) for r in cur.fetchall()}

    def get_elf_stats(self, elf_hash: str) -> dict:
        sym_count = self._conn.execute(
            "SELECT COUNT(*) FROM elf_symbols WHERE elf_hash=?", (elf_hash,)
        ).fetchone()[0]
        func_count = self._conn.execute(
            "SELECT COUNT(*) FROM elf_functions WHERE elf_hash=?", (elf_hash,)
        ).fetchone()[0]
        obj_count = self._conn.execute(
            "SELECT COUNT(*) FROM elf_symbols"
            " WHERE elf_hash=? AND sym_type='STT_OBJECT'", (elf_hash,)
        ).fetchone()[0]
        backend = self._conn.execute(
            "SELECT parser_backend FROM elf_index WHERE elf_hash=?", (elf_hash,)
        ).fetchone()
        parser_backend = backend[0] if backend else "unknown"
        return {
            "total_symbols": sym_count,
            "functions": func_count,
            "objects": obj_count,
            "parser_backend": parser_backend
        }

    def delete_elf(self, elf_hash: str):
        with self._conn:
            for table in ("elf_symbols", "elf_functions", "elf_structures",
                          "elf_global_vars", "elf_inlined_functions",
                          "elf_index"):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE elf_hash=?", (elf_hash,)
                )

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    def _history_chain_head(self) -> str:
        """The entry_hmac of the most-recently-inserted history row ('' if none)."""
        cur = self._conn.execute(
            "SELECT entry_hmac FROM history ORDER BY id DESC LIMIT 1"
        )
        row = cur.fetchone()
        return (row[0] or "") if row else ""

    def add_history_entry(self, description: str,
                          model_name: str = "", username: str = "", release_id: Optional[int] = None,
                          model_id: Optional[int] = None):
        # NC-3: obfuscate the description at rest and extend the HMAC hash-chain.
        ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        # Encrypt under category A when a project cipher is attached; otherwise
        # fall back to the legacy app-key obfuscation so plaintext/legacy projects
        # still store an obfuscated description (and the test suite's cipher-less
        # fixtures keep their existing "enc:" behavior).
        stored_desc = (self._enc_text("A", description) if self._cipher
                       else _obfuscate_history(description))
        with self._conn:
            prev = self._history_chain_head()
            entry_hmac = _history_row_hmac(prev, ts, username, model_name,
                                           stored_desc, release_id, model_id)
            self._conn.execute(
                "INSERT INTO history (timestamp, username, model_name, description,"
                " release_id, entry_hmac, model_id) VALUES (?,?,?,?,?,?,?)",
                (ts, username, model_name, stored_desc, release_id, entry_hmac, model_id)
            )

    def get_history(self, release_id: Optional[int] = None) -> list:
        if release_id is not None:
            cur = self._conn.execute(
                "SELECT timestamp, username, model_name, description, model_id"
                " FROM history WHERE release_id=? ORDER BY id",
                (release_id,)
            )
        else:
            cur = self._conn.execute(
                "SELECT timestamp, username, model_name, description, model_id"
                " FROM history WHERE release_id IS NULL ORDER BY id"
            )
        return [
            {"timestamp": r[0], "user": r[1], "model": r[2],
             "description": self._read_history_desc(r[3]), "model_id": r[4]}
            for r in cur.fetchall()
        ]

    def history_model_name_owners(self) -> dict:
        """{recorded model_name: model_id} from id-attributed history rows, across
        all releases. The earliest row wins, so a name that was renamed away and
        later reused by a new model still maps to its original owner — this is how
        legacy rows (no model_id) are attributed after a rename."""
        owners: dict = {}
        cur = self._conn.execute(
            "SELECT model_name, model_id FROM history"
            " WHERE model_id IS NOT NULL AND model_name != '' ORDER BY id"
        )
        for name, mid in cur.fetchall():
            owners.setdefault(name, mid)
        return owners

    def _read_history_desc(self, stored: str) -> str:
        """Decode a stored description: category-A ciphertext (``fb1:``) via the
        project cipher, legacy app-key obfuscation (``enc:``) otherwise."""
        if self._cipher and isinstance(stored, str) and stored.startswith("fb1:"):
            return self._dec_text("A", stored)
        return _deobfuscate_history(stored)

    def copy_release_history(self, src_release_id: int, dst_release_id: int):
        # Clone the (already-obfuscated) descriptions verbatim but re-chain each
        # cloned row so the global hash-chain stays valid past the new inserts.
        with self._conn:
            src = self._conn.execute(
                "SELECT timestamp, username, model_name, description, model_id"
                " FROM history WHERE release_id=? ORDER BY id",
                (src_release_id,)
            ).fetchall()
            for ts, user, model, stored_desc, model_id in src:
                prev = self._history_chain_head()
                entry_hmac = _history_row_hmac(prev, ts, user, model,
                                               stored_desc, dst_release_id, model_id)
                self._conn.execute(
                    "INSERT INTO history (timestamp, username, model_name, description,"
                    " release_id, entry_hmac, model_id) VALUES (?,?,?,?,?,?,?)",
                    (ts, user, model, stored_desc, dst_release_id, entry_hmac, model_id)
                )

    def verify_history_chain(self) -> bool:
        """Recompute the append-only HMAC chain over ALL history rows (id order)
        and return True iff every stored entry_hmac matches — i.e. no row has
        been edited, deleted, inserted or reordered outside the app. Rows that
        predate the chain (legacy NULL entry_hmac) are skipped, not failed."""
        cur = self._conn.execute(
            "SELECT timestamp, username, model_name, description, release_id, entry_hmac,"
            " model_id FROM history ORDER BY id"
        )
        prev = ""
        for ts, user, model, stored_desc, rel_id, stored_hmac, model_id in cur.fetchall():
            if stored_hmac is not None:  # skip legacy rows, but still advance the head
                expected = _history_row_hmac(prev, ts, user, model, stored_desc, rel_id,
                                             model_id)
                if not hmac.compare_digest(expected, stored_hmac):
                    return False
            prev = stored_hmac or ""     # matches _history_chain_head() NULL->'' coalescing
        return True

    # ------------------------------------------------------------------
    # Target Tests
    # ------------------------------------------------------------------
    _TT_TEXT = ("rationale", "pending_code", "pending_rationale")
    _TT_PLAIN = ("test_key", "title", "port", "requirement", "model_id", "release_id",
                 "approved_version", "approved_by", "approved_at")
    _TT_SELECT = (
        "SELECT t.id, t.test_key, t.title, t.port, t.requirement, t.model_id, "
        "t.release_id, t.rationale, t.approved_version, t.approved_by, t.approved_at, "
        "t.pending_code, t.pending_rationale, t.created_at, t.updated_at, "
        "(SELECT MAX(version) FROM target_test_versions v WHERE v.test_id = t.id) "
        "FROM target_tests t ")

    def _tt_row(self, r) -> dict:
        return {"id": r[0], "test_key": r[1], "title": r[2], "port": r[3],
                "requirement": r[4], "model_id": r[5], "release_id": r[6],
                "rationale": self._dec_text("D", r[7]), "approved_version": r[8],
                "approved_by": r[9], "approved_at": r[10],
                "pending_code": self._dec_text("D", r[11]),
                "pending_rationale": self._dec_text("D", r[12]),
                "created_at": r[13], "updated_at": r[14], "version": r[15] or 0}

    def create_target_test(self, **fields) -> int:
        now = self._now_iso()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO target_tests (created_at, updated_at) VALUES (?, ?)", (now, now))
            test_id = cur.lastrowid
        if fields:
            self.update_target_test(test_id, **fields)
        return test_id

    def update_target_test(self, test_id: int, **fields) -> None:
        sets, params = [], []
        for key, value in fields.items():
            if key in self._TT_TEXT:
                value = self._enc_text("D", value or "")
            elif key not in self._TT_PLAIN:
                raise ValueError(f"Unknown target test field: {key}")
            sets.append(f"{key}=?")
            params.append(value)
        if not sets:
            return
        sets.append("updated_at=?")
        params.append(self._now_iso())
        with self._conn:
            self._conn.execute(f"UPDATE target_tests SET {', '.join(sets)} WHERE id=?",
                               (*params, test_id))

    def get_target_test(self, test_id: int, with_code: bool = True):
        row = self._conn.execute(self._TT_SELECT + "WHERE t.id=?", (test_id,)).fetchone()
        if row is None:
            return None
        t = self._tt_row(row)
        if with_code:
            v = self.get_target_test_version(test_id, t["version"]) if t["version"] else None
            t["code"] = v["code"] if v else ""
            t["origin"] = v["origin"] if v else ""
        return t

    def list_target_tests(self) -> list:
        rows = self._conn.execute(self._TT_SELECT + "ORDER BY t.test_key, t.id").fetchall()
        return [self._tt_row(r) for r in rows]

    def delete_target_test(self, test_id: int) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM target_tests WHERE id=?", (test_id,))

    def add_target_test_version(self, test_id: int, code: str, origin: str = "user",
                                author: str = "", note: str = "") -> int:
        with self._conn:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM target_test_versions WHERE test_id=?",
                (test_id,)).fetchone()
            version = int(row[0]) + 1
            self._conn.execute(
                "INSERT INTO target_test_versions (test_id, version, code, origin, author, "
                "note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (test_id, version, self._enc_text("D", code or ""), origin, author, note,
                 self._now_iso()))
            self._conn.execute("UPDATE target_tests SET updated_at=? WHERE id=?",
                               (self._now_iso(), test_id))
        return version

    def get_target_test_version(self, test_id: int, version: int):
        r = self._conn.execute(
            "SELECT version, code, origin, author, note, created_at FROM "
            "target_test_versions WHERE test_id=? AND version=?", (test_id, version)).fetchone()
        if r is None:
            return None
        return {"version": r[0], "code": self._dec_text("D", r[1]), "origin": r[2],
                "author": r[3], "note": r[4], "created_at": r[5]}

    def list_target_test_versions(self, test_id: int) -> list:
        rows = self._conn.execute(
            "SELECT version, origin, author, note, created_at FROM target_test_versions "
            "WHERE test_id=? ORDER BY version DESC", (test_id,)).fetchall()
        return [{"version": r[0], "origin": r[1], "author": r[2], "note": r[3],
                 "created_at": r[4]} for r in rows]

    def add_target_test_result(self, test_id: int, version: int, approved: bool,
                               release_id, verdict: str, message: str, started_at: str,
                               duration_ms: int, username: str, target_info: dict,
                               evidence: dict) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO target_test_results (test_id, version, approved, release_id, "
                "verdict, message, started_at, duration_ms, username, target_info, evidence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (test_id, version, 1 if approved else 0, release_id, verdict, message,
                 started_at, int(duration_ms or 0), username,
                 json.dumps(target_info or {}),
                 self._enc_text("D", json.dumps(evidence or {}))))
            return cur.lastrowid

    def _tt_result_row(self, r, with_evidence: bool) -> dict:
        out = {"id": r[0], "test_id": r[1], "version": r[2], "approved": bool(r[3]),
               "release_id": r[4], "verdict": r[5], "message": r[6], "started_at": r[7],
               "duration_ms": r[8], "username": r[9],
               "target_info": json.loads(r[10] or "{}")}
        if with_evidence:
            raw = self._dec_text("D", r[11])
            out["evidence"] = json.loads(raw) if raw else {}
        return out

    _TT_RESULT_SELECT = (
        "SELECT id, test_id, version, approved, release_id, verdict, message, started_at, "
        "duration_ms, username, target_info, evidence FROM target_test_results ")

    def list_target_test_results(self, test_id: int, limit: int = 20) -> list:
        rows = self._conn.execute(
            self._TT_RESULT_SELECT + "WHERE test_id=? ORDER BY id DESC LIMIT ?",
            (test_id, limit)).fetchall()
        return [self._tt_result_row(r, False) for r in rows]

    def get_target_test_result(self, result_id: int):
        r = self._conn.execute(self._TT_RESULT_SELECT + "WHERE id=?", (result_id,)).fetchone()
        return self._tt_result_row(r, True) if r else None

    def latest_target_test_results(self) -> dict:
        """{test_id: latest result (no evidence)}."""
        rows = self._conn.execute(
            self._TT_RESULT_SELECT + "WHERE id IN (SELECT MAX(id) FROM target_test_results "
            "GROUP BY test_id)").fetchall()
        return {r[1]: self._tt_result_row(r, False) for r in rows}
