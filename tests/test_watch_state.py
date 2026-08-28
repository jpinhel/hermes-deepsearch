import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import watch_state

# finalize-run honors its --preflight override only for a process that opts in
# here, so that an agent can never pin its own delivery verdict (spec section
# 5.3). Every test module imports this one, so arming it once arms the whole
# suite; the test that pins the refusal unsets it explicitly.
os.environ["WATCH_STATE_TEST_PREFLIGHT"] = "1"


def run_cli(*argv):
    """One helper invocation, exactly as the agent makes it: argv in, exit code
    plus the single stdout JSON object out.

    stderr is swallowed because main() prints a traceback there for an
    unexpected exception; the tests that provoke one assert on the JSON, and
    the traceback would otherwise scroll through a passing suite.
    """
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        code = watch_state.main(list(argv))
    return code, json.loads(buf.getvalue())


@contextlib.contextmanager
def env(**overrides):
    """Temporarily set (value) or unset (None) environment variables."""
    saved = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def init_workdir(tmp, child_timeout="600"):
    """Initialize a workdir fixture. Runs the real two-connection lock probe,
    but with a short busy timeout so the many fixtures below do not each pay
    LOCK_PROBE_BUSY_TIMEOUT_MS. TestInit covers the production timeout.
    """
    wd = os.path.join(tmp, "deepsearch-watch")
    original = watch_state._lock_probe
    watch_state._lock_probe = lambda path, busy_timeout_ms=50: original(path, busy_timeout_ms)
    try:
        code, out = run_cli("init", "--workdir", wd, "--child-timeout", child_timeout)
    finally:
        watch_state._lock_probe = original
    assert code == 0, out
    # The helper works from the resolved workdir root, and on macOS the temp
    # directory sits under the OS-managed /var -> /private/var symlink.
    return os.path.realpath(wd)


def add_topic(wd, slug="topic-one", question="What changed?", lifecycle="active", summary=""):
    conn = watch_state.open_db(wd)
    try:
        cur = conn.execute(
            "INSERT INTO topics (slug, lifecycle, question, summary, created_at) VALUES (?, ?, ?, ?, ?)",
            (slug, lifecycle, question, summary, "2026-08-27T09:00:00Z"),
        )
        return cur.lastrowid
    finally:
        conn.close()


def add_facts(wd, topic_id, count, text="a durable observation about the topic"):
    conn = watch_state.open_db(wd)
    try:
        for n in range(count):
            conn.execute(
                "INSERT INTO facts (topic_id, proposition, text, scope, created_at)"
                " VALUES (?, ?, ?, '', ?)",
                (topic_id, f"p{n}", text, "2026-08-27T09:00:00Z"),
            )
    finally:
        conn.close()


def add_findings(wd, cycle_id, pairs, belief_effect="new_fact"):
    """Insert (display_label, summary_line) rows the way apply-cycle will --
    which includes marking the cycle applied, since findings exist only
    because a decisions.json was adjudicated and committed.
    """
    conn = watch_state.open_db(wd)
    try:
        for label, line in pairs:
            conn.execute(
                "INSERT INTO cycle_findings (cycle_id, source_event, belief_effect, display_label, summary_line)"
                " VALUES (?, 'new_source', ?, ?, ?)",
                (cycle_id, belief_effect, label, line),
            )
        conn.execute("UPDATE cycles SET applied = 1 WHERE id = ?", (cycle_id,))
    finally:
        conn.close()


def begin_bootstrap(wd, topic_id, now):
    """Stand in for Task 3's `topic --action=begin`: take the lease and create
    the pending topic's cycle + discovery lane through the shared helper.
    """
    conn = watch_state.open_db(wd)
    try:
        with env(WATCH_STATE_NOW=now):
            run_id, token, epoch = watch_state.acquire_lease(conn, "run", 1200)
            conn.execute("BEGIN IMMEDIATE")
            cycle_id, lane_id, lane_token = watch_state.create_cycle(conn, topic_id, run_id, token, None)
            conn.execute("COMMIT")
    finally:
        conn.close()
    incoming = os.path.join(wd, "topics", "pending-topic", "cycles", str(cycle_id), "incoming", lane_id)
    os.makedirs(incoming, mode=0o700)
    return {
        "run_id": run_id,
        "token": token,
        "epoch": epoch,
        "cycle_id": cycle_id,
        "lane_id": lane_id,
        "lane_token": lane_token,
    }


def mark_applied(wd, cycle_id):
    """Stand in for a committed apply-cycle.

    finalize-run refuses a cycle nobody adjudicated (spec section 5.3), and
    the fixtures below are about what finalize DOES with a cycle, not about
    how that cycle came to be applied.
    """
    conn = watch_state.open_db(wd)
    try:
        conn.execute("UPDATE cycles SET applied = 1 WHERE id = ?", (cycle_id,))
    finally:
        conn.close()


def set_cycle_outcome(wd, cycle_id, health, research_outcome):
    """The outcome pair apply-cycle would have committed -- `applied` included,
    since only a committed apply-cycle ever writes these two columns.
    """
    conn = watch_state.open_db(wd)
    try:
        conn.execute(
            "UPDATE cycles SET applied = 1, health = ?, research_outcome = ? WHERE id = ?",
            (health, research_outcome, cycle_id),
        )
    finally:
        conn.close()


