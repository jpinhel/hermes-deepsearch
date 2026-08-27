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
import json
import os
import platform
import re
import sqlite3
import sys
from datetime import datetime, timezone

# ============================================================
# Constants / errors
# ============================================================

DB_FILENAME = "state.sqlite3"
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
  filename TEXT,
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
    workdir_input = os.path.abspath(args.workdir)
    _reject_symlinked_path(workdir_input)
    # No symlinks in the path at this point, so resolving is safe and just
    # normalizes to the canonical "resolved workdir root" the spec requires.
    workdir = os.path.realpath(workdir_input)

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
    if not (MIN_CHILD_TIMEOUT_SECONDS <= args.child_timeout <= MAX_CHILD_TIMEOUT_SECONDS):
        raise WatchError(
            f"--child-timeout must be between {MIN_CHILD_TIMEOUT_SECONDS} and {MAX_CHILD_TIMEOUT_SECONDS} seconds",
            code="invalid_child_timeout",
        )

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
# Lease (added by a later task)
# ============================================================

# ============================================================
# Topic (added by a later task)
# ============================================================

# ============================================================
# Lanes / extracts (added by a later task)
# ============================================================

# ============================================================
# Candidate / apply (added by a later task)
# ============================================================

# ============================================================
# Render (added by a later task)
# ============================================================

# ============================================================
# Cron / preflight / status (added by a later task)
# ============================================================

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
    p_init.add_argument("--workdir", default="./deepsearch-watch")
    p_init.add_argument("--child-timeout", type=int, default=None)

    # Later tasks add subparsers here: topic, cron, delivery-preflight,
    # start-run, register-extract, ingest-extracts, candidate-context,
    # apply-cycle, finalize-run, status. Unknown commands stay a usage error.

    return parser


_COMMANDS = {
    "init": cmd_init,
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
