#!/usr/bin/env python3
"""Watch mode state helper for hermes-deepsearch.

SQLite-backed canonical state for a persistent, watched evidence dossier.
Python stdlib only. See docs/watch-mode-spec.md for the full design; this
module implements the CLI surface described in spec section 9.

CLI contract: every invocation prints exactly one JSON object to stdout.
Exit 0 = success (including skipped_overlap); exit 1 = refusal/validation
error with {"error": "<message>", "code": "<slug>"}; exit 2 = usage error.
Diagnostics, if any, go to stderr -- never stdout.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone

# ============================================================
# Constants / errors
# ============================================================

DB_FILENAME = "state.sqlite3"
DEFAULT_WORKDIR = "./deepsearch-watch"
SCHEMA_VERSION = 1

# Filesystem type names (lowercase) that Watch mode is allowed to run on.
# Everything else -- including the spec's named network/distributed types
# (nfs, smbfs, cifs, afpfs, sshfs, 9p, ceph, glusterfs, webdav/davfs) and any
# unclassified type -- fails closed. There is no model-controlled override.
SUPPORTED_FILESYSTEMS = {
    "apfs",
    "hfs",
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "zfs",
    "tmpfs",
}

MIN_CHILD_TIMEOUT_SECONDS = 30
MAX_CHILD_TIMEOUT_SECONDS = 1200

# Lease geometry (spec sections 5.1 and 7). The lease window is the child
# timeout T plus dispatch/validation margin; the deadline is absolute and
# immutable for the life of the lease.
LEASE_MARGIN_SECONDS = 600
LEASE_DEADLINE_SECONDS = 3600

# Bounded brief handed to the discovery child (spec section 10).
BRIEF_SUMMARY_TOKENS = 400
BRIEF_MAX_FACTS = 30
BRIEF_FACT_TOKENS = 3000
DISCOVERY_EXTRACT_CAP = 3

# Topic slugs become path components under the workdir root (spec section 9).
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# Belief effects that reach the digest (spec section 6: a reportable belief
# effect is what makes a cycle 'findings'). Confirmations, irrelevant evidence,
# and inconclusive candidates stay auditable in cycle_findings but are not
# reported. Phase 1 only ever commits 'new_fact' of these; the rest arrive with
# Phase 2's evidence lifecycle.
REPORTABLE_BELIEF_EFFECTS = ("new_fact", "conflict", "correction", "supersession")
REPORTABLE_EFFECTS_SQL = ", ".join(f"'{effect}'" for effect in REPORTABLE_BELIEF_EFFECTS)

# Kept short in tests via an explicit override; production callers use this
# default when probing real local-disk locking semantics.
LOCK_PROBE_BUSY_TIMEOUT_MS = 2000

DIR_MODE = 0o700
FILE_MODE = 0o600

# Env var name tests use to pin the clock. This is the single override point
# for now_iso(); the literal string is the contract, not a module constant.
_NOW_ENV_VAR = "WATCH_STATE_NOW"

# Env var name tests (and only tests) use to trigger fault injection at a
# named checkpoint. See _fault() below.
_FAULT_ENV_VAR = "WATCH_STATE_FAULT"


class WatchError(Exception):
    """A user-facing helper error: carries a stable machine-readable code.

    Caught by main() and rendered as {"error": message, "code": code} with
    the given exit_code (default 1, a refusal/validation error).
    """

    def __init__(self, message: str, code: str, exit_code: int = 1):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code


class WatchFault(Exception):
    """Raised by _fault() when a test requests injected failure at a named
    checkpoint via the WATCH_STATE_FAULT environment variable.
    """

    def __init__(self, name: str):
        super().__init__(f"injected fault: {name}")
        self.name = name


def _fault(name: str) -> None:
    """Raise WatchFault(name) iff env WATCH_STATE_FAULT == name.

    Checkpoints exist only at the specific crash points later tasks' tests
    need (see shared-context.md); this helper and exception are defined now
    so every command can catch WatchFault uniformly.
    """
    if os.environ.get(_FAULT_ENV_VAR) == name:
        raise WatchFault(name)


def estimate_tokens(text: str) -> int:
    """Conservative helper-side token estimate: ceil(UTF-8 bytes / 3).

    The helper has no model tokenizer, so every budget in spec section 10 is
    enforced with this single estimate. Counting bytes rather than codepoints
    keeps it conservative for non-ASCII text.
    """
    return (len(text.encode("utf-8")) + 2) // 3


def _truncate_tokens(text: str, max_tokens: int) -> str:
    """Cut text down to at most max_tokens under estimate_tokens().

    The budget is counted in UTF-8 bytes, so the cut can land mid-character;
    decoding with errors='ignore' drops that trailing partial sequence.
    """
    if estimate_tokens(text) <= max_tokens:
        return text
    return text.encode("utf-8")[: max_tokens * 3].decode("utf-8", "ignore")


# ============================================================
# Time source
# ============================================================
# now_iso() is the ONLY function in this module that calls datetime.now();
# every other timestamp flows from it (directly or via a stored value), so
# tests can pin the clock with the WATCH_STATE_NOW environment variable.

def now_iso() -> str:
    """Return the current time as an ISO-8601 UTC string, e.g.
    '2026-08-27T10:00:00Z'. Overridden by env WATCH_STATE_NOW when set.
    """
    override = os.environ.get(_NOW_ENV_VAR)
    if override:
        return override
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 UTC string of the now_iso() form into an aware
    datetime.
    """
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ============================================================
# Filesystem classification
# ============================================================

class _MacStatfs(ctypes.Structure):
    """Mirrors macOS <sys/mount.h> struct statfs (64-bit inode ABI)."""

    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),  # MFSTYPENAMELEN
        ("f_mntonname", ctypes.c_char * 1024),  # MAXPATHLEN
        ("f_mntfromname", ctypes.c_char * 1024),  # MAXPATHLEN
        ("f_reserved", ctypes.c_uint32 * 8),
    ]


def _classify_filesystem_macos(path: str) -> str:
    buf = _MacStatfs()
    libc = ctypes.CDLL(None, use_errno=True)
    rc = libc.statfs(os.fsencode(path), ctypes.byref(buf))
    if rc != 0:
        errno = ctypes.get_errno()
        raise WatchError(
            f"statfs failed for {path}: {os.strerror(errno)}",
            code="statfs_failed",
        )
    return buf.f_fstypename.decode("utf-8", "replace").lower()


def _unescape_mountinfo_field(value: str) -> str:
    """/proc/self/mountinfo escapes space/tab/newline/backslash as \\NNN
    octal. Reverse that so mount points compare correctly.
    """
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), value)


def _classify_filesystem_linux(path: str) -> str:
    real = os.path.realpath(path)
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as exc:
        raise WatchError(
            f"cannot read /proc/self/mountinfo: {exc}",
            code="mountinfo_unreadable",
        ) from exc

    best_len = -1
    best_fstype = None
    for line in lines:
        fields = line.split(" ")
        try:
            sep = fields.index("-")
        except ValueError:
            continue
        if len(fields) < 5 or sep + 1 >= len(fields):
            continue
        mount_point = _unescape_mountinfo_field(fields[4])
        matches = real == mount_point or mount_point == "/" or real.startswith(mount_point.rstrip("/") + "/")
        if matches and len(mount_point) > best_len:
            best_len = len(mount_point)
            best_fstype = fields[sep + 1]

    if best_fstype is None:
        return "unknown"
    return best_fstype.lower()


def classify_filesystem(path: str) -> str:
    """Return the lowercase filesystem type name for the filesystem
    containing an existing path (longest matching mount on Linux; statfs
    f_fstypename on macOS). Unrecognized platforms return "unknown", which
    is always outside SUPPORTED_FILESYSTEMS and so fails closed.
    """
    system = platform.system()
    if system == "Darwin":
        return _classify_filesystem_macos(path)
    if system == "Linux":
        return _classify_filesystem_linux(path)
    return "unknown"


# ============================================================
# Database open / init / schema
# ============================================================

# Normative baseline (shared-context.md). Implementers may add
# columns/constraints in later tasks; never remove or rename.
SCHEMA_V1 = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- keys: schema_version='1', workdir, child_timeout_seconds, fencing_epoch,
--       schedule, delivery_target, cron_registration ('none'|'creating'|'removing'|'registered'),
--       cron_job_id, cron_fingerprint (JSON), topic_bootstrap (JSON intent or absent)

CREATE TABLE leases (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  kind TEXT NOT NULL CHECK (kind IN ('run','maintenance')),
  epoch INTEGER NOT NULL,
  run_id TEXT NOT NULL,
  token_hash TEXT NOT NULL,          -- sha256 hex of the 128-bit token
  heartbeat_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  deadline_at TEXT NOT NULL          -- immutable for the lease's life
);

CREATE TABLE topics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slug TEXT NOT NULL UNIQUE,
  lifecycle TEXT NOT NULL CHECK (lifecycle IN ('pending','active','deleting')),
  question TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  summary_revision INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  topic_id INTEGER NOT NULL REFERENCES topics(id),
  proposition TEXT NOT NULL,
  text TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','corrected','superseded','contested')),
  observed_at TEXT, published_at TEXT, effective_from TEXT, effective_to TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  last_confirmed TEXT,
  status_changed_at TEXT,
  replaced_by INTEGER REFERENCES facts(id),
  created_at TEXT NOT NULL
);

CREATE TABLE fact_sources (
  fact_id INTEGER NOT NULL REFERENCES facts(id),
  source_id INTEGER NOT NULL REFERENCES sources(id),
  source_version_hash TEXT NOT NULL,
  evidence_quote TEXT NOT NULL,
  PRIMARY KEY (fact_id, source_id)
);

CREATE TABLE sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  topic_id INTEGER NOT NULL REFERENCES topics(id),
  citation_number INTEGER NOT NULL,
  canonical_url TEXT NOT NULL,
  aliases TEXT NOT NULL DEFAULT '[]',
  title TEXT NOT NULL DEFAULT '',
  first_fetch_at TEXT, last_attempt_at TEXT, last_success_at TEXT,
  baseline_hash TEXT,
  baseline_text_z BLOB,              -- P1: baseline stored inline on sources
  current_version_hash TEXT,
  UNIQUE (topic_id, canonical_url),
  UNIQUE (topic_id, citation_number)
);

CREATE TABLE cycles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  topic_id INTEGER NOT NULL REFERENCES topics(id),
  run_id TEXT NOT NULL,
  scheduler_execution_id TEXT,
  lease_epoch INTEGER NOT NULL,
  run_token_hash TEXT,                       -- sha256 of this run's token; lets
                                             -- finalize-run recognise its own
                                             -- already-terminal run after the
                                             -- lease row has been cleared
  run_status TEXT NOT NULL DEFAULT 'running'
    CHECK (run_status IN ('running','finalized','failed','abandoned')),
  health TEXT CHECK (health IN ('complete','partial','failed','skipped')),
  research_outcome TEXT CHECK (research_outcome IN ('findings','quiet','inconclusive','not_run')),
  started_at TEXT NOT NULL, finished_at TEXT,
  digest_path TEXT, digest_hash TEXT,
  budget_flags TEXT NOT NULL DEFAULT '{}',   -- JSON: candidates_truncated, context_over_budget, ...
  applied INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE cycle_lanes (
  lane_id TEXT PRIMARY KEY,                  -- random hex
  cycle_id INTEGER NOT NULL REFERENCES cycles(id),
  kind TEXT NOT NULL CHECK (kind IN ('discovery')),   -- P2 adds 'refresh'
  token_hash TEXT,                           -- NULL once sealing begins (token revoked)
  revoked_token_hash TEXT,                   -- the hash token_hash held before revocation, so a
                                             -- late register-extract is told 'lane_sealed' rather
                                             -- than the misleading 'stale_token'. Grants nothing:
                                             -- it is only ever matched to produce a refusal.
  seal_state TEXT NOT NULL DEFAULT 'open'
    CHECK (seal_state IN ('open','sealing','sealed','discarded')),
  join_status TEXT CHECK (join_status IN ('joined_success','unjoined')),
  expected_paths TEXT NOT NULL DEFAULT '[]', -- JSON list of registered filenames
  sealed_at TEXT
);

