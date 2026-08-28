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
import subprocess
import sys
import traceback
import unicodedata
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

# Env var a test process sets to '1' to make finalize-run honor its
# --preflight override. See _preflight_for_finalize().
_PREFLIGHT_OVERRIDE_ENV = "WATCH_STATE_TEST_PREFLIGHT"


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

    `leases.kind` is deliberately not checked: a token is authorized by being
    THE current lease's token, and the maintenance lease cron --action=begin
    takes is a full run lease for the resume it exists to finish. Kind is
    recorded for `status` to report, not as a second capability bit.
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


def _expected_filenames(conn: sqlite3.Connection, lane_id: str) -> list:
    """The registered filenames a lane seals with.

    From the moment a lane leaves 'open' these are its ONLY filename
    authority, so both entries into sealing -- ingest-extracts and the
    crash-recovery path below -- freeze the same list.
    """
    return [
        name
        for (name,) in conn.execute(
            "SELECT filename FROM cycle_extracts WHERE lane_id = ? AND kind = 'file'"
            " AND state = 'registered' AND filename IS NOT NULL ORDER BY id",
            (lane_id,),
        ).fetchall()
    ]


def _abandon_open_lanes(conn: sqlite3.Connection, cycle_id: int) -> None:
    """Move every still-open lane of an abandoned cycle into 'sealing'/unjoined.

    A run killed before ingest-extracts leaves its lane 'open' with a live
    child token. Spec section 4 owes that lane the unjoined guarantees anyway:
    a late register-extract must fail, no byte may become evidence, and the
    directory must be reclaimable by lifecycle cleanup. Nobody will ever call
    ingest-extracts for it, so the abandonment does the open -> sealing half
    itself -- same transition ingest-extracts makes, same frozen expected
    paths, same revoked token. reconcile_lane() finishes it 'discarded' from
    the recovery pass in _housekeeping(), and cleanup() then reclaims it.
    """
    for (lane_id,) in conn.execute(
        "SELECT lane_id FROM cycle_lanes WHERE cycle_id = ? AND seal_state = 'open' ORDER BY rowid",
        (cycle_id,),
    ).fetchall():
        conn.execute(
            "UPDATE cycle_lanes SET seal_state = 'sealing', join_status = 'unjoined',"
            " expected_paths = ?, revoked_token_hash = token_hash, token_hash = NULL"
            " WHERE lane_id = ?",
            (json.dumps(_expected_filenames(conn, lane_id)), lane_id),
        )


def resume_pending(conn: sqlite3.Connection) -> int:
    """Mark cycles left 'running' by a fenced-out epoch as 'abandoned'.

    Runs inside the caller's transaction. A crashed run never learns its own
    outcome, so the next run records the abandonment rather than inventing a
    delivery result (spec section 5.3). Each abandoned cycle's open lanes are
    sealed unjoined here; the filesystem half of that recovery is
    resume_sealing_lanes(), which runs outside any transaction.
    """
    epoch = int(get_setting(conn, "fencing_epoch", "0"))
    stale = conn.execute(
        "SELECT id FROM cycles WHERE run_status = 'running' AND lease_epoch < ?",
        (epoch,),
    ).fetchall()
    for (cycle_id,) in stale:
        _abandon_open_lanes(conn, cycle_id)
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
                    return _skipped_overlap(conn)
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


# Emitted by finalize-run when a lane of the finalized cycle was sealed
# unjoined (spec section 5.2). Its trigger is join_status='unjoined', which is
# every result that is not an explicit per-task success -- a background handle,
# but equally a timed-out, errored, or interrupted child -- so the line names
# them all rather than only the `status=dispatched` case. It lives in the
# digest body rather than in the agent's prose so the immutable digest_hash
# covers it and the response stays the file verbatim.
COMPATIBILITY_WARNING_UNJOINED = (
    "Compatibility warning: the delegation batch did not return a joined "
    "result (background handle, timeout, or interruption); this pass sealed "
    "its lane unjoined, recorded no evidence, and will retry the topic on the "
    "next pass."
)


def _unjoined_lane(conn: sqlite3.Connection, cycle_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM cycle_lanes WHERE cycle_id = ? AND join_status = 'unjoined' LIMIT 1",
        (cycle_id,),
    ).fetchone() is not None


def _write_digest(
    conn: sqlite3.Connection,
    workdir: str,
    run_id: str,
    cycle_id: int,
    timestamp: str,
    warning=None,
):
    """Render runs/<run-id>/digest.md from this cycle's committed findings.

    Returns (absolute path, sha256 of the file bytes, body). The body is what
    the agent returns verbatim as its response in report mode.

    Two warnings can precede the findings block, each at most once. The
    compatibility warning describes THIS pass's unjoined lane; the delivery
    warning describes the PREVIOUS pass's delivery and therefore comes first,
    even when this cycle is otherwise quiet (spec sections 5.2 and 5.3).

    The file is written through the same atomic temp+rename writer as the
    rendered views: a short write would otherwise leave a truncated digest
    whose stored digest_hash no longer describes it, and the digest is
    immutable.
    """
    rows = conn.execute(
        "SELECT display_label, summary_line, citations FROM cycle_findings"
        f" WHERE cycle_id = ? AND belief_effect IN ({REPORTABLE_EFFECTS_SQL}) ORDER BY id",
        (cycle_id,),
    ).fetchall()
    topic_id = conn.execute("SELECT topic_id FROM cycles WHERE id = ?", (cycle_id,)).fetchone()[0]
    numbers = _citation_numbers(conn, topic_id)
    if rows:
        body = "\n".join(
            _finding_line(label, line, citations, numbers) for label, line, citations in rows
        )
    else:
        body = "No reportable findings."
    if _unjoined_lane(conn, cycle_id):
        body = f"{COMPATIBILITY_WARNING_UNJOINED}\n\n{body}"
    if warning:
        body = f"{warning}\n\n{body}"
    content = f"# Watch digest {run_id}\n\nGenerated {timestamp}\n\n{body}\n"

    path = os.path.join(workdir, "runs", run_id, "digest.md")
    _write_view(path, content)
    return path, hashlib.sha256(content.encode("utf-8")).hexdigest(), body


