"""Task 6: cron registration state machine, delivery preflight, status.

Spec sections 8/8.1 (registration is a reconciled state machine, never a blind
create), 5.3 (delivery preflight and the digest warning), 6 (when a pass is
allowed to be [SILENT]), and 9 (the read-only `status` surface).

Every Hermes CLI call goes through tests/fixtures/watch/hermes_stub.py, a real
executable the helper subprocesses exactly as it would the real binary. The
.txt fixtures reproduce hermes v0.19.1's `cron list --all` and `cron runs`
printers (hermes_cli/cron.py) and ARE the parser contract: one piped listing
with no escapes, one TTY listing carrying SGR codes and a `Delivery failed:`
line, and three execution histories.
"""

import contextlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import watch_state

from test_watch_state import (
    add_findings,
    add_topic,
    db_query,
    env,
    init_workdir,
    lease_row,
    read_text,
    run_cli,
    set_cycle_outcome,
    setting,
    start_run,
)
from test_watch_lanes import begin_topic

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "watch")
STUB = os.path.join(FIXTURES, "hermes_stub.py")

# Identities pinned by the .txt fixtures.
JOB_ID = "a3f9c21b4e77"
OTHER_JOB_ID = "71c4de90aa12"
CURRENT_EXECUTION = "6b1d0d0c9a4f4d5f8e2b7c3a1f0e9d88"
PRIOR_EXECUTION = "5a0c9e7d2b3f41a6b8d4c2e0f1a39b77"

FINGERPRINT = {
    "name": "deepsearch-watch-all",
    "workdir": "/srv/watch/project",
    "prompt": "Run /deepsearch watch-all. Do not create or modify cron jobs.",
    "schedule": "every 6 hours",
    "deliver": "telegram",
}

EMPTY_LISTING = (
    "No scheduled jobs.\n"
    "Create one with 'hermes cron create ...' or the /cron command in chat.\n"
)

# A version-skew reply: escapes, a spinner, and nothing the record parser can
# read. Stripping ANSI is not enough to rescue it, so the verdict is unknown.
ANSI_GARBAGE = (
    "\033[2K\033[1G\033[36m⠋\033[0m loading executions...\n"
    "\033[2K\033[1Ghermes: `cron runs` moved to `hermes cron history --json`\n"
)

# Every sequence below pins its clock, opening instant included, so nothing
# here reads the wall clock and the suite behaves identically at any hour.
# T0 is that instant; every other time is an offset from it.
T0 = "2026-08-27T10:00:00Z"


def at(seconds):
    """T0 plus `seconds`, as the helper's ISO-8601 UTC string."""
    return watch_state._add_seconds(T0, seconds)


# A lease taken at T0 runs for the child timeout (600) plus the 600 second
# margin, under an immutable 3600 second deadline.
T1 = at(300)             # inside the lease opened at T0
T2 = at(600)             # still inside it
T3 = at(900)             # inside a lease opened at T2
EXPIRED = at(7200)       # past both that window and its deadline


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------

def fixture(name):
    return os.path.join(FIXTURES, name)


def listing(name="cron_list_ok.txt", exit_code=0):
    return {"args_contains": "cron list", "stdout_file": fixture(name), "exit": exit_code}


def runs(name="cron_runs_ok.txt", exit_code=0):
    return {"args_contains": "cron runs", "stdout_file": fixture(name), "exit": exit_code}


def inline(args_contains, stdout, exit_code=0):
    return {"args_contains": args_contains, "stdout": stdout, "exit": exit_code}


@contextlib.contextmanager
def hermes(tmp, steps, binary=STUB, **extra):
    """Point WATCH_STATE_HERMES_CLI at the stub, script its answers, and log
    every invocation so a test can assert what was NOT called.
    """
    script = os.path.join(tmp, "hermes-script.json")
    with open(script, "w", encoding="utf-8") as handle:
        json.dump(list(steps), handle)
    log = os.path.join(tmp, "hermes-calls.log")
    with open(log, "w", encoding="utf-8"):
        pass                                   # one block, one call log
    with env(
        WATCH_STATE_HERMES_CLI=binary,
        HERMES_STUB_SCRIPT=script,
        HERMES_STUB_LOG=log,
        **extra,
    ):
        yield log