CREATE TABLE cycle_extracts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id INTEGER NOT NULL REFERENCES cycles(id),
  lane_id TEXT NOT NULL REFERENCES cycle_lanes(lane_id),
  kind TEXT NOT NULL CHECK (kind IN ('file','candidate')),
  handle TEXT,                               -- 'x1','x2',... or NULL for unknown artifacts
  canonical_url TEXT,
  filename TEXT,                             -- registered filename, or the child-controlled name
                                             -- of an unregistered artifact (metadata only)
  quarantine_name TEXT,                      -- helper-generated destination under quarantine/;
                                             -- written and committed BEFORE the move, so an
                                             -- interrupted move is replayable (spec section 4)
  state TEXT NOT NULL CHECK (state IN ('registered','snapshotted','quarantined','missing','invalid')),
  reason TEXT,
  size_bytes INTEGER,
  content_hash TEXT,
  snapshot_z BLOB,                           -- immutable zlib-compressed bytes
  created_at TEXT NOT NULL
);

CREATE TABLE cycle_findings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id INTEGER NOT NULL REFERENCES cycles(id),
  source_event TEXT NOT NULL CHECK (source_event IN
    ('new_source','new_item','content_change','no_source_change')),
  belief_effect TEXT NOT NULL CHECK (belief_effect IN
    ('new_fact','confirmation','conflict','correction','supersession','inconclusive','irrelevant')),
  display_label TEXT NOT NULL,
  fact_id INTEGER REFERENCES facts(id),
  citations TEXT NOT NULL DEFAULT '[]',      -- JSON list of source ids
  summary_line TEXT NOT NULL
);
"""


def db_path(workdir: str) -> str:
    return os.path.join(workdir, DB_FILENAME)


def _connect(path: str) -> sqlite3.Connection:
    """Raw connect + mandated pragmas. Used both by open_db() (existing
    database) and by init()'s creation path (database does not exist yet).
    """
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def open_db(workdir: str) -> sqlite3.Connection:
    """Open an already-initialized workdir's database with the mandated
    pragmas applied. Raises WatchError(code='not_initialized') if init has
    never been run for this workdir.
    """
    path = db_path(workdir)
    if not os.path.exists(path):
        raise WatchError(f"workdir is not initialized: {workdir}", code="not_initialized")
    return _connect(path)


def _verify_wal_mode(conn: sqlite3.Connection) -> str:
    """Return the actual journal_mode SQLite reports for conn, lowercase.
    Monkeypatched by tests to simulate a filesystem that silently refuses
    WAL (SQLite falls back to 'delete' rather than raising).
    """
    row = conn.execute("PRAGMA journal_mode").fetchone()
    return str(row[0]).lower() if row else ""


def _lock_probe(path: str, busy_timeout_ms: int = LOCK_PROBE_BUSY_TIMEOUT_MS) -> None:
    """Two-connection lock probe against the database at path.

    Connection A takes BEGIN IMMEDIATE; connection B (short busy_timeout)
    must fail to acquire its own BEGIN IMMEDIATE while A holds the lock, and
    must succeed once A rolls back. Raises WatchError(code='lock_probe_failed')
    if that isn't what happens -- i.e. this filesystem doesn't give SQLite
    the exclusive locking Watch mode's lease model depends on.
    """
    conn_a = sqlite3.connect(path, isolation_level=None)
    conn_b = sqlite3.connect(path, isolation_level=None)
    try:
        conn_b.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        conn_a.execute("BEGIN IMMEDIATE")
        try:
            conn_b.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass
        else:
            conn_b.execute("ROLLBACK")
            conn_a.execute("ROLLBACK")
            raise WatchError(
                "lock probe: a second connection was not blocked while the first held BEGIN IMMEDIATE",
                code="lock_probe_failed",
            )
        conn_a.execute("ROLLBACK")
        conn_b.execute("BEGIN IMMEDIATE")
        conn_b.execute("ROLLBACK")
    finally:
        conn_a.close()
        conn_b.close()


def _remove_db_files(workdir: str) -> None:
    """Remove the database and any SQLite sidecar files. Used to clean up
    after a refused init (unsupported filesystem, WAL/lock probe failure).
    """
    base = db_path(workdir)
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = base + suffix
        if os.path.exists(candidate):
            os.remove(candidate)


# Well-known OS-managed base symlinks. These exist on every install of the
# OS itself, not because of anything a caller's --workdir choice introduces,
# so they aren't a Watch mode security concern. Every OTHER symlink, at any
# depth, is rejected -- including a symlinked ancestor above an otherwise
# real, already-existing directory: a pre-existing non-symlink directory is
# not, on its own, proof that nothing above it is a symlink.
_ALLOWED_BASE_SYMLINKS = {
    "Darwin": {"/etc", "/tmp", "/var"},
    "Linux": set(),
}


def _reject_symlinked_path(path: str) -> None:
    """Reject if any component of path, walking from the leaf all the way
    up to the filesystem root, is a symlink -- except the hardcoded
    OS-managed allowlist above.

    Checked against the raw (unresolved) absolute path -- callers must call
    this BEFORE resolving with os.path.realpath(), which would silently
    follow the very symlinks this is meant to catch.
    """
    allowed = _ALLOWED_BASE_SYMLINKS.get(platform.system(), set())
    current = path
    while True:
        if os.path.islink(current) and current not in allowed:
            raise WatchError(f"path component is a symlink: {current}", code="symlinked_path")
        parent = os.path.dirname(current)
        if parent == current:
            return
        current = parent


def _makedirs_0700(path: str) -> None:
    """Create path and any missing parent directories, forcing mode 0700 on
    every directory this call actually creates.

    os.makedirs(mode=...) only reliably applies that mode to the leaf under
    a permissive umask -- intermediate components it creates along the way
    keep the umask-reduced default instead. This creates each missing level
    with os.mkdir() and chmod()s it explicitly. Also (re-)applies 0700 to
    the leaf when it already existed, since callers use this for a
    directory Watch mode owns and always wants at 0700; pre-existing
    ancestors above the leaf are left untouched.
    """
    to_create = []
    current = path
    while not os.path.isdir(current):
        to_create.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent

    for created in reversed(to_create):
        os.mkdir(created)
        os.chmod(created, DIR_MODE)
    if not to_create:
        os.chmod(path, DIR_MODE)


def _nearest_existing_ancestor(path: str) -> str:
    current = path
    while not os.path.isdir(current):
        parent = os.path.dirname(current)
        if parent == current:
            return current
        current = parent
    return current


def _resolve_workdir(path: str) -> str:
    """Turn a --workdir argument into the canonical resolved workdir root.

    Absolute, symlink-free (checked before resolving, see
    _reject_symlinked_path), then normalized with realpath.
    """
    absolute = os.path.abspath(path)
    _reject_symlinked_path(absolute)
    return os.path.realpath(absolute)


def _require_valid_child_timeout(value: int) -> int:
    """Watch mode requires a finite 30 <= T <= 1200 (spec section 7)."""
    if not (MIN_CHILD_TIMEOUT_SECONDS <= value <= MAX_CHILD_TIMEOUT_SECONDS):
        raise WatchError(
            f"--child-timeout must be between {MIN_CHILD_TIMEOUT_SECONDS} and {MAX_CHILD_TIMEOUT_SECONDS} seconds",
            code="invalid_child_timeout",
        )
    return value


def _init_existing_schema(workdir: str) -> dict:
    """init on a workdir that already has a database: read-only no-op on a
    current schema; refusal on an unrecognized one. No migration logic
    exists yet -- Phase 1 ships only schema_version=1.
    """
    conn = open_db(workdir)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'schema_version'").fetchone()
    except sqlite3.OperationalError as exc:
        raise WatchError(
            f"existing database is missing expected schema: {exc}",
            code="corrupt_database",
        ) from exc
    finally:
        conn.close()

    if row is None:
        raise WatchError("existing database has no schema_version setting", code="corrupt_database")
    version = row[0]
    if version != str(SCHEMA_VERSION):
        raise WatchError(f"unsupported schema_version: {version}", code="unsupported_schema")
    return {"status": "ok", "schema_version": SCHEMA_VERSION}


def cmd_init(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)

    probe_target = workdir if os.path.isdir(workdir) else _nearest_existing_ancestor(workdir)
    fstype = classify_filesystem(probe_target)
    if fstype not in SUPPORTED_FILESYSTEMS:
        raise WatchError(f"unsupported filesystem: {fstype}", code="unsupported_filesystem")

    path = db_path(workdir)
    if os.path.exists(path):
        return _init_existing_schema(workdir)

    if args.child_timeout is None:
        raise WatchError(
            "--child-timeout is required when creating a new workdir",
            code="missing_child_timeout",
        )
    _require_valid_child_timeout(args.child_timeout)

    _makedirs_0700(workdir)

    conn = _connect(path)
    try:
        os.chmod(path, FILE_MODE)
        mode = _verify_wal_mode(conn)
        if mode != "wal":
            raise WatchError("SQLite WAL mode is not supported on this filesystem", code="wal_unsupported")
    except WatchError:
        conn.close()
        _remove_db_files(workdir)
        raise
    conn.close()

    try:
        _lock_probe(path)
    except WatchError:
        _remove_db_files(workdir)
        raise

    conn = _connect(path)
    try:
        conn.executescript(SCHEMA_V1)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("workdir", workdir),
                ("child_timeout_seconds", str(args.child_timeout)),
                ("fencing_epoch", "0"),
                ("cron_registration", "none"),
            ],
        )
    finally:
        conn.close()

    return {"status": "created", "schema_version": SCHEMA_VERSION}


# ============================================================
# Lease
# ============================================================
# A lease with fencing, not an OS lock (spec section 5.1): one singleton row,
# a monotonic epoch that invalidates every older run, a renewable window, and
# an immutable absolute deadline. Tokens live only in the caller's response;
# the database stores their sha256.

_LEASE_COLUMNS = ("kind", "epoch", "run_id", "token_hash", "heartbeat_at", "expires_at", "deadline_at")


def get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return default if row is None else row[0]


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def _new_token() -> str:
    """A fresh 128-bit secret rendered as 32 hex characters."""
    return secrets.token_hex(16)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _add_seconds(timestamp: str, seconds: int) -> str:
    return (parse_iso(timestamp) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_lease(conn: sqlite3.Connection):
    row = conn.execute(
        f"SELECT {', '.join(_LEASE_COLUMNS)} FROM leases WHERE id = 1"
    ).fetchone()
    return None if row is None else dict(zip(_LEASE_COLUMNS, row))


def _lease_is_expired(lease: dict, now: str) -> bool:
    moment = parse_iso(now)
    return moment >= parse_iso(lease["expires_at"]) or moment >= parse_iso(lease["deadline_at"])


def child_timeout_seconds(conn: sqlite3.Connection) -> int:
    return int(get_setting(conn, "child_timeout_seconds", str(MIN_CHILD_TIMEOUT_SECONDS)))


def acquire_lease(conn: sqlite3.Connection, kind: str, window_s: int):
    """Take the singleton lease under BEGIN IMMEDIATE.

    Refuses (code 'lease_held') while an unexpired lease exists, so competing
    callers serialize on SQLite's write lock rather than on a filesystem
    convention. Bumps and persists the fencing epoch, then copies it onto the
    lease row. Returns (run_id, token, epoch); the clear token is returned
    once and never stored.
    """
    now = now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _read_lease(conn)
        if existing is not None and not _lease_is_expired(existing, now):
            raise WatchError(
                f"another run holds the lease until {existing['expires_at']}",
                code="lease_held",
            )
        epoch = int(get_setting(conn, "fencing_epoch", "0")) + 1
        set_setting(conn, "fencing_epoch", epoch)
        run_id = _new_token()
        token = _new_token()
        conn.execute(
            "INSERT OR REPLACE INTO leases"
            " (id, kind, epoch, run_id, token_hash, heartbeat_at, expires_at, deadline_at)"
            " VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                epoch,
                run_id,
                _hash_token(token),
                now,
                _add_seconds(now, window_s),
                _add_seconds(now, LEASE_DEADLINE_SECONDS),
            ),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return run_id, token, epoch


def require_run_token(conn: sqlite3.Connection, token: str) -> dict:
    """Authorize a parent-state mutation, inside the CALLER'S transaction.

    Every check runs against the same snapshot as the write it guards, so a
    takeover cannot slip between authorization and mutation. Refuses with
    'stale_token' (no matching lease), 'fenced' (a newer epoch exists), or
    'lease_expired' (window or absolute deadline passed -- an expired owner
    fails even before anyone takes over). Returns the lease row.
    """
    lease = _read_lease(conn)
    if lease is None or not secrets.compare_digest(lease["token_hash"], _hash_token(token)):
        raise WatchError("run token does not match the current lease", code="stale_token")

    current_epoch = int(get_setting(conn, "fencing_epoch", "0"))
    if lease["epoch"] != current_epoch:
        raise WatchError(
            f"run token is fenced: lease epoch {lease['epoch']}, current epoch {current_epoch}",
            code="fenced",
        )

    now = now_iso()
    if _lease_is_expired(lease, now):
        raise WatchError(
            f"lease expired at {min(lease['expires_at'], lease['deadline_at'])}",
            code="lease_expired",
        )
    return lease


def renew_lease(conn: sqlite3.Connection, token: str) -> str:
    """Restore the full T + margin window, never past the immutable deadline.

    Runs inside the caller's transaction like require_run_token. Watch has no
    standalone heartbeat command: renewal rides along with start-run,
    ingestion, and commit (spec section 7).
    """
    lease = require_run_token(conn, token)
    now = now_iso()
    candidate = _add_seconds(now, child_timeout_seconds(conn) + LEASE_MARGIN_SECONDS)
    deadline = lease["deadline_at"]
    expires = candidate if parse_iso(candidate) < parse_iso(deadline) else deadline
    conn.execute("UPDATE leases SET heartbeat_at = ?, expires_at = ? WHERE id = 1", (now, expires))
    return expires


def _clear_lease(conn: sqlite3.Connection, token_hash: str) -> None:
    """Drop the singleton lease, but only when it is still the caller's."""
    conn.execute("DELETE FROM leases WHERE id = 1 AND token_hash = ?", (token_hash,))


