"""Task 4: lane sealing state machine, registered extraction, quarantine,
and cycle-artifact cleanup (spec section 4).

The fault matrix is the core of this file: every named checkpoint is crashed
into, the intermediate state is asserted, and the SAME command is then re-run
with the fault cleared to prove the sealing state machine converges without
ever restoring a child token.
"""

import json
import os
import sys
import tempfile
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import watch_state

from test_watch_state import db_query, env, init_workdir, lease_row, mark_applied, run_cli

_is_real_dir = watch_state._is_real_dir

# Cleanup tests pin the clock. They pin it into the PAST on purpose: the lease
# is taken against the real clock in setUp, so a pinned "now" that precedes it
# can never look expired, whatever time of day the suite runs at.
SEAL_AT = "2020-01-01T00:00:00Z"
SEAL_LATER = "2020-01-01T00:05:00Z"
WITHIN_RETENTION = "2020-01-05T00:00:00Z"
PAST_RETENTION = "2020-01-12T00:00:00Z"
# Two scheduled passes far enough apart that the first one's lease (T + 600 s
# at T = 600) has expired by the time the second one asks for it.
NEXT_PASS = "2020-01-01T00:25:00Z"


def far_future():
    """A pinned 'now' that is certainly past the lease the caller is holding.

    Used only to close a lease window mid-command. It is derived from the
    clock the lease was taken against -- these cases open theirs against the
    wall clock -- because a literal instant silently stops expiring anything
    the day it becomes the past.
    """
    return watch_state._add_seconds(watch_state.now_iso(), 2 * watch_state.LEASE_DEADLINE_SECONDS)


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------

def begin_topic(tmp, slug="topic-one", now=None):
    """init + topic --action=begin: a pending topic with one open lane.

    `now` pins the clock for the begin call, which is what fixes the lease
    window every follow-up command has to sit inside. Callers that leave it
    None take the real clock and must pin their follow-ups into the past.
    """
    wd = init_workdir(tmp)
    with env(WATCH_STATE_NOW=now):
        code, out = run_cli(
            "topic", "--workdir", wd, "--action", "begin", "--question", "What changed?",
            "--slug", slug,
        )
    assert code == 0, out
    return wd, out


def register(wd, lane_token, url):
    return run_cli("register-extract", "--workdir", wd, "--lane-token", lane_token, "--url", url)


def ingest(wd, run_token, cycle_id, *lane_status, fault=None, now=None):
    argv = ["ingest-extracts", "--workdir", wd, "--run-token", run_token, "--cycle", str(cycle_id)]
    for pair in lane_status:
        argv += ["--lane-status", pair]
    with env(WATCH_STATE_FAULT=fault, WATCH_STATE_NOW=now):
        return run_cli(*argv)


def write_file(path, data=b"an extracted paragraph"):
    with open(path, "wb") as handle:
        handle.write(data)


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def lane_row(wd, lane_id):
    rows = db_query(
        wd,
        "SELECT seal_state, join_status, expected_paths, token_hash, sealed_at"
        " FROM cycle_lanes WHERE lane_id = ?",
        (lane_id,),
    )
    return rows[0]


def extract_rows(wd):
    return db_query(
        wd,
        "SELECT id, handle, filename, state, reason, size_bytes, content_hash, snapshot_z,"
        " quarantine_name FROM cycle_extracts ORDER BY id",
    )


def by_handle(wd, handle):
    for row in extract_rows(wd):
        if row[1] == handle:
            return row
    return None


def set_run_status(wd, cycle_id, status):
    conn = watch_state.open_db(wd)
    try:
        conn.execute("UPDATE cycles SET run_status = ? WHERE id = ?", (status, cycle_id))
    finally:
        conn.close()


def set_seal_state(wd, lane_id, seal_state):
    conn = watch_state.open_db(wd)
    try:
        conn.execute("UPDATE cycle_lanes SET seal_state = ? WHERE lane_id = ?", (seal_state, lane_id))
    finally:
        conn.close()


def add_cycle(wd, slug, topic_id, run_id, run_token):
    """A second cycle + open lane for the same run, so cleanup tests can hold
    two independently timestamped quarantine artifacts.
    """
    conn = watch_state.open_db(wd)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cycle_id, lane_id, lane_token = watch_state.create_cycle(conn, topic_id, run_id, run_token, None)
        conn.execute("COMMIT")
    finally:
        conn.close()
    incoming = watch_state.incoming_dir(wd, slug, cycle_id, lane_id)
    os.makedirs(incoming, mode=0o700)
    return {"cycle_id": cycle_id, "lane_id": lane_id, "lane_token": lane_token, "incoming": incoming}


def run_cleanup(wd, now=None):
    conn = watch_state.open_db(wd)
    try:
        with env(WATCH_STATE_NOW=now):
            return watch_state.cleanup(conn, wd)
    finally:
        conn.close()


def _path_size(path):
    return os.lstat(path).st_size


def snapshot_tree(root):
    """path -> (size, mtime_ns) for every entry under root, links included."""
    seen = {}
    for current, dirs, files in os.walk(root):
        for name in list(dirs) + list(files):
            path = os.path.join(current, name)
            info = os.lstat(path)
            seen[path] = (info.st_size, info.st_mtime_ns)
    return seen