def calls(log):
    return read_text(log).splitlines() if os.path.exists(log) else []


def put_setting(wd, key, value):
    conn = watch_state.open_db(wd)
    try:
        watch_state.set_setting(conn, key, value)
        conn.commit()
    finally:
        conn.close()


def cron_cli(wd, action, *extra):
    return run_cli("cron", "--workdir", wd, "--action", action, *extra)


def commit_intent(wd, token, fingerprint=None):
    return cron_cli(
        wd, "commit", "--run-token", token,
        "--intent", "creating",
        "--fingerprint-json", json.dumps(FINGERPRINT if fingerprint is None else fingerprint),
    )


def register_cron(tmp, wd, token, list_fixture="cron_list_ok.txt"):
    """Drive the registration to 'registered' by adopting the listed job."""
    with hermes(tmp, [listing(list_fixture)], WATCH_STATE_NOW=T1):
        code, out = commit_intent(wd, token)
    assert code == 0, out
    return out


def finalized_cycle(tmp, execution_id, now=T1, outcome=("complete", "quiet")):
    """A workdir whose last cycle is finalized, with a real digest on disk."""
    wd = init_workdir(tmp)
    conn = watch_state.open_db(wd)
    try:
        conn.execute(
            "INSERT INTO topics (slug, lifecycle, question, summary, created_at)"
            " VALUES ('topic-one', 'active', 'What changed?', '', ?)",
            (T0,),
        )
        conn.commit()
    finally:
        conn.close()
    code, started = start_run(wd, T0, "0", "--scheduler-execution-id", execution_id)
    assert (code, started["status"]) == (0, "started"), started
    add_findings(wd, started["cycle_id"], [("Regulator", "Deadline moved to August 2027.")])
    set_cycle_outcome(wd, started["cycle_id"], *outcome)
    with env(WATCH_STATE_NOW=now):
        code, final = run_cli(
            "finalize-run", "--workdir", wd, "--run-token", started["run_token"], "--preflight", "ok"
        )
    assert (code, final["status"]) == (0, "finalized"), final
    return wd, started, final


# ------------------------------------------------------------------
# Registration (spec section 8.1)
# ------------------------------------------------------------------