def db_query(wd, sql, params=()):
    conn = watch_state.open_db(wd)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def lease_row(wd):
    rows = db_query(wd, "SELECT kind, epoch, run_id, token_hash, heartbeat_at, expires_at, deadline_at FROM leases")
    return rows[0] if rows else None


def setting(wd, key):
    rows = db_query(wd, "SELECT value FROM settings WHERE key = ?", (key,))
    return rows[0][0] if rows else None


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def seconds_between(start, end):
    return (watch_state.parse_iso(end) - watch_state.parse_iso(start)).total_seconds()


def start_run(wd, now, watchdog="0", *extra):
    with env(WATCH_STATE_NOW=now, HERMES_CRON_TIMEOUT=watchdog):
        return run_cli("start-run", "--workdir", wd, *extra)


class TestInit(unittest.TestCase):
    def test_init_creates_schema_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "deepsearch-watch")
            code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            self.assertEqual(code, 0)
            self.assertEqual(out["status"], "created")
            self.assertEqual(out["schema_version"], 1)
            # idempotent no-op
            code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            self.assertEqual((code, out["status"]), (0, "ok"))

    def test_init_rejects_network_filesystem(self):
        with tempfile.TemporaryDirectory() as d:
            orig = watch_state.classify_filesystem
            watch_state.classify_filesystem = lambda p: "nfs"
            try:
                code, out = run_cli("init", "--workdir", os.path.join(d, "w"), "--child-timeout", "600")
            finally:
                watch_state.classify_filesystem = orig
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "unsupported_filesystem")
            self.assertFalse(os.path.exists(os.path.join(d, "w", "state.sqlite3")))

    def test_unknown_filesystem_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            orig = watch_state.classify_filesystem
            watch_state.classify_filesystem = lambda p: "weirdfs"
            try:
                code, out = run_cli("init", "--workdir", os.path.join(d, "w"), "--child-timeout", "600")
            finally:
                watch_state.classify_filesystem = orig
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "unsupported_filesystem")
            self.assertFalse(os.path.exists(os.path.join(d, "w", "state.sqlite3")))

    def test_wal_probe_failure_removes_db(self):
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "deepsearch-watch")
            orig = watch_state._verify_wal_mode
            watch_state._verify_wal_mode = lambda conn: "delete"
            try:
                code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            finally:
                watch_state._verify_wal_mode = orig
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "wal_unsupported")
            self.assertFalse(os.path.exists(os.path.join(wd, "state.sqlite3")))

    def test_lock_probe(self):
        # Call the real two-connection probe directly against a real temp db.
        # Connection B (short busy_timeout) must be blocked while connection A
        # holds BEGIN IMMEDIATE, then succeed once A releases it. A working
        # probe returns normally; if locking semantics were broken it would
        # raise WatchError(code="lock_probe_failed").
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "probe.sqlite3")
            sqlite3.connect(path).close()
            watch_state._lock_probe(path, busy_timeout_ms=200)

    def test_child_timeout_bounds(self):
        for value, accepted in [(29, False), (1201, False), (30, True), (600, True), (1200, True)]:
            with tempfile.TemporaryDirectory() as d:
                wd = os.path.join(d, "deepsearch-watch")
                code, out = run_cli("init", "--workdir", wd, "--child-timeout", str(value))
                if accepted:
                    self.assertEqual(code, 0, msg=(value, out))
                    self.assertEqual(out["status"], "created", msg=(value, out))
                else:
                    self.assertEqual(code, 1, msg=(value, out))
                    self.assertEqual(out["code"], "invalid_child_timeout", msg=(value, out))

    def test_symlinked_workdir_parent_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            real_parent = os.path.join(d, "real")
            os.makedirs(real_parent)
            link = os.path.join(d, "link")
            os.symlink(real_parent, link)
            wd = os.path.join(link, "deepsearch-watch")
            code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "symlinked_path")

    def test_symlinked_grandparent_above_existing_parent_rejected(self):
        # A real (non-symlink) directory exists one level below a symlink,
        # reached only via that symlinked component above it. The check must
        # not stop at the first pre-existing ancestor -- it has to keep
        # walking up and catch the symlink further above.
        with tempfile.TemporaryDirectory() as d:
            real_target = os.path.join(d, "target")
            os.makedirs(real_target)
            link = os.path.join(d, "link")
            os.symlink(real_target, link)
            existing_parent = os.path.join(link, "project")
            os.makedirs(existing_parent)
            wd = os.path.join(existing_parent, "deepsearch-watch")
            code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "symlinked_path")

    def test_lock_probe_failure_removes_db(self):
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "deepsearch-watch")
            orig = watch_state._lock_probe

            def _broken_lock_probe(path, busy_timeout_ms=watch_state.LOCK_PROBE_BUSY_TIMEOUT_MS):
                raise watch_state.WatchError(
                    "simulated: second connection was not blocked",
                    code="lock_probe_failed",
                )

            watch_state._lock_probe = _broken_lock_probe
            try:
                code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            finally:
                watch_state._lock_probe = orig
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "lock_probe_failed")
            self.assertFalse(os.path.exists(os.path.join(wd, "state.sqlite3")))

    def test_nested_workdir_creates_all_levels_0700(self):
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "a", "b", "c", "deepsearch-watch")
            orig_umask = os.umask(0o022)
            try:
                code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            finally:
                os.umask(orig_umask)
            self.assertEqual(code, 0)
            for level in (
                os.path.join(d, "a"),
                os.path.join(d, "a", "b"),
                os.path.join(d, "a", "b", "c"),
                wd,
            ):
                self.assertEqual(stat.S_IMODE(os.stat(level).st_mode), 0o700, msg=level)

    def test_modes(self):
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "deepsearch-watch")
            code, out = run_cli("init", "--workdir", wd, "--child-timeout", "600")
            self.assertEqual(code, 0)
            self.assertEqual(stat.S_IMODE(os.stat(wd).st_mode), 0o700)
            db_path = os.path.join(wd, "state.sqlite3")
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)

    def test_usage_error(self):
        code, out = run_cli("bogus-command")
        self.assertEqual(code, 2)
        self.assertEqual(out["code"], "usage")