def resume_pending(conn: sqlite3.Connection) -> int:
    """Mark cycles left 'running' by a fenced-out epoch as 'abandoned'.

    Runs inside the caller's transaction. A crashed run never learns its own
    outcome, so the next run records the abandonment rather than inventing a
    delivery result (spec section 5.3). The filesystem half of that recovery
    is resume_sealing_lanes(), which runs outside any transaction.
    """
    epoch = int(get_setting(conn, "fencing_epoch", "0"))
    cursor = conn.execute(
        "UPDATE cycles SET run_status = 'abandoned' WHERE run_status = 'running' AND lease_epoch < ?",
        (epoch,),
    )
    return cursor.rowcount


# ============================================================
# Run (start-run / finalize-run)
# ============================================================

def _select_topic(conn: sqlite3.Connection, lifecycle: str):
    """Phase 1 runs exactly one topic per pass (spec section 12.1)."""
    return conn.execute(
        "SELECT id, slug, question, summary FROM topics WHERE lifecycle = ? ORDER BY id LIMIT 1",
        (lifecycle,),
    ).fetchone()


def cycle_dir(workdir: str, slug: str, cycle_id) -> str:
    """<workdir>/topics/<slug>/cycles/<cycle-id> -- the root of one cycle's
    filesystem layout (spec section 2). Every lane, sealed, and quarantine
    path below is derived from here, so the layout exists in one place only
    and no caller ever hand-builds a path.
    """
    return os.path.join(workdir, "topics", slug, "cycles", str(cycle_id))


def incoming_dir(workdir: str, slug: str, cycle_id, lane_id: str) -> str:
    """One lane's incoming-extraction directory: fixed filenames live here
    while the child that owns the lane token may still write.
    """
    return os.path.join(cycle_dir(workdir, slug, cycle_id), "incoming", lane_id)


def sealed_dir(workdir: str, slug: str, cycle_id, lane_id: str) -> str:
    """Where a lane directory lands once it is atomically detached from the
    child that wrote it. Sibling of incoming/, so the rename never crosses a
    filesystem.
    """
    return os.path.join(cycle_dir(workdir, slug, cycle_id), "sealed", lane_id)


def quarantine_dir(workdir: str, slug: str, cycle_id) -> str:
    """Per-cycle home of helper-renamed unregistered or invalid artifacts.
    Nothing under here is ever evidence.
    """
    return os.path.join(cycle_dir(workdir, slug, cycle_id), "quarantine")


def create_cycle(conn, topic_id: int, run_id: str, run_token: str, scheduler_execution_id):
    """Create a cycle and its open discovery lane, inside the caller's transaction.

    Always records `run_token_hash` so `finalize-run` can still resolve its own
    run after the lease row has been cleared -- every cycle creator must go
    through here, including Task 3's `topic --action=begin`.

    Returns (cycle_id, lane_id, lane_token). The clear lane token is returned
    once; only its sha256 is stored.
    """
    now = now_iso()
    cycle_id = conn.execute(
        "INSERT INTO cycles (topic_id, run_id, scheduler_execution_id,"
        " lease_epoch, run_token_hash, run_status, started_at)"
        " VALUES (?, ?, ?, ?, ?, 'running', ?)",
        (
            topic_id,
            run_id,
            scheduler_execution_id,
            int(get_setting(conn, "fencing_epoch", "0")),
            _hash_token(run_token),
            now,
        ),
    ).lastrowid

    lane_id = secrets.token_hex(8)
    lane_token = _new_token()
    conn.execute(
        "INSERT INTO cycle_lanes (lane_id, cycle_id, kind, token_hash) VALUES (?, ?, 'discovery', ?)",
        (lane_id, cycle_id, _hash_token(lane_token)),
    )
    return cycle_id, lane_id, lane_token


def _adopt_cycle(conn: sqlite3.Connection, topic_id: int):
    """Reuse the pending topic's bootstrap cycle instead of starting a new one.

    `topic --action=begin` already created the cycle, the lane, and the incoming
    directory; adopting means picking them back up, not duplicating them. The
    lane token is rotated so only this run can write to the lane -- the token
    handed out at `topic --action=begin` stops working.

    Returns (cycle_id, lane_id, fresh lane_token).
    """
    cycle = conn.execute(
        "SELECT id FROM cycles WHERE topic_id = ? AND run_status = 'running' ORDER BY id DESC LIMIT 1",
        (topic_id,),
    ).fetchone()
    if cycle is None:
        raise WatchError("the pending topic has no running cycle to adopt", code="no_cycle")
    cycle_id = cycle[0]

    lane = conn.execute(
        "SELECT lane_id FROM cycle_lanes"
        " WHERE cycle_id = ? AND kind = 'discovery' AND seal_state = 'open' ORDER BY rowid LIMIT 1",
        (cycle_id,),
    ).fetchone()
    if lane is None:
        raise WatchError(
            f"bootstrap cycle {cycle_id} has no open discovery lane to adopt",
            code="no_cycle",
        )

    lane_id = lane[0]
    lane_token = _new_token()
    conn.execute(
        "UPDATE cycle_lanes SET token_hash = ? WHERE lane_id = ?",
        (_hash_token(lane_token), lane_id),
    )
    return cycle_id, lane_id, lane_token


def _build_brief(conn: sqlite3.Connection, topic_id: int, question: str, summary: str, lane: dict) -> dict:
    """Bounded discovery brief: 400-token Summary, at most 30 active facts and
    3,000 fact tokens, truncated at a fact boundary (spec section 10).

    `lane` is repeated here so the brief is a self-contained child payload.
    """
    rows = conn.execute(
        "SELECT id, proposition, text, scope, effective_from, effective_to FROM facts"
        " WHERE topic_id = ? AND status = 'active' ORDER BY id",
        (topic_id,),
    ).fetchall()

    facts = []
    spent = 0
    truncated = False
    for fact_id, proposition, text, scope, effective_from, effective_to in rows:
        cost = estimate_tokens(proposition + text + scope)
        if len(facts) >= BRIEF_MAX_FACTS or spent + cost > BRIEF_FACT_TOKENS:
            truncated = True
            break
        spent += cost
        facts.append(
            {
                "id": fact_id,
                "proposition": proposition,
                "text": text,
                "scope": scope,
                "effective_from": effective_from,
                "effective_to": effective_to,
            }
        )

    return {
        "question": question,
        "summary": _truncate_tokens(summary, BRIEF_SUMMARY_TOKENS),
        "facts": facts,
        "candidates_truncated": truncated,
        "extract_cap": DISCOVERY_EXTRACT_CAP,
        "lane": lane,
    }