def cmd_finalize_run(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        # Outside the write transaction on purpose: the preflight subprocesses
        # the Hermes CLI, and holding SQLite's write lock across that wait
        # would block every other command for the CLI's timeout.
        verdict, warning = _preflight_for_finalize(conn, args.preflight)

        conn.execute("BEGIN IMMEDIATE")
        try:
            token_hash = _hash_token(args.run_token)
            # Looked up by token hash rather than through the lease, so a
            # repeat call still resolves its own run after the lease is gone.
            row = conn.execute(
                "SELECT id, run_id, run_status, health, research_outcome, applied FROM cycles"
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
                topic_id = None
                failure_text = (
                    f"Watch run {run_id} failed before finalization; no digest was written."
                )
                # A failed run writes no digest, but the PRIOR run's delivery
                # is a separate fact and still has to be said: spec section 6
                # puts any delivery-preflight warning in the response.
                result = {
                    "status": "failed",
                    "digest_path": None,
                    "delivery": verdict,
                    "response_mode": "report",
                    "response_text": f"{warning}\n\n{failure_text}" if warning else failure_text,
                }
            else:
                if row is None:
                    raise WatchError("this run has no cycle to finalize", code="no_cycle")
                cycle_id, run_id, _, health, research_outcome, applied = row
                if not applied:
                    # A digest is assembled from an ADJUDICATED cycle (spec
                    # section 5.3). Finalizing before apply-cycle wrote a "No
                    # reportable findings." digest over snapshots nobody had
                    # judged, left health NULL, and closed the only door back:
                    # the lease went with it, so apply-cycle could never run.
                    # Refusing keeps the lease, so the retry is apply then
                    # finalize -- or --failed, if the pass really has nothing.
                    raise WatchError(
                        f"cycle {cycle_id} has not been applied; run apply-cycle first,"
                        " or finalize with --failed",
                        code="cycle_not_applied",
                    )
                topic_id = conn.execute(
                    "SELECT topic_id FROM cycles WHERE id = ?", (cycle_id,)
                ).fetchone()[0]
                digest_path, digest_hash, body = _write_digest(
                    conn, workdir, run_id, cycle_id, now, warning
                )
                conn.execute(
                    "UPDATE cycles SET run_status = 'finalized', finished_at = ?,"
                    " digest_path = ?, digest_hash = ? WHERE id = ?",
                    (now, digest_path, digest_hash, cycle_id),
                )
                # [SILENT] is earned, not assumed: it needs a healthy quiet
                # cycle AND a delivery preflight that came back ok (section 6).
                silent = verdict == "ok" and health == "complete" and research_outcome == "quiet"
                result = {
                    "status": "finalized",
                    "digest_path": digest_path,
                    "delivery": verdict,
                    "response_mode": "silent" if silent else "report",
                    "response_text": "" if silent else body,
                }

            # What `status` reports later: the verdict of the last preflight,
            # never a fresh probe of its own.
            set_setting(conn, "last_delivery_verdict", verdict)
            if warning:
                set_setting(conn, "last_delivery_warning", warning)
            else:
                conn.execute("DELETE FROM settings WHERE key = 'last_delivery_warning'")

            _clear_lease(conn, token_hash)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        # An apply-cycle that could not finish rendering left `render: stale`;
        # the nominal apply -> finalize flow heals it here, so the digest and
        # the views a reader follows out of it describe the same revision.
        # Derived files only, and best effort: the digest is already committed.
        if topic_id is not None:
            try:
                ensure_views_fresh(conn, workdir, topic_id, cycle_id)
            except WatchFault:
                raise
            except _HOUSEKEEPING_ERRORS:
                pass                       # derived files; the digest is committed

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
        expected = _expected_filenames(conn, lane_id)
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


# Errors housekeeping absorbs: ANY exception the maintenance work can raise.
# The list used to be a tuple of the expected three, which left a corrupt
# timestamp (ValueError out of parse_iso) or a stray TypeError free to kill the
# command housekeeping was riding on -- after its commit, in finalize-run's
# case. Best effort has to mean best effort. WatchFault is deliberately NOT
# absorbed: it is the test harness's crash simulator, and swallowing it would
# hide the very crashes the recovery path exists to survive.
_HOUSEKEEPING_ERRORS = Exception


def _housekeeping_error(label: str, exc: Exception) -> str:
    """One collected best-effort failure, typed so the reader can tell a denied
    unlink from a corrupt row without a traceback.
    """
    return f"{label}: {type(exc).__name__}: {exc}"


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
        except WatchFault:
            raise
        except _HOUSEKEEPING_ERRORS as exc:
            errors.append(_housekeeping_error(f"resume lane {lane_id}", exc))
    try:
        errors.extend(cleanup(conn, workdir)["errors"])
    except WatchFault:
        raise
    except _HOUSEKEEPING_ERRORS as exc:
        errors.append(_housekeeping_error("cleanup", exc))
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
    # kind = 'file' only: apply-cycle records uncitable CANDIDATES as
    # quarantined rows too, and they are reported separately (trace.json's
    # quarantined_candidates). Counting both would inflate this number on any
    # report rendered after apply.
    quarantined = conn.execute(
        "SELECT COUNT(*) FROM cycle_extracts"
        " WHERE cycle_id = ? AND kind = 'file' AND state = 'quarantined'",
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
        except WatchFault:
            raise
        except _HOUSEKEEPING_ERRORS as exc:
            errors.append(_housekeeping_error(f"cleanup {unit['path']}", exc))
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
# Candidate / apply
# ============================================================

# Candidate matching bounds (spec section 10). The per-call caps bound one
# adjudication; the aggregate bounds the whole topic and, once crossed, forces
# partial + inconclusive rather than letting a starved pass look quiet.
CANDIDATE_CONTEXT_MAX_FACTS = 20
CANDIDATE_CONTEXT_TOKENS = 2500
TOPIC_CONTEXT_TOKEN_BUDGET = 12000

MAX_CANDIDATES = 12
MAX_EVIDENCE_QUOTE_CHARS = 500
MAX_DECISIONS_BYTES = 256 * 1024
MAX_CANDIDATE_ID_CHARS = 64
MAX_HANDLE_CHARS = 32
MAX_TITLE_CHARS = 512
DECISIONS_FILENAME = "decisions.json"

SOURCE_EVENTS = ("new_source", "new_item", "content_change", "no_source_change")
# Phase 1 applies these four; the rest need the evidence lifecycle that ships
# with Phase 2, so a decisions.json carrying one is refused outright.
PHASE1_BELIEF_EFFECTS = ("new_fact", "confirmation", "irrelevant", "inconclusive")
DEFERRED_BELIEF_EFFECTS = ("correction", "conflict", "supersession")
DECISIONS_HEALTH = ("complete", "partial", "failed")

DECISIONS_KEYS = frozenset(
    ("schema", "run_id", "topic_id", "cycle_id", "summary", "health", "candidates")
)
CANDIDATE_KEYS = frozenset(
    (
        "candidate_id", "handle", "source_event", "belief_effect", "url", "title",
        "evidence_quote", "fact", "existing_fact_id", "summary_line",
    )
)
FACT_KEYS = frozenset(
    (
        "proposition", "text", "scope", "observed_at", "published_at",
        "effective_from", "effective_to",
    )
)
FACT_TEMPORAL_KEYS = ("observed_at", "published_at", "effective_from", "effective_to")

# Display labels are derived from the two axes, never guessed by the child
# (spec section 3.1). Phase 1 only reaches the new_fact row of that table.
# no_source_change + new_fact has no label in the spec, and 'discovered' would
# claim a source event that did not happen, so it renders as 'noted'.
DISPLAY_LABELS = {
    ("new_source", "new_fact"): "discovered",
    ("new_item", "new_fact"): "published",
    ("content_change", "new_fact"): "modified",
    ("no_source_change", "new_fact"): "noted",
}

_HEALTH_RANK = {"complete": 0, "partial": 1, "failed": 2}

# Citations are the helper's to render, never the child's to type: the child
# has no way to know a source's topic-local citation number, and a hand-typed
# [n] would drift from sources.md the moment numbering changed. apply-cycle
# refuses the whole file on sight of one and renders the marks itself from
# cycle_findings.citations.
_SUMMARY_CITATION = re.compile(r"\[\d+\]")

_WORD = re.compile(r"\w+", re.UNICODE)


def _worst_health(left: str, right: str) -> str:
    """Health only ever degrades: the decisions.json value is a floor, and what
    the lanes actually did can push it down but never up.
    """
    return left if _HEALTH_RANK[left] >= _HEALTH_RANK[right] else right


def _citation_numbers(conn: sqlite3.Connection, topic_id: int) -> dict:
    """source id -> the topic-local citation number sources.md prints."""
    return {
        source_id: number
        for source_id, number in conn.execute(
            "SELECT id, citation_number FROM sources WHERE topic_id = ?", (topic_id,)
        ).fetchall()
    }


def _finding_line(label: str, summary_line: str, citations: str, numbers: dict) -> str:
    """One digest/delta line, with its citation marks appended by the helper.

    cycle_findings.citations holds source ids; the marks are their citation
    numbers, so a line reads '- [discovered] X costs 10 [1][3]' and every [n]
    resolves against sources.md.
    """
    marks = "".join(
        f"[{numbers[source_id]}]"
        for source_id in json.loads(citations)
        if source_id in numbers
    )
    return f"- [{label}] {summary_line}{' ' + marks if marks else ''}"


def _tokens(text: str) -> set:
    """Normalize case and Unicode whitespace, then tokenize (spec section 3.2).

    NFKC folds compatibility forms and non-breaking spaces into their ordinary
    equivalents, so 'PRIX X' and 'prix x' produce the same tokens.
    """
    return set(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def _require_cycle(conn: sqlite3.Connection, cycle_id: int, run_token: str) -> dict:
    """Resolve a cycle that belongs to THIS run, inside the caller's transaction.

    Ownership is proved by the token hash stored at cycle creation, exactly
    like ingest-extracts: a valid lease for a different run is not authority
    over this cycle.
    """
    columns = ("id", "topic_id", "run_id", "applied", "health", "research_outcome", "budget_flags")
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM cycles WHERE id = ? AND run_token_hash = ?",
        (cycle_id, _hash_token(run_token)),
    ).fetchone()
    if row is None:
        raise WatchError(f"cycle {cycle_id} does not belong to this run", code="unknown_cycle")
    return dict(zip(columns, row))


# ------------------------------------------------------------
# candidate-context
# ------------------------------------------------------------

def rank_facts(conn: sqlite3.Connection, topic_id: int, text: str):
    """Deterministic token-overlap ranking over EVERY fact of the topic, active
    and historical alike (spec section 3.2).

    Score is the size of the token intersection between the candidate and the
    fact's proposition + text + scope; ties order by ascending fact id. A fact
    sharing no token is not a match, so it never spends the caller's context
    budget. Returns (facts, tokens_spent, truncated).
    """
    wanted = _tokens(text)
    scored = []
    for row in conn.execute(
        "SELECT id, proposition, text, scope, status, effective_from, effective_to"
        " FROM facts WHERE topic_id = ? ORDER BY id",
        (topic_id,),
    ).fetchall():
        score = len(wanted & _tokens(f"{row[1]} {row[2]} {row[3]}"))
        if score:
            scored.append((-score, row[0], row))
    scored.sort(key=lambda item: (item[0], item[1]))

    facts, spent, truncated = [], 0, False
    for _, _, row in scored:
        entry = {
            "id": row[0], "proposition": row[1], "text": row[2], "scope": row[3],
            "status": row[4], "effective_from": row[5], "effective_to": row[6],
        }
        # ensure_ascii=False: the reply is UTF-8 JSON, so \uXXXX escapes would
        # charge an accented fact about three times its real cost and starve
        # non-English topics of context (spec section 10).
        cost = estimate_tokens(json.dumps(entry, sort_keys=True, ensure_ascii=False))
        if len(facts) >= CANDIDATE_CONTEXT_MAX_FACTS or spent + cost > CANDIDATE_CONTEXT_TOKENS:
            truncated = True
            break
        facts.append(entry)
        spent += cost
    return facts, spent, truncated


def cmd_candidate_context(args: argparse.Namespace) -> dict:
    """Bounded historical context for one candidate, before it is classified.

    The parent calls this for every admissible candidate, so the aggregate is
    metered on the cycle: once a topic has spent its 12,000 tokens the reply
    says so and the flag persists, which forces partial + inconclusive at apply
    (spec section 10).
    """
    workdir = _resolve_workdir(args.workdir)
    text = sys.stdin.read() if args.stdin else (args.text or "")
    if not text.strip():
        raise WatchError("--text or --stdin must carry the candidate text", code="missing_text")

    conn = open_db(workdir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            renew_lease(conn, args.run_token)
            cycle = _require_cycle(conn, args.cycle, args.run_token)
            facts, spent, truncated = rank_facts(conn, cycle["topic_id"], text)

            flags = json.loads(cycle["budget_flags"])
            used = int(flags.get("context_tokens_used", 0)) + spent
            flags["context_tokens_used"] = used
            if used >= TOPIC_CONTEXT_TOKEN_BUDGET:
                flags["context_over_budget"] = True
            conn.execute(
                "UPDATE cycles SET budget_flags = ? WHERE id = ?",
                (json.dumps(flags), cycle["id"]),
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        return {
            "facts": facts,
            "truncated": truncated,
            "over_budget": bool(flags.get("context_over_budget")),
        }
    finally:
        conn.close()


# ------------------------------------------------------------
# apply-cycle: reading and validating decisions.json
# ------------------------------------------------------------

def _read_decisions(workdir: str, slug: str, cycle_id: int) -> dict:
    """Read the ONE helper-known decisions path for this cycle.

    The helper exposes no `stage <file>` and accepts no caller-supplied
    destination (spec section 5.2), so the path is derived here and the file is
    opened without following symlinks.
    """
    path = os.path.join(cycle_dir(workdir, slug, cycle_id), DECISIONS_FILENAME)
    try:
        descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        raise WatchError(
            f"no readable {DECISIONS_FILENAME} for cycle {cycle_id}", code="no_decisions"
        )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise WatchError(f"{DECISIONS_FILENAME} is not a regular file", code="no_decisions")
        if info.st_size > MAX_DECISIONS_BYTES:
            raise WatchError(
                f"{DECISIONS_FILENAME} is {info.st_size} bytes, over the"
                f" {MAX_DECISIONS_BYTES} byte limit",
                code="decisions_too_large",
            )
        chunks = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)

    raw = b"".join(chunks)
    if len(raw) > MAX_DECISIONS_BYTES:
        raise WatchError(
            f"{DECISIONS_FILENAME} grew past the {MAX_DECISIONS_BYTES} byte limit",
            code="decisions_too_large",
        )
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise WatchError(f"{DECISIONS_FILENAME} is not valid UTF-8 JSON", code="invalid_json")
    if not isinstance(doc, dict):
        raise WatchError(f"{DECISIONS_FILENAME} must be a JSON object", code="invalid_json")
    return doc


def _require_text(value, field: str, code: str = "invalid_candidate", limit=None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WatchError(f"{field} must be a non-empty string", code=code)
    if limit is not None and len(value) > limit:
        raise WatchError(f"{field} is longer than {limit} characters", code=code)
    return value


def _validate_timestamp(value, field: str):
    if value is None:
        return None
    if not isinstance(value, str):
        raise WatchError(
            f"{field} must be an ISO-8601 UTC string or null", code="invalid_timestamp"
        )
    try:
        parse_iso(value)
    except ValueError:
        raise WatchError(
            f"{field} must look like 2026-08-27T10:00:00Z, got {value!r}", code="invalid_timestamp"
        )
    return value


def _validate_fact(fact: dict) -> dict:
    unknown = sorted(set(fact) - FACT_KEYS)
    if unknown:
        raise WatchError(f"fact has unknown fields: {unknown}", code="unknown_field")

    validated = {
        "proposition": _require_text(fact.get("proposition"), "fact.proposition", "fact_required"),
        "text": _require_text(fact.get("text"), "fact.text", "fact_required"),
        "scope": fact.get("scope") or "",
    }
    if not isinstance(validated["scope"], str):
        raise WatchError("fact.scope must be a string", code="invalid_candidate")
    for key in FACT_TEMPORAL_KEYS:
        validated[key] = _validate_timestamp(fact.get(key), f"fact.{key}")

    start, end = validated["effective_from"], validated["effective_to"]
    if start and end and parse_iso(start) > parse_iso(end):
        raise WatchError(
            f"fact.effective_from {start} is after fact.effective_to {end}", code="invalid_period"
        )
    return validated


def _validate_candidate(conn: sqlite3.Connection, topic_id: int, entry, seen: set) -> dict:
    if not isinstance(entry, dict):
        raise WatchError("each candidate must be a JSON object", code="invalid_candidate")
    unknown = sorted(set(entry) - CANDIDATE_KEYS)
    if unknown:
        raise WatchError(f"candidate has unknown fields: {unknown}", code="unknown_field")

    candidate_id = _require_text(
        entry.get("candidate_id"), "candidate_id", limit=MAX_CANDIDATE_ID_CHARS
    )
    if candidate_id in seen:
        raise WatchError(f"duplicate candidate_id: {candidate_id}", code="invalid_candidate")
    seen.add(candidate_id)

    source_event = entry.get("source_event")
    if source_event not in SOURCE_EVENTS:
        raise WatchError(
            f"source_event must be one of {list(SOURCE_EVENTS)}, got {source_event!r}",
            code="invalid_source_event",
        )

    effect = entry.get("belief_effect")
    if effect in DEFERRED_BELIEF_EFFECTS:
        raise WatchError(
            f"belief_effect {effect!r} is not applied in Phase 1; classify the candidate"
            " inconclusive and rewrite decisions.json",
            code="phase1_effect",
        )
    if effect not in PHASE1_BELIEF_EFFECTS:
        raise WatchError(
            f"belief_effect must be one of {list(PHASE1_BELIEF_EFFECTS)}, got {effect!r}",
            code="invalid_belief_effect",
        )

    quote = entry.get("evidence_quote") or ""
    if not isinstance(quote, str):
        raise WatchError("evidence_quote must be a string", code="invalid_candidate")
    if len(quote) > MAX_EVIDENCE_QUOTE_CHARS:
        raise WatchError(
            f"evidence_quote is {len(quote)} characters, over the"
            f" {MAX_EVIDENCE_QUOTE_CHARS} character limit",
            code="quote_too_long",
        )

    handle = entry.get("handle")
    if handle is not None:
        handle = _require_text(handle, "handle", limit=MAX_HANDLE_CHARS)
    url = entry.get("url")
    if url is not None and (not isinstance(url, str) or len(url) > MAX_URL_CHARS):
        raise WatchError("url must be a string no longer than the URL limit", code="invalid_url")
    title = entry.get("title") or ""
    if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
        raise WatchError(
            f"title must be a string no longer than {MAX_TITLE_CHARS} characters",
            code="invalid_candidate",
        )

    fact = entry.get("fact")
    existing_fact_id = entry.get("existing_fact_id")
    if effect == "new_fact":
        if not isinstance(fact, dict):
            raise WatchError("belief_effect new_fact requires a fact object", code="fact_required")
        fact = _validate_fact(fact)
        if existing_fact_id is not None:
            raise WatchError(
                "existing_fact_id belongs to a confirmation, not a new_fact",
                code="unexpected_existing_fact",
            )
    else:
        if fact is not None:
            raise WatchError(
                f"belief_effect {effect} must not carry a fact object", code="unexpected_fact"
            )
        if effect == "confirmation":
            if not isinstance(existing_fact_id, int) or isinstance(existing_fact_id, bool):
                raise WatchError(
                    "belief_effect confirmation requires existing_fact_id",
                    code="existing_fact_required",
                )
            known = conn.execute(
                "SELECT 1 FROM facts WHERE id = ? AND topic_id = ? AND status = 'active'",
                (existing_fact_id, topic_id),
            ).fetchone()
            if known is None:
                raise WatchError(
                    f"existing_fact_id {existing_fact_id} is not an active fact of this topic",
                    code="unknown_fact",
                )
        elif existing_fact_id is not None:
            raise WatchError(
                f"belief_effect {effect} must not carry existing_fact_id",
                code="unexpected_existing_fact",
            )

    summary_line = _require_text(entry.get("summary_line"), "summary_line")
    if _SUMMARY_CITATION.search(summary_line):
        raise WatchError(
            f"summary_line of candidate {candidate_id} contains a [n] citation mark;"
            " write the line without citations, the helper renders them from the"
            " sources it committed",
            code="summary_line_has_citation",
        )

    return {
        "candidate_id": candidate_id,
        "handle": handle,
        "source_event": source_event,
        "belief_effect": effect,
        "url": url,
        "title": title,
        "evidence_quote": quote,
        "fact": fact,
        "existing_fact_id": existing_fact_id,
        "summary_line": summary_line,
    }


def _validate_decisions(conn: sqlite3.Connection, doc: dict, cycle: dict, topic_id: int) -> dict:
    """Refuse the WHOLE file on any structural problem, before anything is
    written: a half-applied decisions.json is exactly what section 5.2's single
    transaction exists to prevent.
    """
    unknown = sorted(set(doc) - DECISIONS_KEYS)
    if unknown:
        raise WatchError(
            f"{DECISIONS_FILENAME} has unknown fields: {unknown}", code="unknown_field"
        )
    if doc.get("schema") != 1:
        raise WatchError(
            f"{DECISIONS_FILENAME} schema must be 1, got {doc.get('schema')!r}",
            code="schema_mismatch",
        )
    if (doc.get("run_id"), doc.get("topic_id"), doc.get("cycle_id")) != (
        cycle["run_id"],
        topic_id,
        cycle["id"],
    ):
        raise WatchError(
            f"{DECISIONS_FILENAME} does not identify run {cycle['run_id']},"
            f" topic {topic_id}, cycle {cycle['id']}",
            code="id_mismatch",
        )

    health = doc.get("health")
    if health not in DECISIONS_HEALTH:
        raise WatchError(
            f"health must be one of {list(DECISIONS_HEALTH)}, got {health!r}",
            code="invalid_health",
        )

    summary = doc.get("summary", "")
    if not isinstance(summary, str):
        raise WatchError("summary must be a string", code="invalid_summary")
    if estimate_tokens(summary) > BRIEF_SUMMARY_TOKENS:
        raise WatchError(
            f"summary is about {estimate_tokens(summary)} tokens, over the"
            f" {BRIEF_SUMMARY_TOKENS} token limit",
            code="summary_too_long",
        )

    candidates = doc.get("candidates", [])
    if not isinstance(candidates, list):
        raise WatchError("candidates must be a JSON list", code="invalid_candidate")
    if len(candidates) > MAX_CANDIDATES:
        raise WatchError(
            f"{len(candidates)} candidates, over the {MAX_CANDIDATES} per topic limit",
            code="too_many_candidates",
        )

    seen = set()
    return {
        "summary": summary,
        "health": health,
        "candidates": [_validate_candidate(conn, topic_id, entry, seen) for entry in candidates],
    }


# ------------------------------------------------------------
# apply-cycle: the single transaction
# ------------------------------------------------------------

def _require_terminal_lanes(conn: sqlite3.Connection, cycle_id: int) -> None:
    """apply-cycle accepts only terminal lane states (spec section 4): a lane
    still open or mid-seal means ingestion has not finished deciding what is
    admissible, so no snapshot may be trusted yet.
    """
    unsealed = conn.execute(
        "SELECT lane_id, seal_state FROM cycle_lanes"
        " WHERE cycle_id = ? AND seal_state NOT IN ('sealed', 'discarded') ORDER BY rowid",
        (cycle_id,),
    ).fetchall()
    if unsealed:
        raise WatchError(
            f"lane {unsealed[0][0]} is {unsealed[0][1]}; run ingest-extracts first",
            code="lanes_not_sealed",
        )


def _cycle_lane_id(conn: sqlite3.Connection, cycle_id: int) -> str:
    row = conn.execute(
        "SELECT lane_id FROM cycle_lanes WHERE cycle_id = ? ORDER BY rowid LIMIT 1", (cycle_id,)
    ).fetchone()
    if row is None:
        raise WatchError(f"cycle {cycle_id} has no lane", code="no_lane")
    return row[0]


def _cited_extract(conn: sqlite3.Connection, cycle_id: int, handle):
    """Resolve a candidate's handle to admissible evidence.

    Returns (extract, None) for a snapshotted extract of THIS cycle, or
    (None, reason) for every other outcome. A bad handle is not a validation
    error -- it is quarantine metadata (spec section 4), so that forgetting
    register-extract stays visible and retryable instead of silently
    discarding the evidence.
    """
    if handle is None:
        return None, "no_handle"
    columns = ("id", "lane_id", "canonical_url", "content_hash", "snapshot_z", "state")
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM cycle_extracts"
        " WHERE cycle_id = ? AND kind = 'file' AND handle = ? ORDER BY id LIMIT 1",
        (cycle_id, handle),
    ).fetchone()
    if row is None:
        return None, "unknown_handle"
    extract = dict(zip(columns, row))
    if extract["state"] != "snapshotted":
        return None, f"extract_{extract['state']}"
    return extract, None


def _quarantine_candidate(
    conn: sqlite3.Connection, cycle_id: int, lane_id: str, entry: dict, reason: str, now: str
) -> None:
    """Keep an uncitable candidate as bounded metadata: its id, the URL it
    claimed, and why it was rejected. No bytes, no source, no fact. The
    child-controlled candidate id lands in `filename`, the column that already
    holds child-chosen names as metadata only.
    """
    conn.execute(
        "INSERT INTO cycle_extracts (cycle_id, lane_id, kind, handle, canonical_url, filename,"
        " state, reason, created_at) VALUES (?, ?, 'candidate', ?, ?, ?, 'quarantined', ?, ?)",
        (cycle_id, lane_id, entry["handle"], entry["url"], entry["candidate_id"], reason, now),
    )


def _upsert_source(conn: sqlite3.Connection, topic_id: int, extract: dict, entry: dict, now: str):
    """Find or create the topic-local source row for a cited extract.

    Deduplication is by the canonicalized URL the HELPER recorded at
    registration, never the URL the child restated. A source keeps the baseline
    of its first valid snapshot forever: a later cycle refreshes the success
    timestamps and nothing else (spec section 4).
    """
    url = extract["canonical_url"]
    row = conn.execute(
        "SELECT id, citation_number FROM sources WHERE topic_id = ? AND canonical_url = ?",
        (topic_id, url),
    ).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE sources SET last_attempt_at = ?, last_success_at = ? WHERE id = ?",
            (now, now, row[0]),
        )
        return row[0], row[1]

    citation_number = conn.execute(
        "SELECT COALESCE(MAX(citation_number), 0) + 1 FROM sources WHERE topic_id = ?", (topic_id,)
    ).fetchone()[0]
    source_id = conn.execute(
        "INSERT INTO sources (topic_id, citation_number, canonical_url, title, first_fetch_at,"
        " last_attempt_at, last_success_at, baseline_hash, baseline_text_z, current_version_hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            topic_id, citation_number, url, entry["title"], now, now, now,
            extract["content_hash"], extract["snapshot_z"], extract["content_hash"],
        ),
    ).lastrowid
    return source_id, citation_number


def _commit_new_fact(
    conn: sqlite3.Connection, cycle_id: int, topic_id: int, entry: dict, extract: dict, now: str
) -> list:
    """One new fact, its source, its immutable evidence relation, and the
    digest row that makes it reportable.

    Returns the citation numbers the finding will render, so apply-cycle can
    tell the parent which [n] its candidate earned.
    """
    source_id, citation_number = _upsert_source(conn, topic_id, extract, entry, now)
    fact = entry["fact"]
    fact_id = conn.execute(
        "INSERT INTO facts (topic_id, proposition, text, scope, status, observed_at, published_at,"
        " effective_from, effective_to, version, created_at)"
        " VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, 1, ?)",
        (
            topic_id, fact["proposition"], fact["text"], fact["scope"], fact["observed_at"],
            fact["published_at"], fact["effective_from"], fact["effective_to"], now,
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO fact_sources (fact_id, source_id, source_version_hash, evidence_quote)"
        " VALUES (?, ?, ?, ?)",
        (fact_id, source_id, extract["content_hash"], entry["evidence_quote"]),
    )
    conn.execute(
        "INSERT INTO cycle_findings (cycle_id, source_event, belief_effect, display_label,"
        " fact_id, citations, summary_line) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            cycle_id, entry["source_event"], entry["belief_effect"],
            DISPLAY_LABELS[(entry["source_event"], entry["belief_effect"])],
            fact_id, json.dumps([source_id]), entry["summary_line"],
        ),
    )
    return [citation_number]


def _cycle_outcome(
    conn: sqlite3.Connection, cycle: dict, reported: str, quarantined: int,
    inconclusive: bool, findings: int,
):
    """Execution health and research outcome are separate fields (section 6).

    Health is the worst of what the agent reported and what the lanes actually
    did. The outcome reports findings first, then everything that stops a pass
    from being honestly quiet: 'quiet' means complete execution with nothing to
    report, so a degraded pass with no findings is inconclusive, never silent.
    """
    cycle_id = cycle["id"]
    lanes = conn.execute(
        "SELECT seal_state, join_status FROM cycle_lanes WHERE cycle_id = ?", (cycle_id,)
    ).fetchall()
    joined = any(state == "sealed" and status == "joined_success" for state, status in lanes)
    discarded = any(state == "discarded" for state, _ in lanes)
    admissible = conn.execute(
        "SELECT COUNT(*) FROM cycle_extracts WHERE cycle_id = ? AND kind = 'file'"
        " AND state = 'snapshotted'",
        (cycle_id,),
    ).fetchone()[0]
    degraded = conn.execute(
        "SELECT COUNT(*) FROM cycle_extracts WHERE cycle_id = ? AND kind = 'file'"
        " AND state IN ('missing', 'invalid', 'quarantined')",
        (cycle_id,),
    ).fetchone()[0]
    over_budget = bool(json.loads(cycle["budget_flags"]).get("context_over_budget"))

    health = reported
    if discarded or degraded or quarantined or over_budget:
        health = _worst_health(health, "partial")
    # 'failed' is "no lane produced valid evidence AND execution errored or
    # timed out" (spec section 6) -- both halves, not just the first. The
    # second half is a degraded extract: a child was asked for a file and what
    # came back was missing, invalid, or inadmissible. That covers a joined
    # lane whose extracts are all invalid (section 6's own example) as well as
    # a lane declared unjoined over files a child had already produced.
    # A lane discarded with nothing registered at all is neither, because no
    # child ever ran -- exactly what a `status=dispatched` cron reply leaves
    # behind, which spec section 5.2 records partial + inconclusive so the
    # topic is retried rather than reported as a research failure.
    if not admissible and degraded:
        health = _worst_health(health, "failed")

    if findings:
        outcome = "findings"
    elif inconclusive or quarantined or over_budget or health != "complete":
        outcome = "inconclusive"
    else:
        outcome = "quiet"
    return health, outcome


def _commit_cycle(conn: sqlite3.Connection, cycle: dict, topic_id: int, plan: dict) -> dict:
    """Apply every candidate, the new Summary, and the outcome pair -- all
    inside the caller's single transaction (spec section 5.2 step 6).
    """
    now = now_iso()
    lane_id = _cycle_lane_id(conn, cycle["id"])
    findings = quarantined = 0
    inconclusive = False
    citations = {}

    for entry in plan["candidates"]:
        extract, reason = _cited_extract(conn, cycle["id"], entry["handle"])
        if extract is None:
            _quarantine_candidate(conn, cycle["id"], lane_id, entry, reason, now)
            quarantined += 1
            continue

        effect = entry["belief_effect"]
        if effect == "new_fact":
            citations[entry["candidate_id"]] = _commit_new_fact(
                conn, cycle["id"], topic_id, entry, extract, now
            )
            findings += 1
        elif effect == "confirmation":
            # A confirmation supports an existing scoped fact without changing
            # it: last_confirmed is the only column it may touch (section 3.1).
            conn.execute(
                "UPDATE facts SET last_confirmed = ? WHERE id = ?",
                (now, entry["existing_fact_id"]),
            )
        elif effect == "inconclusive":
            inconclusive = True
        # 'irrelevant' does not change the watched dossier at all.

    health, outcome = _cycle_outcome(
        conn, cycle, plan["health"], quarantined, inconclusive, findings
    )
    flags = json.loads(cycle["budget_flags"])
    if quarantined:
        flags["quarantined_candidates"] = quarantined

    conn.execute(
        "UPDATE topics SET summary = ?, summary_revision = summary_revision + 1 WHERE id = ?",
        (plan["summary"], topic_id),
    )
    conn.execute(
        "UPDATE cycles SET applied = 1, health = ?, research_outcome = ?, budget_flags = ?"
        " WHERE id = ? AND applied = 0",
        (health, outcome, json.dumps(flags), cycle["id"]),
    )
    return {
        "status": "applied", "findings": findings, "health": health,
        "research_outcome": outcome, "citations": citations,
    }


def _applied_report(conn: sqlite3.Connection, cycle_id: int, status: str) -> dict:
    """What a cycle already committed, read back rather than recomputed."""
    health, outcome = conn.execute(
        "SELECT health, research_outcome FROM cycles WHERE id = ?", (cycle_id,)
    ).fetchone()
    findings = conn.execute(
        "SELECT COUNT(*) FROM cycle_findings WHERE cycle_id = ?", (cycle_id,)
    ).fetchone()[0]
    return {"status": status, "findings": findings, "health": health, "research_outcome": outcome}


def _noop_apply(conn: sqlite3.Connection, workdir: str, cycle: dict) -> dict:
    """An applied cycle is terminal: report the stored counters, mutate no
    canonical state, and only catch up rendering the first apply may have owed.
    """
    result = _applied_report(conn, cycle["id"], "noop")
    result["render"] = ensure_views_fresh(conn, workdir, cycle["topic_id"], cycle["id"])["render"]
    return result


def cmd_apply_cycle(args: argparse.Namespace) -> dict:
    """Commit one research cycle: all of it, or none of it.

    The idempotency key is (run_id, topic_id, cycle_id), carried by the cycle
    row itself -- which only this run's token can resolve. A re-invocation
    after a successful apply neither re-reads nor re-validates decisions.json.
    """
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        token = args.run_token
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_run_token(conn, token)
            cycle = _require_cycle(conn, args.cycle, token)
            topic = _load_topic(conn, cycle["topic_id"])
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        if cycle["applied"]:
            return _noop_apply(conn, workdir, cycle)

        _require_terminal_lanes(conn, cycle["id"])
        doc = _read_decisions(workdir, topic["slug"], cycle["id"])
        plan = _validate_decisions(conn, doc, cycle, cycle["topic_id"])

        conn.execute("BEGIN IMMEDIATE")
        try:
            renew_lease(conn, token)
            # Re-read under the write lock: authorization, the applied flag and
            # the metered context budget must come from the same snapshot as
            # the writes they guard.
            current = _require_cycle(conn, args.cycle, token)
            if current["applied"]:
                conn.execute("ROLLBACK")
                return _noop_apply(conn, workdir, current)
            result = _commit_cycle(conn, current, current["topic_id"], plan)
            _fault("apply_mid")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

        # Rendering sits outside the transaction on purpose: canonical state is
        # committed, and a render failure only leaves the views stale for the
        # next command to regenerate (spec section 5.2 step 7).
        try:
            render_topic(conn, workdir, cycle["topic_id"], cycle["id"])
            result["render"] = "ok"
        except (OSError, sqlite3.Error, WatchError):
            result["render"] = "stale"
        return result
    finally:
        conn.close()


# ============================================================
# Render
# ============================================================
# Rendered views are derived, never canonical (spec section 2). Each carries
# the database revision it was built from, so a stale file is detectable
# without reading the whole database back.

DOSSIER_MAX_FACTS = 200
HISTORY_MAX_FACTS = 200

# The views whose revision headers decide freshness, in the order
# render_topic writes them: dossier.md is last, so it is the commit marker of
# a render rather than its first casualty.
TOPIC_VIEWS = ("sources.md", "facts-history.md", "dossier.md")

# A rendered trace is bounded by the cycle's extract and candidate caps; a
# file past this cap is not one we wrote, so it reads as stale and is
# regenerated rather than parsed.
MAX_TRACE_READ_BYTES = 1 << 20

_REVISION_HEADER = re.compile(r"^<!-- revision: (\d+) -->")


def _revision_header(revision: int) -> str:
    return f"<!-- revision: {revision} -->"


def _write_view(path: str, content: str) -> None:
    """Write one rendered view atomically: private, whole, never through a
    symlink.

    The bytes land in a sibling temp file that is written to the end (os.write
    is allowed to be short), fsynced, and only then renamed over the target.
    A reader therefore sees the previous complete view or the new complete
    one -- never a torn file, and never a view a concurrent `status` render
    interleaved with an apply-cycle render.
    """
    directory = os.path.dirname(path)
    _makedirs_0700(directory)
    payload = content.encode("utf-8")
    temp = os.path.join(directory, f".{os.path.basename(path)}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, FILE_MODE)
    try:
        try:
            written = 0
            while written < len(payload):
                chunk = os.write(descriptor, payload[written:])
                if not chunk:
                    raise OSError(errno.EIO, f"wrote no bytes to {temp}")
                written += chunk
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.chmod(temp, FILE_MODE)
        os.rename(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _view_revision(path: str):
    """The revision a rendered file claims, or None when it is absent,
    unreadable, or does not start with the header.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        head = os.read(descriptor, 64)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    match = _REVISION_HEADER.match(head.decode("utf-8", "ignore"))
    return int(match.group(1)) if match else None


def _trace_revision(path: str):
    """The revision trace.json claims, or None when it is absent, unreadable,
    oversized, or not the JSON object we render.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        handle = os.fdopen(descriptor, "rb")
    except OSError:
        os.close(descriptor)
        return None
    try:
        body = json.loads(handle.read(MAX_TRACE_READ_BYTES).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        handle.close()
    revision = body.get("revision") if isinstance(body, dict) else None
    return revision if isinstance(revision, int) and not isinstance(revision, bool) else None


def _fact_citations(conn: sqlite3.Connection, topic_id: int) -> dict:
    """fact id -> its citation numbers, in citation order."""
    citations = {}
    for fact_id, number in conn.execute(
        "SELECT fs.fact_id, s.citation_number FROM fact_sources fs"
        " JOIN sources s ON s.id = fs.source_id WHERE s.topic_id = ?"
        " ORDER BY fs.fact_id, s.citation_number",
        (topic_id,),
    ).fetchall():
        citations.setdefault(fact_id, []).append(number)
    return citations


def _fact_line(row, citations: dict) -> str:
    fact_id, proposition, text, scope = row
    marks = "".join(f"[{number}]" for number in citations.get(fact_id, []))
    scoped = f" ({scope})" if scope else ""
    return f"- {proposition}: {text}{scoped}{' ' + marks if marks else ''}"


def _render_dossier(
    conn: sqlite3.Connection, topic_id: int, question: str, summary: str, revision: int
) -> str:
    rows = conn.execute(
        "SELECT id, proposition, text, scope FROM facts WHERE topic_id = ? AND status = 'active'"
        " ORDER BY id LIMIT ?",
        (topic_id, DOSSIER_MAX_FACTS + 1),
    ).fetchall()
    truncated = len(rows) > DOSSIER_MAX_FACTS
    rows = rows[:DOSSIER_MAX_FACTS]
    citations = _fact_citations(conn, topic_id)

    lines = [_revision_header(revision), "", f"# {question}", "", "## Summary", ""]
    lines.append(summary if summary else "No summary recorded yet.")
    lines += ["", "## Active facts", ""]
    if rows:
        lines += [_fact_line(row, citations) for row in rows]
    else:
        lines.append("No active facts recorded yet.")
    if truncated:
        lines += ["", f"Truncated at {DOSSIER_MAX_FACTS} active facts; the rest stay queryable."]
    return "\n".join(lines) + "\n"


def _render_sources(conn: sqlite3.Connection, topic_id: int, revision: int) -> str:
    rows = conn.execute(
        "SELECT citation_number, title, canonical_url, first_fetch_at, last_success_at"
        " FROM sources WHERE topic_id = ? ORDER BY citation_number",
        (topic_id,),
    ).fetchall()
    lines = [_revision_header(revision), "", "# Sources", ""]
    if not rows:
        lines.append("No sources recorded yet.")
    for number, title, url, first_fetch, last_success in rows:
        lines.append(
            f"[{number}] {title or 'untitled'} - {url}"
            f" (first fetch {first_fetch or 'unknown'}, last success {last_success or 'never'})"
        )
    return "\n".join(lines) + "\n"


def _render_history(conn: sqlite3.Connection, topic_id: int, revision: int) -> str:
    rows = conn.execute(
        "SELECT id, proposition, text, scope, status, status_changed_at FROM facts"
        " WHERE topic_id = ? AND status != 'active'"
        " ORDER BY COALESCE(status_changed_at, created_at) DESC, id DESC LIMIT ?",
        (topic_id, HISTORY_MAX_FACTS),
    ).fetchall()
    lines = [_revision_header(revision), "", "# Fact history", ""]
    if not rows:
        # Phase 1 commits no fact transitions, so this section is empty by
        # design rather than missing.
        lines.append("No historical facts: Phase 1 records no fact transitions.")
    for _, proposition, text, scope, status, changed_at in rows:
        scoped = f" ({scope})" if scope else ""
        lines.append(
            f"- [{status}] {proposition}: {text}{scoped} (since {changed_at or 'unknown'})"
        )
    return "\n".join(lines) + "\n"


def _render_delta(
    conn: sqlite3.Connection, topic_id: int, cycle_id: int, revision: int
) -> str:
    rows = conn.execute(
        "SELECT display_label, summary_line, citations FROM cycle_findings"
        " WHERE cycle_id = ? ORDER BY id",
        (cycle_id,),
    ).fetchall()
    numbers = _citation_numbers(conn, topic_id)
    lines = [_revision_header(revision), "", f"# Cycle {cycle_id} delta", ""]
    if not rows:
        lines.append("No reportable findings committed by this cycle.")
    lines += [_finding_line(label, line, citations, numbers) for label, line, citations in rows]
    return "\n".join(lines) + "\n"


def _render_trace(conn: sqlite3.Connection, cycle_id: int, revision: int) -> str:
    # run_status is deliberately absent: finalize-run flips it without bumping
    # summary_revision, so a trace carrying it would go stale undetectably.
    row = conn.execute(
        "SELECT topic_id, run_id, health, research_outcome, applied, budget_flags"
        " FROM cycles WHERE id = ?",
        (cycle_id,),
    ).fetchone()
    report = _ingest_report(conn, cycle_id)
    candidates = [
        {"candidate_id": candidate_id, "handle": handle, "reason": reason}
        for candidate_id, handle, reason in conn.execute(
            "SELECT filename, handle, reason FROM cycle_extracts"
            " WHERE cycle_id = ? AND kind = 'candidate' ORDER BY id",
            (cycle_id,),
        ).fetchall()
    ]
    trace = {
        "revision": revision,
        "cycle_id": cycle_id,
        "topic_id": row[0],
        "run_id": row[1],
        "health": row[2],
        "research_outcome": row[3],
        "applied": bool(row[4]),
        "budget_flags": json.loads(row[5]),
        "lanes": report["lanes"],
        "extracts": report["extracts"],
        "quarantined": report["quarantined"],
        "quarantined_candidates": candidates,
    }
    return json.dumps(trace, indent=2, sort_keys=True) + "\n"


def render_topic(conn: sqlite3.Connection, workdir: str, topic_id: int, cycle_id=None) -> None:
    """Render every view of one topic from the committed revision.

    Called after apply-cycle commits, and by ensure_views_fresh whenever a
    rendered file no longer matches the database.
    """
    row = conn.execute(
        "SELECT slug, question, summary, summary_revision FROM topics WHERE id = ?", (topic_id,)
    ).fetchone()
    if row is None:
        raise WatchError(f"unknown topic: {topic_id}", code="unknown_topic")
    slug, question, summary, revision = row
    directory = _topic_dir(workdir, slug)

    # dossier.md last, on purpose: it is the view every [n] citation points
    # out of, so it may not claim a revision before sources.md can resolve
    # those citations. A render that dies halfway therefore leaves a dossier
    # that is visibly behind, and the next command regenerates the set.
    _write_view(os.path.join(directory, "sources.md"), _render_sources(conn, topic_id, revision))
    _write_view(
        os.path.join(directory, "facts-history.md"), _render_history(conn, topic_id, revision)
    )
    if cycle_id is not None:
        cycle_root = cycle_dir(workdir, slug, cycle_id)
        _write_view(
            os.path.join(cycle_root, "delta.md"),
            _render_delta(conn, topic_id, cycle_id, revision),
        )
        _write_view(
            os.path.join(cycle_root, "trace.json"), _render_trace(conn, cycle_id, revision)
        )
    _write_view(
        os.path.join(directory, "dossier.md"),
        _render_dossier(conn, topic_id, question, summary, revision),
    )


def _views_are_stale(workdir: str, slug: str, revision: int, cycle_id) -> bool:
    """True when ANY view of the set is not at the committed revision.

    Every view is a witness, not just dossier.md: a render that failed partway
    leaves the rest of the set behind, and a set where sources.md is one
    revision old renders [n] marks that resolve to the wrong source -- or to
    nothing. A file that is absent, unreadable, or headerless reads as stale.
    When a cycle is named, its delta.md and trace.json join the set, so cycle
    views a failed render never wrote are regenerated too.
    """
    directory = _topic_dir(workdir, slug)
    if any(
        _view_revision(os.path.join(directory, name)) != revision for name in TOPIC_VIEWS
    ):
        return True
    if cycle_id is None:
        return False
    cycle_root = cycle_dir(workdir, slug, cycle_id)
    return (
        _view_revision(os.path.join(cycle_root, "delta.md")) != revision
        or _trace_revision(os.path.join(cycle_root, "trace.json")) != revision
    )


def ensure_views_fresh(conn: sqlite3.Connection, workdir: str, topic_id: int, cycle_id=None) -> dict:
    """Regenerate a topic's views when they no longer carry the committed
    revision (spec section 2). Cheap: a header read per view decides.

    Best effort by design -- a command that merely happens to return a view
    path must not fail because rendering could not write.
    """
    row = conn.execute(
        "SELECT slug, summary_revision FROM topics WHERE id = ?", (topic_id,)
    ).fetchone()
    if row is None:
        raise WatchError(f"unknown topic: {topic_id}", code="unknown_topic")
    slug, revision = row
    dossier = os.path.join(_topic_dir(workdir, slug), "dossier.md")

    render = "ok"
    if _views_are_stale(workdir, slug, revision, cycle_id):
        try:
            render_topic(conn, workdir, topic_id, cycle_id)
        except (OSError, sqlite3.Error):
            render = "stale"
    return {"dossier": dossier, "revision": revision, "render": render}

# ============================================================
# Cron / preflight / status
# ============================================================
# The helper never creates and never removes a cron job. Creation needs the
# tool-side `cronjob` semantics the agent owns; what the helper owns is the
# INTENT and the reconciliation around it (spec section 8.1), so that a crash
# between the agent's remote create and the helper's local write converges on
# ADOPTING the existing job instead of creating a second one. Removal is the
# mirror image: the helper names the one stored job id and never more.

CRON_WATCHDOG_ENV_VAR = "HERMES_CRON_TIMEOUT"
DEFAULT_CRON_WATCHDOG_SECONDS = 600

# The `hermes` binary the read-only cron commands run. Tests point this at a
# stub; production leaves it unset and the binary is resolved on PATH.
HERMES_CLI_ENV_VAR = "WATCH_STATE_HERMES_CLI"
DEFAULT_HERMES_CLI = "hermes"
HERMES_CLI_TIMEOUT_SECONDS = 30
# A job block is a few hundred bytes; anything past this is not output these
# parsers were written for, and reading it all would be the only unbounded
# read in the helper.
MAX_CLI_OUTPUT_BYTES = 1024 * 1024

# Exactly the identity + drift fields of the creation contract (spec 8.1).
FINGERPRINT_FIELDS = ("name", "workdir", "prompt", "schedule", "deliver")
# The CLI never prints the prompt, so drift can only ever be checked on the
# fields it does print.
FINGERPRINT_LISTED_FIELDS = ("name", "workdir", "schedule", "deliver")

# Hermes job ids are 12 hex characters (cron/jobs.py: uuid4().hex[:12]), but
# the pattern stays permissive about shape and strict about content: an id
# read out of CLI output becomes an argv element of the next call.
CRON_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

DELIVERY_WARNING_TEMPLATE = (
    "Delivery warning: digest {run_id} generated {timestamp} may not have reached you."
    " Inspect {digest_path}."
)
DELIVERY_WARNING_PRIOR = (
    "Delivery warning: scheduled execution {execution_id} did not deliver successfully"
    " and no local digest matches it, so an earlier report may not have reached you."
)
DELIVERY_WARNING_NO_RECORD = (
    "Delivery warning: the previous scheduled execution did not deliver successfully"
    " and no local digest matches it, so an earlier report may not have reached you."
)
DELIVERY_WARNING_UNKNOWN = (
    "Delivery warning: delivery status is unknown. The Hermes cron CLI returned no"
    " output this helper can read, so an earlier digest may not have reached you."
)

# CSI (ESC [ ... final byte) and OSC (ESC ] ... BEL or ST). hermes_cli.colors
# only ever emits SGR, but a pager or a wrapper between the binary and this
# helper can add cursor control, and the parsers have to survive all of it.
_ANSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# `  <job-id> [active]` opens a job block in `hermes cron list --all`.
_CRON_JOB_HEADER = re.compile(r"^ {0,4}(\S+) +\[(active|paused|completed|disabled)\]\s*$")
# `    Name:      deepsearch-watch-all`. Only contract fields are read; every
# other key a later Hermes adds is skipped.
_CRON_JOB_FIELD = re.compile(r"^ +([A-Za-z][A-Za-z ]{0,20}):\s*(.*)$")
# `    <marker> Delivery failed: <error>` -- the marker is a coloured glyph.
_CRON_DELIVERY_FAILED = re.compile(r"Delivery failed:\s*(.*)$")
_CRON_FIELD_KEYS = {
    "name": "name",
    "schedule": "schedule",
    "next run": "next_run",
    "deliver": "deliver",
    "skills": "skills",
    "script": "script",
    "workdir": "workdir",
    "last run": "last_run",
    # No "execution" entry: the listing's `Execution:` line duplicates what
    # `cron runs` reports, and delivery_verdict() reads the live execution id
    # from the run records instead (LIVE_EXECUTION_STATUSES below).
}
# `<exec-id>  completed  job=<job-id>  source=cron  <claimed-at>`
_CRON_RUN_RECORD = re.compile(
    r"^(\S+)\s+(claimed|running|completed|failed|unknown)\s+job=(\S+)\s+source=(\S+)\s+(.*)$"
)
# cron/executions.py marks an attempt terminal by moving it out of
# claimed/running; only a terminal one describes a delivery that happened.
TERMINAL_EXECUTION_STATUSES = ("completed", "failed", "unknown")
LIVE_EXECUTION_STATUSES = ("claimed", "running")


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


# ------------------------------------------------------------
# Hermes CLI: the helper's only subprocess
# ------------------------------------------------------------

def hermes_cli(args: list) -> tuple:
    """Run a read-only Hermes cron command; return (exit_code, stdout).

    Never a shell, never an inherited stdin, bounded by a timeout. The
    MAX_CLI_OUTPUT_BYTES slice caps what is HANDED TO THE PARSERS, not what
    the child may produce: capture_output buffers the whole of stdout first,
    so the timeout is the only real bound on a runaway child. That is the
    right trade here -- the alternative is streaming the pipe by hand for a
    command whose output is a few hundred bytes per job.

    A missing binary, a timeout, or any other launch failure
    returns (None, "") so that every caller can treat "the CLI did not answer"
    exactly like "the CLI answered something unreadable": as `unknown`. This
    is the ONLY place watch mode shells out (spec section 9), and it never
    interpolates fetched text into a command line.
    """
    binary = os.environ.get(HERMES_CLI_ENV_VAR) or DEFAULT_HERMES_CLI
    try:
        completed = subprocess.run(                      # noqa: S603 - argv list, shell=False
            [binary, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=HERMES_CLI_TIMEOUT_SECONDS,
            shell=False,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, ""
    return completed.returncode, completed.stdout[:MAX_CLI_OUTPUT_BYTES].decode("utf-8", "replace")


def strip_ansi(text: str) -> str:
    """Drop terminal escape sequences so the parsers read plain text."""
    return _ANSI_PATTERN.sub("", text)


def _split_last_run(value):
    """`<timestamp>  ok` / `<timestamp>  error: <detail>` -> (timestamp, status)."""
    if not value:
        return None, None
    parts = re.split(r"\s{2,}", value.strip(), maxsplit=1)
    return parts[0], (parts[1].strip() if len(parts) > 1 else None)


def parse_cron_list(text: str) -> list:
    """Job blocks printed by `hermes cron list --all` (hermes_cli/cron.py's
    cron_list). Everything this parser does not recognise -- the box header,
    the gateway-not-running warning, fields a later version adds -- is skipped
    rather than treated as an error, so version skew degrades to a missing
    field and never to an exception.
    """
    jobs = []
    current = None
    for line in strip_ansi(text).splitlines():
        header = _CRON_JOB_HEADER.match(line)
        if header is not None:
            current = {"id": header.group(1), "state": header.group(2)}
            jobs.append(current)
            continue
        if current is None:
            continue
        failure = _CRON_DELIVERY_FAILED.search(line)
        if failure is not None:
            current["delivery_error"] = failure.group(1).strip()
            continue
        field = _CRON_JOB_FIELD.match(line)
        if field is None:
            continue
        key = _CRON_FIELD_KEYS.get(field.group(1).strip().lower())
        if key is not None:
            current[key] = field.group(2).strip()

    for job in jobs:
        job["last_run_at"], job["last_status"] = _split_last_run(job.get("last_run"))
    return jobs


def parse_cron_runs(text: str) -> list:
    """Execution records printed by `hermes cron runs <job-id>`, newest first
    (cron/executions.py orders by claimed_at DESC). An indented line following
    a record is that record's error text.
    """
    records = []
    for line in strip_ansi(text).splitlines():
        match = _CRON_RUN_RECORD.match(line)
        if match is not None:
            records.append(
                {
                    "id": match.group(1),
                    "status": match.group(2),
                    "job_id": match.group(3),
                    "source": match.group(4),
                    "claimed_at": match.group(5).strip(),
                    "error": None,
                }
            )
            continue
        if records and line.startswith("    ") and line.strip():
            records[-1]["error"] = line.strip()
    return records


# ------------------------------------------------------------
# delivery-preflight (spec section 5.3)
# ------------------------------------------------------------

def _delivery_warning(conn: sqlite3.Connection, execution_id=None) -> str:
    """The warning for a failed delivery, correlated against local records.

    A digest path is attached only when a finalized cycle actually claims the
    scheduler execution the CLI reported. Without that correlation the warning
    stays generic: the helper does not guess which digest went missing.
    """
    if execution_id is None:
        row = conn.execute(
            "SELECT run_id, finished_at, digest_path FROM cycles"
            " WHERE run_status = 'finalized' AND digest_path IS NOT NULL"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT run_id, finished_at, digest_path FROM cycles"
            " WHERE run_status = 'finalized' AND scheduler_execution_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (execution_id,),
        ).fetchone()
    if row is None or not row[2]:
        if execution_id is None:
            return DELIVERY_WARNING_NO_RECORD
        return DELIVERY_WARNING_PRIOR.format(execution_id=execution_id)
    return DELIVERY_WARNING_TEMPLATE.format(run_id=row[0], timestamp=row[1], digest_path=row[2])


def delivery_verdict(conn: sqlite3.Connection) -> dict:
    """Read-only verdict on the PRIOR scheduled attempt's delivery.

    Validated Hermes v0.19.1 has already marked the current execution
    `running` by the time this runs, so its id is recorded and its status is
    ignored; the job-level `Last run`, `last_error` and `Delivery failed:`
    fields still describe the prior completed attempt until `mark_job_run`
    fires after the agent responds (spec section 5.3).

    Never raises: no stored job id, an unreachable binary, a non-zero exit, or
    output these parsers cannot read all yield `unknown` plus a compatibility
    warning. Neither `failed` nor `unknown` may collapse to [SILENT].
    """
    verdict = {
        "delivery": "unknown",
        "warning": DELIVERY_WARNING_UNKNOWN,
        "job_id": None,
        "current_execution_id": None,
    }

    job_id = get_setting(conn, "cron_job_id")
    if not job_id:
        return verdict
    verdict["job_id"] = job_id

    code, listed = hermes_cli(["cron", "list", "--all"])
    if code != 0:
        return verdict
    matches = [job for job in parse_cron_list(listed) if job["id"] == job_id]
    if len(matches) != 1:
        return verdict
    job = matches[0]

    code, history = hermes_cli(["cron", "runs", job_id])
    if code != 0:
        return verdict
    records = [record for record in parse_cron_runs(history) if record["job_id"] == job_id]
    if not records:
        return verdict

    for record in records:
        if record["status"] in LIVE_EXECUTION_STATUSES:
            verdict["current_execution_id"] = record["id"]
            break
    terminal = next(
        (record for record in records if record["status"] in TERMINAL_EXECUTION_STATUSES), None
    )
    if terminal is None:
        return verdict

    # A job can succeed and still fail delivery (cron/jobs.py tracks
    # last_delivery_error separately), so the execution status alone is not
    # the whole verdict.
    failed = (
        terminal["status"] != "completed"
        or bool(job.get("delivery_error"))
        or (job.get("last_status") or "").startswith("error")
    )
    if not failed:
        verdict.update({"delivery": "ok", "warning": None})
        return verdict

    verdict.update({"delivery": "failed", "warning": _delivery_warning(conn, terminal["id"])})
    return verdict


def cmd_delivery_preflight(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        verdict = delivery_verdict(conn)
    finally:
        conn.close()
    return {
        "delivery": verdict["delivery"],
        "warning": verdict["warning"],
        "job_id": verdict["job_id"],
        "current_execution_id": verdict["current_execution_id"],
    }


def _preflight_for_finalize(conn: sqlite3.Connection, override):
    """(verdict, warning) for finalize-run.

    With no override the real read-only preflight runs. The answer is computed
    BEFORE the write transaction opens, because it can subprocess the Hermes
    CLI and must not hold SQLite's write lock while it waits.

    `--preflight` pins a verdict without a CLI, which is what the test suite
    needs and what an agent must never have: `--preflight ok` would earn
    [SILENT] with no probe at all, the collapse spec section 5.3 forbids and
    the model-controlled override section 2 rules out. Documenting "do not
    pass it" is not a guard, so the flag is honored only for a process that
    opts in through the environment.
    """
    if override is None:
        verdict = delivery_verdict(conn)
        return verdict["delivery"], verdict["warning"]
    if os.environ.get(_PREFLIGHT_OVERRIDE_ENV) != "1":
        raise WatchError(
            "--preflight pins the delivery verdict and is available to the test"
            " suite only; finalize-run runs the real preflight itself",
            code="preflight_override_disabled",
        )
    if override == "ok":
        return "ok", None
    if override == "unknown":
        return "unknown", DELIVERY_WARNING_UNKNOWN
    return "failed", _delivery_warning(conn)


def _skipped_overlap(conn: sqlite3.Connection) -> dict:
    """An overlapping pass writes nothing at all, and still may not go
    [SILENT] on an unverified delivery (spec sections 5.3 and 6). The warning
    is rendered from the prior run's immutable metadata; no run, cycle, or
    digest is created for it.
    """
    verdict = delivery_verdict(conn)
    silent = verdict["delivery"] == "ok"
    return {
        "status": "skipped_overlap",
        "delivery": verdict["delivery"],
        "response_mode": "silent" if silent else "report",
        "response_text": "" if silent else (verdict["warning"] or DELIVERY_WARNING_UNKNOWN),
    }


# ------------------------------------------------------------
# Cron registration state machine (spec section 8.1)
# ------------------------------------------------------------

def _validate_fingerprint(raw) -> dict:
    """The desired job's identity + drift fields, exactly as the creation
    contract lists them. Extra or missing keys are refused rather than
    ignored: the fingerprint is what a later reconciliation matches on.
    """
    try:
        fingerprint = json.loads(raw)
    except (TypeError, ValueError):
        raise WatchError("--fingerprint-json is not valid JSON", code="invalid_fingerprint")
    if not isinstance(fingerprint, dict) or set(fingerprint) != set(FINGERPRINT_FIELDS):
        raise WatchError(
            "fingerprint must carry exactly: " + ", ".join(FINGERPRINT_FIELDS),
            code="invalid_fingerprint",
        )
    for field in FINGERPRINT_FIELDS:
        if not isinstance(fingerprint[field], str) or not fingerprint[field].strip():
            raise WatchError(
                f"fingerprint field {field} must be a non-empty string",
                code="invalid_fingerprint",
            )
    if not os.path.isabs(fingerprint["workdir"]):
        raise WatchError(
            "fingerprint workdir must be an absolute path", code="invalid_fingerprint"
        )
    return {field: fingerprint[field] for field in FINGERPRINT_FIELDS}


def _stored_fingerprint(conn: sqlite3.Connection):
    raw = get_setting(conn, "cron_fingerprint")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _same_workdir(left, right) -> bool:
    """Identity comparison on the absolute workdir, textual on purpose: the
    job may name a directory this host cannot resolve.
    """
    if not left or not right:
        return False
    return os.path.normpath(left).rstrip("/") == os.path.normpath(right).rstrip("/")


def _identity_matches(job: dict, fingerprint: dict) -> bool:
    return job.get("name") == fingerprint["name"] and _same_workdir(
        job.get("workdir"), fingerprint["workdir"]
    )


def _fingerprint_drift(job: dict, fingerprint: dict) -> list:
    """Fields where the listed job no longer matches the desired fingerprint.
    Reported, never silently corrected: editing the job belongs to the agent.
    """
    drift = []
    for field in FINGERPRINT_LISTED_FIELDS:
        listed = job.get(field)
        if listed is None:
            continue
        same = _same_workdir(listed, fingerprint[field]) if field == "workdir" else (
            listed == fingerprint[field]
        )
        if not same:
            drift.append(field)
    return drift


def _list_cron_jobs() -> list:
    """`hermes cron list --all`, or a refusal that leaves the intent intact.

    A reconciliation that cannot see the remote side must not guess. The
    persisted intent survives, so `cron --action=begin` can resume it after
    the lease expires.
    """
    code, text = hermes_cli(["cron", "list", "--all"])
    if code != 0:
        raise WatchError(
            "hermes cron list --all did not answer; the registration intent stays"
            " persisted and cron --action=begin can resume it",
            code="cron_cli_unavailable",
        )
    return _parse_cron_jobs_or_refuse(text)


def _parse_cron_jobs_or_refuse(text: str) -> list:
    jobs = parse_cron_list(text)
    for job in jobs:
        if not CRON_JOB_ID_PATTERN.match(job["id"]):
            raise WatchError(
                f"cron listing contains an unusable job id: {job['id']!r}",
                code="cron_cli_unavailable",
            )
    return jobs


def _persist_registration(conn: sqlite3.Connection, token: str, job_id: str) -> None:
    """Commit the adopted/created job id under a re-checked token: a
    reconciliation spends a subprocess call outside any transaction, and a
    takeover during it must not slip through behind the write.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        require_run_token(conn, token)
        set_setting(conn, "cron_job_id", job_id)
        set_setting(conn, "cron_registration", "registered")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _persist_intent(conn: sqlite3.Connection, token: str, intent: str, fingerprint) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        require_run_token(conn, token)
        set_setting(conn, "cron_registration", intent)
        if fingerprint is not None:
            set_setting(conn, "cron_fingerprint", json.dumps(fingerprint, sort_keys=True))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _reconcile_creating(conn: sqlite3.Connection, token: str, fingerprint: dict) -> dict:
    """Step 2-4 of the registration contract: list, match identity, adopt.

    More than one identity match fails visibly rather than picking one. No
    match hands the creation back to the agent and leaves the intent at
    `creating`, which is exactly the state a retry re-enters.
    """
    matches = [job for job in _list_cron_jobs() if _identity_matches(job, fingerprint)]
    if len(matches) > 1:
        raise WatchError(
            f"{len(matches)} cron jobs share the identity ({fingerprint['name']},"
            f" {fingerprint['workdir']}); resolve the duplicates before registering",
            code="duplicate_cron",
        )
    if not matches:
        return {"status": "creating", "action_required": "create", "fingerprint": fingerprint}

    job = matches[0]
    _persist_registration(conn, token, job["id"])
    return {
        "status": "registered",
        "cron_job_id": job["id"],
        "adopted": True,
        "drift": _fingerprint_drift(job, fingerprint),
    }


def _authorize(conn: sqlite3.Connection, token: str) -> None:
    """Prove the token before a read-only command shells out on its behalf."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        require_run_token(conn, token)
    finally:
        conn.execute("ROLLBACK")


def _cron_commit(args: argparse.Namespace) -> dict:
    workdir = _resolve_workdir(args.workdir)
    token = _require_run_token_arg(args)
    conn = open_db(workdir)
    try:
        registration = get_setting(conn, "cron_registration", "none")
        if args.job_id is not None and (args.intent is not None or args.fingerprint_json):
            raise WatchError(
                "--job-id commits a job the agent already created; it does not take"
                " an intent or a fingerprint",
                code="conflicting_arguments",
            )

        if args.job_id is not None:
            if not CRON_JOB_ID_PATTERN.match(args.job_id):
                raise WatchError(f"unusable job id: {args.job_id!r}", code="invalid_job_id")
            if registration != "creating":
                raise WatchError(
                    "there is no creating intent to commit a job id against",
                    code="no_intent",
                )
            # The crash point the retry path exists for: the agent's remote
            # create has happened, this write has not (spec 8.1 point 4).
            _fault("cron_after_create")
            _persist_registration(conn, token, args.job_id)
            return {"status": "registered", "cron_job_id": args.job_id, "adopted": False}

        if args.intent is not None:
            if registration in ("registered", "removing"):
                raise WatchError(
                    f"cron registration is already {registration}; clear it first",
                    code="already_registered",
                )
            fingerprint = _validate_fingerprint(args.fingerprint_json)
            _persist_intent(conn, token, args.intent, fingerprint)
        else:
            # The retry shape: no job id, no fingerprint, just "reconcile the
            # intent you already hold" -- so a crashed create is adopted.
            fingerprint = _stored_fingerprint(conn)
            if registration != "creating" or fingerprint is None:
                raise WatchError(
                    "there is no creating intent to reconcile; pass --intent creating"
                    " --fingerprint-json <json>",
                    code="no_intent",
                )
            _authorize(conn, token)

        return _reconcile_creating(conn, token, fingerprint)
    finally:
        conn.close()


def _cron_begin(args: argparse.Namespace) -> dict:
    """Crash recovery only: resume a persisted intent whose lease is gone.

    It verifies the intent and its fingerprint and then takes a fenced
    MAINTENANCE lease. It cannot bootstrap arbitrary cron changes -- with no
    persisted intent there is nothing for it to resume (spec section 8.1).
    """
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        intent = get_setting(conn, "cron_registration", "none")
        if intent not in ("creating", "removing") or _stored_fingerprint(conn) is None:
            raise WatchError(
                "cron --action=begin resumes a persisted registration intent;"
                " there is none to resume",
                code="no_intent",
            )
        timeout = child_timeout_seconds(conn)
        _, token, epoch = acquire_lease(conn, "maintenance", timeout + LEASE_MARGIN_SECONDS)
        return {"intent": intent, "run_token": token, "epoch": epoch}
    finally:
        conn.close()


def _cron_clear(args: argparse.Namespace) -> dict:
    """The inverse intent: mark `removing`, reconcile by the STORED id, and
    name that one job for the agent to remove. The helper issues no removal of
    its own, so touching an unrelated job is impossible by construction.
    """
    workdir = _resolve_workdir(args.workdir)
    token = _require_run_token_arg(args)
    conn = open_db(workdir)
    try:
        registration = get_setting(conn, "cron_registration", "none")

        if args.cleared:
            if registration not in ("removing", "none"):
                raise WatchError(
                    f"cron registration is {registration}, not removing", code="not_removing"
                )
            conn.execute("BEGIN IMMEDIATE")
            try:
                require_run_token(conn, token)
                set_setting(conn, "cron_registration", "none")
                conn.execute(
                    "DELETE FROM settings WHERE key IN ('cron_job_id', 'cron_fingerprint')"
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return {"status": "none"}

        job_id = get_setting(conn, "cron_job_id")
        if registration not in ("registered", "removing") or not job_id:
            raise WatchError("there is no registered cron job to clear", code="not_registered")

        _persist_intent(conn, token, "removing", None)
        fingerprint = _stored_fingerprint(conn)
        listed = [job for job in _list_cron_jobs() if job["id"] == job_id]
        if listed and fingerprint is not None and not _identity_matches(listed[0], fingerprint):
            # Same id, different job: something else owns it now, so the
            # helper refuses to point the agent at it.
            raise WatchError(
                f"cron job {job_id} no longer matches the stored fingerprint;"
                " remove it by hand or re-register",
                code="cron_identity_mismatch",
            )
        return {
            "status": "removing",
            "action_required": "remove" if listed else "none",
            "job_id": job_id,
        }
    finally:
        conn.close()


def cmd_cron(args: argparse.Namespace) -> dict:
    if args.action == "begin":
        return _cron_begin(args)
    if args.action == "commit":
        return _cron_commit(args)
    return _cron_clear(args)


# ------------------------------------------------------------
# status
# ------------------------------------------------------------

def _status_topics(conn: sqlite3.Connection, workdir: str) -> list:
    topics = []
    for topic_id, slug, lifecycle, question, revision in conn.execute(
        "SELECT id, slug, lifecycle, question, summary_revision FROM topics"
        " WHERE lifecycle IN ('pending', 'active', 'deleting') ORDER BY id"
    ).fetchall():
        views = ensure_views_fresh(conn, workdir, topic_id)
        active, total = conn.execute(
            "SELECT COALESCE(SUM(status = 'active'), 0), COUNT(*) FROM facts WHERE topic_id = ?",
            (topic_id,),
        ).fetchone()
        topics.append(
            {
                "id": topic_id,
                "slug": slug,
                "lifecycle": lifecycle,
                "question": question,
                "summary_revision": revision,
                "facts": {"active": active, "total": total},
                "revision": views["revision"],
                "dossier": views["dossier"],
                "views": views["render"],
            }
        )
    return topics


def _status_lease(conn: sqlite3.Connection):
    lease = _read_lease(conn)
    if lease is None:
        return None
    return {
        "kind": lease["kind"],
        "epoch": lease["epoch"],
        "run_id": lease["run_id"],
        "heartbeat_at": lease["heartbeat_at"],
        "expires_at": lease["expires_at"],
        "deadline_at": lease["deadline_at"],
        "expired": _lease_is_expired(lease, now_iso()),
    }


def _status_last_cycle(conn: sqlite3.Connection):
    row = conn.execute(
        "SELECT id, run_id, scheduler_execution_id, run_status, health, research_outcome,"
        " digest_path FROM cycles ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    keys = (
        "id", "run_id", "scheduler_execution_id", "run_status", "health",
        "research_outcome", "digest_path",
    )
    return dict(zip(keys, row))


def cmd_status(args: argparse.Namespace) -> dict:
    """Read-only view of what the workdir is holding.

    Read-only is literal: it takes no lease, runs no recovery, reclaims no
    bytes, and -- unlike delivery-preflight -- never shells out. The delivery
    line is the verdict the LAST finalize-run stored, not a fresh probe, so
    `status` cannot block on a cron CLI that is not answering.

    Returning a view path obliges the command to hand back a CURRENT one, so
    stale views regenerate here (spec section 2). That writes derived files
    only; no canonical state changes.
    """
    workdir = _resolve_workdir(args.workdir)
    conn = open_db(workdir)
    try:
        fingerprint = _stored_fingerprint(conn)
        # Retention accounting walks the filesystem and reads stored
        # timestamps, so it is the one part of this report that a corrupt row
        # or an unreadable directory can take down. It is best effort like
        # every other housekeeping read: the lease, cron, and topic state a
        # troubleshooter came for still come back, and the null says plainly
        # that the count is unknown rather than zero.
        errors = []
        try:
            pending = pending_cleanup(conn, workdir)
        except WatchFault:
            raise
        except _HOUSEKEEPING_ERRORS as exc:
            pending = None
            errors.append(_housekeeping_error("pending cleanup", exc))
        report = {
            "topics": _status_topics(conn, workdir),
            "lease": _status_lease(conn),
            "cron": {
                "registration": get_setting(conn, "cron_registration", "none"),
                "job_id": get_setting(conn, "cron_job_id"),
                "fingerprint": fingerprint,
            },
            "last_cycle": _status_last_cycle(conn),
            "delivery": {
                "verdict": get_setting(conn, "last_delivery_verdict", "unknown"),
                "warning": get_setting(conn, "last_delivery_warning"),
            },
            "pending_cleanup": pending,
        }
        if errors:
            report["housekeeping_errors"] = errors
        return report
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
    # Absent, finalize-run runs the real delivery-preflight itself; the flag
    # stays so tests can pin a verdict without a Hermes CLI.
    p_finalize_run.add_argument("--preflight", choices=("ok", "failed", "unknown"), default=None)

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

    p_context = subparsers.add_parser("candidate-context")
    p_context.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_context.add_argument("--run-token", required=True)
    p_context.add_argument("--cycle", type=int, required=True)
    p_context.add_argument("--text", default=None)
    p_context.add_argument("--stdin", action="store_true")

    p_apply = subparsers.add_parser("apply-cycle")
    p_apply.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_apply.add_argument("--run-token", required=True)
    p_apply.add_argument("--cycle", type=int, required=True)

    p_status = subparsers.add_parser("status")
    p_status.add_argument("--workdir", default=DEFAULT_WORKDIR)

    p_cron = subparsers.add_parser("cron")
    p_cron.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_cron.add_argument("--action", required=True, choices=("begin", "commit", "clear"))
    p_cron.add_argument("--run-token", default=None)
    p_cron.add_argument("--intent", default=None, choices=("creating",))
    p_cron.add_argument("--fingerprint-json", default=None)
    p_cron.add_argument("--job-id", default=None)
    p_cron.add_argument("--cleared", action="store_true")

    p_preflight = subparsers.add_parser("delivery-preflight")
    p_preflight.add_argument("--workdir", default=DEFAULT_WORKDIR)

    return parser


_COMMANDS = {
    "init": cmd_init,
    "start-run": cmd_start_run,
    "finalize-run": cmd_finalize_run,
    "topic": cmd_topic,
    "register-extract": cmd_register_extract,
    "ingest-extracts": cmd_ingest_extracts,
    "candidate-context": cmd_candidate_context,
    "apply-cycle": cmd_apply_cycle,
    "cron": cmd_cron,
    "delivery-preflight": cmd_delivery_preflight,
    "status": cmd_status,
}


def main(argv: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(json.dumps({"error": str(exc), "code": "usage"}))
        return 2

    try:
        result = _COMMANDS[args.command](args)
    except WatchFault as exc:
        print(json.dumps({"error": str(exc), "code": "fault"}))
        return 1
    except WatchError as exc:
        print(json.dumps({"error": exc.message, "code": exc.code}))
        return exc.exit_code
    except Exception as exc:                      # noqa: BLE001 - deliberate
        # The caller is a scheduled agent that can only read JSON. An
        # unexpected exception used to reach it as a traceback on stderr and
        # nothing at all on stdout, which reads exactly like a command that
        # never ran. It gets the same one-object contract as every refusal;
        # the traceback still goes to stderr for a human.
        traceback.print_exc()
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "code": "internal"}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