class TestLease(unittest.TestCase):
    def test_overlap_returns_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)

            code, overlap = start_run(wd, "2026-08-27T10:01:00Z", "0", "--scheduler-execution-id", "e2")
            self.assertEqual(code, 0)
            self.assertEqual(overlap["status"], "skipped_overlap")
            # No cron job is registered, so delivery cannot be verified, and
            # an unverified delivery may not collapse to [SILENT] even on an
            # overlap (spec sections 5.3 and 6).
            self.assertEqual(overlap["delivery"], "unknown")
            self.assertEqual(overlap["response_mode"], "report")
            self.assertTrue(overlap["response_text"].startswith("Delivery warning:"))
            # No mutation: same epoch, same single cycle, same lease token.
            self.assertEqual(setting(wd, "fencing_epoch"), "1")
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 1)
            self.assertEqual(lease_row(wd)[3], hashlib.sha256(out["run_token"].encode()).hexdigest())

    def test_takeover_after_expiry_increments_epoch_and_fences_old_token(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d, "600")
            add_topic(wd)
            code, first = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, first["status"]), (0, "started"), msg=first)
            self.assertEqual(first["epoch"], 1)
            # T=600 -> expires t0+1200 (10:20:00). Take over at t0+1300.
            self.assertEqual(seconds_between(lease_row(wd)[4], lease_row(wd)[5]), 1200)

            code, second = start_run(wd, "2026-08-27T10:21:40Z", "0", "--scheduler-execution-id", "e2")
            self.assertEqual((code, second["status"]), (0, "started"), msg=second)
            self.assertEqual(second["epoch"], first["epoch"] + 1)
            self.assertEqual(setting(wd, "fencing_epoch"), "2")

            with env(WATCH_STATE_NOW="2026-08-27T10:22:00Z"):
                code, refused = run_cli("finalize-run", "--workdir", wd, "--run-token", first["run_token"])
            self.assertEqual(code, 1)
            self.assertIn(refused["code"], {"stale_token", "fenced"}, msg=refused)

    def test_deadline_fences_even_valid_owner(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d, "600")
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            self.assertEqual(seconds_between(lease_row(wd)[4], lease_row(wd)[6]), 3600)

            conn = watch_state.open_db(wd)
            try:
                for minute in ("10:15:00", "10:30:00", "10:45:00", "10:55:00"):
                    with env(WATCH_STATE_NOW=f"2026-08-27T{minute}Z"):
                        conn.execute("BEGIN IMMEDIATE")
                        watch_state.renew_lease(conn, out["run_token"])
                        conn.execute("COMMIT")
            finally:
                conn.close()
            # Renewal restores the window but is capped at the immutable deadline.
            self.assertEqual(lease_row(wd)[5], lease_row(wd)[6])
            self.assertEqual(lease_row(wd)[5], "2026-08-27T11:00:00Z")

            with env(WATCH_STATE_NOW="2026-08-27T11:00:01Z"):
                code, refused = run_cli("finalize-run", "--workdir", wd, "--run-token", out["run_token"])
            self.assertEqual(code, 1)
            self.assertIn(refused["code"], {"lease_expired", "fenced"}, msg=refused)

    def test_wrong_owner_finalize_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)

            with env(WATCH_STATE_NOW="2026-08-27T10:05:00Z"):
                code, refused = run_cli("finalize-run", "--workdir", wd, "--run-token", "f" * 32)
            self.assertEqual(code, 1)
            self.assertEqual(refused["code"], "stale_token")
            # The real owner's lease and cycle are untouched.
            self.assertEqual(db_query(wd, "SELECT run_status FROM cycles")[0][0], "running")
            self.assertIsNotNone(lease_row(wd))

    def test_lease_windows_at_600_and_1200(self):
        for child_timeout, window in ((600, 1200), (1200, 1800)):
            with self.subTest(child_timeout=child_timeout):
                with tempfile.TemporaryDirectory() as d:
                    wd = init_workdir(d, str(child_timeout))
                    add_topic(wd)
                    code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
                    self.assertEqual((code, out["status"]), (0, "started"), msg=out)
                    _, _, _, _, heartbeat, expires, deadline = lease_row(wd)
                    self.assertEqual(heartbeat, "2026-08-27T10:00:00Z")
                    self.assertEqual(seconds_between(heartbeat, expires), window)
                    self.assertEqual(seconds_between(heartbeat, deadline), 3600)