class TestCronRegistration(unittest.TestCase):
    def test_intent_is_persisted_before_the_cli_is_ever_called(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with hermes(tmp, [inline("cron list", EMPTY_LISTING)], WATCH_STATE_NOW=T1) as log:
                code, out = commit_intent(wd, begun["run_token"])
            self.assertEqual(code, 0, msg=out)
            # Nothing exists remotely, so the helper hands the creation back
            # to the agent -- it never creates the job itself.
            self.assertEqual(out["status"], "creating")
            self.assertEqual(out["action_required"], "create")
            self.assertEqual(out["fingerprint"], FINGERPRINT)
            self.assertEqual(setting(wd, "cron_registration"), "creating")
            self.assertEqual(json.loads(setting(wd, "cron_fingerprint")), FINGERPRINT)
            self.assertIsNone(setting(wd, "cron_job_id"))
            self.assertEqual(calls(log), ["cron list --all"])

    def test_crash_after_remote_create_adopts_instead_of_duplicating(self):
        """Spec section 8.1 point 4 / spec test 6: the agent created the job,
        the helper died before writing its id, and the retry lists first.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            token = begun["run_token"]

            with hermes(tmp, [inline("cron list", EMPTY_LISTING)], WATCH_STATE_NOW=T1):
                code, out = commit_intent(wd, token)
            self.assertEqual((code, out["action_required"]), (0, "create"), msg=out)

            # The agent creates the job with its cron tool; the helper crashes
            # between that remote write and its own.
            with env(WATCH_STATE_FAULT="cron_after_create", WATCH_STATE_NOW=T1):
                code, crashed = cron_cli(wd, "commit", "--run-token", token, "--job-id", JOB_ID)
            self.assertEqual(code, 1)
            self.assertEqual(crashed["code"], "fault")
            self.assertEqual(setting(wd, "cron_registration"), "creating")
            self.assertIsNone(setting(wd, "cron_job_id"))

            # The retry carries no job id at all: it re-lists, finds the job
            # the crashed attempt created, and adopts it.
            with hermes(tmp, [listing()], WATCH_STATE_NOW=T2) as log:
                code, adopted = cron_cli(wd, "commit", "--run-token", token)
            self.assertEqual(code, 0, msg=adopted)
            self.assertEqual(adopted["status"], "registered")
            self.assertEqual(adopted["cron_job_id"], JOB_ID)
            self.assertTrue(adopted["adopted"])
            self.assertEqual(setting(wd, "cron_registration"), "registered")
            self.assertEqual(setting(wd, "cron_job_id"), JOB_ID)
            self.assertEqual(calls(log), ["cron list --all"])

    def test_adoption_reports_fingerprint_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            drifted = dict(FINGERPRINT, schedule="every 12 hours", deliver="slack")
            with hermes(tmp, [listing()], WATCH_STATE_NOW=T1):
                code, out = commit_intent(wd, begun["run_token"], drifted)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["cron_job_id"], JOB_ID)
            self.assertEqual(sorted(out["drift"]), ["deliver", "schedule"])

    def test_two_identity_matches_refuse_rather_than_guess(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            duplicated = read_text(fixture("cron_list_ok.txt")).replace(
                "morning-briefing", "deepsearch-watch-all"
            ).replace("/srv/briefing", FINGERPRINT["workdir"])
            with hermes(tmp, [inline("cron list", duplicated)], WATCH_STATE_NOW=T1):
                code, out = commit_intent(wd, begun["run_token"])
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "duplicate_cron")
            # The intent stays persisted so `cron --action=begin` can resume it.
            self.assertEqual(setting(wd, "cron_registration"), "creating")
            self.assertIsNone(setting(wd, "cron_job_id"))

    def test_commit_with_job_id_requires_a_persisted_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with env(WATCH_STATE_NOW=T1):
                code, out = cron_cli(
                    wd, "commit", "--run-token", begun["run_token"], "--job-id", JOB_ID
                )
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "no_intent")
            self.assertIsNone(setting(wd, "cron_job_id"))

    def test_commit_requires_the_run_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _ = begin_topic(tmp, now=T0)
            with hermes(tmp, [listing()], WATCH_STATE_NOW=T1) as log:
                code, out = commit_intent(wd, "0" * 32)
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "stale_token")
            self.assertEqual(setting(wd, "cron_registration"), "none")
            self.assertEqual(calls(log), [])

    def test_fingerprint_must_carry_exactly_the_contract_fields(self):
        cases = [
            ("missing", {k: v for k, v in FINGERPRINT.items() if k != "prompt"}),
            ("extra", dict(FINGERPRINT, skills="deepsearch")),
            ("relative workdir", dict(FINGERPRINT, workdir="project")),
            ("empty name", dict(FINGERPRINT, name="")),
        ]
        for label, bad in cases:
            with self.subTest(label):
                with tempfile.TemporaryDirectory() as tmp:
                    wd, begun = begin_topic(tmp, now=T0)
                    with hermes(tmp, [listing()], WATCH_STATE_NOW=T1) as log:
                        code, out = commit_intent(wd, begun["run_token"], bad)
                    self.assertEqual(code, 1)
                    self.assertEqual(out["code"], "invalid_fingerprint")
                    self.assertEqual(setting(wd, "cron_registration"), "none")
                    self.assertEqual(calls(log), [])

    def test_begin_without_a_persisted_intent_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd = init_workdir(tmp)
            with env(WATCH_STATE_NOW=T1):
                code, out = cron_cli(wd, "begin")
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "no_intent")
            # It cannot bootstrap arbitrary cron changes, so it takes no lease.
            self.assertIsNone(lease_row(wd))

    def test_begin_refuses_while_the_original_lease_is_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with hermes(tmp, [inline("cron list", EMPTY_LISTING)], WATCH_STATE_NOW=T1):
                commit_intent(wd, begun["run_token"])
            with env(WATCH_STATE_NOW=T2):
                code, out = cron_cli(wd, "begin")
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "lease_held")

    def test_begin_resumes_the_intent_on_a_fenced_maintenance_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with hermes(tmp, [inline("cron list", EMPTY_LISTING)], WATCH_STATE_NOW=T1):
                commit_intent(wd, begun["run_token"])
            before = int(setting(wd, "fencing_epoch"))

            with env(WATCH_STATE_NOW=EXPIRED):
                code, out = cron_cli(wd, "begin")
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["intent"], "creating")
            self.assertEqual(out["epoch"], before + 1)
            self.assertEqual(lease_row(wd)[0], "maintenance")
            self.assertEqual(setting(wd, "fencing_epoch"), str(before + 1))

            # The old token is fenced out; the new one can finish the job.
            with env(WATCH_STATE_NOW=EXPIRED):
                code, fenced = cron_cli(
                    wd, "commit", "--run-token", begun["run_token"], "--job-id", JOB_ID
                )
            self.assertEqual(code, 1)
            self.assertIn(fenced["code"], {"stale_token", "fenced"}, msg=fenced)
            with env(WATCH_STATE_NOW=EXPIRED):
                code, done = cron_cli(wd, "commit", "--run-token", out["run_token"], "--job-id", JOB_ID)
            self.assertEqual((code, done["status"]), (0, "registered"), msg=done)

    def test_clear_names_only_the_stored_job_and_removes_nothing_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            register_cron(tmp, wd, begun["run_token"])

            with hermes(tmp, [listing()], WATCH_STATE_NOW=T2) as log:
                code, out = cron_cli(wd, "clear", "--run-token", begun["run_token"])
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["action_required"], "remove")
            self.assertEqual(out["job_id"], JOB_ID)
            # The listing holds a second, unrelated job. It is never named,
            # and the helper issued no removal of its own.
            self.assertNotIn(OTHER_JOB_ID, json.dumps(out))
            self.assertEqual(calls(log), ["cron list --all"])
            self.assertEqual(setting(wd, "cron_registration"), "removing")
            self.assertEqual(setting(wd, "cron_job_id"), JOB_ID)

            with env(WATCH_STATE_NOW=T2):
                code, cleared = cron_cli(wd, "clear", "--run-token", begun["run_token"], "--cleared")
            self.assertEqual((code, cleared["status"]), (0, "none"), msg=cleared)
            self.assertEqual(setting(wd, "cron_registration"), "none")
            self.assertIsNone(setting(wd, "cron_job_id"))
            self.assertIsNone(setting(wd, "cron_fingerprint"))

    def test_clear_reports_nothing_to_remove_when_the_job_is_already_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            register_cron(tmp, wd, begun["run_token"])
            with hermes(tmp, [inline("cron list", EMPTY_LISTING)], WATCH_STATE_NOW=T2):
                code, out = cron_cli(wd, "clear", "--run-token", begun["run_token"])
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["action_required"], "none")
            self.assertEqual(out["job_id"], JOB_ID)

    def test_clear_requires_a_registration_to_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with hermes(tmp, [listing()], WATCH_STATE_NOW=T1) as log:
                code, out = cron_cli(wd, "clear", "--run-token", begun["run_token"])
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "not_registered")
            self.assertEqual(calls(log), [])

    def test_a_cli_failure_leaves_the_intent_resumable(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with hermes(tmp, [listing(exit_code=1)], WATCH_STATE_NOW=T1):
                code, out = commit_intent(wd, begun["run_token"])
            self.assertEqual(code, 1)
            self.assertEqual(out["code"], "cron_cli_unavailable")
            self.assertEqual(setting(wd, "cron_registration"), "creating")
            self.assertEqual(json.loads(setting(wd, "cron_fingerprint")), FINGERPRINT)

    def test_topic_removal_is_blocked_until_the_cron_job_is_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            topic_id = begun["topic_id"]
            register_cron(tmp, wd, begun["run_token"])
            with env(WATCH_STATE_NOW=T2):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", begun["run_token"],
                    "--failed", "--preflight", "ok",
                )
            self.assertEqual(code, 0, msg=final)

            # A fresh lease, so the rest of the sequence moves into ITS window.
            with env(WATCH_STATE_NOW=T2):
                code, removing = run_cli(
                    "topic", "--workdir", wd, "--action", "remove", "--topic", str(topic_id),
                    "--confirmed",
                )
            self.assertEqual((code, removing["status"]), (0, "deleting"), msg=removing)
            token = removing["run_token"]

            with env(WATCH_STATE_NOW=T3):
                code, refused = run_cli(
                    "topic", "--workdir", wd, "--action", "remove", "--topic", str(topic_id),
                    "--commit", "--run-token", token,
                )
            self.assertEqual((code, refused["code"]), (1, "cron_still_registered"))

            with hermes(tmp, [listing()], WATCH_STATE_NOW=T3):
                code, out = cron_cli(wd, "clear", "--run-token", token)
            self.assertEqual((code, out["action_required"]), (0, "remove"), msg=out)
            with env(WATCH_STATE_NOW=T3):
                code, out = cron_cli(wd, "clear", "--run-token", token, "--cleared")
            self.assertEqual((code, out["status"]), (0, "none"), msg=out)

            with env(WATCH_STATE_NOW=T3):
                code, removed = run_cli(
                    "topic", "--workdir", wd, "--action", "remove", "--topic", str(topic_id),
                    "--commit", "--run-token", token,
                )
            self.assertEqual((code, removed["status"]), (0, "removed"), msg=removed)


# ------------------------------------------------------------------
# delivery-preflight (spec section 5.3)
# ------------------------------------------------------------------

class TestPreflightOverride(unittest.TestCase):
    """`--preflight` pins a verdict without a Hermes CLI.

    That is a test affordance and nothing else: an agent free to pass
    `--preflight ok` would earn [SILENT] with no probe at all, which is the
    collapse spec section 5.3 forbids and the model-controlled override
    section 2 rules out. The helper honors the flag only for a process that
    opted in through the environment; the suite does, a scheduled agent does
    not.
    """

    def _applied_cycle(self, tmp):
        wd = init_workdir(tmp)
        add_topic(wd)
        code, started = start_run(wd, T0, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
        self.assertEqual((code, started["status"]), (0, "started"), msg=started)
        set_cycle_outcome(wd, started["cycle_id"], "complete", "quiet")
        return wd, started

    def test_refused_without_the_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, started = self._applied_cycle(tmp)
            with env(WATCH_STATE_NOW=T1, WATCH_STATE_TEST_PREFLIGHT=None):
                code, refused = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", started["run_token"],
                    "--preflight", "ok",
                )
            self.assertEqual((code, refused["code"]), (1, "preflight_override_disabled"))
            # Refused before anything was written, and the run is still the
            # caller's to finalize properly.
            self.assertEqual(
                db_query(wd, "SELECT run_status FROM cycles WHERE id = ?", (started["cycle_id"],)),
                [("running",)],
            )
            self.assertFalse(os.path.exists(os.path.join(wd, "runs")))
            self.assertIsNotNone(lease_row(wd))

    def test_honored_for_an_opted_in_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, started = self._applied_cycle(tmp)
            # No Hermes CLI is scripted here: a honored override is precisely a
            # verdict reached without one.
            with env(WATCH_STATE_NOW=T1, WATCH_STATE_TEST_PREFLIGHT="1"):
                code, final = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", started["run_token"],
                    "--preflight", "failed",
                )
            self.assertEqual((code, final["status"]), (0, "finalized"), msg=final)
            self.assertEqual(final["delivery"], "failed")
            self.assertEqual(final["response_mode"], "report")


class TestDeliveryPreflight(unittest.TestCase):
    def preflight(self, wd):
        return run_cli("delivery-preflight", "--workdir", wd)

    def test_no_stored_job_id_is_unknown_and_shells_out_to_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd = init_workdir(tmp)
            with hermes(tmp, [listing(), runs()]) as log:
                code, out = self.preflight(wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["delivery"], "unknown")
            self.assertEqual(out["warning"], watch_state.DELIVERY_WARNING_UNKNOWN)
            self.assertEqual(calls(log), [])

    def test_prior_success_is_ok_and_the_running_execution_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing(), runs("cron_runs_ok.txt")]) as log:
                code, out = self.preflight(wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["delivery"], "ok")
            self.assertIsNone(out["warning"])
            # The current execution is recorded but never judged: v0.19.1 has
            # already marked it `running` before this helper runs.
            self.assertEqual(out["current_execution_id"], CURRENT_EXECUTION)
            self.assertEqual(calls(log), ["cron list --all", f"cron runs {JOB_ID}"])

    def test_prior_failure_matching_a_local_digest_names_that_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, started, final = finalized_cycle(tmp, PRIOR_EXECUTION, now=T1)
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")]):
                code, out = self.preflight(wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["delivery"], "failed")
            self.assertEqual(
                out["warning"],
                f"Delivery warning: digest {started['run_id']} generated {T1}"
                f" may not have reached you. Inspect {final['digest_path']}.",
            )

    def test_prior_failure_with_no_local_record_never_guesses_a_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, final = finalized_cycle(tmp, "an-unrelated-execution-id")
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")]):
                code, out = self.preflight(wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["delivery"], "failed")
            self.assertIn(PRIOR_EXECUTION, out["warning"])
            self.assertNotIn(final["digest_path"], out["warning"])

    def test_ansi_is_stripped_before_the_records_are_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing(), runs("cron_runs_ansi.txt")]):
                code, out = self.preflight(wd)
            self.assertEqual((code, out["delivery"]), (0, "ok"), msg=out)
            self.assertEqual(out["current_execution_id"], CURRENT_EXECUTION)

    def test_unreadable_cli_output_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing(), inline("cron runs", ANSI_GARBAGE)]):
                code, out = self.preflight(wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["delivery"], "unknown")
            self.assertEqual(out["warning"], watch_state.DELIVERY_WARNING_UNKNOWN)

    def test_a_job_id_absent_from_the_listing_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", "deadbeef0000")
            with hermes(tmp, [listing(), runs()]):
                code, out = self.preflight(wd)
            self.assertEqual((code, out["delivery"]), (0, "unknown"), msg=out)

    def test_a_nonzero_cli_exit_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            with hermes(tmp, [listing(exit_code=2), runs()]):
                code, out = self.preflight(wd)
            self.assertEqual((code, out["delivery"]), (0, "unknown"), msg=out)

    def test_a_missing_binary_is_unknown_rather_than_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            missing = os.path.join(tmp, "no-such-hermes")
            with hermes(tmp, [listing()], binary=missing):
                code, out = self.preflight(wd)
            self.assertEqual((code, out["delivery"]), (0, "unknown"), msg=out)

    def test_preflight_mutates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, started, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            before = db_query(wd, "SELECT key, value FROM settings ORDER BY key")
            cycles = db_query(wd, "SELECT * FROM cycles ORDER BY id")
            with hermes(tmp, [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")]):
                code, _ = self.preflight(wd)
            self.assertEqual(code, 0)
            self.assertEqual(db_query(wd, "SELECT key, value FROM settings ORDER BY key"), before)
            self.assertEqual(db_query(wd, "SELECT * FROM cycles ORDER BY id"), cycles)


# ------------------------------------------------------------------
# Silence rules (spec sections 5.3 and 6)
# ------------------------------------------------------------------

class TestSilentRules(unittest.TestCase):
    def test_failed_preflight_forces_a_report_on_an_otherwise_quiet_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, started = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            self.assertEqual((code, started["status"]), (0, "started"), msg=started)
            set_cycle_outcome(wd, started["cycle_id"], "complete", "quiet")

            with hermes(
                tmp,
                [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")],
                WATCH_STATE_NOW=T2,
            ):
                code, final = run_cli("finalize-run", "--workdir", wd, "--run-token", started["run_token"])
            self.assertEqual(code, 0, msg=final)
            # complete + quiet would be [SILENT]; a failed preflight cannot.
            self.assertEqual(final["response_mode"], "report")
            self.assertTrue(final["response_text"].startswith("Delivery warning: digest "))

            digest = read_text(final["digest_path"])
            self.assertEqual(digest.count("Delivery warning:"), 1)
            self.assertEqual(final["delivery"], "failed")
            self.assertEqual(setting(wd, "last_delivery_verdict"), "failed")

    def test_ok_preflight_still_earns_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, started = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            set_cycle_outcome(wd, started["cycle_id"], "complete", "quiet")
            with hermes(tmp, [listing(), runs()], WATCH_STATE_NOW=T2):
                code, final = run_cli("finalize-run", "--workdir", wd, "--run-token", started["run_token"])
            self.assertEqual(code, 0, msg=final)
            self.assertEqual(final["response_mode"], "silent")
            self.assertEqual(final["response_text"], "")
            self.assertNotIn("Delivery warning:", read_text(final["digest_path"]))

    def test_a_failed_run_still_carries_the_delivery_warning(self):
        """A failed run writes no digest of its own, but the PRIOR run's
        delivery is a separate fact: spec section 6 puts any preflight
        warning in the response.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, started, final = finalized_cycle(tmp, PRIOR_EXECUTION, now=T1)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, running = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            self.assertEqual((code, running["status"]), (0, "started"), msg=running)

            with hermes(
                tmp,
                [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")],
                WATCH_STATE_NOW=T2,
            ):
                code, out = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", running["run_token"], "--failed"
                )
            self.assertEqual((code, out["status"]), (0, "failed"), msg=out)
            self.assertEqual(out["delivery"], "failed")
            self.assertIsNone(out["digest_path"])
            self.assertEqual(out["response_mode"], "report")
            self.assertTrue(
                out["response_text"].startswith(
                    f"Delivery warning: digest {started['run_id']} generated {T1}"
                    f" may not have reached you. Inspect {final['digest_path']}."
                ),
                msg=out["response_text"],
            )
            self.assertIn("failed before finalization", out["response_text"])

    def test_a_failed_run_with_ok_preflight_reports_only_the_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION, now=T1)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, running = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            with env(WATCH_STATE_NOW=T2):
                code, out = run_cli(
                    "finalize-run", "--workdir", wd, "--run-token", running["run_token"],
                    "--failed", "--preflight", "ok",
                )
            self.assertEqual((code, out["status"]), (0, "failed"), msg=out)
            self.assertNotIn("Delivery warning:", out["response_text"])
            self.assertTrue(out["response_text"].startswith("Watch run "))

    def test_overlap_with_ok_preflight_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, _ = finalized_cycle(tmp, PRIOR_EXECUTION)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, held = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            self.assertEqual((code, held["status"]), (0, "started"), msg=held)

            with hermes(tmp, [listing(), runs()], WATCH_STATE_NOW=T1, HERMES_CRON_TIMEOUT="0"):
                code, overlap = run_cli(
                    "start-run", "--workdir", wd, "--scheduler-execution-id", "e-later"
                )
            self.assertEqual(code, 0, msg=overlap)
            self.assertEqual(overlap["status"], "skipped_overlap")
            self.assertEqual(overlap["response_mode"], "silent")
            self.assertEqual(overlap["response_text"], "")

    def test_overlap_with_failed_preflight_reports_without_writing_a_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, started, final = finalized_cycle(tmp, PRIOR_EXECUTION, now=T1)
            put_setting(wd, "cron_job_id", JOB_ID)
            code, held = start_run(wd, T1, "0", "--scheduler-execution-id", CURRENT_EXECUTION)
            self.assertEqual((code, held["status"]), (0, "started"), msg=held)
            cycles_before = db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0]
            runs_before = sorted(os.listdir(os.path.join(wd, "runs")))

            with hermes(
                tmp,
                [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")],
                WATCH_STATE_NOW=T2,
                HERMES_CRON_TIMEOUT="0",
            ):
                code, overlap = run_cli(
                    "start-run", "--workdir", wd, "--scheduler-execution-id", "e-later"
                )
            self.assertEqual(code, 0, msg=overlap)
            self.assertEqual(overlap["status"], "skipped_overlap")
            self.assertEqual(overlap["response_mode"], "report")
            # Rendered from prior immutable metadata only: no new run, no new
            # digest, no claim about findings.
            self.assertEqual(
                overlap["response_text"],
                f"Delivery warning: digest {started['run_id']} generated {T1}"
                f" may not have reached you. Inspect {final['digest_path']}.",
            )
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycles")[0][0], cycles_before)
            self.assertEqual(sorted(os.listdir(os.path.join(wd, "runs"))), runs_before)


# ------------------------------------------------------------------
# status (spec section 9)
# ------------------------------------------------------------------

class TestStatus(unittest.TestCase):
    def test_status_reports_topics_lease_cron_and_last_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _, final = finalized_cycle(tmp, PRIOR_EXECUTION, now=T1)
            put_setting(wd, "cron_job_id", JOB_ID)
            put_setting(wd, "cron_registration", "registered")
            put_setting(wd, "cron_fingerprint", json.dumps(FINGERPRINT))

            with hermes(tmp, [listing(), runs()], WATCH_STATE_NOW=T2) as log:
                code, out = run_cli("status", "--workdir", wd)
            self.assertEqual(code, 0, msg=out)
            # Read-only means read-only: status never subprocesses.
            self.assertEqual(calls(log), [])

            topic = out["topics"][0]
            self.assertEqual(topic["slug"], "topic-one")
            self.assertEqual(topic["lifecycle"], "active")
            self.assertEqual(topic["question"], "What changed?")
            self.assertEqual(topic["summary_revision"], 0)
            self.assertEqual(topic["facts"], {"active": 0, "total": 0})
            self.assertTrue(topic["dossier"].endswith("dossier.md"))

            self.assertIsNone(out["lease"])
            self.assertEqual(
                out["cron"],
                {"registration": "registered", "job_id": JOB_ID, "fingerprint": FINGERPRINT},
            )
            self.assertEqual(out["last_cycle"]["run_status"], "finalized")
            self.assertEqual(out["last_cycle"]["health"], "complete")
            self.assertEqual(out["last_cycle"]["research_outcome"], "quiet")
            self.assertEqual(out["last_cycle"]["digest_path"], final["digest_path"])
            # The verdict the last finalize-run stored, not a fresh probe.
            self.assertEqual(out["delivery"], {"verdict": "ok", "warning": None})
            self.assertIn("pending_cleanup", out)

    def test_status_reports_a_live_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = begin_topic(tmp, now=T0)
            with env(WATCH_STATE_NOW=T1):
                code, out = run_cli("status", "--workdir", wd)
            self.assertEqual(code, 0, msg=out)
            self.assertEqual(out["lease"]["kind"], "run")
            self.assertFalse(out["lease"]["expired"])
            self.assertEqual(out["lease"]["epoch"], begun["epoch"])
            self.assertTrue(out["lease"]["expires_at"])
            self.assertTrue(out["lease"]["deadline_at"])
            self.assertEqual(out["topics"][0]["lifecycle"], "pending")
            self.assertEqual(
                out["cron"], {"registration": "none", "job_id": None, "fingerprint": None}
            )
            self.assertIsNone(out["last_cycle"]["digest_path"])
            self.assertEqual(out["delivery"], {"verdict": "unknown", "warning": None})


if __name__ == "__main__":
    unittest.main()