class LaneCase(unittest.TestCase):
    """A pending topic with one open discovery lane, ready to register into."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wd, begin = begin_topic(self.tmp.name)
        self.topic_id = begin["topic_id"]
        self.run_id = begin["run_id"]
        self.run_token = begin["run_token"]
        self.cycle_id = begin["cycle_id"]
        self.lane_id = begin["lane"]["lane_id"]
        self.lane_token = begin["lane"]["lane_token"]
        self.incoming = begin["lane"]["incoming_dir"]
        self.cycle_dir = os.path.dirname(os.path.dirname(self.incoming))
        self.sealed = os.path.join(self.cycle_dir, "sealed", self.lane_id)
        self.quarantine = os.path.join(self.cycle_dir, "quarantine")

    def register_files(self, bodies):
        """Register one extract per body; a body of None registers without
        writing anything (the 'registered but missing' case).
        """
        paths = []
        for n, body in enumerate(bodies):
            code, out = register(self.wd, self.lane_token, f"https://example.com/doc{n}")
            self.assertEqual(code, 0, out)
            if body is not None:
                write_file(out["path"], body)
            paths.append(out["path"])
        return paths

    def seal(self, status="joined_success", **kwargs):
        return ingest(self.wd, self.run_token, self.cycle_id, f"{self.lane_id}={status}", **kwargs)

    def quarantined_names(self):
        return sorted(os.listdir(self.quarantine)) if os.path.isdir(self.quarantine) else []

    def _quarantine_one(self, body=b"unregistered bytes", now=None):
        """Seal the lane with one unregistered artifact; returns its row."""
        write_file(os.path.join(self.incoming, "surprise.md"), body)
        code, out = self.seal(now=now)
        self.assertEqual(code, 0, out)
        return [r for r in extract_rows(self.wd) if r[3] == "quarantined"][0]

    def _reclaimable_artifact(self, run_status="finalized"):
        """One quarantined artifact of a terminal cycle, old enough that
        cleanup wants to delete it at PAST_RETENTION. Returns its path.
        """
        row = self._quarantine_one(now=SEAL_AT)
        set_run_status(self.wd, self.cycle_id, run_status)
        return os.path.join(self.quarantine, row[8])

    def _activate_topic_for_start_run(self):
        conn = watch_state.open_db(self.wd)
        try:
            conn.execute("UPDATE topics SET lifecycle = 'active' WHERE id = ?", (self.topic_id,))
            conn.execute("DELETE FROM leases")
        finally:
            conn.close()


# ------------------------------------------------------------------
# register-extract
# ------------------------------------------------------------------

class TestRegister(LaneCase):
    def test_canonicalization_pairs(self):
        pairs = [
            ("HTTPS://Example.COM:443/a#frag", "https://example.com/a"),
            ("HTTP://Example.COM:80/a", "http://example.com/a"),
            ("https://example.com:8443/a?q=Z#x", "https://example.com:8443/a?q=Z"),
            ("HTTP://EXAMPLE.com/Case/Path", "http://example.com/Case/Path"),
            ("https://example.com/a?b=1&c=2", "https://example.com/a?b=1&c=2"),
        ]
        for raw, expected in pairs:
            with self.subTest(raw=raw):
                self.assertEqual(watch_state.canonicalize_url(raw), expected)

    def test_non_http_schemes_refused(self):
        for raw in ("ftp://example.com/x", "file:///etc/passwd", "javascript:alert(1)", "/etc/passwd"):
            with self.subTest(raw=raw):
                with self.assertRaises(watch_state.WatchError) as caught:
                    watch_state.canonicalize_url(raw)
                self.assertEqual(caught.exception.code, "invalid_url")
        code, out = register(self.wd, self.lane_token, "file:///etc/passwd")
        self.assertEqual((code, out["code"]), (1, "invalid_url"))
        self.assertEqual(extract_rows(self.wd), [])

    def test_urls_with_credentials_are_refused(self):
        for raw in (
            "https://user:pass@example.com/a",
            "https://user@example.com/a",
            "https://evil.com@good.com/a",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(watch_state.WatchError) as caught:
                    watch_state.canonicalize_url(raw)
                self.assertEqual(caught.exception.code, "invalid_url")
        code, out = register(self.wd, self.lane_token, "https://user:pass@example.com/a")
        self.assertEqual((code, out["code"]), (1, "invalid_url"))
        self.assertEqual(extract_rows(self.wd), [])

    def test_handles_and_paths_are_helper_generated(self):
        for n in (1, 2, 3):
            code, out = register(self.wd, self.lane_token, f"https://example.com/doc{n}")
            self.assertEqual(code, 0, out)
            self.assertEqual(out["handle"], f"x{n}")
            self.assertEqual(out["path"], os.path.join(self.incoming, f"extract-{n}.md"))
        self.assertEqual([row[3] for row in extract_rows(self.wd)], ["registered"] * 3)

    def test_same_url_returns_same_handle(self):
        code, first = register(self.wd, self.lane_token, "HTTPS://Example.com/dup#frag")
        self.assertEqual(code, 0, first)
        code, again = register(self.wd, self.lane_token, "https://example.com/dup")
        self.assertEqual(code, 0, again)
        self.assertEqual(first, again)
        self.assertEqual(len(extract_rows(self.wd)), 1)

    def test_cap_refuses_a_fourth_distinct_url(self):
        for n in range(watch_state.DISCOVERY_EXTRACT_CAP):
            code, _ = register(self.wd, self.lane_token, f"https://example.com/doc{n}")
            self.assertEqual(code, 0)
        code, out = register(self.wd, self.lane_token, "https://example.com/one-too-many")
        self.assertEqual((code, out["code"]), (1, "extract_cap"))
        self.assertEqual(len(extract_rows(self.wd)), watch_state.DISCOVERY_EXTRACT_CAP)

    def test_traversal_inside_the_url_stays_data(self):
        hostile = "https://example.com/../../../../etc/passwd"
        code, out = register(self.wd, self.lane_token, hostile)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["path"], os.path.join(self.incoming, "extract-1.md"))
        self.assertEqual(os.path.dirname(out["path"]), self.incoming)
        self.assertEqual(db_query(self.wd, "SELECT canonical_url FROM cycle_extracts")[0][0], hostile)

    def test_unknown_lane_token_refused(self):
        code, out = register(self.wd, "0" * 32, "https://example.com/a")
        self.assertEqual((code, out["code"]), (1, "stale_token"))


# ------------------------------------------------------------------
# Sealing state machine + fault matrix
# ------------------------------------------------------------------

class TestSealingFaults(LaneCase):
    def _run_to_registered(self, bodies=(b"alpha bytes", b"beta bytes")):
        self.register_files(list(bodies))
        return list(bodies)

    def _assert_converged(self, bodies):
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealed")
        self.assertFalse(os.path.exists(self.incoming))
        rows = extract_rows(self.wd)
        self.assertEqual([row[3] for row in rows], ["snapshotted"] * len(bodies))
        for row, body in zip(rows, bodies):
            self.assertEqual(zlib.decompress(row[7]), body)
            self.assertEqual(row[5], len(body))
        # source bytes are gone once their snapshot is committed
        self.assertEqual(os.listdir(self.sealed), [])

    def test_crash_after_sealing_commit_converges(self):
        bodies = self._run_to_registered()
        code, out = self.seal(fault="seal_after_db_sealing")
        self.assertEqual((code, out["code"]), (1, "fault"))

        seal_state, join_status, expected, token_hash, sealed_at = lane_row(self.wd, self.lane_id)
        self.assertEqual(seal_state, "sealing")
        self.assertEqual(join_status, "joined_success")
        self.assertEqual(json.loads(expected), ["extract-1.md", "extract-2.md"])
        self.assertIsNone(token_hash)
        self.assertIsNone(sealed_at)
        self.assertTrue(os.path.isdir(self.incoming))
        self.assertFalse(os.path.exists(self.sealed))

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"][self.lane_id], "sealed")
        self._assert_converged(bodies)

    def test_crash_after_rename_converges(self):
        bodies = self._run_to_registered()
        code, out = self.seal(fault="seal_after_rename")
        self.assertEqual((code, out["code"]), (1, "fault"))

        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealing")
        self.assertFalse(os.path.exists(self.incoming))
        self.assertTrue(os.path.isdir(self.sealed))
        self.assertEqual([row[3] for row in extract_rows(self.wd)], ["registered"] * 2)

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self._assert_converged(bodies)

    def test_crash_after_quarantine_journal_converges(self):
        self.register_files([b"alpha bytes"])
        write_file(os.path.join(self.incoming, "surprise.md"), b"unregistered bytes")

        code, out = self.seal(fault="quarantine_mid")
        self.assertEqual((code, out["code"]), (1, "fault"))
        rows = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual(len(rows), 1)
        journaled = rows[0][8]
        self.assertIsNotNone(journaled)
        self.assertNotEqual(journaled, "surprise.md")
        # journal committed, bytes not yet moved
        self.assertTrue(os.path.exists(os.path.join(self.sealed, "surprise.md")))
        self.assertNotIn(journaled, self.quarantined_names())

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["quarantined"], 1)
        self.assertEqual([row[8] for row in extract_rows(self.wd) if row[3] == "quarantined"], [journaled])
        self.assertEqual(self.quarantined_names(), [journaled])
        self.assertEqual(read_bytes(os.path.join(self.quarantine, journaled)), b"unregistered bytes")
        self.assertEqual(os.listdir(self.sealed), [])

    def test_late_register_after_seal_refused(self):
        self.register_files([b"alpha bytes"])
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        code, out = register(self.wd, self.lane_token, "https://example.com/late")
        self.assertEqual((code, out["code"]), (1, "lane_sealed"))
        self.assertEqual(len(extract_rows(self.wd)), 1)

    def test_late_register_during_sealing_refused(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_db_sealing")
        code, out = register(self.wd, self.lane_token, "https://example.com/late")
        self.assertEqual((code, out["code"]), (1, "lane_sealed"))

    def test_expected_paths_is_the_only_filename_authority(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_db_sealing")
        # A registration that appears after the expected paths were frozen is
        # not evidence, however well-formed the row looks.
        conn = watch_state.open_db(self.wd)
        try:
            conn.execute(
                "INSERT INTO cycle_extracts (cycle_id, lane_id, kind, handle, canonical_url,"
                " filename, state, created_at) VALUES (?, ?, 'file', 'x9',"
                " 'https://example.com/smuggled', 'extract-9.md', 'registered', ?)",
                (self.cycle_id, self.lane_id, SEAL_AT),
            )
        finally:
            conn.close()
        write_file(os.path.join(self.incoming, "extract-9.md"), b"smuggled bytes")

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        smuggled = by_handle(self.wd, "x9")
        self.assertNotEqual(smuggled[3], "snapshotted")
        self.assertIsNone(smuggled[7])
        quarantined = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual([row[2] for row in quarantined], ["extract-9.md"])
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")
        self.assertEqual(os.listdir(self.sealed), [])

    def test_late_writer_bytes_inadmissible(self):
        self.register_files([b"original bytes"])
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        before = extract_rows(self.wd)

        late = os.path.join(self.sealed, "extract-1.md")
        write_file(late, b"tampered bytes")
        code, out = self.seal()
        self.assertEqual(code, 0, out)

        after = extract_rows(self.wd)
        self.assertEqual(before, after)
        self.assertEqual(len([row for row in after if row[3] == "snapshotted"]), 1)
        snapshot = zlib.decompress(after[0][7])
        self.assertEqual(snapshot, b"original bytes")
        self.assertNotEqual(snapshot, read_bytes(late))

    def test_expired_lease_stops_the_filesystem_phase(self):
        self.register_files([b"alpha bytes"])
        real_begin = watch_state._begin_sealing

        def expire_after_txn_a(*args, **kwargs):
            outcome = real_begin(*args, **kwargs)
            os.environ["WATCH_STATE_NOW"] = far_future()   # the lease window closes
            return outcome

        with env(WATCH_STATE_NOW=None):
            with mock.patch.object(watch_state, "_begin_sealing", expire_after_txn_a):
                code, out = self.seal()

        self.assertEqual((code, out["code"]), (1, "lease_expired"))
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealing")
        # nothing on disk moved: a fenced-out run must not reshape the lane
        self.assertTrue(os.path.isdir(self.incoming))
        self.assertFalse(os.path.exists(self.sealed))

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"][self.lane_id], "sealed")

    def test_expired_lease_stops_the_seal_before_it_commits(self):
        self.register_files([b"alpha bytes"])
        real_complete = watch_state._complete_pending_quarantines

        def expire_mid_reconcile(*args, **kwargs):
            os.environ["WATCH_STATE_NOW"] = far_future()  # expires during the fs phase
            return real_complete(*args, **kwargs)

        with env(WATCH_STATE_NOW=None):
            with mock.patch.object(
                watch_state, "_complete_pending_quarantines", expire_mid_reconcile
            ):
                code, out = self.seal()

        self.assertEqual((code, out["code"]), (1, "lease_expired"))
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealing")
        self.assertIsNone(by_handle(self.wd, "x1")[7])       # no snapshot committed
        self.assertEqual(by_handle(self.wd, "x1")[3], "registered")

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"][self.lane_id], "sealed")
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")

    def test_rename_lost_to_a_concurrent_pass_is_reabsorbed(self):
        self.register_files([b"alpha bytes"])
        real_rename = os.rename
        raced = []

        def racing_rename(source, destination, *args, **kwargs):
            if not raced and source == self.incoming:
                raced.append(True)
                real_rename(source, destination)         # the other pass wins
                raise FileNotFoundError(2, "No such file or directory", source)
            return real_rename(source, destination, *args, **kwargs)

        with mock.patch.object(watch_state.os, "rename", racing_rename):
            code, out = self.seal()

        self.assertEqual(code, 0, out)
        self.assertTrue(raced)
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")
        self.assertEqual([r for r in extract_rows(self.wd) if r[3] == "quarantined"], [])

    def test_stale_both_exist_read_invents_no_artifact(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_rename")     # lane sealing, incoming already moved
        real_is_real_dir = watch_state._is_real_dir
        stale = []

        def stale_probe(path):
            # The first look at the (already renamed away) incoming directory
            # answers from a read taken before the other pass finished.
            if path == self.incoming and not stale:
                stale.append(True)
                return True
            return real_is_real_dir(path)

        with mock.patch.object(watch_state, "_is_real_dir", stale_probe):
            code, out = self.seal()

        self.assertEqual(code, 0, out)
        self.assertTrue(stale)
        self.assertEqual([r for r in extract_rows(self.wd) if r[3] == "quarantined"], [])
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")

    def test_recovery_needs_no_lane_token(self):
        bodies = self._run_to_registered()
        self.seal(fault="seal_after_db_sealing")
        conn = watch_state.open_db(self.wd)
        try:
            self.assertEqual(watch_state.resume_sealing_lanes(conn, self.wd), 1)
        finally:
            conn.close()
        self._assert_converged(bodies)

    def test_finalize_run_resumes_a_stuck_lane(self):
        bodies = self._run_to_registered()
        self.seal(fault="seal_after_db_sealing")
        mark_applied(self.wd, self.cycle_id)
        code, out = run_cli("finalize-run", "--workdir", self.wd, "--run-token", self.run_token)
        self.assertEqual(code, 0, out)
        self._assert_converged(bodies)


# ------------------------------------------------------------------
# Quarantine matrix
# ------------------------------------------------------------------

class TestQuarantine(LaneCase):
    def test_unregistered_file_is_quarantined_under_a_generated_name(self):
        self.register_files([b"alpha bytes"])
        write_file(os.path.join(self.incoming, "child-chosen.md"), b"unregistered bytes")

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["quarantined"], 1)

        rows = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual(len(rows), 1)
        _, handle, filename, _, reason, size_bytes, content_hash, snapshot, qname = rows[0]
        self.assertIsNone(handle)
        self.assertEqual(filename, "child-chosen.md")  # child name kept as metadata only
        self.assertIsNotNone(reason)
        self.assertEqual(size_bytes, len(b"unregistered bytes"))
        self.assertIsNone(content_hash)
        self.assertIsNone(snapshot)
        self.assertNotEqual(qname, "child-chosen.md")
        self.assertEqual(self.quarantined_names(), [qname])
        self.assertEqual(os.listdir(self.sealed), [])

    def test_symlink_is_quarantined_and_never_followed(self):
        secret = os.path.join(self.tmp.name, "secret.txt")
        write_file(secret, b"do not read me")
        self.register_files([None])
        os.symlink(secret, os.path.join(self.incoming, "extract-1.md"))

        code, out = self.seal()
        self.assertEqual(code, 0, out)

        registered = by_handle(self.wd, "x1")
        self.assertEqual(registered[3], "missing")
        self.assertIsNone(registered[7])
        quarantined = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual(len(quarantined), 1)
        qname = quarantined[0][8]
        moved = os.path.join(self.quarantine, qname)
        self.assertTrue(os.path.islink(moved))
        self.assertEqual(read_bytes(secret), b"do not read me")
        self.assertEqual(
            db_query(self.wd, "SELECT COUNT(*) FROM cycle_extracts WHERE snapshot_z IS NOT NULL")[0][0], 0
        )

    def test_subdirectory_is_quarantined(self):
        self.register_files([b"alpha bytes"])
        nested = os.path.join(self.incoming, "nested")
        os.mkdir(nested)
        write_file(os.path.join(nested, "inside.md"), b"nested bytes")

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["quarantined"], 1)
        qname = [row[8] for row in extract_rows(self.wd) if row[3] == "quarantined"][0]
        self.assertTrue(os.path.isdir(os.path.join(self.quarantine, qname)))
        self.assertEqual(os.listdir(self.sealed), [])

    def test_registered_but_missing_is_recorded(self):
        self.register_files([b"alpha bytes", None])
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        states = {row[1]: row[3] for row in extract_rows(self.wd)}
        self.assertEqual(states, {"x1": "snapshotted", "x2": "missing"})
        self.assertEqual(by_handle(self.wd, "x2")[4], "file_absent")

    def test_oversized_file_is_invalid_without_snapshot(self):
        big = b"x" * (watch_state.MAX_EXTRACT_BYTES + 1)
        self.register_files([big])
        code, out = self.seal()
        self.assertEqual(code, 0, out)

        row = by_handle(self.wd, "x1")
        self.assertEqual(row[3], "invalid")
        self.assertEqual(row[4], "oversize")
        self.assertEqual(row[5], len(big))
        self.assertIsNone(row[7])
        # the bytes are detached rather than left where a later pass could read them
        self.assertEqual(os.listdir(self.sealed), [])
        self.assertEqual(self.quarantined_names(), [row[8]])

    def test_empty_and_undecodable_files_are_invalid(self):
        self.register_files([b"", b"\xff\xfe\x00binary"])
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        rows = {row[1]: (row[3], row[4]) for row in extract_rows(self.wd) if row[1]}
        self.assertEqual(rows["x1"], ("invalid", "empty"))
        self.assertEqual(rows["x2"], ("invalid", "not_utf8"))
        self.assertEqual(
            db_query(self.wd, "SELECT COUNT(*) FROM cycle_extracts WHERE snapshot_z IS NOT NULL")[0][0], 0
        )

    def test_unjoined_lane_takes_no_snapshots(self):
        self.register_files([b"alpha bytes"])
        write_file(os.path.join(self.incoming, "surprise.md"), b"unregistered bytes")

        code, out = self.seal(status="unjoined")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"][self.lane_id], "discarded")
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "discarded")
        self.assertEqual(
            db_query(self.wd, "SELECT COUNT(*) FROM cycle_extracts WHERE snapshot_z IS NOT NULL")[0][0], 0
        )
        states = sorted(row[3] for row in extract_rows(self.wd))
        self.assertEqual(states, ["quarantined", "quarantined"])
        # the detached directory keeps the bytes until cleanup reclaims them
        self.assertEqual(sorted(os.listdir(self.sealed)), ["extract-1.md", "surprise.md"])
        self.assertFalse(os.path.exists(self.incoming))

    def test_both_directories_quarantines_the_unexpected_source(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_rename")
        # a resurrected writer recreates the incoming directory after the rename
        os.makedirs(self.incoming, mode=0o700)
        write_file(os.path.join(self.incoming, "extract-1.md"), b"resurrected bytes")

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(self.incoming))
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")
        quarantined = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual(len(quarantined), 1)
        moved = os.path.join(self.quarantine, quarantined[0][8])
        self.assertTrue(os.path.isdir(moved))
        self.assertEqual(read_bytes(os.path.join(moved, "extract-1.md")), b"resurrected bytes")

    def test_planted_sealed_directory_survives_a_crash_after_the_rename(self):
        self.register_files([b"alpha bytes"])
        # The child plants something where the sealed lane directory will land,
        # so the journaled move and the rename both target the same path.
        os.makedirs(os.path.dirname(self.sealed), mode=0o700)
        os.symlink(self.tmp.name, self.sealed)

        code, out = self.seal(fault="seal_after_rename")
        self.assertEqual((code, out["code"]), (1, "fault"))
        self.assertTrue(_is_real_dir(self.sealed))
        planted = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual([row[2] for row in planted], [f"sealed/{self.lane_id}"])

        # Replaying that journal must not mistake the freshly renamed lane
        # directory for the artifact it already detached.
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")
        self.assertEqual(len([r for r in extract_rows(self.wd) if r[3] == "quarantined"]), 1)
        self.assertTrue(os.path.islink(os.path.join(self.quarantine, planted[0][8])))

    def test_recreated_stray_after_a_completed_move_is_a_new_artifact(self):
        self.register_files([b"alpha bytes"])
        write_file(os.path.join(self.incoming, "surprise.md"), b"first stray")
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        first = [row for row in extract_rows(self.wd) if row[3] == "quarantined"][0]

        # A lane back in 'sealing' whose writer recreates a name the helper
        # already detached: the recreated bytes are a second artifact, and the
        # ones already in quarantine are never overwritten.
        set_seal_state(self.wd, self.lane_id, "sealing")
        write_file(os.path.join(self.sealed, "surprise.md"), b"second stray")
        code, out = self.seal()
        self.assertEqual(code, 0, out)

        quarantined = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual(len(quarantined), 2)
        names = sorted(row[8] for row in quarantined)
        self.assertEqual(len(set(names)), 2)
        self.assertEqual(self.quarantined_names(), names)
        self.assertEqual(
            sorted(read_bytes(os.path.join(self.quarantine, name)) for name in names),
            [b"first stray", b"second stray"],
        )
        self.assertEqual(first[8], [row[8] for row in quarantined if row[0] == first[0]][0])

    def test_neither_directory_records_missing(self):
        self.register_files([b"alpha bytes"])
        os.remove(os.path.join(self.incoming, "extract-1.md"))
        os.rmdir(self.incoming)

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"][self.lane_id], "sealed")
        self.assertEqual(by_handle(self.wd, "x1")[3], "missing")

    def test_symlinked_lane_directory_is_never_scanned(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        write_file(os.path.join(outside, "extract-1.md"), b"planted bytes")
        self.register_files([None])
        os.rmdir(self.incoming)
        os.symlink(outside, self.incoming)

        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(by_handle(self.wd, "x1")[3], "missing")
        self.assertEqual(
            db_query(self.wd, "SELECT COUNT(*) FROM cycle_extracts WHERE snapshot_z IS NOT NULL")[0][0], 0
        )
        self.assertEqual(read_bytes(os.path.join(outside, "extract-1.md")), b"planted bytes")
        # the planted link is detached rather than left as the lane directory
        self.assertFalse(os.path.lexists(self.incoming))
        quarantined = [row for row in extract_rows(self.wd) if row[3] == "quarantined"]
        self.assertEqual([row[2] for row in quarantined], [f"incoming/{self.lane_id}"])
        self.assertTrue(os.path.islink(os.path.join(self.quarantine, quarantined[0][8])))
        self.assertEqual(sorted(os.listdir(outside)), ["extract-1.md"])


# ------------------------------------------------------------------
# Cleanup + status reporting
# ------------------------------------------------------------------

class TestCleanup(LaneCase):
    def test_expired_bytes_deleted_metadata_retained(self):
        row = self._quarantine_one(now=SEAL_AT)
        path = os.path.join(self.quarantine, row[8])
        set_run_status(self.wd, self.cycle_id, "finalized")

        self.assertEqual(run_cleanup(self.wd, now=WITHIN_RETENTION)["deleted"], 0)
        self.assertTrue(os.path.exists(path))

        result = run_cleanup(self.wd, now=PAST_RETENTION)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["bytes_reclaimed"], len(b"unregistered bytes"))
        self.assertFalse(os.path.exists(path))
        kept = [r for r in extract_rows(self.wd) if r[3] == "quarantined"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0][5], len(b"unregistered bytes"))

    def test_discarded_lane_bytes_expire(self):
        self.register_files([b"alpha bytes"])
        code, out = self.seal(status="unjoined", now=SEAL_AT)
        self.assertEqual(code, 0, out)
        set_run_status(self.wd, self.cycle_id, "abandoned")

        self.assertTrue(os.path.isdir(self.sealed))
        run_cleanup(self.wd, now=PAST_RETENTION)
        self.assertFalse(os.path.exists(self.sealed))
        self.assertEqual(len(extract_rows(self.wd)), 1)

    def test_size_cap_evicts_oldest_first(self):
        old = self._quarantine_one(b"o" * 200, now=SEAL_AT)
        second = add_cycle(self.wd, "topic-one", self.topic_id, self.run_id, self.run_token)
        write_file(os.path.join(second["incoming"], "surprise.md"), b"n" * 200)
        code, out = ingest(
            self.wd,
            self.run_token,
            second["cycle_id"],
            f"{second['lane_id']}=joined_success",
            now=SEAL_LATER,
        )
        self.assertEqual(code, 0, out)
        new = [r for r in extract_rows(self.wd) if r[3] == "quarantined" and r[0] != old[0]][0]

        set_run_status(self.wd, self.cycle_id, "finalized")
        set_run_status(self.wd, second["cycle_id"], "finalized")
        old_path = os.path.join(self.quarantine, old[8])
        new_path = os.path.join(
            watch_state.quarantine_dir(self.wd, "topic-one", second["cycle_id"]), new[8]
        )
        self.assertTrue(os.path.exists(old_path) and os.path.exists(new_path))

        with mock.patch.object(watch_state, "CLEANUP_MAX_BYTES", 300):
            result = run_cleanup(self.wd, now="2020-01-01T01:00:00Z")
        self.assertEqual(result["deleted"], 1)
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(new_path))
        self.assertEqual(len([r for r in extract_rows(self.wd) if r[3] == "quarantined"]), 2)

    def test_oversized_artifact_recorded_then_deleted(self):
        row = self._quarantine_one(b"z" * 200, now=SEAL_AT)
        set_run_status(self.wd, self.cycle_id, "finalized")
        path = os.path.join(self.quarantine, row[8])

        with mock.patch.object(watch_state, "CLEANUP_MAX_BYTES", 100):
            result = run_cleanup(self.wd, now="2020-01-01T00:01:00Z")
        self.assertEqual(result["deleted"], 1)
        self.assertFalse(os.path.exists(path))
        kept = [r for r in extract_rows(self.wd) if r[3] == "quarantined"][0]
        self.assertEqual(kept[5], 200)

    def test_open_and_sealing_lanes_are_untouched(self):
        # an open lane whose cycle is terminal: its incoming bytes stay put
        self.register_files([b"alpha bytes"])
        write_file(os.path.join(self.incoming, "surprise.md"), b"unregistered bytes")
        set_run_status(self.wd, self.cycle_id, "abandoned")
        run_cleanup(self.wd, now="2027-01-01T00:00:00Z")
        self.assertEqual(sorted(os.listdir(self.incoming)), ["extract-1.md", "surprise.md"])

        # a lane stuck in 'sealing' with a journaled but unmoved artifact
        self.seal(fault="quarantine_mid")
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealing")
        run_cleanup(self.wd, now="2027-01-01T00:00:00Z")
        self.assertEqual(sorted(os.listdir(self.sealed)), ["extract-1.md", "surprise.md"])

    def test_cleanup_never_touches_a_sealing_lane(self):
        row = self._quarantine_one(now=SEAL_AT)
        path = os.path.join(self.quarantine, row[8])
        set_run_status(self.wd, self.cycle_id, "abandoned")
        # A lane that detached some bytes and then crashed before reaching a
        # terminal state keeps every one of them, however old they are.
        set_seal_state(self.wd, self.lane_id, "sealing")
        self.assertEqual(run_cleanup(self.wd, now=PAST_RETENTION)["deleted"], 0)
        self.assertTrue(os.path.exists(path))

        set_seal_state(self.wd, self.lane_id, "sealed")
        self.assertEqual(run_cleanup(self.wd, now=PAST_RETENTION)["deleted"], 1)
        self.assertFalse(os.path.exists(path))

    def test_leftover_source_bytes_are_reclaimable(self):
        # Crash between the snapshot commit and the source deletion: the lane
        # is sealed and the plaintext is still on disk.
        self.register_files([b"alpha bytes"])
        with mock.patch.object(watch_state, "_remove_snapshotted_source", lambda path: None):
            code, out = self.seal(now=SEAL_AT)
        self.assertEqual(code, 0, out)
        leftover = os.path.join(self.sealed, "extract-1.md")
        self.assertEqual(read_bytes(leftover), b"alpha bytes")
        set_run_status(self.wd, self.cycle_id, "finalized")

        conn = watch_state.open_db(self.wd)
        try:
            with env(WATCH_STATE_NOW=PAST_RETENTION):
                pending = watch_state.pending_cleanup(conn, self.wd)
        finally:
            conn.close()
        self.assertEqual(pending["artifacts"], 1)
        self.assertEqual(pending["reclaimable_bytes"], len(b"alpha bytes"))

        self.assertEqual(run_cleanup(self.wd, now=PAST_RETENTION)["deleted"], 1)
        self.assertFalse(os.path.exists(leftover))
        # the immutable snapshot is untouched by any of it
        self.assertEqual(zlib.decompress(by_handle(self.wd, "x1")[7]), b"alpha bytes")

    def test_one_unreclaimable_artifact_does_not_block_the_rest(self):
        first = self._reclaimable_artifact()
        second = add_cycle(self.wd, "topic-one", self.topic_id, self.run_id, self.run_token)
        write_file(os.path.join(second["incoming"], "surprise.md"), b"second artifact")
        code, out = ingest(
            self.wd, self.run_token, second["cycle_id"],
            f"{second['lane_id']}=joined_success", now=SEAL_LATER,
        )
        self.assertEqual(code, 0, out)
        set_run_status(self.wd, second["cycle_id"], "finalized")
        newest = [r for r in extract_rows(self.wd) if r[3] == "quarantined"][-1]
        second_path = os.path.join(
            watch_state.quarantine_dir(self.wd, "topic-one", second["cycle_id"]), newest[8]
        )
        self.assertTrue(os.path.exists(first) and os.path.exists(second_path))

        real_remove = os.remove

        def deny_the_first(path, *args, **kwargs):
            if path == first:
                raise PermissionError(13, "Permission denied")
            return real_remove(path, *args, **kwargs)

        with mock.patch.object(watch_state.os, "remove", deny_the_first):
            result = run_cleanup(self.wd, now=PAST_RETENTION)

        # One artifact nobody can delete must not cost the workdir the rest of
        # its retention pass.
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("Permission denied", result["errors"][0])
        self.assertTrue(os.path.exists(first))
        self.assertFalse(os.path.exists(second_path))

    def test_adopt_token_is_rejected_before_anything_is_deleted(self):
        path = self._reclaimable_artifact()
        with env(WATCH_STATE_NOW=PAST_RETENTION, HERMES_CRON_TIMEOUT="0"):
            code, out = run_cli("start-run", "--workdir", self.wd, "--adopt-token", "0" * 32)
        self.assertEqual((code, out["code"]), (1, "stale_token"))
        self.assertTrue(os.path.exists(path))

    def test_recovery_runs_before_cleanup_in_the_same_pass(self):
        # Reclaimed by the size rule, not the age rule: re-sealing a lane
        # restamps sealed_at, which is the retention clock.
        row = self._quarantine_one()
        path = os.path.join(self.quarantine, row[8])
        set_run_status(self.wd, self.cycle_id, "abandoned")
        set_seal_state(self.wd, self.lane_id, "sealing")     # crashed mid-seal
        self._activate_topic_for_start_run()

        with mock.patch.object(watch_state, "CLEANUP_MAX_BYTES", 1):
            with env(HERMES_CRON_TIMEOUT="0"):
                code, out = run_cli("start-run", "--workdir", self.wd)

        self.assertEqual(code, 0, out)
        # Sealing the lane is what makes its expired artifact eligible, so the
        # order (resume, then clean) is visible in one pass.
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealed")
        self.assertFalse(os.path.exists(path))

    def test_status_reports_pending_cleanup_without_mutating(self):
        row = self._quarantine_one(now=SEAL_AT)
        set_run_status(self.wd, self.cycle_id, "finalized")
        # Scoped to the cycle tree, which is the whole of what cleanup ever
        # touches. status DOES refresh the topic's rendered views one level up
        # (Task 5) -- derived files, never reclaimable bytes.
        cycles = watch_state.cycle_dir(self.wd, "topic-one", self.cycle_id)

        before = snapshot_tree(cycles)
        with env(WATCH_STATE_NOW=PAST_RETENTION):
            code, out = run_cli("status", "--workdir", self.wd)
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot_tree(cycles), before)

        pending = out["pending_cleanup"]
        self.assertEqual(pending["artifacts"], 1)
        self.assertEqual(pending["bytes"], len(b"unregistered bytes"))
        self.assertEqual(pending["reclaimable_artifacts"], 1)
        self.assertEqual(pending["reclaimable_bytes"], len(b"unregistered bytes"))
        self.assertTrue(os.path.exists(os.path.join(self.quarantine, row[8])))

    def test_start_run_recovery_seals_then_cleans(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_db_sealing", now=SEAL_AT)
        set_run_status(self.wd, self.cycle_id, "abandoned")
        self._activate_topic_for_start_run()

        with env(WATCH_STATE_NOW=PAST_RETENTION, HERMES_CRON_TIMEOUT="0"):
            code, out = run_cli("start-run", "--workdir", self.wd)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "started")
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealed")


# ------------------------------------------------------------------
# A crash BEFORE ingest-extracts
# ------------------------------------------------------------------

class TestAbandonedLaneRecovery(LaneCase):
    """The lane never left 'open': nobody ever called ingest-extracts for it.

    This is the likeliest crash of the whole flow -- a watchdog or gateway
    kill during delegation -- and spec section 4 is unconditional about what
    the lane still owes afterwards: a revoked child token, a late
    register-extract that fails, no admissible bytes, and a directory
    lifecycle cleanup can actually reclaim.
    """

    def test_crash_before_ingest_seals_discards_and_reclaims(self):
        self.register_files([b"alpha bytes", b"beta bytes"])
        self._activate_topic_for_start_run()

        # Pass N+1 fences the crashed run out and abandons its cycle.
        with env(WATCH_STATE_NOW=SEAL_AT, HERMES_CRON_TIMEOUT="0"):
            code, first = run_cli("start-run", "--workdir", self.wd)
        self.assertEqual((code, first["status"]), (0, "started"), msg=first)
        self.assertEqual(
            db_query(self.wd, "SELECT run_status FROM cycles WHERE id = ?", (self.cycle_id,)),
            [("abandoned",)],
        )
        seal_state, join_status, expected, token_hash, _ = lane_row(self.wd, self.lane_id)
        self.assertEqual((seal_state, join_status), ("sealing", "unjoined"))
        self.assertIsNone(token_hash)
        self.assertEqual(json.loads(expected), ["extract-1.md", "extract-2.md"])

        # The child token dies with the cycle, not one pass later.
        code, late = register(self.wd, self.lane_token, "https://example.com/late")
        self.assertEqual((code, late["code"]), (1, "lane_sealed"))

        # Pass N+2's recovery finishes the seal: discarded, nothing snapshotted.
        with env(WATCH_STATE_NOW=NEXT_PASS, HERMES_CRON_TIMEOUT="0"):
            code, second = run_cli("start-run", "--workdir", self.wd)
        self.assertEqual((code, second["status"]), (0, "started"), msg=second)
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "discarded")
        self.assertEqual(
            [(row[3], row[4]) for row in extract_rows(self.wd)],
            [("quarantined", "lane_unjoined")] * 2,
        )
        self.assertEqual(
            db_query(self.wd, "SELECT COUNT(*) FROM cycle_extracts WHERE snapshot_z IS NOT NULL"),
            [(0,)],
        )
        self.assertTrue(os.path.isdir(self.sealed))

        # And the bytes belong to a cleanup unit rather than to nobody at all.
        conn = watch_state.open_db(self.wd)
        try:
            with env(WATCH_STATE_NOW=PAST_RETENTION):
                pending = watch_state.pending_cleanup(conn, self.wd)
        finally:
            conn.close()
        self.assertEqual(pending["reclaimable_artifacts"], 1)
        self.assertEqual(pending["reclaimable_bytes"], len(b"alpha bytes") + len(b"beta bytes"))

        result = run_cleanup(self.wd, now=PAST_RETENTION)
        self.assertEqual(result["deleted"], 1)
        self.assertFalse(os.path.exists(self.sealed))


# ------------------------------------------------------------------
# Housekeeping never fails the command it rides on
# ------------------------------------------------------------------

def _deny(*args, **kwargs):
    raise PermissionError(13, "Permission denied")


class TestHousekeeping(LaneCase):
    def test_cleanup_failure_still_starts_the_run(self):
        path = self._reclaimable_artifact("abandoned")
        self._activate_topic_for_start_run()

        with mock.patch.object(watch_state.os, "remove", _deny):
            with env(WATCH_STATE_NOW=PAST_RETENTION, HERMES_CRON_TIMEOUT="0"):
                code, out = run_cli("start-run", "--workdir", self.wd)

        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "started")
        self.assertTrue(out["housekeeping_errors"])
        self.assertIn("Permission denied", out["housekeeping_errors"][0])
        self.assertTrue(os.path.exists(path))

    def test_cleanup_failure_preserves_the_finalize_payload(self):
        # An over-cap artifact is reclaimable immediately, so this needs no
        # clock movement -- and finalize-run still holds a live lease.
        self._quarantine_one()
        mark_applied(self.wd, self.cycle_id)

        with mock.patch.object(watch_state, "CLEANUP_MAX_BYTES", 1):
            with mock.patch.object(watch_state.os, "remove", _deny):
                code, out = run_cli(
                    "finalize-run", "--workdir", self.wd, "--run-token", self.run_token
                )

        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "finalized")
        self.assertEqual(out["response_mode"], "report")
        self.assertIn("response_text", out)
        self.assertIsNotNone(out["digest_path"])
        self.assertTrue(out["housekeeping_errors"])
        # and the retry that would otherwise be needed is not: the run is done
        code, retry = run_cli("finalize-run", "--workdir", self.wd, "--run-token", self.run_token)
        self.assertEqual((code, retry["code"]), (1, "already_finalized"))

    def test_resume_failure_is_reported_not_raised(self):
        self.register_files([b"alpha bytes"])
        self.seal(fault="seal_after_db_sealing")       # lane stuck in 'sealing'
        mark_applied(self.wd, self.cycle_id)

        # Only the lane's sealing move is denied. finalize-run's own digest
        # write renames a temp file into runs/ (Task 6 made it atomic), and
        # that is core work, not housekeeping: it is allowed to succeed so
        # this test still exercises exactly what it names.
        real_rename = watch_state.os.rename

        def deny_lane_rename(src, dst, *args, **kwargs):
            if os.sep + "cycles" + os.sep in str(dst):
                raise PermissionError(13, "Permission denied")
            return real_rename(src, dst, *args, **kwargs)

        with mock.patch.object(watch_state.os, "rename", deny_lane_rename):
            code, out = run_cli(
                "finalize-run", "--workdir", self.wd, "--run-token", self.run_token
            )

        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "finalized")
        self.assertTrue(any("resume lane" in message for message in out["housekeeping_errors"]))
        self.assertEqual(lane_row(self.wd, self.lane_id)[0], "sealing")

    def test_a_failed_start_run_always_gives_the_lease_back(self):
        self._activate_topic_for_start_run()

        def explode(*args, **kwargs):
            raise RuntimeError("housekeeping exploded")

        with mock.patch.object(watch_state, "_housekeeping", explode):
            with env(HERMES_CRON_TIMEOUT="0"):
                code, out = run_cli("start-run", "--workdir", self.wd)

        # An unexpected exception is still ONE JSON object on stdout: the
        # caller is a cron agent that can only read JSON (spec section 9).
        self.assertEqual((code, out["code"]), (1, "internal"))
        self.assertIn("RuntimeError", out["error"])
        self.assertIsNone(lease_row(self.wd))


# ------------------------------------------------------------------
# Out-of-root deletion fails closed
# ------------------------------------------------------------------

class TestOutOfRootDeletion(LaneCase):
    """Every byte the helper deletes sits under a path it generated itself,
    and both deletion paths re-check that the RESOLVED path is still inside
    the resolved workdir root before unlinking anything. One symlinked parent
    is all it takes for a generated path to resolve somewhere else, so the
    check is tested by making exactly that happen.
    """

    def _escapes(self, target, outside):
        """os.path.realpath, except that `target` resolves outside the root."""
        real = os.path.realpath

        def fake(path, *args, **kwargs):
            if os.path.abspath(path) == os.path.abspath(target):
                return outside
            return real(path, *args, **kwargs)

        return fake

    def test_delete_unit_refuses_a_unit_outside_the_root(self):
        row = self._quarantine_one(now=SEAL_AT)
        path = os.path.join(self.quarantine, row[8])
        unit = {"row_id": row[0], "path": path, "at": SEAL_AT, "bytes": _path_size(path)}

        with mock.patch.object(
            watch_state.os.path, "realpath", self._escapes(path, "/elsewhere/loot")
        ):
            with self.assertRaises(watch_state.WatchError) as caught:
                watch_state._delete_unit(self.wd, unit)
        self.assertEqual(caught.exception.code, "unsafe_path")
        self.assertTrue(os.path.exists(path))

    def test_cleanup_records_the_refusal_and_keeps_the_bytes(self):
        row = self._quarantine_one(now=SEAL_AT)
        path = os.path.join(self.quarantine, row[8])
        set_run_status(self.wd, self.cycle_id, "finalized")

        with mock.patch.object(
            watch_state.os.path, "realpath", self._escapes(path, "/elsewhere/loot")
        ):
            result = run_cleanup(self.wd, now=PAST_RETENTION)

        self.assertEqual((result["deleted"], result["bytes_reclaimed"]), (0, 0))
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("refusing to remove path outside workdir", result["errors"][0])
        self.assertTrue(os.path.exists(path))

    def test_remove_topic_tree_refuses_a_tree_outside_the_root(self):
        tree = os.path.join(self.wd, "topics", "topic-one")
        self.assertTrue(os.path.isdir(tree))
        before = snapshot_tree(tree)

        with mock.patch.object(
            watch_state.os.path, "realpath", self._escapes(tree, "/elsewhere/topics")
        ):
            with self.assertRaises(watch_state.WatchError) as caught:
                watch_state._remove_topic_tree(self.wd, "topic-one")
        self.assertEqual(caught.exception.code, "unsafe_path")
        self.assertEqual(snapshot_tree(tree), before)


# ------------------------------------------------------------------
# No command may lose its reply to an unexpected exception
# ------------------------------------------------------------------

class TestCorruptTimestamp(LaneCase):
    """One unparseable `cycle_lanes.sealed_at` used to crash three commands.

    It reaches _cleanup_plan() through every retention path, and the ValueError
    it raises is not a WatchError: `status` and `start-run` died with a
    traceback and an empty stdout, and `finalize-run` died AFTER its commit --
    the run was finalized, its payload was lost, and the retry could only be
    told `already_finalized`.
    """

    def _corrupt(self, run_status="finalized"):
        row = self._quarantine_one(now=SEAL_AT)
        set_run_status(self.wd, self.cycle_id, run_status)
        conn = watch_state.open_db(self.wd)
        try:
            conn.execute(
                "UPDATE cycle_lanes SET sealed_at = 'garbage' WHERE lane_id = ?", (self.lane_id,)
            )
        finally:
            conn.close()
        return os.path.join(self.quarantine, row[8])

    def test_status_still_answers(self):
        self._corrupt()
        with env(WATCH_STATE_NOW=PAST_RETENTION):
            code, out = run_cli("status", "--workdir", self.wd)
        self.assertEqual(code, 0, out)
        # The half status can still compute is the half that matters here.
        self.assertEqual([topic["slug"] for topic in out["topics"]], ["topic-one"])
        self.assertIsNone(out["pending_cleanup"])
        self.assertTrue(any("ValueError" in message for message in out["housekeeping_errors"]))

    def test_start_run_still_starts(self):
        self._corrupt("abandoned")
        self._activate_topic_for_start_run()
        with env(WATCH_STATE_NOW=PAST_RETENTION, HERMES_CRON_TIMEOUT="0"):
            code, out = run_cli("start-run", "--workdir", self.wd)
        self.assertEqual((code, out["status"]), (0, "started"), msg=out)
        self.assertTrue(any("ValueError" in message for message in out["housekeeping_errors"]))

    def test_finalize_run_keeps_its_payload(self):
        self._corrupt("running")
        mark_applied(self.wd, self.cycle_id)
        # Sealing at SEAL_AT renewed the lease against that same pinned clock,
        # so finalize has to stay inside the window it just opened.
        with env(WATCH_STATE_NOW=SEAL_LATER):
            code, out = run_cli("finalize-run", "--workdir", self.wd, "--run-token", self.run_token)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "finalized")
        self.assertIsNotNone(out["digest_path"])
        self.assertTrue(os.path.exists(out["digest_path"]))
        self.assertIn("response_text", out)
        self.assertTrue(any("ValueError" in message for message in out["housekeeping_errors"]))
        # The retry the crash used to force is exactly the one that cannot work.
        with env(WATCH_STATE_NOW=SEAL_LATER):
            code, retry = run_cli("finalize-run", "--workdir", self.wd, "--run-token", self.run_token)
        self.assertEqual((code, retry["code"]), (1, "already_finalized"))


# ------------------------------------------------------------------
# ingest-extracts input validation
# ------------------------------------------------------------------

class TestIngestValidation(LaneCase):
    def test_foreign_cycle_refused(self):
        code, out = ingest(self.wd, self.run_token, 999, f"{self.lane_id}=joined_success")
        self.assertEqual((code, out["code"]), (1, "unknown_cycle"))

    def test_unknown_lane_refused(self):
        code, out = ingest(self.wd, self.run_token, self.cycle_id, "deadbeef=joined_success")
        self.assertEqual((code, out["code"]), (1, "unknown_lane"))

    def test_malformed_lane_status_refused(self):
        for pair in (f"{self.lane_id}=maybe", "no-equals-sign", "NOTHEX=joined_success"):
            with self.subTest(pair=pair):
                code, out = ingest(self.wd, self.run_token, self.cycle_id, pair)
                self.assertEqual((code, out["code"]), (1, "invalid_lane_status"))

    def test_stale_run_token_refused(self):
        code, out = ingest(self.wd, "0" * 32, self.cycle_id, f"{self.lane_id}=joined_success")
        self.assertEqual((code, out["code"]), (1, "stale_token"))

    def test_output_shape(self):
        self.register_files([b"alpha bytes", None])
        write_file(os.path.join(self.incoming, "surprise.md"), b"unregistered bytes")
        code, out = self.seal()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["lanes"], {self.lane_id: "sealed"})
        self.assertEqual(out["quarantined"], 1)
        self.assertEqual(
            out["extracts"],
            [
                {
                    "handle": "x1",
                    "state": "snapshotted",
                    "reason": None,
                    "size_bytes": len(b"alpha bytes"),
                    "content_hash": by_handle(self.wd, "x1")[6],
                },
                {"handle": "x2", "state": "missing", "reason": "file_absent",
                 "size_bytes": None, "content_hash": None},
                {"handle": None, "state": "quarantined",
                 "reason": [r for r in extract_rows(self.wd) if r[3] == "quarantined"][0][4],
                 "size_bytes": len(b"unregistered bytes"), "content_hash": None},
            ],
        )
        self.assertNotIn("snapshot_z", json.dumps(out))


if __name__ == "__main__":
    unittest.main()