class TestWatchdog(unittest.TestCase):
    # Spec section 7 / test 12: H = HERMES_CRON_TIMEOUT, missing or non-integer
    # means 600, "0" means unlimited. Watch requires H == 0 or H >= T.
    MATRIX = {
        (None, 600): "started",
        (None, 1200): "refused_config",
        ("abc", 600): "started",
        ("abc", 1200): "refused_config",
        ("0", 600): "started",
        ("0", 1200): "started",
        ("300", 600): "refused_config",
        ("300", 1200): "refused_config",
        ("600", 600): "started",
        ("600", 1200): "refused_config",
        ("1200", 600): "started",
        ("1200", 1200): "started",
    }

    def test_watchdog_matrix(self):
        for (watchdog, child_timeout), expected in sorted(self.MATRIX.items(), key=lambda kv: repr(kv[0])):
            with self.subTest(HERMES_CRON_TIMEOUT=watchdog, child_timeout=child_timeout):
                with tempfile.TemporaryDirectory() as d:
                    wd = init_workdir(d, str(child_timeout))
                    add_topic(wd)
                    code, out = start_run(wd, "2026-08-27T10:00:00Z", watchdog, "--scheduler-execution-id", "e1")
                    self.assertEqual(code, 0, msg=out)
                    self.assertEqual(out["status"], expected, msg=out)
                    if expected == "refused_config":
                        # Visible warning, no lease, no epoch bump, no cycle.
                        self.assertIsInstance(out["warning"], str)
                        self.assertTrue(out["warning"])
                        self.assertIsNone(lease_row(wd))
                        self.assertEqual(setting(wd, "fencing_epoch"), "0")
                        self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 0)

    def test_child_timeout_flag_updates_settings(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d, "600")
            add_topic(wd)
            code, out = start_run(
                wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1", "--child-timeout", "1200"
            )
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            self.assertEqual(setting(wd, "child_timeout_seconds"), "1200")
            heartbeat, expires = lease_row(wd)[4], lease_row(wd)[5]
            self.assertEqual(seconds_between(heartbeat, expires), 1800)

    def test_child_timeout_flag_refuses_out_of_range(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d, "600")
            add_topic(wd)
            code, out = start_run(
                wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1", "--child-timeout", "1201"
            )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "invalid_child_timeout")
            self.assertIsNone(lease_row(wd))