def _release_failed_start(conn: sqlite3.Connection, token: str) -> None:
    """Give the lease back after a start-run that mutated nothing else.

    A refusal such as 'no_topic' must not leave the workdir locked for the
    rest of the lease window.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _clear_lease(conn, _hash_token(token))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def cmd_start_run(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        timeout = child_timeout_seconds(conn)
        if args.child_timeout is not None:
            timeout = _require_valid_child_timeout(args.child_timeout)

        # Checked before anything is written: an incompatible watchdog takes
        # no lease and starts no delegation (spec section 7).
        warning = check_cron_watchdog(timeout)
        if warning is not None:
            return {"status": "refused_config", "warning": warning}

        adopted = bool(args.adopt_token)
        if adopted:
            # Pending-topic bootstrap: reuse the exact token topic --action=begin
            # returned rather than fencing it out (spec section 8.1).
            run_token = args.adopt_token
            lifecycle = "pending"
            # Housekeeping below DELETES bytes, so an adopted token proves
            # itself before any of it runs -- a stranger's token must not be
            # able to trigger retention on someone else's workdir. The
            # authoritative check still happens inside the mutating
            # transaction; this one only refuses early.
            require_run_token(conn, run_token)
        else:
            try:
                _, run_token, _ = acquire_lease(conn, "run", timeout + LEASE_MARGIN_SECONDS)
            except WatchError as exc:
                if exc.code == "lease_held":
                    return {"status": "skipped_overlap"}
                raise
            lifecycle = "active"

        try:
            return _start_run_body(conn, workdir, args, run_token, adopted, lifecycle, timeout)
        except BaseException:
            # Anything at all between taking the lease and returning gives it
            # back: a refusal such as 'no_topic', a filesystem error, a
            # takeover -- none of them may leave the workdir locked for the
            # rest of the lease window. An adopted lease belongs to
            # topic --action=begin, which releases it through finalize-run.
            if not adopted:
                try:
                    _release_failed_start(conn, run_token)
                except (OSError, sqlite3.Error):
                    pass                      # the lease expires on its own
            raise
    finally:
        conn.close()


def _start_run_body(conn, workdir, args, run_token, adopted, lifecycle, timeout) -> dict:
    """Everything start-run does once it holds an authorized token."""
    # Token-bearing recovery, before this pass does any work of its own, so
    # that even a refused pass (no topic to run) still performs it. Best
    # effort: housekeeping never fails the run it rides on (spec section 4).
    housekeeping = _housekeeping(conn, workdir)

    conn.execute("BEGIN IMMEDIATE")
    try:
        lease = require_run_token(conn, run_token)
        run_id, epoch = lease["run_id"], lease["epoch"]
        if args.child_timeout is not None:
            set_setting(conn, "child_timeout_seconds", timeout)
        if adopted:
            # An adopted bootstrap lease was taken by topic --action=begin
            # some time earlier; start-run restores its window (spec 5.1).
            # The non-adopted branch just took a fresh one.
            renew_lease(conn, run_token)

        resume_pending(conn)

        topic = _select_topic(conn, lifecycle)
        if topic is None:
            raise WatchError(f"no {lifecycle} topic to run", code="no_topic")
        topic_id, slug, question, summary = topic
        if not SLUG_PATTERN.match(slug):
            raise WatchError(f"topic slug is not a safe path component: {slug!r}", code="invalid_slug")

        if adopted:
            cycle_id, lane_id, lane_token = _adopt_cycle(conn, topic_id)
        else:
            cycle_id, lane_id, lane_token = create_cycle(
                conn, topic_id, run_id, run_token, args.scheduler_execution_id
            )
        incoming = incoming_dir(workdir, slug, cycle_id, lane_id)
        # Always re-assert the directory, even on the adopted path: the
        # call is idempotent, and an adopted run must still find the
        # directory topic --action=begin created for it (spec section 8.1).
        _makedirs_0700(incoming)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")

    lane = {"lane_id": lane_id, "lane_token": lane_token, "incoming_dir": incoming}
    result = {
    "status": "started",
    "run_id": run_id,
    "run_token": run_token,
    "epoch": epoch,
    "topic": {"id": topic_id, "slug": slug, "question": question},
    "cycle_id": cycle_id,
    "lane": lane,
    "brief": _build_brief(conn, topic_id, question, summary, lane),
    }
    if housekeeping:
        result["housekeeping_errors"] = housekeeping
    return result


def _write_digest(conn: sqlite3.Connection, workdir: str, run_id: str, cycle_id: int, timestamp: str):
    """Render runs/<run-id>/digest.md from this cycle's committed findings.

    Returns (absolute path, sha256 of the file bytes, body). The body is what
    the agent returns verbatim as its response in report mode.
    """
    rows = conn.execute(
        "SELECT display_label, summary_line FROM cycle_findings"
        f" WHERE cycle_id = ? AND belief_effect IN ({REPORTABLE_EFFECTS_SQL}) ORDER BY id",
        (cycle_id,),
    ).fetchall()
    if rows:
        body = "\n".join(f"- [{label}] {line}" for label, line in rows)
    else:
        body = "No reportable findings."
    content = f"# Watch digest {run_id}\n\nGenerated {timestamp}\n\n{body}\n".encode("utf-8")

    directory = os.path.join(workdir, "runs", run_id)
    _makedirs_0700(directory)
    path = os.path.join(directory, "digest.md")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, FILE_MODE)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(path, FILE_MODE)
    return path, hashlib.sha256(content).hexdigest(), body


def cmd_finalize_run(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            token_hash = _hash_token(args.run_token)
            # Looked up by token hash rather than through the lease, so a
            # repeat call still resolves its own run after the lease is gone.
            row = conn.execute(
                "SELECT id, run_id, run_status, health, research_outcome FROM cycles"
                " WHERE run_token_hash = ? ORDER BY id DESC LIMIT 1",
                (token_hash,),
            ).fetchone()
            if row is not None and row[2] in ("finalized", "failed"):
                raise WatchError(f"run {row[1]} is already {row[2]}", code="already_finalized")

            lease = require_run_token(conn, args.run_token)
            now = now_iso()

            if args.failed:
                # A failed bootstrap (topic --action=begin, then an aborted
                # initialization) has a lease but no cycle yet, and still has
                # to give the lease back (spec section 8.1).
                run_id = lease["run_id"] if row is None else row[1]
                if row is not None:
                    conn.execute(
                        "UPDATE cycles SET run_status = 'failed', finished_at = ? WHERE id = ?",
                        (now, row[0]),
                    )
                result = {
                    "status": "failed",
                    "digest_path": None,
                    "response_mode": "report",
                    "response_text": f"Watch run {run_id} failed before finalization; no digest was written.",
                }
            else:
                if row is None:
                    raise WatchError("this run has no cycle to finalize", code="no_cycle")
                cycle_id, run_id, _, health, research_outcome = row
                digest_path, digest_hash, body = _write_digest(conn, workdir, run_id, cycle_id, now)
                conn.execute(
                    "UPDATE cycles SET run_status = 'finalized', finished_at = ?,"
                    " digest_path = ?, digest_hash = ? WHERE id = ?",
                    (now, digest_path, digest_hash, cycle_id),
                )
                # [SILENT] is earned, not assumed: it needs a healthy quiet
                # cycle AND a delivery preflight that came back ok (section 6).
                silent = args.preflight == "ok" and health == "complete" and research_outcome == "quiet"
                result = {
                    "status": "finalized",
                    "digest_path": digest_path,
                    "response_mode": "silent" if silent else "report",
                    "response_text": "" if silent else body,
                }

            _clear_lease(conn, token_hash)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        # The run is terminal now, so this pass can both finish any lane left
        # mid-seal and reclaim the artifacts the cycle just retired. Best
        # effort by design: the digest is already committed, and losing the
        # reply to a housekeeping error would strand the caller -- a retry
        # would only be told the run is already finalized.
        housekeeping = _housekeeping(conn, workdir)
        if housekeeping:
            result["housekeeping_errors"] = housekeeping
        return result
    finally:
        conn.close()


# ============================================================
# Topic
# ============================================================
# Phase 1 is single-topic (spec section 12.1): begin refuses while a
# pending or active topic already exists. begin/remove-initiate acquire the
# singleton run lease themselves (like start-run); activate/abort/
# remove-commit are authorized against a lease already held by the caller.

def _derive_slug(question: str) -> str:
    """Derive a path-safe slug from a free-text question: lowercase, every
    run of non [a-z0-9] characters becomes one '-', leading/trailing '-'
    trimmed, then capped at 64 characters (spec section 9).
    """
    collapsed = re.sub(r"[^a-z0-9]+", "-", question.lower())
    return collapsed.strip("-")[:64]


def _resolve_topic_slug(question: str, explicit) -> str:
    """An explicit --slug is validated as-is; otherwise one is derived from
    the question. Either way it must match SLUG_PATTERN before it becomes a
    path component.
    """
    slug = explicit if explicit else _derive_slug(question)
    if not SLUG_PATTERN.match(slug):
        raise WatchError(f"invalid slug: {slug!r}", code="invalid_slug")
    return slug


def _topic_dir(workdir: str, slug: str) -> str:
    return os.path.join(workdir, "topics", slug)


def _remove_topic_tree(workdir: str, slug: str) -> None:
    """Delete topics/<slug> for an aborted or removed topic.

    slug is validated against SLUG_PATTERN everywhere it enters the
    database, but this still confirms the resolved path lands inside the
    resolved workdir root before deleting anything -- helper-generated
    paths only (spec section 9).
    """
    path = _topic_dir(workdir, slug)
    real = os.path.realpath(path)
    if os.path.commonpath([real, workdir]) != workdir:
        raise WatchError(f"refusing to remove path outside workdir: {path}", code="unsafe_path")
    if os.path.isdir(real):
        shutil.rmtree(real)


def _delete_topic_cascade(conn: sqlite3.Connection, topic_id: int) -> None:
    """Delete every row that traces back to one topic, children before
    parents so foreign_keys=ON never blocks a delete. Shared by
    topic --action=abort and topic --action=remove --commit.
    """
    conn.execute(
        "DELETE FROM cycle_findings WHERE cycle_id IN (SELECT id FROM cycles WHERE topic_id = ?)",
        (topic_id,),
    )
    conn.execute(
        "DELETE FROM cycle_extracts WHERE cycle_id IN (SELECT id FROM cycles WHERE topic_id = ?)",
        (topic_id,),
    )
    conn.execute(
        "DELETE FROM cycle_lanes WHERE cycle_id IN (SELECT id FROM cycles WHERE topic_id = ?)",
        (topic_id,),
    )
    conn.execute("DELETE FROM cycles WHERE topic_id = ?", (topic_id,))
    conn.execute(
        "DELETE FROM fact_sources WHERE fact_id IN (SELECT id FROM facts WHERE topic_id = ?)",
        (topic_id,),
    )
    conn.execute("DELETE FROM facts WHERE topic_id = ?", (topic_id,))
    conn.execute("DELETE FROM sources WHERE topic_id = ?", (topic_id,))
    conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))


def _require_run_token_arg(args: argparse.Namespace) -> str:
    if not args.run_token:
        raise WatchError("--run-token is required", code="missing_run_token")
    return args.run_token


def _require_topic_id_arg(args: argparse.Namespace) -> int:
    if args.topic is None:
        raise WatchError("--topic is required", code="missing_topic")
    return args.topic


def _load_topic(conn: sqlite3.Connection, topic_id: int) -> dict:
    row = conn.execute("SELECT lifecycle, slug FROM topics WHERE id = ?", (topic_id,)).fetchone()
    if row is None:
        raise WatchError(f"unknown topic: {topic_id}", code="unknown_topic")
    return {"lifecycle": row[0], "slug": row[1]}


def _topic_begin(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        if not args.question:
            raise WatchError("--question is required", code="missing_question")
        question = args.question

        # Phase 1 is single-topic: a stuck pending topic must be aborted
        # before a new one can begin (spec section 12.1).
        existing = conn.execute(
            "SELECT id FROM topics WHERE lifecycle IN ('pending', 'active') LIMIT 1"
        ).fetchone()
        if existing is not None:
            raise WatchError(
                "a pending or active topic already exists; abort it first",
                code="topic_exists",
            )

        slug = _resolve_topic_slug(question, args.slug)
        if conn.execute("SELECT id FROM topics WHERE slug = ?", (slug,)).fetchone() is not None:
            raise WatchError(f"slug already in use: {slug}", code="slug_exists")

        timeout = child_timeout_seconds(conn)
        run_id, token, epoch = acquire_lease(conn, "run", timeout + LEASE_MARGIN_SECONDS)

        conn.execute("BEGIN IMMEDIATE")
        try:
            now = now_iso()
            topic_id = conn.execute(
                "INSERT INTO topics (slug, lifecycle, question, summary, created_at)"
                " VALUES (?, 'pending', ?, '', ?)",
                (slug, question, now),
            ).lastrowid
            _makedirs_0700(_topic_dir(workdir, slug))

            cycle_id, lane_id, lane_token = create_cycle(conn, topic_id, run_id, token, None)
            incoming = incoming_dir(workdir, slug, cycle_id, lane_id)
            _makedirs_0700(incoming)

            set_setting(
                conn, "topic_bootstrap", json.dumps({"topic_id": topic_id, "action": "creating"})
            )
        except BaseException:
            conn.execute("ROLLBACK")
            _release_failed_start(conn, token)
            raise
        conn.execute("COMMIT")

        return {
            "topic_id": topic_id,
            "slug": slug,
            "run_id": run_id,
            "run_token": token,
            "epoch": epoch,
            "cycle_id": cycle_id,
            "lane": {"lane_id": lane_id, "lane_token": lane_token, "incoming_dir": incoming},
            "brief": {"question": question, "facts": [], "extract_cap": DISCOVERY_EXTRACT_CAP},
        }
    finally:
        conn.close()


def _topic_activate(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    token = _require_run_token_arg(args)
    topic_id = _require_topic_id_arg(args)
    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_run_token(conn, token)
            topic = _load_topic(conn, topic_id)
            if topic["lifecycle"] != "pending":
                raise WatchError(f"topic {topic_id} is not pending", code="not_pending")
            applied = conn.execute(
                "SELECT COUNT(*) FROM cycles WHERE topic_id = ? AND applied = 1", (topic_id,)
            ).fetchone()[0]
            if applied == 0:
                raise WatchError(f"topic {topic_id} has no applied cycle yet", code="not_applied")
            conn.execute("UPDATE topics SET lifecycle = 'active' WHERE id = ?", (topic_id,))
            conn.execute("DELETE FROM settings WHERE key = 'topic_bootstrap'")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return {"status": "active"}
    finally:
        conn.close()


def _topic_abort(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    token = _require_run_token_arg(args)
    topic_id = _require_topic_id_arg(args)
    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_run_token(conn, token)
            topic = _load_topic(conn, topic_id)
            if topic["lifecycle"] != "pending":
                raise WatchError(f"topic {topic_id} is not pending", code="not_pending")
            _delete_topic_cascade(conn, topic_id)
            conn.execute("DELETE FROM settings WHERE key = 'topic_bootstrap'")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        # The caller runs finalize-run --failed next; abort itself does not
        # touch the lease (shared-context.md cross-task ruling).
        _remove_topic_tree(workdir, topic["slug"])
        return {"status": "aborted"}
    finally:
        conn.close()


def _topic_remove_initiate(args: argparse.Namespace) -> dict:
    if not args.confirmed:
        raise WatchError("removal requires --confirmed", code="confirmation_required")
    topic_id = _require_topic_id_arg(args)
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        _load_topic(conn, topic_id)  # raises unknown_topic if absent

        timeout = child_timeout_seconds(conn)
        run_id, token, epoch = acquire_lease(conn, "run", timeout + LEASE_MARGIN_SECONDS)

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("UPDATE topics SET lifecycle = 'deleting' WHERE id = ?", (topic_id,))
            set_setting(
                conn, "topic_bootstrap", json.dumps({"topic_id": topic_id, "action": "removing"})
            )
        except BaseException:
            conn.execute("ROLLBACK")
            _release_failed_start(conn, token)
            raise
        conn.execute("COMMIT")
        return {"status": "deleting", "run_token": token, "epoch": epoch}
    finally:
        conn.close()


def _topic_remove_commit(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    token = _require_run_token_arg(args)
    topic_id = _require_topic_id_arg(args)
    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_run_token(conn, token)
            topic = _load_topic(conn, topic_id)
            if topic["lifecycle"] != "deleting":
                raise WatchError(f"topic {topic_id} is not pending deletion", code="not_deleting")
            # Task 6 owns cron_registration; until it runs, settings default
            # it to 'none' so this guard is testable today.
            cron_registration = get_setting(conn, "cron_registration", "none")
            if cron_registration != "none":
                raise WatchError(
                    "cron job is still registered; run cron --action=clear first",
                    code="cron_still_registered",
                )
            _delete_topic_cascade(conn, topic_id)
            conn.execute("DELETE FROM settings WHERE key = 'topic_bootstrap'")
            # Unlike abort, the commit is the terminal step: it gives the
            # lease back itself (shared-context.md cross-task ruling).
            _clear_lease(conn, _hash_token(token))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        _remove_topic_tree(workdir, topic["slug"])
        return {"status": "removed"}
    finally:
        conn.close()


def cmd_topic(args: argparse.Namespace) -> dict:
    if args.action == "begin":
        return _topic_begin(args)
    if args.action == "activate":
        return _topic_activate(args)
    if args.action == "abort":
        return _topic_abort(args)
    # action == "remove": two phases distinguished by --commit.
    if args.commit:
        return _topic_remove_commit(args)
    return _topic_remove_initiate(args)

# ============================================================
# Lanes / extracts
# ============================================================
# A discovery lane is the only channel through which a delegated child's bytes
# can become evidence. Sealing is a recoverable state machine
# (open -> sealing -> sealed | discarded) because no transaction covers both
# SQLite and the filesystem: each step is either a committed journal entry
# followed by a filesystem move, or a move followed by a commit that tolerates
# having already happened. Every crash point therefore converges on the next
# reconcile, and none of them needs the child's token back (spec section 4).

MAX_EXTRACT_BYTES = 2 * 1024 * 1024
MAX_URL_CHARS = 2048
LANE_ID_PATTERN = re.compile(r"^[0-9a-f]{2,64}$")
LANE_JOIN_STATUSES = ("joined_success", "unjoined")

# Cycle-artifact retention (spec sections 4 and 10).
CLEANUP_MAX_AGE_DAYS = 7
CLEANUP_MAX_BYTES = 50 * 1024 * 1024

TERMINAL_RUN_STATUSES_SQL = "'finalized', 'failed', 'abandoned'"

# Not every platform defines O_NOFOLLOW; where it is missing the scan still
# refuses symlinks through scandir/fstat, it just cannot do it atomically.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def canonicalize_url(url: str) -> str:
    """Canonical form of a registered source URL: lowercase scheme and host,
    no fragment, no default port. Everything else -- path case, query, and
    any '..' the child put in the path -- is preserved verbatim, because the
    URL is data that is never turned into a filesystem path.
    """
    text = (url or "").strip()
    if not text:
        raise WatchError("--url is required", code="invalid_url")
    if len(text) > MAX_URL_CHARS:
        raise WatchError(f"url is longer than {MAX_URL_CHARS} characters", code="invalid_url")
    try:
        parts = urllib.parse.urlsplit(text)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise WatchError(f"unparseable url: {exc}", code="invalid_url") from None

    if scheme not in ("http", "https"):
        raise WatchError(
            f"only http and https urls can be registered, not {scheme or '(no scheme)'!r}",
            code="invalid_url",
        )
    if not host:
        raise WatchError("url has no host", code="invalid_url")
    if parts.netloc.rpartition("@")[0]:
        # Credentials are refused outright rather than canonicalized. Keeping
        # them would leak a secret into rendered views and the digest, and
        # 'https://evil.com@good.com' would otherwise register as a source
        # distinct from 'https://good.com' while resolving to the same host --
        # a dedup split the child controls.
        raise WatchError("url must not carry credentials or userinfo", code="invalid_url")

    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != (80 if scheme == "http" else 443):
        netloc = f"{netloc}:{port}"
    return urllib.parse.urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def _is_real_dir(path: str) -> bool:
    """True only for a directory that is not itself a symlink."""
    return os.path.isdir(path) and not os.path.islink(path)


_LANE_COLUMNS = ("lane_id", "cycle_id", "seal_state", "join_status", "expected_paths", "slug")


def _load_lane(conn: sqlite3.Connection, lane_id: str):
    """The one row every lane operation works from, joined to its topic slug
    so path helpers have everything they need.
    """
    row = conn.execute(
        "SELECT l.lane_id, l.cycle_id, l.seal_state, l.join_status, l.expected_paths, t.slug"
        " FROM cycle_lanes l JOIN cycles c ON c.id = l.cycle_id JOIN topics t ON t.id = c.topic_id"
        " WHERE l.lane_id = ?",
        (lane_id,),
    ).fetchone()
    if row is None:
        return None
    lane = dict(zip(_LANE_COLUMNS, row))
    if not SLUG_PATTERN.match(lane["slug"]):
        raise WatchError(
            f"topic slug is not a safe path component: {lane['slug']!r}", code="invalid_slug"
        )
    return lane


# ------------------------------------------------------------
# register-extract
# ------------------------------------------------------------

def cmd_register_extract(args: argparse.Namespace) -> dict:
    """Hand the child one fixed, helper-generated path per canonical URL.

    The child never proposes a path and never names a file: it presents its
    lane token and a URL, and gets back a handle plus the only path in this
    lane it is allowed to write. Registering the same URL twice is the same
    registration, so a retrying child does not burn its extract budget.
    """
    workdir = _resolve_workdir(args.workdir)
    if not args.lane_token:
        raise WatchError("--lane-token is required", code="missing_lane_token")
    canonical = canonicalize_url(args.url)

    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            token_hash = _hash_token(args.lane_token)
            row = conn.execute(
                "SELECT lane_id, cycle_id, seal_state FROM cycle_lanes WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                # The token is gone. If it is the hash sealing revoked, say so
                # plainly rather than pretending the token was never valid.
                revoked = conn.execute(
                    "SELECT 1 FROM cycle_lanes WHERE revoked_token_hash = ?", (token_hash,)
                ).fetchone()
                if revoked is not None:
                    raise WatchError(
                        "this lane is sealed and accepts no further extracts", code="lane_sealed"
                    )
                raise WatchError("lane token does not match an open lane", code="stale_token")

            lane_id, cycle_id, seal_state = row
            if seal_state != "open":
                raise WatchError(
                    f"this lane is {seal_state} and accepts no further extracts", code="lane_sealed"
                )
            slug = _load_lane(conn, lane_id)["slug"]

            existing = conn.execute(
                "SELECT handle, filename FROM cycle_extracts"
                " WHERE lane_id = ? AND kind = 'file' AND canonical_url = ? ORDER BY id LIMIT 1",
                (lane_id, canonical),
            ).fetchone()
            if existing is None:
                registered = conn.execute(
                    "SELECT COUNT(*) FROM cycle_extracts"
                    " WHERE lane_id = ? AND kind = 'file' AND state = 'registered'",
                    (lane_id,),
                ).fetchone()[0]
                if registered >= DISCOVERY_EXTRACT_CAP:
                    raise WatchError(
                        f"this lane already registered {DISCOVERY_EXTRACT_CAP} extracts",
                        code="extract_cap",
                    )
                ordinal = registered + 1
                handle, filename = f"x{ordinal}", f"extract-{ordinal}.md"
                conn.execute(
                    "INSERT INTO cycle_extracts (cycle_id, lane_id, kind, handle, canonical_url,"
                    " filename, state, created_at) VALUES (?, ?, 'file', ?, ?, ?, 'registered', ?)",
                    (cycle_id, lane_id, handle, canonical, filename, now_iso()),
                )
            else:
                handle, filename = existing
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        incoming = incoming_dir(workdir, slug, cycle_id, lane_id)
        _reject_symlinked_path(incoming)
        return {"handle": handle, "path": os.path.join(incoming, filename)}
    finally:
        conn.close()


# ------------------------------------------------------------
# Sealing: quarantine journal
# ------------------------------------------------------------

def _artifact_reason(entry: os.DirEntry) -> str:
    if entry.is_symlink():
        return "symlink"
    if entry.is_dir(follow_symlinks=False):
        return "directory"
    if entry.is_file(follow_symlinks=False):
        return "unregistered_file"
    return "unexpected_artifact"


def _entry_size(entry: os.DirEntry):
    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
        return None
    return entry.stat(follow_symlinks=False).st_size


def _quarantine_source_path(workdir: str, lane: dict, filename: str) -> str:
    """Where a journaled artifact is moved FROM.

    A bare name is an entry inside the lane's sealed directory. The two
    directory-level cases journal '<incoming|sealed>/<lane-id>' instead, which
    is read relative to the cycle directory.
    """
    root = cycle_dir(workdir, lane["slug"], lane["cycle_id"])
    if "/" in filename:
        return os.path.join(root, filename)
    return os.path.join(sealed_dir(workdir, lane["slug"], lane["cycle_id"], lane["lane_id"]), filename)


def _finish_quarantine_move(workdir: str, lane: dict, filename: str, quarantine_name: str) -> None:
    """Carry out (or replay) one journaled move.

    Does nothing when the source is already gone (the move ran) or when the
    journaled destination is occupied (the move ran, and something else has
    since taken the source path). Quarantined bytes are never overwritten.
    """
    source = _quarantine_source_path(workdir, lane, filename)
    if not os.path.lexists(source):
        return
    destination_dir = quarantine_dir(workdir, lane["slug"], lane["cycle_id"])
    _reject_symlinked_path(destination_dir)
    _makedirs_0700(destination_dir)
    destination = os.path.join(destination_dir, quarantine_name)
    if os.path.lexists(destination):
        return
    os.rename(source, destination)


def _quarantine_artifact(
    conn: sqlite3.Connection,
    lane: dict,
    workdir: str,
    *,
    filename: str,
    reason: str,
    size_bytes=None,
    row_id=None,
    state: str = "quarantined",
) -> None:
    """Detach one artifact's bytes, journal first.

    The row naming the helper-generated destination is committed BEFORE the
    rename, so a crash in between leaves a replayable intent rather than an
    orphaned file. `row_id` updates an existing registered row in place (an
    invalid or unjoined extract); otherwise a fresh row records an artifact
    nobody registered, keeping the child-controlled name as metadata only.
    """
    quarantine_name = "q-" + secrets.token_hex(8)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if row_id is None:
            conn.execute(
                "INSERT INTO cycle_extracts (cycle_id, lane_id, kind, handle, filename,"
                " quarantine_name, state, reason, size_bytes, created_at)"
                " VALUES (?, ?, 'file', NULL, ?, ?, ?, ?, ?, ?)",
                (
                    lane["cycle_id"], lane["lane_id"], filename, quarantine_name,
                    state, reason, size_bytes, now_iso(),
                ),
            )
        else:
            conn.execute(
                "UPDATE cycle_extracts SET state = ?, reason = ?, size_bytes = ?,"
                " quarantine_name = ? WHERE id = ?",
                (state, reason, size_bytes, quarantine_name, row_id),
            )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")

    _fault("quarantine_mid")
    _finish_quarantine_move(workdir, lane, filename, quarantine_name)


def _complete_pending_quarantines(conn: sqlite3.Connection, lane: dict, workdir: str) -> None:
    """Replay every move whose journal row is committed but whose bytes are
    still at the source -- the crash window at 'quarantine_mid'.
    """
    rows = conn.execute(
        "SELECT filename, quarantine_name FROM cycle_extracts"
        " WHERE lane_id = ? AND quarantine_name IS NOT NULL ORDER BY id",
        (lane["lane_id"],),
    ).fetchall()
    for filename, quarantine_name in rows:
        if filename is not None:
            # A move that reports it cannot finish is one that already ran: its
            # destination is occupied, so what sits at the source path now is
            # something else -- the renamed lane directory, or bytes the writer
            # recreated under a name already detached. Both are the reconcile's
            # own business below, and replaying the journal onto them would
            # quarantine the very directory the seal exists to keep.
            _finish_quarantine_move(workdir, lane, filename, quarantine_name)


# ------------------------------------------------------------
# Sealing: state machine
# ------------------------------------------------------------

def _reauthorize(conn: sqlite3.Connection, run_token) -> None:
    """Re-check a caller's run token part-way through a multi-step seal.

    Sealing spans several transactions with filesystem work in between, so the
    authorization that opened it can go stale while it runs: the lease can
    expire, or a takeover can fence this epoch out. Callers that HAVE a token
    (ingest-extracts) are re-checked at each step, inside the transaction they
    are about to write. Token-free recovery (start-run / finalize-run resuming
    a crashed seal) passes None and is authorized by its own command instead --
    that path exists precisely because no child token survives the crash.
    """
    if run_token is not None:
        require_run_token(conn, run_token)


def _begin_sealing(conn: sqlite3.Connection, run_token: str, lane_id: str, join_status: str) -> bool:
    """Transaction A: open -> sealing.

    Freezes the registered filenames as the lane's expected paths -- from here
    on they are the ONLY filename authority -- records the reported join
    status, and revokes the child token. Returns False when another call
    already made the transition.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        require_run_token(conn, run_token)
        row = conn.execute(
            "SELECT seal_state FROM cycle_lanes WHERE lane_id = ?", (lane_id,)
        ).fetchone()
        if row is None or row[0] != "open":
            conn.execute("ROLLBACK")
            return False
        expected = [
            name
            for (name,) in conn.execute(
                "SELECT filename FROM cycle_extracts WHERE lane_id = ? AND kind = 'file'"
                " AND state = 'registered' AND filename IS NOT NULL ORDER BY id",
                (lane_id,),
            ).fetchall()
        ]
        conn.execute(
            "UPDATE cycle_lanes SET seal_state = 'sealing', join_status = ?, expected_paths = ?,"
            " revoked_token_hash = token_hash, token_hash = NULL WHERE lane_id = ?",
            (join_status, json.dumps(expected), lane_id),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return True


def _pending_extracts(conn: sqlite3.Connection, lane_id: str, expected: list) -> dict:
    """Registered filename -> row id for the extracts still awaiting a verdict.

    Rows that already reached a terminal state (a replayed quarantine, say)
    are left alone, so a resumed reconcile never overwrites a decision an
    earlier pass committed.
    """
    rows = conn.execute(
        "SELECT id, filename FROM cycle_extracts WHERE lane_id = ? AND kind = 'file'"
        " AND state = 'registered' AND filename IS NOT NULL ORDER BY id",
        (lane_id,),
    ).fetchall()
    return {name: row_id for row_id, name in rows if name in expected}


def _read_extract(path: str):
    """Read one registered extract without following symlinks.

    Returns (data, reason, size_bytes); data is None for every rejected file
    and reason names the rejection. Validity is exactly: a regular file, not
    empty, at most MAX_EXTRACT_BYTES, and UTF-8 decodable (spec section 4).
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None, "unreadable", None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None, "not_a_regular_file", None
        if info.st_size == 0:
            return None, "empty", 0
        if info.st_size > MAX_EXTRACT_BYTES:
            return None, "oversize", info.st_size
        chunks = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)

    data = b"".join(chunks)
    if len(data) > MAX_EXTRACT_BYTES:
        return None, "oversize", len(data)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not_utf8", len(data)
    return data, None, len(data)


def _remove_snapshotted_source(path: str) -> None:
    """Drop one source file now that its snapshot is durable. A path that
    turned into a symlink between validation and here is left behind rather
    than followed; leftover bytes are inert, a followed symlink would not be.
    """
    try:
        if os.path.islink(path) or not os.path.exists(path):
            return
        os.remove(path)
    except OSError:
        pass


def _seal_joined(
    conn: sqlite3.Connection, lane: dict, workdir: str, sealed: str, expected: list, run_token=None
) -> None:
    """Scan a joined lane rather than trusting its registrations.

    A regular non-symlink file whose exact name is expected is validated and
    snapshotted; any other artifact is detached to quarantine; a registered
    name with no file is recorded missing. The snapshots and the
    sealing -> sealed transition commit together, and only then do the mutable
    source files go away.
    """
    pending = _pending_extracts(conn, lane["lane_id"], expected)
    snapshots = []
    present = set()

    if _is_real_dir(sealed):
        with os.scandir(sealed) as entries:
            listing = sorted(entries, key=lambda entry: entry.name)
        for entry in listing:
            name = entry.name
            if name in pending and entry.is_file(follow_symlinks=False):
                present.add(name)
                data, reason, size = _read_extract(entry.path)
                if data is None:
                    # Recorded, then detached: invalid bytes are never
                    # evidence, and leaving them in the lane directory would
                    # put them beyond every deletion path the spec defines.
                    _quarantine_artifact(
                        conn, lane, workdir, filename=name, reason=reason,
                        size_bytes=size, row_id=pending[name], state="invalid",
                    )
                else:
                    snapshots.append((pending[name], entry.path, data, size))
                continue
            _quarantine_artifact(
                conn, lane, workdir, filename=name,
                reason=_artifact_reason(entry), size_bytes=_entry_size(entry),
            )

    now = now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _reauthorize(conn, run_token)
        for row_id, _, data, size in snapshots:
            conn.execute(
                "UPDATE cycle_extracts SET state = 'snapshotted', reason = NULL, size_bytes = ?,"
                " content_hash = ?, snapshot_z = ? WHERE id = ? AND state = 'registered'",
                (size, hashlib.sha256(data).hexdigest(), zlib.compress(data), row_id),
            )
        for name, row_id in pending.items():
            if name not in present:
                conn.execute(
                    "UPDATE cycle_extracts SET state = 'missing', reason = 'file_absent'"
                    " WHERE id = ? AND state = 'registered'",
                    (row_id,),
                )
        conn.execute(
            "UPDATE cycle_lanes SET seal_state = 'sealed', sealed_at = ?"
            " WHERE lane_id = ? AND seal_state = 'sealing'",
            (now, lane["lane_id"]),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")

    for _, path, _, _ in snapshots:
        _remove_snapshotted_source(path)


def _seal_unjoined(
    conn: sqlite3.Connection, lane: dict, sealed: str, expected: list, run_token=None
) -> None:
    """An unjoined lane yields no evidence at all.

    Nothing is read and nothing is snapshotted: every registered extract
    becomes quarantine metadata, anything else the child left behind is
    recorded the same way, and the detached directory keeps the bytes until
    retention cleanup reclaims them (spec section 4).
    """
    pending = _pending_extracts(conn, lane["lane_id"], expected)
    present, strays = {}, []
    if _is_real_dir(sealed):
        with os.scandir(sealed) as entries:
            listing = sorted(entries, key=lambda entry: entry.name)
        for entry in listing:
            if entry.name in pending:
                present[entry.name] = _entry_size(entry)
            else:
                strays.append((entry.name, _artifact_reason(entry), _entry_size(entry)))

    now = now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _reauthorize(conn, run_token)
        for name, row_id in pending.items():
            if name in present:
                conn.execute(
                    "UPDATE cycle_extracts SET state = 'quarantined', reason = 'lane_unjoined',"
                    " size_bytes = ? WHERE id = ? AND state = 'registered'",
                    (present[name], row_id),
                )
            else:
                conn.execute(
                    "UPDATE cycle_extracts SET state = 'missing', reason = 'file_absent'"
                    " WHERE id = ? AND state = 'registered'",
                    (row_id,),
                )
        for name, reason, size in strays:
            conn.execute(
                "INSERT INTO cycle_extracts (cycle_id, lane_id, kind, handle, filename, state,"
                " reason, size_bytes, created_at)"
                " VALUES (?, ?, 'file', NULL, ?, 'quarantined', ?, ?, ?)",
                (lane["cycle_id"], lane["lane_id"], name, reason, size, now),
            )
        conn.execute(
            "UPDATE cycle_lanes SET seal_state = 'discarded', sealed_at = ?"
            " WHERE lane_id = ? AND seal_state = 'sealing'",
            (now, lane["lane_id"]),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# rename() races another pass that is reconciling the same lane: the source
# vanished under us, or the destination appeared. Both mean the other pass got
# there first, so the answer is to re-read the filesystem, never to fail.
_RENAME_RACE_ERRNOS = frozenset({errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR})


def _reconcile_directories(
    conn: sqlite3.Connection, lane: dict, workdir: str, incoming: str, sealed: str
) -> None:
    """Move the lane directory to its sealed location (spec section 4).

    Source only renames, destination only continues, both quarantines the
    unexpected source, neither leaves the expected files to be recorded
    missing. Every branch re-reads the filesystem immediately before acting on
    it: a probe taken a few microseconds earlier can already be stale if
    another pass is reconciling the same lane, and acting on the stale read
    would either fail the command or invent a quarantined artifact that forces
    a clean cycle to 'partial'.
    """
    lane_id = lane["lane_id"]
    for _ in range(3):
        if not _is_real_dir(incoming):
            return                                    # nothing to move
        if _is_real_dir(sealed):
            if not _is_real_dir(incoming):
                return                                # the race resolved itself
            _quarantine_artifact(
                conn, lane, workdir, filename=f"incoming/{lane_id}", reason="unexpected_source_dir"
            )
            return
        _makedirs_0700(os.path.dirname(sealed))
        try:
            os.rename(incoming, sealed)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno not in _RENAME_RACE_ERRNOS:
                raise
            continue
        _fault("seal_after_rename")
        return


def reconcile_lane(conn: sqlite3.Connection, workdir: str, lane, run_token=None) -> bool:
    """Drive one sealing lane to a terminal state, idempotently.

    Safe to call any number of times and from anywhere -- ingest-extracts, or
    token-bearing start-run / finalize-run recovery -- because it reads the
    lane's own recorded join status and expected paths rather than anything a
    caller supplies, and never needs the revoked child token.

    The directory reconcile follows spec section 4 exactly: source only means
    rename, destination only means continue, both means quarantine the
    unexpected source, neither means every expected file is recorded missing.
    """
    if lane is None or lane["seal_state"] != "sealing":
        return False

    # Nothing on the filesystem moves before the caller is re-authorized: a
    # fenced or expired run must not still be renaming and quarantining a lane
    # a newer run may already own.
    _reauthorize(conn, run_token)

    slug, cycle_id, lane_id = lane["slug"], lane["cycle_id"], lane["lane_id"]
    incoming = incoming_dir(workdir, slug, cycle_id, lane_id)
    sealed = sealed_dir(workdir, slug, cycle_id, lane_id)
    _reject_symlinked_path(os.path.dirname(incoming))
    _reject_symlinked_path(os.path.dirname(sealed))
    expected = json.loads(lane["expected_paths"] or "[]")

    _complete_pending_quarantines(conn, lane, workdir)

    # Neither lane directory may be a symlink or a plain file: scanning
    # through one would snapshot bytes the child picked from anywhere on disk.
    for path, label in ((incoming, "incoming"), (sealed, "sealed")):
        if os.path.lexists(path) and not _is_real_dir(path):
            _quarantine_artifact(
                conn, lane, workdir, filename=f"{label}/{lane_id}", reason="unexpected_artifact"
            )

    _reconcile_directories(conn, lane, workdir, incoming, sealed)

    # Snapshotting is the privileged branch, so it takes the positive test:
    # anything other than an explicitly reported success is treated as an
    # unjoined lane and yields no evidence.
    if lane["join_status"] == "joined_success":
        _seal_joined(conn, lane, workdir, sealed, expected, run_token)
    else:
        _seal_unjoined(conn, lane, sealed, expected, run_token)
    return True


def _sealing_lane_ids(conn: sqlite3.Connection, cycle_id=None) -> list:
    if cycle_id is None:
        rows = conn.execute(
            "SELECT lane_id FROM cycle_lanes WHERE seal_state = 'sealing' ORDER BY rowid"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT lane_id FROM cycle_lanes WHERE cycle_id = ? AND seal_state = 'sealing'"
            " ORDER BY rowid",
            (cycle_id,),
        ).fetchall()
    return [lane_id for (lane_id,) in rows]


def resume_sealing_lanes(conn: sqlite3.Connection, workdir: str, cycle_id=None, run_token=None) -> int:
    """Reconcile every lane a crash left in 'sealing'.

    Runs outside any transaction (reconcile_lane manages its own). `run_token`
    is optional because the whole point of the recovery path is that no child
    token survives a crash; ingest-extracts passes its run token so a fenced
    run stops mid-seal, and this is where the seal MUST fail loudly rather than
    report a lane it did not actually finish.
    """
    return sum(
        1
        for lane_id in _sealing_lane_ids(conn, cycle_id)
        if reconcile_lane(conn, workdir, _load_lane(conn, lane_id), run_token)
    )


# Errors housekeeping absorbs. WatchFault is deliberately NOT here: it is the
# test harness's crash simulator, and swallowing it would hide the very crashes
# the recovery path exists to survive.
_HOUSEKEEPING_ERRORS = (OSError, WatchError, sqlite3.Error)


def _housekeeping(conn: sqlite3.Connection, workdir: str) -> list:
    """Resume crashed seals, then reclaim expired artifacts -- best effort.

    Both are maintenance the current command performs on the workdir's behalf,
    not work the caller asked for, so neither may fail it: a permission error
    while deleting a week-old quarantined file must not cost start-run its
    lease or finalize-run its digest reply. Failures are collected per lane and
    per artifact and reported as `housekeeping_errors` in the command's JSON.

    Order is fixed by spec section 4: resume sealing before cleanup, never the
    reverse, so a lane that just reached a terminal state is eligible in the
    same pass.
    """
    errors = []
    for lane_id in _sealing_lane_ids(conn):
        try:
            reconcile_lane(conn, workdir, _load_lane(conn, lane_id))
        except _HOUSEKEEPING_ERRORS as exc:
            errors.append(f"resume lane {lane_id}: {exc}")
    try:
        errors.extend(cleanup(conn, workdir)["errors"])
    except _HOUSEKEEPING_ERRORS as exc:
        errors.append(f"cleanup: {exc}")
    return errors


# ------------------------------------------------------------
# ingest-extracts
# ------------------------------------------------------------

def _parse_lane_status(values) -> dict:
    requested = {}
    for raw in values or []:
        lane_id, separator, join_status = raw.partition("=")
        if not separator or not LANE_ID_PATTERN.match(lane_id) or join_status not in LANE_JOIN_STATUSES:
            raise WatchError(
                f"--lane-status must be <lane-id>=joined_success|unjoined, got {raw!r}",
                code="invalid_lane_status",
            )
        if lane_id in requested:
            raise WatchError(
                f"--lane-status given twice for lane {lane_id}", code="invalid_lane_status"
            )
        requested[lane_id] = join_status
    if not requested:
        raise WatchError("--lane-status is required", code="invalid_lane_status")
    return requested


def _ingest_report(conn: sqlite3.Connection, cycle_id: int) -> dict:
    """The whole cycle's state, so a repeated call reports the same thing.
    Snapshot bytes never leave the database.
    """
    lanes = {
        lane_id: seal_state
        for lane_id, seal_state in conn.execute(
            "SELECT lane_id, seal_state FROM cycle_lanes WHERE cycle_id = ? ORDER BY rowid",
            (cycle_id,),
        ).fetchall()
    }
    extracts = [
        {
            "handle": handle,
            "state": state,
            "reason": reason,
            "size_bytes": size_bytes,
            "content_hash": content_hash,
        }
        for handle, state, reason, size_bytes, content_hash in conn.execute(
            "SELECT handle, state, reason, size_bytes, content_hash FROM cycle_extracts"
            " WHERE cycle_id = ? AND kind = 'file' ORDER BY id",
            (cycle_id,),
        ).fetchall()
    ]
    quarantined = conn.execute(
        "SELECT COUNT(*) FROM cycle_extracts WHERE cycle_id = ? AND state = 'quarantined'",
        (cycle_id,),
    ).fetchone()[0]
    return {"lanes": lanes, "extracts": extracts, "quarantined": quarantined}


def cmd_ingest_extracts(args: argparse.Namespace) -> dict:
    """Seal the cycle's lanes against Hermes's per-lane completion status.

    Idempotent by construction: it first resumes anything a crash left
    mid-seal, then transitions only lanes that are still open, so re-running
    the exact same command after any failure converges instead of duplicating.
    """
    workdir = _resolve_workdir(args.workdir)
    requested = _parse_lane_status(args.lane_status)
    conn = open_db(workdir)
    try:
        token = args.run_token
        conn.execute("BEGIN IMMEDIATE")
        try:
            renew_lease(conn, token)
            owned = conn.execute(
                "SELECT id FROM cycles WHERE id = ? AND run_token_hash = ?",
                (args.cycle, _hash_token(token)),
            ).fetchone()
            if owned is None:
                raise WatchError(
                    f"cycle {args.cycle} does not belong to this run", code="unknown_cycle"
                )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        resume_sealing_lanes(conn, workdir, args.cycle, token)

        for lane_id, join_status in requested.items():
            lane = _load_lane(conn, lane_id)
            if lane is None or lane["cycle_id"] != args.cycle:
                raise WatchError(
                    f"unknown lane for cycle {args.cycle}: {lane_id}", code="unknown_lane"
                )
            if lane["seal_state"] != "open":
                # Already terminal, or just resumed above: the recorded
                # disposition wins over a repeated request.
                continue
            _begin_sealing(conn, token, lane_id, join_status)
            _fault("seal_after_db_sealing")
            reconcile_lane(conn, workdir, _load_lane(conn, lane_id), token)

        return _ingest_report(conn, args.cycle)
    finally:
        conn.close()


# ------------------------------------------------------------
# Cycle-artifact cleanup
# ------------------------------------------------------------

def _path_bytes(path: str) -> int:
    """On-disk size of one retained unit; a directory counts recursively and
    symlinks count as themselves (they are never followed).
    """
    if not os.path.lexists(path):
        return 0
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        return info.st_size
    total = 0
    for current, directories, files in os.walk(path):
        for name in directories + files:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                pass
    return total


def _cleanup_units(conn: sqlite3.Connection, workdir: str) -> list:
    """Every retained byte unit of a terminal cycle, oldest first.

    Two kinds: an artifact detached under quarantine/, and the whole sealed
    directory of a discarded lane. Lanes still open or sealing are excluded
    here and therefore can never be touched. Read-only.
    """
    units = []
    for row_id, quarantine_name, slug, cycle_id, retained_at in conn.execute(
        "SELECT e.id, e.quarantine_name, t.slug, c.id, COALESCE(l.sealed_at, e.created_at)"
        " FROM cycle_extracts e"
        " JOIN cycle_lanes l ON l.lane_id = e.lane_id"
        " JOIN cycles c ON c.id = e.cycle_id"
        " JOIN topics t ON t.id = c.topic_id"
        " WHERE e.quarantine_name IS NOT NULL"
        f"   AND c.run_status IN ({TERMINAL_RUN_STATUSES_SQL})"
        "   AND l.seal_state IN ('sealed', 'discarded')"
    ).fetchall():
        if not SLUG_PATTERN.match(slug):
            continue
        path = os.path.join(quarantine_dir(workdir, slug, cycle_id), quarantine_name)
        units.append({"row_id": row_id, "path": path, "at": retained_at})

    for lane_id, sealed_at, slug, cycle_id in conn.execute(
        "SELECT l.lane_id, l.sealed_at, t.slug, c.id FROM cycle_lanes l"
        " JOIN cycles c ON c.id = l.cycle_id JOIN topics t ON t.id = c.topic_id"
        " WHERE l.seal_state = 'discarded'"
        f"   AND c.run_status IN ({TERMINAL_RUN_STATUSES_SQL})"
    ).fetchall():
        if not SLUG_PATTERN.match(slug):
            continue
        units.append(
            {
                "row_id": None,
                "path": sealed_dir(workdir, slug, cycle_id, lane_id),
                "at": sealed_at,
            }
        )

    # A joined lane's directory is empty by construction once its snapshots are
    # committed and their sources deleted. Anything still in there is a
    # leftover from a crash in that window: already snapshotted, never
    # readmissible, and otherwise reclaimable by no path at all.
    for lane_id, sealed_at, slug, cycle_id in conn.execute(
        "SELECT l.lane_id, l.sealed_at, t.slug, c.id FROM cycle_lanes l"
        " JOIN cycles c ON c.id = l.cycle_id JOIN topics t ON t.id = c.topic_id"
        " WHERE l.seal_state = 'sealed'"
        f"   AND c.run_status IN ({TERMINAL_RUN_STATUSES_SQL})"
    ).fetchall():
        if not SLUG_PATTERN.match(slug):
            continue
        directory = sealed_dir(workdir, slug, cycle_id, lane_id)
        if not _is_real_dir(directory):
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                units.append({"row_id": None, "path": entry.path, "at": sealed_at})

    units = [unit for unit in units if os.path.lexists(unit["path"])]
    for unit in units:
        unit["bytes"] = _path_bytes(unit["path"])
    units.sort(key=lambda unit: (unit["at"] or "", unit["path"]))
    return units


def _cleanup_plan(units: list, now: str):
    """Split units into (delete, keep): anything past the age bound or bigger
    on its own than the whole cap goes immediately, then the oldest survivors
    are evicted until the workdir total fits under the cap.
    """
    expiry = parse_iso(now) - timedelta(days=CLEANUP_MAX_AGE_DAYS)
    delete, keep = [], []
    for unit in units:
        expired = unit["at"] is not None and parse_iso(unit["at"]) < expiry
        if expired or unit["bytes"] > CLEANUP_MAX_BYTES:
            delete.append(unit)
        else:
            keep.append(unit)

    total = sum(unit["bytes"] for unit in keep)
    while total > CLEANUP_MAX_BYTES and keep:
        oldest = keep.pop(0)
        delete.append(oldest)
        total -= oldest["bytes"]
    return delete, keep


def _delete_unit(workdir: str, unit: dict) -> bool:
    """Remove one unit's bytes. Helper-generated paths only: a path that
    resolves outside the workdir root is refused rather than deleted.
    """
    path = unit["path"]
    if not os.path.lexists(path):
        return False
    # For a quarantined symlink the link itself is the unit, so the containment
    # check looks at where it LIVES, never at what it points to.
    reference = os.path.dirname(path) if os.path.islink(path) else path
    if os.path.commonpath([os.path.realpath(reference), workdir]) != workdir:
        raise WatchError(f"refusing to remove path outside workdir: {path}", code="unsafe_path")
    if os.path.islink(path) or not os.path.isdir(path):
        os.remove(path)
    else:
        shutil.rmtree(path)
    return True


def cleanup(conn: sqlite3.Connection, workdir: str) -> dict:
    """Cycle-artifact retention for terminal cycles (spec section 4).

    Quarantined artifacts and discarded-lane directories are kept at most
    seven days and 50 MiB per workdir, evicted oldest first, with a single
    over-cap artifact recorded and dropped immediately. Lanes still open or
    sealing are never touched, and every cycle_extracts row outlives the bytes
    it describes so the audit trail survives the deletion.
    """
    units = _cleanup_units(conn, workdir)
    delete, keep = _cleanup_plan(units, now_iso())
    reclaimed, deleted, errors = 0, 0, []
    for unit in delete:
        # Per unit, so one unreadable artifact cannot cost the workdir the rest
        # of its retention pass -- or cost the command cleanup is riding on.
        try:
            if unit["row_id"] is not None:
                conn.execute(
                    "UPDATE cycle_extracts SET size_bytes = ? WHERE id = ? AND size_bytes IS NULL",
                    (unit["bytes"], unit["row_id"]),
                )
            if _delete_unit(workdir, unit):
                reclaimed += unit["bytes"]
            deleted += 1
        except (OSError, WatchError, sqlite3.Error) as exc:
            errors.append(f"cleanup {unit['path']}: {exc}")
    return {
        "deleted": deleted,
        "bytes_reclaimed": reclaimed,
        "retained_bytes": sum(unit["bytes"] for unit in keep),
        "errors": errors,
    }


def pending_cleanup(conn: sqlite3.Connection, workdir: str) -> dict:
    """What cleanup() would reclaim right now, without reclaiming any of it."""
    units = _cleanup_units(conn, workdir)
    delete, _ = _cleanup_plan(units, now_iso())
    return {
        "artifacts": len(units),
        "bytes": sum(unit["bytes"] for unit in units),
        "reclaimable_artifacts": len(delete),
        "reclaimable_bytes": sum(unit["bytes"] for unit in delete),
    }


# ============================================================
# Candidate / apply (added by a later task)
# ============================================================

# ============================================================
# Render (added by a later task)
# ============================================================

# ============================================================
# Cron / preflight / status
# ============================================================

CRON_WATCHDOG_ENV_VAR = "HERMES_CRON_TIMEOUT"
DEFAULT_CRON_WATCHDOG_SECONDS = 600


def check_cron_watchdog(timeout_s: int):
    """Return None when Hermes's cron inactivity watchdog can cover a child
    timeout of T seconds, or a user-visible warning string when it cannot.

    Hermes v0.19.1 semantics: HERMES_CRON_TIMEOUT missing or non-integer means
    600 seconds, 0 means unlimited. Watch requires H == 0 or H >= T (spec
    section 7). This is rechecked at runtime, not just at setup, because an
    interactive shell and the gateway service may inherit different
    environments.
    """
    raw = os.environ.get(CRON_WATCHDOG_ENV_VAR)
    try:
        watchdog = int(raw)
    except (TypeError, ValueError):
        watchdog = DEFAULT_CRON_WATCHDOG_SECONDS
    if watchdog == 0 or watchdog >= timeout_s:
        return None
    return (
        f"Hermes cron inactivity watchdog is {watchdog}s, shorter than the {timeout_s}s "
        f"delegation child timeout, so a delegated child would be killed mid-run. "
        f"Set {CRON_WATCHDOG_ENV_VAR}=0 or at least {timeout_s} for the service that runs "
        f"the cron job, or lower the child timeout. No research ran and no state changed."
    )


def cmd_status(args: argparse.Namespace) -> dict:
    """Read-only view of what the workdir is holding.

    Phase 1 fills this in across two tasks: the cleanup half is here, and it
    only ever REPORTS what retention would reclaim -- performing it is
    reserved for the token-bearing commands (spec section 4). Topics, lease,
    cron registration, and the last outcome pair arrive with the cron task.
    """
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        return {"pending_cleanup": pending_cleanup(conn, workdir)}
    finally:
        conn.close()


# ============================================================
# CLI dispatch
# ============================================================

class _UsageError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D102 - argparse override
        raise _UsageError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="watch_state.py", add_help=True)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init")
    p_init.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_init.add_argument("--child-timeout", type=int, default=None)

    p_start_run = subparsers.add_parser("start-run")
    p_start_run.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_start_run.add_argument("--scheduler-execution-id", default=None)
    p_start_run.add_argument("--adopt-token", default=None)
    p_start_run.add_argument("--child-timeout", type=int, default=None)

    p_finalize_run = subparsers.add_parser("finalize-run")
    p_finalize_run.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_finalize_run.add_argument("--run-token", required=True)
    p_finalize_run.add_argument("--failed", action="store_true")
    # Task 6 replaces this flag's caller with the real delivery-preflight
    # command; the conservative default keeps [SILENT] out of reach until then.
    p_finalize_run.add_argument("--preflight", choices=("ok", "failed", "unknown"), default="unknown")

    p_topic = subparsers.add_parser("topic")
    p_topic.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_topic.add_argument("--action", required=True, choices=("begin", "activate", "abort", "remove"))
    p_topic.add_argument("--question", default=None)
    p_topic.add_argument("--slug", default=None)
    p_topic.add_argument("--run-token", default=None)
    p_topic.add_argument("--topic", type=int, default=None)
    p_topic.add_argument("--confirmed", action="store_true")
    p_topic.add_argument("--commit", action="store_true")

    p_register = subparsers.add_parser("register-extract")
    p_register.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_register.add_argument("--lane-token", default=None)
    p_register.add_argument("--url", default=None)

    p_ingest = subparsers.add_parser("ingest-extracts")
    p_ingest.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_ingest.add_argument("--run-token", required=True)
    p_ingest.add_argument("--cycle", type=int, required=True)
    p_ingest.add_argument("--lane-status", action="append", default=None)

    p_status = subparsers.add_parser("status")
    p_status.add_argument("--workdir", default=DEFAULT_WORKDIR)

    # Later tasks add subparsers here: cron, delivery-preflight,
    # candidate-context, apply-cycle. Unknown commands stay a usage error.

    return parser


_COMMANDS = {
    "init": cmd_init,
    "start-run": cmd_start_run,
    "finalize-run": cmd_finalize_run,
    "topic": cmd_topic,
    "register-extract": cmd_register_extract,
    "ingest-extracts": cmd_ingest_extracts,
    "status": cmd_status,
}


def main(argv: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(json.dumps({"error": str(exc), "code": "usage"}))
        return 2

    handler = _COMMANDS.get(args.command)
    if handler is None:
        print(json.dumps({"error": f"unknown command: {args.command}", "code": "usage"}))
        return 2

    try:
        result = handler(args)
    except WatchFault as exc:
        print(json.dumps({"error": str(exc), "code": "fault"}))
        return 1
    except WatchError as exc:
        print(json.dumps({"error": exc.message, "code": exc.code}))
        return exc.exit_code

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
