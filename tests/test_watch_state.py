import contextlib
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


def run_cli(*argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = watch_state.main(list(argv))
    return code, json.loads(buf.getvalue())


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


if __name__ == "__main__":
    unittest.main()