class TestStartRun(unittest.TestCase):
    def test_started_creates_cycle_lane_and_incoming_dir(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, question="Which regulations changed?")
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "exec-9")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)

            self.assertEqual(len(out["run_id"]), 32)
            self.assertEqual(len(out["run_token"]), 32)
            self.assertEqual(out["epoch"], 1)
            self.assertEqual(out["topic"], {"id": topic_id, "slug": "topic-one", "question": "Which regulations changed?"})

            lane = out["lane"]
            self.assertEqual(sorted(lane), ["incoming_dir", "lane_id", "lane_token"])
            self.assertEqual(len(lane["lane_token"]), 32)
            self.assertEqual(
                lane["incoming_dir"],
                os.path.join(wd, "topics", "topic-one", "cycles", str(out["cycle_id"]), "incoming", lane["lane_id"]),
            )
            self.assertTrue(os.path.isdir(lane["incoming_dir"]))
            for level in (
                os.path.join(wd, "topics"),
                os.path.join(wd, "topics", "topic-one"),
                os.path.join(wd, "topics", "topic-one", "cycles"),
                lane["incoming_dir"],
            ):
                self.assertEqual(stat.S_IMODE(os.stat(level).st_mode), 0o700, msg=level)

            brief = out["brief"]
            self.assertEqual(brief["question"], "Which regulations changed?")
            self.assertEqual(brief["extract_cap"], 3)
            self.assertEqual(brief["facts"], [])
            self.assertFalse(brief["candidates_truncated"])
            self.assertEqual(brief["lane"], lane)

            cycle = db_query(
                wd,
                "SELECT topic_id, run_id, scheduler_execution_id, lease_epoch, run_status FROM cycles WHERE id = ?",
                (out["cycle_id"],),
            )[0]
            self.assertEqual(cycle, (topic_id, out["run_id"], "exec-9", 1, "running"))
            lane_db = db_query(
                wd,
                "SELECT cycle_id, kind, token_hash, seal_state FROM cycle_lanes WHERE lane_id = ?",
                (lane["lane_id"],),
            )[0]
            self.assertEqual(
                lane_db,
                (out["cycle_id"], "discovery", hashlib.sha256(lane["lane_token"].encode()).hexdigest(), "open"),
            )
            # Secrets are stored only as hashes.
            self.assertEqual(lease_row(wd)[3], hashlib.sha256(out["run_token"].encode()).hexdigest())

    def test_brief_truncates_at_thirty_facts(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd)
            add_facts(wd, topic_id, 31)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            self.assertEqual(len(out["brief"]["facts"]), 30)
            self.assertTrue(out["brief"]["candidates_truncated"])
            self.assertEqual(out["brief"]["facts"][0]["proposition"], "p0")

    def test_brief_keeps_exactly_thirty_facts_without_flag(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd)
            add_facts(wd, topic_id, 30)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual(len(out["brief"]["facts"]), 30)
            self.assertFalse(out["brief"]["candidates_truncated"])

    def test_brief_truncates_on_token_budget(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd)
            # 2-char proposition + 1498 chars of text = 500 estimated tokens
            # each, so exactly six facts fit the 3,000-token brief budget.
            add_facts(wd, topic_id, 10, text="x" * 1498)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            self.assertEqual(len(out["brief"]["facts"]), 6)
            self.assertTrue(out["brief"]["candidates_truncated"])

    def test_summary_truncated_to_four_hundred_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd, summary="s" * 1500)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual(len(out["brief"]["summary"]), 1200)

    def test_token_estimate_counts_utf8_bytes(self):
        # "e" with an acute accent is two UTF-8 bytes, so the budget is spent
        # twice as fast as a codepoint count would suggest.
        self.assertEqual(watch_state.estimate_tokens("abc"), 1)
        self.assertEqual(watch_state.estimate_tokens("é" * 3), 2)
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd, summary="é" * 1000)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            summary = out["brief"]["summary"]
            # 1,200 bytes of budget, two bytes per character, cut cleanly.
            self.assertEqual(summary, "é" * 600)

    def test_no_topic_refusal_leaves_no_lease(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "no_topic")
            self.assertIsNone(lease_row(wd))
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 0)

    def test_resume_pending_marks_stale_running_cycle_abandoned(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, first = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, first["status"]), (0, "started"), msg=first)
            code, second = start_run(wd, "2026-08-27T10:21:40Z", "0", "--scheduler-execution-id", "e2")
            self.assertEqual((code, second["status"]), (0, "started"), msg=second)
            statuses = dict(db_query(wd, "SELECT id, run_status FROM cycles"))
            self.assertEqual(statuses[first["cycle_id"]], "abandoned")
            self.assertEqual(statuses[second["cycle_id"]], "running")

    def test_adopt_token_reuses_bootstrap_lease(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, slug="pending-topic", lifecycle="pending")
            bootstrap = begin_bootstrap(wd, topic_id, "2026-08-27T10:00:00Z")

            # t0 + 1100s: the bootstrap lease is still inside its 1200s window.
            code, out = start_run(wd, "2026-08-27T10:18:20Z", "0", "--adopt-token", bootstrap["token"])
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            self.assertEqual(out["run_token"], bootstrap["token"])
            self.assertEqual(out["run_id"], bootstrap["run_id"])
            self.assertEqual(out["epoch"], bootstrap["epoch"])
            self.assertEqual(out["topic"]["id"], topic_id)

            # Adoption never bumps the epoch and never replaces the lease...
            self.assertEqual(setting(wd, "fencing_epoch"), str(bootstrap["epoch"]))
            self.assertEqual(lease_row(wd)[3], hashlib.sha256(bootstrap["token"].encode()).hexdigest())
            # ...but start-run does restore its window, capped at the deadline.
            self.assertEqual(lease_row(wd)[5], "2026-08-27T10:38:20Z")
            self.assertEqual(lease_row(wd)[6], "2026-08-27T11:00:00Z")

            # The bootstrap cycle and lane are reused, not duplicated.
            self.assertEqual(out["cycle_id"], bootstrap["cycle_id"])
            self.assertEqual(out["lane"]["lane_id"], bootstrap["lane_id"])
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 1)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycle_lanes")[0][0], 1)
            self.assertEqual(
                out["lane"]["incoming_dir"],
                os.path.join(
                    wd, "topics", "pending-topic", "cycles", str(bootstrap["cycle_id"]),
                    "incoming", bootstrap["lane_id"],
                ),
            )

            # The lane token is rotated: the one topic --action=begin handed out
            # no longer opens the lane, the freshly returned one does.
            stored = db_query(
                wd, "SELECT token_hash FROM cycle_lanes WHERE lane_id = ?", (bootstrap["lane_id"],)
            )[0][0]
            self.assertNotEqual(out["lane"]["lane_token"], bootstrap["lane_token"])
            self.assertNotEqual(stored, hashlib.sha256(bootstrap["lane_token"].encode()).hexdigest())
            self.assertEqual(stored, hashlib.sha256(out["lane"]["lane_token"].encode()).hexdigest())

    def test_adopt_token_rejects_a_foreign_token(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, slug="pending-topic", lifecycle="pending")
            bootstrap = begin_bootstrap(wd, topic_id, "2026-08-27T10:00:00Z")
            code, out = start_run(wd, "2026-08-27T10:01:00Z", "0", "--adopt-token", "a" * 32)
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "stale_token")
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 1)
            # The bootstrap lane token survives a refused adoption.
            self.assertEqual(
                db_query(wd, "SELECT token_hash FROM cycle_lanes WHERE lane_id = ?", (bootstrap["lane_id"],))[0][0],
                hashlib.sha256(bootstrap["lane_token"].encode()).hexdigest(),
            )

    def test_adopt_without_a_bootstrap_cycle_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd, slug="pending-topic", lifecycle="pending")
            conn = watch_state.open_db(wd)
            try:
                with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                    _, token, _ = watch_state.acquire_lease(conn, "run", 1200)
            finally:
                conn.close()
            code, out = start_run(wd, "2026-08-27T10:01:00Z", "0", "--adopt-token", token)
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "no_cycle")
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 0)
            # A refused adoption keeps the bootstrap lease; only topic abort
            # and finalize-run --failed give it back.
            self.assertIsNotNone(lease_row(wd))

    def test_finalize_writes_digest_from_findings(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            add_findings(
                wd,
                out["cycle_id"],
                [("EU AI Act", "Article 6 obligations move to August 2027."),
                 ("Vendor changelog", "Model card now lists a new evaluation suite.")],
            )

            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"], "--preflight", "ok"
                )
            self.assertEqual((code, final["status"]), (0, "finalized"), msg=final)
            self.assertEqual(final["digest_path"], os.path.join(wd, "runs", out["run_id"], "digest.md"))
            self.assertEqual(stat.S_IMODE(os.stat(final["digest_path"]).st_mode), 0o600)
            content = read_text(final["digest_path"])
            self.assertIn(f"# Watch digest {out['run_id']}", content)
            self.assertIn("2026-08-27T10:12:00Z", content)
            self.assertIn("- [EU AI Act] Article 6 obligations move to August 2027.", content)
            self.assertIn("- [Vendor changelog] Model card now lists a new evaluation suite.", content)
            self.assertEqual(final["response_text"], content.split("\n\n", 2)[2].rstrip("\n"))

            cycle = db_query(
                wd, "SELECT run_status, finished_at, digest_path, digest_hash FROM cycles WHERE id = ?",
                (out["cycle_id"],),
            )[0]
            expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            self.assertEqual(cycle, ("finalized", "2026-08-27T10:12:00Z", final["digest_path"], expected_hash))
            self.assertIsNone(lease_row(wd))

    def test_digest_lists_only_reportable_findings(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            add_findings(wd, out["cycle_id"], [("Vendor blog", "Restates a fact already held.")], "confirmation")
            add_findings(wd, out["cycle_id"], [("Press release", "Unrelated marketing copy.")], "irrelevant")
            add_findings(wd, out["cycle_id"], [("Regulator", "Deadline moved to August 2027.")], "new_fact")

            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"], "--preflight", "ok"
                )
            self.assertEqual(code, 0, msg=final)
            self.assertEqual(final["response_text"], "- [Regulator] Deadline moved to August 2027.")
            content = read_text(final["digest_path"])
            self.assertNotIn("Vendor blog", content)
            self.assertNotIn("Press release", content)
            # The unreportable rows stay auditable in the database.
            self.assertEqual(
                db_query(wd, "SELECT COUNT(*) FROM cycle_findings WHERE cycle_id = ?", (out["cycle_id"],))[0][0],
                3,
            )

    def test_finalize_with_no_findings_says_so(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            mark_applied(wd, out["cycle_id"])       # applied, and nothing to report
            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"], "--preflight", "ok"
                )
            self.assertEqual((code, final["status"]), (0, "finalized"), msg=final)
            self.assertEqual(final["response_text"], "No reportable findings.")

    def test_failed_finalize_clears_lease_without_digest(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            with env(WATCH_STATE_NOW="2026-08-27T10:05:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"], "--failed", "--preflight", "ok"
                )
            self.assertEqual(code, 0)
            self.assertEqual(final["status"], "failed")
            self.assertIsNone(final["digest_path"])
            self.assertEqual(final["response_mode"], "report")
            self.assertTrue(final["response_text"])
            self.assertFalse(os.path.exists(os.path.join(wd, "runs")))
            self.assertIsNone(lease_row(wd))
            cycle = db_query(
                wd, "SELECT run_status, digest_path, finished_at FROM cycles WHERE id = ?", (out["cycle_id"],)
            )[0]
            self.assertEqual(cycle, ("failed", None, "2026-08-27T10:05:00Z"))

    def test_failed_finalize_clears_a_bootstrap_lease_with_no_cycle(self):
        # topic --action=begin holds the lease before any cycle exists; a
        # failed initialization must still give it back (spec section 8.1).
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            conn = watch_state.open_db(wd)
            try:
                with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                    _, token, _ = watch_state.acquire_lease(conn, "run", 1200)
            finally:
                conn.close()

            with env(WATCH_STATE_NOW="2026-08-27T10:02:00Z"):
                code, final = run_cli("finalize-run", "--workdir", wd, "--run-token", token, "--failed")
            self.assertEqual((code, final["status"]), (0, "failed"), msg=final)
            self.assertIsNone(final["digest_path"])
            self.assertIsNone(lease_row(wd))

    def test_finalize_without_cycle_refuses_to_invent_a_digest(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            conn = watch_state.open_db(wd)
            try:
                with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                    _, token, _ = watch_state.acquire_lease(conn, "run", 1200)
            finally:
                conn.close()

            with env(WATCH_STATE_NOW="2026-08-27T10:02:00Z"):
                code, refused = run_cli("finalize-run", "--workdir", wd, "--run-token", token)
            self.assertEqual(code, 1)
            self.assertEqual(refused["code"], "no_cycle")
            self.assertFalse(os.path.exists(os.path.join(wd, "runs")))
            self.assertIsNotNone(lease_row(wd))

    def test_finalize_refuses_a_cycle_that_was_never_applied(self):
        # Skipping apply-cycle used to finalize the run anyway: a "No
        # reportable findings." digest over snapshots nobody adjudicated, a
        # cycle with NULL health, and no way back -- the lease was gone, so
        # apply-cycle could never run.
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)

            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, refused = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"],
                    "--preflight", "ok",
                )
            self.assertEqual((code, refused["code"]), (1, "cycle_not_applied"))
            # Refused means nothing happened: no digest, and the lease is still
            # the caller's, so apply-cycle is still reachable.
            self.assertFalse(os.path.exists(os.path.join(wd, "runs")))
            self.assertIsNotNone(lease_row(wd))
            self.assertEqual(
                db_query(wd, "SELECT run_status FROM cycles WHERE id = ?", (out["cycle_id"],)),
                [("running",)],
            )

            # Applied, the same call goes through.
            mark_applied(wd, out["cycle_id"])
            with env(WATCH_STATE_NOW="2026-08-27T10:13:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"],
                    "--preflight", "ok",
                )
            self.assertEqual((code, final["status"]), (0, "finalized"), msg=final)

    def test_failed_finalize_accepts_a_cycle_that_was_never_applied(self):
        # The other half of the rule: --failed is exactly the outcome for a
        # pass that never got to adjudicate anything.
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            self.assertEqual((code, out["status"]), (0, "started"), msg=out)
            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"],
                    "--failed", "--preflight", "ok",
                )
            self.assertEqual((code, final["status"]), (0, "failed"), msg=final)
            self.assertIsNone(lease_row(wd))

    def test_second_finalize_refused_already_finalized(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            add_topic(wd)
            code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
            add_findings(wd, out["cycle_id"], [("Source", "Something moved.")])
            with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                code, final = run_cli("finalize-run", "--workdir", wd, "--run-token", out["run_token"])
            self.assertEqual(code, 0, msg=final)
            digest = final["digest_path"]
            before = read_text(digest)

            add_findings(wd, out["cycle_id"], [("Late", "Should never reach the digest.")])
            with env(WATCH_STATE_NOW="2026-08-27T10:13:00Z"):
                code, refused = run_cli("finalize-run", "--workdir", wd, "--run-token", out["run_token"])
            self.assertEqual(code, 1)
            self.assertEqual(refused["code"], "already_finalized")
            self.assertEqual(read_text(digest), before)
            self.assertNotIn("Late", before)

            # A failed run is equally terminal.
            with env(WATCH_STATE_NOW="2026-08-27T10:14:00Z"):
                code, refused = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", out["run_token"], "--failed"
                )
            self.assertEqual(code, 1)
            self.assertEqual(refused["code"], "already_finalized")

    def test_response_mode_matrix(self):
        cases = [
            ("complete", "quiet", "ok", "silent"),
            ("complete", "findings", "ok", "report"),
            ("complete", "quiet", "failed", "report"),
            ("complete", "quiet", "unknown", "report"),
            ("partial", "quiet", "ok", "report"),
            (None, None, "ok", "report"),
        ]
        for health, outcome, preflight, expected in cases:
            with self.subTest(health=health, outcome=outcome, preflight=preflight):
                with tempfile.TemporaryDirectory() as d:
                    wd = init_workdir(d)
                    add_topic(wd)
                    code, out = start_run(wd, "2026-08-27T10:00:00Z", "0", "--scheduler-execution-id", "e1")
                    self.assertEqual((code, out["status"]), (0, "started"), msg=out)
                    set_cycle_outcome(wd, out["cycle_id"], health, outcome)
                    with env(WATCH_STATE_NOW="2026-08-27T10:12:00Z"):
                        code, final = run_cli(
                            "finalize-run", "--workdir", wd, "--run-token", out["run_token"],
                            "--preflight", preflight,
                        )
                    self.assertEqual(code, 0, msg=final)
                    self.assertEqual(final["response_mode"], expected, msg=final)
                    if expected == "silent":
                        self.assertEqual(final["response_text"], "")
                    else:
                        self.assertTrue(final["response_text"])
                    # The digest is written either way; silence is a delivery choice.
                    self.assertTrue(os.path.exists(final["digest_path"]))


class TestTopic(unittest.TestCase):
    """A command that takes the lease under a pinned clock persists a pinned
    expiry, so every follow-up command it authorizes has to be pinned too --
    inside that lease window. Left on the real clock, the follow-up passes
    only while the wall clock happens to sit before the pinned expiry.
    """

    def test_begin_creates_pending_topic_with_lease_and_lane(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "What changed in QUIC?"
                )
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["slug"], "what-changed-in-quic")
            self.assertEqual(len(out["run_token"]), 32)
            self.assertEqual(out["epoch"], 1)
            self.assertEqual(
                out["brief"], {"question": "What changed in QUIC?", "facts": [], "extract_cap": 3}
            )

            lane = out["lane"]
            self.assertEqual(sorted(lane), ["incoming_dir", "lane_id", "lane_token"])
            self.assertTrue(os.path.isdir(lane["incoming_dir"]))
            self.assertEqual(
                lane["incoming_dir"],
                os.path.join(
                    wd, "topics", "what-changed-in-quic", "cycles", str(out["cycle_id"]), "incoming",
                    lane["lane_id"],
                ),
            )
            topic_dir = os.path.join(wd, "topics", "what-changed-in-quic")
            self.assertEqual(stat.S_IMODE(os.stat(topic_dir).st_mode), 0o700)

            topic_row = db_query(
                wd, "SELECT slug, lifecycle, question FROM topics WHERE id = ?", (out["topic_id"],)
            )[0]
            self.assertEqual(topic_row, ("what-changed-in-quic", "pending", "What changed in QUIC?"))
            self.assertEqual(
                db_query(wd, "SELECT COUNT(*) FROM cycles WHERE id = ?", (out["cycle_id"],))[0][0], 1
            )
            self.assertEqual(
                db_query(wd, "SELECT COUNT(*) FROM cycle_lanes WHERE lane_id = ?", (lane["lane_id"],))[0][0],
                1,
            )
            self.assertEqual(
                json.loads(setting(wd, "topic_bootstrap")),
                {"topic_id": out["topic_id"], "action": "creating"},
            )
            self.assertEqual(
                lease_row(wd)[3], hashlib.sha256(out["run_token"].encode()).hexdigest()
            )

    def test_begin_refused_while_topic_pending_or_active(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, first = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "First question"
                )
            self.assertEqual(code, 0, msg=first)

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "Second question"
                )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "topic_exists")
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM topics")[0][0], 1)

        with tempfile.TemporaryDirectory() as d2:
            wd2 = init_workdir(d2)
            add_topic(wd2, lifecycle="active")
            code, out = run_cli(
                "topic", "--workdir", wd2, "--action", "begin", "--question", "Another question"
            )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "topic_exists")

    def test_slug_derivation_pinned(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "What's new in QUIC?"
                )
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["slug"], "what-s-new-in-quic")

    def test_invalid_explicit_slug_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "begin",
                    "--question", "Q", "--slug", "Not Valid!",
                )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "invalid_slug")
            self.assertIsNone(lease_row(wd))
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM topics")[0][0], 0)

    def test_activate_before_applied_cycle_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, begin = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "Q1"
                )
            self.assertEqual(code, 0, msg=begin)

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "activate",
                    "--run-token", begin["run_token"], "--topic", str(begin["topic_id"]),
                )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "not_applied")
            self.assertEqual(
                db_query(wd, "SELECT lifecycle FROM topics WHERE id = ?", (begin["topic_id"],))[0][0],
                "pending",
            )

    def test_activate_happy_path_flips_to_active_and_clears_bootstrap(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, begin = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "Q1"
                )
            self.assertEqual(code, 0, msg=begin)
            conn = watch_state.open_db(wd)
            try:
                conn.execute("UPDATE cycles SET applied = 1 WHERE id = ?", (begin["cycle_id"],))
            finally:
                conn.close()

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "activate",
                    "--run-token", begin["run_token"], "--topic", str(begin["topic_id"]),
                )
            self.assertEqual((code, out), (0, {"status": "active"}))
            self.assertEqual(
                db_query(wd, "SELECT lifecycle FROM topics WHERE id = ?", (begin["topic_id"],))[0][0],
                "active",
            )
            self.assertIsNone(setting(wd, "topic_bootstrap"))

    def test_abort_removes_rows_and_directory(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, begin = run_cli(
                    "topic", "--workdir", wd, "--action", "begin", "--question", "Q1"
                )
            self.assertEqual(code, 0, msg=begin)
            topic_dir = os.path.join(wd, "topics", begin["slug"])
            self.assertTrue(os.path.isdir(topic_dir))

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "abort",
                    "--run-token", begin["run_token"], "--topic", str(begin["topic_id"]),
                )
            self.assertEqual((code, out), (0, {"status": "aborted"}))
            self.assertFalse(os.path.exists(topic_dir))
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM topics")[0][0], 0)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], 0)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycle_lanes")[0][0], 0)
            self.assertIsNone(setting(wd, "topic_bootstrap"))
            # Abort does not clear the lease -- the caller runs finalize-run --failed.
            self.assertIsNotNone(lease_row(wd))

    def test_remove_without_confirmed_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, lifecycle="active")
            code, out = run_cli(
                "topic", "--workdir", wd, "--action", "remove", "--topic", str(topic_id)
            )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "confirmation_required")
            self.assertIsNone(lease_row(wd))
            self.assertEqual(
                db_query(wd, "SELECT lifecycle FROM topics WHERE id = ?", (topic_id,))[0][0], "active"
            )

    def test_remove_marks_deleting_then_commit_deletes(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, slug="topic-one", lifecycle="active")
            os.makedirs(os.path.join(wd, "topics", "topic-one"), mode=0o700)

            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "remove",
                    "--topic", str(topic_id), "--confirmed",
                )
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["status"], "deleting")
            self.assertEqual(len(out["run_token"]), 32)
            self.assertEqual(
                db_query(wd, "SELECT lifecycle FROM topics WHERE id = ?", (topic_id,))[0][0], "deleting"
            )
            self.assertEqual(
                json.loads(setting(wd, "topic_bootstrap")), {"topic_id": topic_id, "action": "removing"}
            )

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, final = run_cli(
                    "topic", "--workdir", wd, "--action", "remove",
                    "--topic", str(topic_id), "--commit", "--run-token", out["run_token"],
                )
            self.assertEqual((code, final), (0, {"status": "removed"}))
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM topics")[0][0], 0)
            self.assertFalse(os.path.exists(os.path.join(wd, "topics", "topic-one")))
            self.assertIsNone(setting(wd, "topic_bootstrap"))
            self.assertIsNone(lease_row(wd))

    def test_remove_commit_refused_when_cron_still_registered(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            topic_id = add_topic(wd, slug="topic-one", lifecycle="active")
            conn = watch_state.open_db(wd)
            try:
                watch_state.set_setting(conn, "cron_registration", "registered")
            finally:
                conn.close()

            with env(WATCH_STATE_NOW="2026-08-27T10:00:00Z"):
                code, begin = run_cli(
                    "topic", "--workdir", wd, "--action", "remove",
                    "--topic", str(topic_id), "--confirmed",
                )
            self.assertEqual(code, 0, msg=begin)

            with env(WATCH_STATE_NOW="2026-08-27T10:01:00Z"):
                code, out = run_cli(
                    "topic", "--workdir", wd, "--action", "remove",
                    "--topic", str(topic_id), "--commit", "--run-token", begin["run_token"],
                )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "cron_still_registered")
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM topics")[0][0], 1)

    def test_remove_unknown_topic_refused(self):
        with tempfile.TemporaryDirectory() as d:
            wd = init_workdir(d)
            code, out = run_cli(
                "topic", "--workdir", wd, "--action", "remove",
                "--topic", "999", "--confirmed",
            )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "unknown_topic")
            self.assertIsNone(lease_row(wd))


if __name__ == "__main__":
    unittest.main()
