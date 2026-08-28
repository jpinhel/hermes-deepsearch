"""Task 7: end-to-end fake cron passes (spec tests 9-13).

Every other test file drives one layer of the helper. This one drives the
WHOLE surface the way the agent will inside a scheduled `watch-all` turn:
delivery preflight, start-run, a simulated delegated child that registers each
extracted URL and writes bytes to the path the helper handed it,
ingest-extracts, candidate-context per candidate, decisions.json, apply-cycle,
finalize-run -- against a real workdir, a real SQLite database, and the
`hermes` CLI stub.

`run_watch_pass` is that script. Nothing here reaches into the helper's
internals except read-only database inspection for assertions: every state
change goes through `main(argv)`, exactly like the agent's shell calls.

The clock is pinned on EVERY command of every sequence. A pass is a fixed
ladder of offsets from one instant (spec section 5.1's lease window is 1200
seconds at T=600, so a whole pass fits inside the window it opens), and a test
that wants a second pass moves its base rather than reading the wall clock.
"""

import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import watch_state

from test_watch_state import db_query, env, init_workdir, lease_row, read_text, run_cli, setting, start_run
from test_watch_cron_reg import (
    ANSI_GARBAGE,
    CURRENT_EXECUTION,
    FINGERPRINT,
    JOB_ID,
    PRIOR_EXECUTION,
    at,
    calls,
    hermes,
    inline,
    listing,
    runs,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "watch")
PAGES = os.path.join(FIXTURES, "pages")

# The watched topic. One question, one slug, three source URLs -- Phase 1 is
# single-topic and caps a discovery lane at three extracts.
SLUG = "coastal-ferry-fares"
QUESTION = "Which coastal ferry fares and sailings change on the island route?"
URL_A = "https://ferry-authority.example/fares/2026"
URL_B = "https://island-line.example/timetable/winter"
URL_C = "https://harbour-board.example/dredging/2026"

SUMMARY = "The island ferry route is watched for regulated fare and sailing changes."

# The line finalize-run puts in the digest body when any lane of the finalized
# cycle was sealed unjoined. Spelled out here on purpose: this suite is what
# pins the wording, not a reference to the helper's own constant. It names
# every trigger, because join_status='unjoined' covers a timed-out or
# interrupted child as well as a background handle.
COMPATIBILITY_WARNING = (
    "Compatibility warning: the delegation batch did not return a joined "
    "result (background handle, timeout, or interruption); this pass sealed "
    "its lane unjoined, recorded no evidence, and will retry the topic on the "
    "next pass."
)


# ------------------------------------------------------------------
# The extracted pages, and the candidate each one supports
# ------------------------------------------------------------------
# A child_behavior entry is (url, page). A page fixture name is written
# verbatim; literal bytes are written as given (b"" seals `invalid`); None
# registers the URL and writes nothing at all, which seals `missing`.

PAGE_A = (URL_A, "page-a.txt")
PAGE_B = (URL_B, "page-b.txt")
PAGE_C = (URL_C, "page-c.txt")
EMPTY_PAGE = (URL_C, b"")

# What the agent would classify out of each page. The quote is a verbatim
# fragment of the fixture; summary_line carries NO [n] mark, because citations
# are the helper's to render (shared-context: apply-cycle refuses `\[\d+\]`).
PAGE_CANDIDATES = {
    "page-a.txt": {
        "title": "Coastal Ferry Authority fare schedule notice",
        "evidence_quote": (
            "The authority will publish the 2027 regulated fare on 1 March 2027"
        ),
        "proposition": "publication date of the 2027 regulated fare",
        "text": "The 2027 regulated fare is published on 1 March 2027.",
        "scope": "mainland to island route",
        "summary_line": "The 2027 regulated fare is published on 1 March 2027.",
    },
    "page-b.txt": {
        "title": "Island Line winter sailing timetable",
        "evidence_quote": (
            "From 1 November 2026 the midday sailing is withdrawn on Tuesdays and"
            " Thursdays for scheduled maintenance of the loading ramp."
        ),
        "proposition": "midday sailing on the winter timetable",
        "text": "The midday sailing is withdrawn on Tuesdays and Thursdays from 1 November 2026.",
        "scope": "winter timetable",
        "summary_line": "The midday sailing is withdrawn on Tuesdays and Thursdays from November.",
    },
    "page-c.txt": {
        "title": "Harbour Board dredging programme",
        "evidence_quote": (
            "the approach channel depth measured in the most recent survey is"
            " unchanged from the previous survey"
        ),
        "proposition": "approach channel depth",
        "text": "The approach channel depth is unchanged from the previous survey.",
        "scope": "island harbour approach",
        "summary_line": "The approach channel depth is unchanged, so no vessel restriction applies.",
    },
}


def page_bytes(name):
    with open(os.path.join(PAGES, name), "rb") as handle:
        return handle.read()


# ------------------------------------------------------------------
# The Hermes CLI the preflight subprocesses
# ------------------------------------------------------------------
# Entries are matched by substring and never consumed, so one script answers
# every `cron list --all` / `cron runs <id>` a pass makes.

HERMES_SCRIPTS = {
    # A delivered prior execution: `cron list` shows `Last run ... ok` and the
    # newest terminal record completed.
    "ok": [listing("cron_list_ok.txt"), runs("cron_runs_ok.txt")],
    # The prior execution failed delivery: the job carries a `Delivery failed:`
    # line and its newest terminal record is `failed`.
    "failed": [listing("cron_list_failed.txt"), runs("cron_runs_failed.txt")],
    # Version skew: the listing parses, the execution history does not.
    "unknown": [listing("cron_list_ok.txt"), inline("cron runs", ANSI_GARBAGE)],
}


# ------------------------------------------------------------------
# The pass driver
# ------------------------------------------------------------------

# Offsets, in seconds, from a pass's base instant. The whole ladder fits well
# inside the 1200 second window start-run opens at +10.
# What a scheduled pass passes for --scheduler-execution-id: whatever
# delivery-preflight just reported as the running execution, which is where the
# agent gets it in production (spec section 5.3). A test that needs the cycle
# to claim a DIFFERENT execution -- the correlation cases -- passes an explicit
# id instead, and None omits the flag the way an interactive bootstrap does.
FROM_PREFLIGHT = object()

STEP_PREFLIGHT = 0
STEP_START = 10
STEP_CHILD = 20
STEP_INGEST = 60
STEP_CONTEXT = 70
STEP_APPLY = 80
STEP_SETUP = 90
STEP_FINALIZE = 100


class WatchPass:
    """Every JSON reply one simulated pass produced, in call order.

    A pass that never gets past `start-run` (refused_config, skipped_overlap)
    leaves everything downstream as None, which is what the agent sees too.
    """

    def __init__(self, workdir, child_behavior):
        self.workdir = workdir
        self.child_behavior = tuple(child_behavior)
        self.preflight = None
        self.start_code = self.started = None
        self.handles = {}                 # url -> handle
        self.paths = {}                   # handle -> absolute incoming path
        self.ingest_code = self.ingested = None
        self.contexts = []
        self.decisions = self.decisions_path = None
        self.apply_code = self.applied = None
        self.activated = self.registered = None
        self.final_code = self.final = None
        self.calls = []

    @property
    def status(self):
        return (self.started or {}).get("status")

    @property
    def token(self):
        return self.started["run_token"]

    @property
    def topic_id(self):
        return self.started["topic"]["id"]

    @property
    def cycle_id(self):
        return self.started["cycle_id"]

    @property
    def lane_id(self):
        return self.started["lane"]["lane_id"]


def run_watch_pass(
    workdir,
    tmp,
    *,
    child_behavior=(PAGE_B,),
    preflight_fixture="ok",
    lane_status="joined_success",
    base=0,
    execution_id=FROM_PREFLIGHT,
    adopt_token=None,
    decide=None,
    watchdog="0",
    slug=SLUG,
    activate=False,
    register_cron=False,
    ingest_fault=None,
):
    """Drive one whole watch pass through `main(argv)`.

    `child_behavior` is what the delegated child did: the (url, page) pairs it
    registered, and the bytes it wrote to the path register-extract returned.
    An empty tuple is a child that produced nothing at all -- which is what a
    `status=dispatched` cron reply leaves behind.

    `preflight_fixture` selects the Hermes CLI output the delivery preflight
    reads. `lane_status` is the per-lane completion status the agent reports
    to ingest-extracts.

    `activate` / `register_cron` belong to the one-off bootstrap pass (spec
    section 8.1): a scheduled pass runs neither.
    """
    result = WatchPass(workdir, child_behavior)
    with hermes(tmp, HERMES_SCRIPTS[preflight_fixture], HERMES_CRON_TIMEOUT=watchdog) as log:
        # 1. Delivery preflight, before start-run (spec section 5.3).
        with env(WATCH_STATE_NOW=at(base + STEP_PREFLIGHT)):
            code, result.preflight = run_cli("delivery-preflight", "--workdir", workdir)
        assert code == 0, result.preflight

        # 2. The lease. The execution id comes from the preflight reply the
        #    agent has in hand; an interactive bootstrap has no scheduler
        #    execution at all, passes None, and omits the flag.
        execution = (
            result.preflight["current_execution_id"]
            if execution_id is FROM_PREFLIGHT
            else execution_id
        )
        argv = ["start-run", "--workdir", workdir]
        if execution is not None:
            argv += ["--scheduler-execution-id", execution]
        if adopt_token is not None:
            argv += ["--adopt-token", adopt_token]
        with env(WATCH_STATE_NOW=at(base + STEP_START)):
            result.start_code, result.started = run_cli(*argv)
        if result.start_code != 0 or result.status != "started":
            result.calls = calls(log)
            return result                 # refused_config / skipped_overlap end the pass

        token = result.token
        cycle = str(result.cycle_id)
        lane_token = result.started["lane"]["lane_token"]

        # 3. The delegated child: one registration per extracted URL, and the
        #    bytes written to the only path this lane accepts.
        for url, page_name in result.child_behavior:
            with env(WATCH_STATE_NOW=at(base + STEP_CHILD)):
                code, registered = run_cli(
                    "register-extract", "--workdir", workdir,
                    "--lane-token", lane_token, "--url", url,
                )
            assert code == 0, registered
            result.handles[url] = registered["handle"]
            result.paths[registered["handle"]] = registered["path"]
            if page_name is not None:
                with open(registered["path"], "wb") as handle:
                    handle.write(
                        page_name if isinstance(page_name, bytes) else page_bytes(page_name)
                    )

        # 4. Seal the lane against the status the cron batch reported.
        with env(WATCH_STATE_NOW=at(base + STEP_INGEST), WATCH_STATE_FAULT=ingest_fault):
            result.ingest_code, result.ingested = run_cli(
                "ingest-extracts", "--workdir", workdir, "--run-token", token,
                "--cycle", cycle, "--lane-status", f"{result.lane_id}={lane_status}",
            )
        if result.ingest_code != 0:
            result.calls = calls(log)
            return result                 # a crashed seal ends the pass here

        # 5. Every admissible candidate passes through candidate-context
        #    before the parent writes its decision (spec section 5.2 step 4).
        doc = (decide or report_new_facts)(result)
        result.decisions = doc
        for entry in doc["candidates"]:
            fact = entry.get("fact") or {}
            text = f"{fact.get('proposition', '')} {fact.get('text') or entry['summary_line']}"
            with env(WATCH_STATE_NOW=at(base + STEP_CONTEXT)):
                code, context = run_cli(
                    "candidate-context", "--workdir", workdir, "--run-token", token,
                    "--cycle", cycle, "--text", text.strip(),
                )
            assert code == 0, context
            result.contexts.append(context)

        # 6. One fixed-schema decisions.json at the one path the helper knows.
        result.decisions_path = os.path.join(
            watch_state.cycle_dir(workdir, slug, result.cycle_id), "decisions.json"
        )
        with open(result.decisions_path, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)

        # 7. Commit the cycle.
        with env(WATCH_STATE_NOW=at(base + STEP_APPLY)):
            result.apply_code, result.applied = run_cli(
                "apply-cycle", "--workdir", workdir, "--run-token", token, "--cycle", cycle,
            )
        if result.apply_code != 0:
            result.calls = calls(log)
            return result

        # 8. Bootstrap only: the topic becomes schedulable, and the first
        #    watched topic registers the one global cron job.
        if activate:
            with env(WATCH_STATE_NOW=at(base + STEP_SETUP)):
                code, result.activated = run_cli(
                    "topic", "--workdir", workdir, "--action", "activate",
                    "--run-token", token, "--topic", str(result.topic_id),
                )
            assert code == 0, result.activated
        if register_cron:
            with env(WATCH_STATE_NOW=at(base + STEP_SETUP)):
                code, result.registered = run_cli(
                    "cron", "--workdir", workdir, "--action", "commit", "--run-token", token,
                    "--intent", "creating", "--fingerprint-json", json.dumps(FINGERPRINT),
                )
            assert code == 0, result.registered

        # 9. The digest, and the lease back. No --preflight: the helper runs
        #    the real read-only probe against the same stub.
        with env(WATCH_STATE_NOW=at(base + STEP_FINALIZE)):
            result.final_code, result.final = run_cli(
                "finalize-run", "--workdir", workdir, "--run-token", token,
            )
        result.calls = calls(log)
    return result


# ------------------------------------------------------------------
# decisions.json builders
# ------------------------------------------------------------------

def envelope(passing, candidates, *, health="complete", summary=SUMMARY):
    started = passing.started
    return {
        "schema": 1,
        "run_id": started["run_id"],
        "topic_id": started["topic"]["id"],
        "cycle_id": started["cycle_id"],
        "summary": summary,
        "health": health,
        "candidates": candidates,
    }


def new_fact(candidate_id, handle, url, page_name, source_event="new_source"):
    entry = PAGE_CANDIDATES[page_name]
    return {
        "candidate_id": candidate_id,
        "handle": handle,
        "source_event": source_event,
        "belief_effect": "new_fact",
        "url": url,
        "title": entry["title"],
        "evidence_quote": entry["evidence_quote"],
        "fact": {
            "proposition": entry["proposition"],
            "text": entry["text"],
            "scope": entry["scope"],
            "observed_at": None,
            "published_at": None,
            "effective_from": None,
            "effective_to": None,
        },
        "existing_fact_id": None,
        "summary_line": entry["summary_line"],
    }


def irrelevant(candidate_id, handle, url):
    return {
        "candidate_id": candidate_id,
        "handle": handle,
        "source_event": "no_source_change",
        "belief_effect": "irrelevant",
        "url": url,
        "title": "",
        "evidence_quote": "",
        "fact": None,
        "existing_fact_id": None,
        "summary_line": "Nothing on this page bears on the watched question.",
    }


def report_new_facts(passing):
    """The default decision: one new fact per page the child actually wrote."""
    candidates = []
    for index, (url, page_name) in enumerate(passing.child_behavior, start=1):
        if page_name is None:
            continue
        candidates.append(new_fact(f"c{index}", passing.handles[url], url, page_name))
    return envelope(passing, candidates)


def quiet(passing):
    """A complete pass that looked at a page and found nothing reportable."""
    url, _ = passing.child_behavior[0]
    return envelope(passing, [irrelevant("c1", passing.handles[url], url)])


def optimistic(passing):
    """No candidates, and the agent claiming a clean run. Whatever health the
    pass records is then the helper's own reading of what the lanes did.
    """
    return envelope(passing, [], health="complete")


def dispatched(passing):
    """What the agent writes when cron returned `status=dispatched`: no
    candidate at all, and health floored at partial (spec section 5.2).
    """
    return envelope(passing, [], health="partial")


# ------------------------------------------------------------------
# Workdir fixtures
# ------------------------------------------------------------------

def bootstrap(tmp, *, base=0):
    """`/deepsearch watch <question>`, run end to end (spec section 8.1).

    A pending topic, its bootstrap cycle adopted by start-run, one committed
    fact and source, the topic activated, the one global cron job adopted from
    the listing, and the run finalized. Every later pass in a test starts from
    this state, which is the state a real scheduled pass starts from.
    """
    workdir = init_workdir(tmp)
    with env(WATCH_STATE_NOW=at(base)):
        code, begun = run_cli(
            "topic", "--workdir", workdir, "--action", "begin",
            "--question", QUESTION, "--slug", SLUG,
        )
    assert code == 0, begun

    passing = run_watch_pass(
        workdir, tmp,
        child_behavior=(PAGE_A,),
        preflight_fixture="ok",
        base=base + 10,
        # The bootstrap is interactive, not a scheduled execution: it records
        # no scheduler execution id of its own.
        execution_id=None,
        adopt_token=begun["run_token"],
        activate=True,
        register_cron=True,
    )
    # Everything downstream depends on this state, so it is checked here
    # rather than left to fail obscurely inside a test.
    assert passing.final_code == 0, passing.final
    assert passing.applied["findings"] == 1, passing.applied
    assert passing.activated == {"status": "active"}, passing.activated
    assert passing.registered["status"] == "registered", passing.registered
    assert setting(workdir, "cron_job_id") == JOB_ID
    assert setting(workdir, "cron_registration") == "registered"
    assert setting(workdir, "topic_bootstrap") is None
    # start-run --adopt-token reuses the bootstrap cycle rather than opening
    # a second one, and rotates the lane token it was handed.
    assert passing.cycle_id == begun["cycle_id"], (passing.cycle_id, begun["cycle_id"])
    assert passing.lane_id == begun["lane"]["lane_id"]
    assert passing.started["lane"]["lane_token"] != begun["lane"]["lane_token"]
    assert db_query(workdir, "SELECT COUNT(*) FROM cycles")[0][0] == 1
    assert lease_row(workdir) is None
    return workdir, begun, passing


def cycle_row(workdir, cycle_id):
    row = db_query(
        workdir,
        "SELECT run_status, health, research_outcome, applied, digest_path, digest_hash,"
        " scheduler_execution_id, lease_epoch FROM cycles WHERE id = ?",
        (cycle_id,),
    )[0]
    return dict(zip(
        ("run_status", "health", "research_outcome", "applied", "digest_path", "digest_hash",
         "scheduler_execution_id", "lease_epoch"),
        row,
    ))


def lane_row(workdir, lane_id):
    row = db_query(
        workdir,
        "SELECT seal_state, join_status, token_hash FROM cycle_lanes WHERE lane_id = ?",
        (lane_id,),
    )[0]
    return dict(zip(("seal_state", "join_status", "token_hash"), row))


def file_extracts(workdir, cycle_id):
    return db_query(
        workdir,
        "SELECT handle, state, reason, canonical_url, content_hash FROM cycle_extracts"
        " WHERE cycle_id = ? AND kind = 'file' ORDER BY id",
        (cycle_id,),
    )


def candidate_extracts(workdir, cycle_id):
    return db_query(
        workdir,
        "SELECT filename, handle, state, reason FROM cycle_extracts"
        " WHERE cycle_id = ? AND kind = 'candidate' ORDER BY id",
        (cycle_id,),
    )


def counts(workdir):
    return {
        table: db_query(workdir, f"SELECT COUNT(*) FROM {table}")[0][0]
        for table in ("facts", "sources", "fact_sources", "cycle_findings")
    }


def digest_body(passing):
    """The digest text under its header -- what finalize-run hands back as
    response_text in report mode.
    """
    text = read_text(passing.final["digest_path"])
    return text.split("\n\n", 2)[2].rstrip("\n")


def trace(workdir, cycle_id, slug=SLUG):
    return json.loads(
        read_text(os.path.join(watch_state.cycle_dir(workdir, slug, cycle_id), "trace.json"))
    )


def view(workdir, name, slug=SLUG):
    return read_text(os.path.join(workdir, "topics", slug, name))


def citation_number(workdir, url):
    rows = db_query(
        workdir,
        "SELECT citation_number FROM sources WHERE canonical_url = ?",
        (watch_state.canonicalize_url(url),),
    )
    return rows[0][0] if rows else None


# ------------------------------------------------------------------
# Spec test 9: a nominal scheduled pass
# ------------------------------------------------------------------

class TestNominalPass(unittest.TestCase):
    def test_nominal_pass_finding_reported(self):
        """One new fact discovered on a scheduled pass reaches the digest with
        a helper-rendered citation, and the stored hash describes the file.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, boot = bootstrap(tmp)
            before = counts(workdir)

            passing = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B,), preflight_fixture="ok",
                lane_status="joined_success", base=2000,
            )
            self.assertEqual(passing.start_code, 0, msg=passing.started)
            self.assertEqual(passing.status, "started")
            self.assertEqual(passing.final_code, 0, msg=passing.final)

            # The child never named a file: it presented a lane token and a
            # URL, and got back the only path this lane accepts.
            self.assertEqual(
                passing.paths["x1"],
                os.path.join(
                    watch_state.incoming_dir(
                        workdir, SLUG, passing.cycle_id, passing.lane_id
                    ),
                    "extract-1.md",
                ),
            )

            # The lane sealed with the child's bytes admitted.
            self.assertEqual(
                lane_row(workdir, passing.lane_id),
                {"seal_state": "sealed", "join_status": "joined_success", "token_hash": None},
            )
            extracts = file_extracts(workdir, passing.cycle_id)
            self.assertEqual([(row[0], row[1]) for row in extracts], [("x1", "snapshotted")])
            self.assertEqual(extracts[0][3], watch_state.canonicalize_url(URL_B))
            self.assertEqual(
                extracts[0][4], hashlib.sha256(page_bytes("page-b.txt")).hexdigest()
            )

            # The bytes are in SQLite, and the lane directory moved out of
            # incoming: the sealed copy is retained artifact, not evidence.
            self.assertEqual(
                zlib.decompress(
                    db_query(
                        workdir,
                        "SELECT snapshot_z FROM cycle_extracts WHERE cycle_id = ? AND handle = 'x1'",
                        (passing.cycle_id,),
                    )[0][0]
                ),
                page_bytes("page-b.txt"),
            )
            self.assertFalse(os.path.exists(
                watch_state.incoming_dir(workdir, SLUG, passing.cycle_id, passing.lane_id)
            ))
            sealed = watch_state.sealed_dir(workdir, SLUG, passing.cycle_id, passing.lane_id)
            self.assertTrue(os.path.isdir(sealed))
            # Snapshotting is a move into SQLite: the source file is gone, so
            # no later writer can alter the bytes the cycle admitted.
            self.assertEqual(os.listdir(sealed), [])

            # One new fact, one new source, one evidence relation, one digest row.
            after = counts(workdir)
            self.assertEqual(after["facts"], before["facts"] + 1)
            self.assertEqual(after["sources"], before["sources"] + 1)
            self.assertEqual(after["fact_sources"], before["fact_sources"] + 1)
            self.assertEqual(after["cycle_findings"], before["cycle_findings"] + 1)

            self.assertEqual(passing.applied["status"], "applied")
            self.assertEqual(passing.applied["findings"], 1)
            self.assertEqual(passing.applied["health"], "complete")
            self.assertEqual(passing.applied["research_outcome"], "findings")
            self.assertEqual(passing.applied["render"], "ok")

            # The citation the helper minted for this candidate, echoed back.
            number = citation_number(workdir, URL_B)
            self.assertEqual(number, 2)                    # 1 belongs to the bootstrap source
            self.assertEqual(passing.applied["citations"], {"c1": [number]})

            # The digest is a report, and its line carries the helper's [n].
            self.assertEqual(passing.final["status"], "finalized")
            self.assertEqual(passing.final["delivery"], "ok")
            self.assertEqual(passing.final["response_mode"], "report")
            line = (
                f"- [discovered] {PAGE_CANDIDATES['page-b.txt']['summary_line']} [{number}]"
            )
            self.assertEqual(digest_body(passing), line)
            self.assertEqual(passing.final["response_text"], line)

            # The stored hash describes the bytes on disk, and the file is 0600.
            stored = cycle_row(workdir, passing.cycle_id)
            self.assertEqual(stored["run_status"], "finalized")
            self.assertEqual(stored["digest_path"], passing.final["digest_path"])
            self.assertEqual(
                stored["digest_hash"],
                hashlib.sha256(
                    read_text(passing.final["digest_path"]).encode("utf-8")
                ).hexdigest(),
            )
            self.assertEqual(
                stat.S_IMODE(os.stat(passing.final["digest_path"]).st_mode), 0o600
            )
            # And the id the cycle stored is the one the preflight reported,
            # not a constant this driver invented: that correlation is the only
            # thing that lets a later failed delivery name this exact digest.
            self.assertEqual(stored["scheduler_execution_id"], CURRENT_EXECUTION)
            self.assertEqual(
                stored["scheduler_execution_id"], passing.preflight["current_execution_id"]
            )

            # The same line renders into the cycle delta, and [n] resolves.
            delta = read_text(
                os.path.join(
                    watch_state.cycle_dir(workdir, SLUG, passing.cycle_id), "delta.md"
                )
            )
            self.assertIn(line, delta)
            self.assertIn(f"[{number}]", view(workdir, "sources.md"))
            self.assertIn(watch_state.canonicalize_url(URL_B), view(workdir, "sources.md"))
            self.assertIn(PAGE_CANDIDATES["page-b.txt"]["text"], view(workdir, "dossier.md"))

            # The pass is the only one that ran: the bootstrap cycle is untouched.
            self.assertEqual(cycle_row(workdir, boot.cycle_id)["run_status"], "finalized")
            self.assertIsNone(lease_row(workdir))

            # The preflight really did subprocess the CLI, twice: once for the
            # agent's own read, once inside finalize-run.
            self.assertEqual(
                passing.calls,
                ["cron list --all", f"cron runs {JOB_ID}"] * 2,
            )


# ------------------------------------------------------------------
# Spec tests 9 / 10: [SILENT] is earned
# ------------------------------------------------------------------

class TestQuietPass(unittest.TestCase):
    def test_quiet_pass_is_silent_only_when_preflight_ok(self):
        """A complete quiet pass goes [SILENT] only while delivery preflight
        says ok; the same pass under a failed prior delivery reports, with
        exactly one warning naming the digest that may not have arrived.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            before = counts(workdir)

            # Pass one: quiet, delivery ok -> silent.
            first = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_C,), preflight_fixture="ok",
                lane_status="joined_success", base=2000, decide=quiet,
                execution_id=PRIOR_EXECUTION,
            )
            self.assertEqual(first.final_code, 0, msg=first.final)
            self.assertEqual(first.preflight["delivery"], "ok")
            self.assertIsNone(first.preflight["warning"])
            self.assertEqual(first.applied["findings"], 0)
            self.assertEqual(
                (first.applied["health"], first.applied["research_outcome"]),
                ("complete", "quiet"),
            )
            self.assertEqual(first.final["response_mode"], "silent")
            self.assertEqual(first.final["response_text"], "")
            # Silent still writes the immutable digest: [SILENT] is what the
            # agent says, not a decision to record nothing.
            self.assertEqual(digest_body(first), "No reportable findings.")
            self.assertEqual(counts(workdir), before)      # irrelevant changes nothing

            # Pass two: the same quiet cycle, but the prior delivery failed.
            second = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_C,), preflight_fixture="failed",
                lane_status="joined_success", base=4000, decide=quiet,
                execution_id=CURRENT_EXECUTION,
            )
            self.assertEqual(second.final_code, 0, msg=second.final)
            self.assertEqual(second.preflight["delivery"], "failed")
            self.assertEqual(
                (second.applied["health"], second.applied["research_outcome"]),
                ("complete", "quiet"),
            )
            self.assertEqual(second.final["response_mode"], "report")

            # The warning names pass one's digest, because pass one is the
            # finalized record that claims the failed scheduler execution.
            prior = cycle_row(workdir, first.cycle_id)
            self.assertEqual(prior["scheduler_execution_id"], PRIOR_EXECUTION)
            expected = watch_state.DELIVERY_WARNING_TEMPLATE.format(
                run_id=first.started["run_id"],
                timestamp=db_query(
                    workdir, "SELECT finished_at FROM cycles WHERE id = ?", (first.cycle_id,)
                )[0][0],
                digest_path=prior["digest_path"],
            )
            self.assertEqual(second.preflight["warning"], expected)
            self.assertEqual(
                digest_body(second), f"{expected}\n\nNo reportable findings."
            )
            self.assertEqual(second.final["response_text"], digest_body(second))
            # Exactly one warning, even though the cycle is otherwise quiet.
            self.assertEqual(read_text(second.final["digest_path"]).count(expected), 1)
            self.assertEqual(setting(workdir, "last_delivery_verdict"), "failed")
            self.assertEqual(setting(workdir, "last_delivery_warning"), expected)

    def test_quiet_pass_with_unreadable_cli_is_not_silent(self):
        """`unknown` is not `ok`: a compatibility warning still forces a
        response out of an otherwise silent pass (spec section 5.3).
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            passing = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_C,), preflight_fixture="unknown",
                base=2000, decide=quiet,
            )
            self.assertEqual(passing.final_code, 0, msg=passing.final)
            self.assertEqual(passing.preflight["delivery"], "unknown")
            self.assertEqual(
                (passing.applied["health"], passing.applied["research_outcome"]),
                ("complete", "quiet"),
            )
            self.assertEqual(passing.final["response_mode"], "report")
            self.assertEqual(
                digest_body(passing),
                f"{watch_state.DELIVERY_WARNING_UNKNOWN}\n\nNo reportable findings.",
            )


# ------------------------------------------------------------------
# Spec test 11: a background cron handle
# ------------------------------------------------------------------

class TestDispatchedResult(unittest.TestCase):
    def test_dispatched_result_seals_unjoined(self):
        """`status=dispatched` means no synchronous result exists. The pass
        seals its lane unjoined, snapshots no bytes, mutates no canonical
        state, and records partial + inconclusive (spec section 5.2).
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            before = counts(workdir)

            # The child never ran, so it registered nothing.
            passing = run_watch_pass(
                workdir, tmp, child_behavior=(), preflight_fixture="ok",
                lane_status="unjoined", base=2000, decide=dispatched,
            )
            self.assertEqual(passing.final_code, 0, msg=passing.final)

            # The lane is discarded and its child token revoked. `discarded` is
            # reachable only through an unjoined seal, and the join status the
            # agent reported is recorded alongside it.
            lane = lane_row(workdir, passing.lane_id)
            self.assertEqual(lane["seal_state"], "discarded")
            self.assertEqual(lane["join_status"], "unjoined")
            self.assertIsNone(lane["token_hash"])
            self.assertEqual(passing.ingested["lanes"], {passing.lane_id: "discarded"})

            # No bytes: no snapshot rows at all, and none stored.
            self.assertEqual(file_extracts(workdir, passing.cycle_id), [])
            self.assertEqual(passing.ingested["extracts"], [])
            self.assertEqual(passing.ingested["quarantined"], 0)
            self.assertEqual(
                db_query(
                    workdir,
                    "SELECT COUNT(*) FROM cycle_extracts WHERE cycle_id = ?"
                    " AND snapshot_z IS NOT NULL",
                    (passing.cycle_id,),
                )[0][0],
                0,
            )

            # No source or fact mutation: the dossier is exactly what the
            # bootstrap left, and no finding row was written.
            self.assertEqual(counts(workdir), before)

            # partial + inconclusive: a discarded lane caps health at partial,
            # and no admissible evidence can never be honestly quiet.
            self.assertEqual(
                (passing.applied["health"], passing.applied["research_outcome"]),
                ("partial", "inconclusive"),
            )
            stored = cycle_row(workdir, passing.cycle_id)
            self.assertEqual((stored["health"], stored["research_outcome"]),
                             ("partial", "inconclusive"))

            # The pass is reported even though delivery preflight was ok: an
            # inconclusive outcome may not collapse to [SILENT].
            self.assertEqual(passing.preflight["delivery"], "ok")
            self.assertEqual(passing.final["response_mode"], "report")
            # The compatibility warning is the HELPER's, written into the
            # digest body -- so the immutable digest_hash covers it and the
            # agent still returns the file verbatim.
            self.assertEqual(
                digest_body(passing),
                f"{COMPATIBILITY_WARNING}\n\nNo reportable findings.",
            )
            self.assertEqual(passing.final["response_text"], digest_body(passing))
            digest = read_text(passing.final["digest_path"])
            self.assertEqual(digest.count(COMPATIBILITY_WARNING), 1)
            self.assertEqual(
                cycle_row(workdir, passing.cycle_id)["digest_hash"],
                hashlib.sha256(digest.encode("utf-8")).hexdigest(),
            )

            # The audit trace records the discarded lane and nothing else.
            recorded = trace(workdir, passing.cycle_id)
            self.assertEqual(recorded["lanes"], {passing.lane_id: "discarded"})
            self.assertEqual(recorded["extracts"], [])
            self.assertEqual(recorded["quarantined_candidates"], [])
            self.assertEqual(recorded["health"], "partial")
            self.assertEqual(recorded["research_outcome"], "inconclusive")

            # And the floor is the HELPER's, not the agent's: the same
            # dispatched pass with decisions.json claiming a clean run still
            # lands partial + inconclusive. health in decisions.json is a
            # floor the agent can only lower (spec section 6).
            optimistic_pass = run_watch_pass(
                workdir, tmp, child_behavior=(), preflight_fixture="ok",
                lane_status="unjoined", base=3000, decide=optimistic,
            )
            self.assertEqual(optimistic_pass.final_code, 0, msg=optimistic_pass.final)
            self.assertEqual(optimistic_pass.decisions["health"], "complete")
            self.assertEqual(
                (optimistic_pass.applied["health"], optimistic_pass.applied["research_outcome"]),
                ("partial", "inconclusive"),
            )
            self.assertEqual(
                cycle_row(workdir, optimistic_pass.cycle_id)["health"], "partial"
            )
            self.assertEqual(counts(workdir), before)

            # The topic is retried on the next pass, and that one commits.
            self.assertEqual(
                db_query(workdir, "SELECT lifecycle FROM topics WHERE id = ?",
                         (passing.topic_id,))[0][0],
                "active",
            )
            retry = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B,), preflight_fixture="ok", base=4000,
            )
            self.assertEqual(retry.final_code, 0, msg=retry.final)
            self.assertNotEqual(retry.cycle_id, passing.cycle_id)
            self.assertEqual(retry.applied["findings"], 1)
            self.assertEqual(
                (retry.applied["health"], retry.applied["research_outcome"]),
                ("complete", "findings"),
            )
            self.assertEqual(counts(workdir)["facts"], before["facts"] + 1)


    def test_dispatched_digest_orders_delivery_warning_first(self):
        """Both warnings can land on the same digest. The delivery warning is
        about the PREVIOUS pass and comes first; the compatibility warning is
        about this one; the findings block stays last.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            passing = run_watch_pass(
                workdir, tmp, child_behavior=(), preflight_fixture="failed",
                lane_status="unjoined", base=2000, decide=dispatched,
            )
            self.assertEqual(passing.final_code, 0, msg=passing.final)
            self.assertEqual(passing.preflight["delivery"], "failed")
            self.assertEqual(passing.final["response_mode"], "report")
            self.assertEqual(
                digest_body(passing),
                f"{passing.preflight['warning']}\n\n{COMPATIBILITY_WARNING}"
                "\n\nNo reportable findings.",
            )
            self.assertEqual(passing.final["response_text"], digest_body(passing))


# ------------------------------------------------------------------
# Spec section 6: the execution-health matrix
# ------------------------------------------------------------------

class TestOutcomeMatrix(unittest.TestCase):
    def test_outcome_matrix(self):
        """The four lane shapes a Phase 1 pass can end in.

        Every row writes decisions.json with health "complete", so what the
        pass records is the helper's own reading of what the lanes did.
        `failed` needs both halves of spec section 6 -- no lane produced valid
        evidence AND execution errored -- and a degraded extract is the
        evidence that a child attempted the work and it did not survive.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            before = counts(workdir)

            # Row 1 -- dispatched. The lane is discarded and nothing was ever
            # registered: no child ran, so nothing errored.
            row = run_watch_pass(
                workdir, tmp, child_behavior=(), lane_status="unjoined",
                base=2000, decide=optimistic,
            )
            self.assertEqual(row.final_code, 0, msg=row.final)
            self.assertEqual(file_extracts(workdir, row.cycle_id), [])
            self.assertEqual(
                (row.applied["health"], row.applied["research_outcome"]),
                ("partial", "inconclusive"),
                msg="dispatched lane with nothing registered",
            )

            # Row 2 -- a child produced a file and the lane was still declared
            # unjoined. Work was attempted and none of it survived.
            row = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B,), lane_status="unjoined",
                base=4000, decide=optimistic,
            )
            self.assertEqual(row.final_code, 0, msg=row.final)
            self.assertEqual(
                [(entry[0], entry[1], entry[2]) for entry in file_extracts(workdir, row.cycle_id)],
                [("x1", "quarantined", "lane_unjoined")],
            )
            self.assertEqual(
                (row.applied["health"], row.applied["research_outcome"]),
                ("failed", "inconclusive"),
                msg="unjoined lane over a produced file",
            )
            # The compatibility warning keys off join_status, so an unjoined
            # lane carries it whatever the child left behind.
            self.assertIn(COMPATIBILITY_WARNING, digest_body(row))

            # Row 3 -- the lane joined and every extract it returned is
            # invalid. Spec section 6: "Backend returned only invalid
            # extracts: failed + inconclusive."
            row = run_watch_pass(
                workdir, tmp, child_behavior=(EMPTY_PAGE,), lane_status="joined_success",
                base=6000, decide=optimistic,
            )
            self.assertEqual(row.final_code, 0, msg=row.final)
            self.assertEqual(
                [(entry[0], entry[1]) for entry in file_extracts(workdir, row.cycle_id)],
                [("x1", "invalid")],
            )
            self.assertEqual(
                (row.applied["health"], row.applied["research_outcome"]),
                ("failed", "inconclusive"),
                msg="joined lane whose only extract is invalid",
            )
            self.assertEqual(row.final["response_mode"], "report")

            # Row 4 -- the lane joined and there was simply nothing worth
            # extracting. A complete pass with nothing to say.
            row = run_watch_pass(
                workdir, tmp, child_behavior=(), lane_status="joined_success",
                base=8000, decide=optimistic,
            )
            self.assertEqual(row.final_code, 0, msg=row.final)
            self.assertEqual(file_extracts(workdir, row.cycle_id), [])
            self.assertEqual(
                (row.applied["health"], row.applied["research_outcome"]),
                ("complete", "quiet"),
                msg="joined lane with nothing extract-worthy",
            )
            self.assertEqual(row.final["response_mode"], "silent")
            # A joined lane never carries the warning, even with no extracts.
            self.assertEqual(digest_body(row), "No reportable findings.")

            # Not one of the four rows touched canonical state.
            self.assertEqual(counts(workdir), before)


# ------------------------------------------------------------------
# Spec tests 3 / 9: overlap
# ------------------------------------------------------------------

class TestOverlapPass(unittest.TestCase):
    def test_overlap_pass(self):
        """A pass that starts while another still holds the lease writes
        nothing, and is [SILENT] only when delivery preflight is ok.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            before = counts(workdir)

            # A previous pass is still mid-flight: it took the lease and has
            # not finalized.
            code, holder = start_run(
                workdir, at(2000), "0", "--scheduler-execution-id", "held-execution"
            )
            self.assertEqual((code, holder["status"]), (0, "started"), msg=holder)
            held = lease_row(workdir)
            cycles_before = db_query(workdir, "SELECT COUNT(*) FROM cycles")[0][0]

            # The scheduled pass arrives on top of it. Preflight ok -> silent.
            passing = run_watch_pass(
                workdir, tmp, preflight_fixture="ok", base=2100,
            )
            self.assertEqual(passing.start_code, 0, msg=passing.started)
            self.assertEqual(passing.status, "skipped_overlap")
            self.assertEqual(passing.started["delivery"], "ok")
            self.assertEqual(passing.started["response_mode"], "silent")
            self.assertEqual(passing.started["response_text"], "")

            # Nothing was written: same lease, same epoch, no new cycle, no
            # digest, no canonical change.
            self.assertEqual(lease_row(workdir), held)
            self.assertEqual(db_query(workdir, "SELECT COUNT(*) FROM cycles")[0][0], cycles_before)
            self.assertEqual(counts(workdir), before)
            self.assertNotIn("digest_path", passing.started)

            # Same overlap, unverified delivery -> the warning is rendered from
            # prior immutable metadata, and the pass may not go silent.
            warned = run_watch_pass(
                workdir, tmp, preflight_fixture="failed", base=2200,
            )
            self.assertEqual(warned.status, "skipped_overlap")
            self.assertEqual(warned.started["delivery"], "failed")
            self.assertEqual(warned.started["response_mode"], "report")
            self.assertEqual(
                warned.started["response_text"], warned.preflight["warning"]
            )
            self.assertTrue(
                warned.started["response_text"].startswith("Delivery warning:"),
                msg=warned.started["response_text"],
            )
            self.assertEqual(lease_row(workdir), held)
            self.assertEqual(counts(workdir), before)

            # The overlapping passes fenced nothing: the run that held the
            # lease still owns it and finishes on its own token.
            with env(WATCH_STATE_NOW=at(2300)):
                code, finished = run_cli(
                    "finalize-run", "--workdir", workdir,
                    "--run-token", holder["run_token"], "--failed", "--preflight", "ok",
                )
            self.assertEqual((code, finished["status"]), (0, "failed"), msg=finished)
            self.assertIsNone(lease_row(workdir))


# ------------------------------------------------------------------
# Spec test 13: discovery traces carry only this cycle's handles
# ------------------------------------------------------------------

class TestDiscoveryTrace(unittest.TestCase):
    def test_discovery_trace_only_registered_handles(self):
        """Every citable handle is one THIS cycle registered. A handle that
        was valid in an earlier cycle is quarantine metadata here, and its
        presence prevents the pass from being quiet.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)

            # An earlier pass registers two URLs, so x2 is a real handle --
            # of a cycle that is over.
            earlier = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B, PAGE_C), preflight_fixture="ok",
                base=2000,
            )
            self.assertEqual(earlier.final_code, 0, msg=earlier.final)
            self.assertEqual(
                [(row[0], row[1]) for row in file_extracts(workdir, earlier.cycle_id)],
                [("x1", "snapshotted"), ("x2", "snapshotted")],
            )
            after_earlier = counts(workdir)

            # This pass registers only one URL, and the parent cites x2 anyway.
            def stale_handle(passing):
                url, _ = passing.child_behavior[0]
                return envelope(passing, [
                    irrelevant("c1", passing.handles[url], url),
                    new_fact("c2", "x2", URL_C, "page-c.txt"),
                ])

            passing = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B,), preflight_fixture="ok",
                base=4000, decide=stale_handle,
            )
            self.assertEqual(passing.final_code, 0, msg=passing.final)

            # Only x1 exists in this cycle, freshly registered and snapshotted.
            extracts = file_extracts(workdir, passing.cycle_id)
            self.assertEqual([(row[0], row[1]) for row in extracts], [("x1", "snapshotted")])
            self.assertEqual(extracts[0][3], watch_state.canonicalize_url(URL_B))
            self.assertEqual(passing.handles, {URL_B: "x1"})

            # x2 is genuinely stale, not fictional: it belongs to the earlier
            # cycle and is still snapshotted there.
            self.assertEqual(
                db_query(
                    workdir,
                    "SELECT cycle_id, state FROM cycle_extracts"
                    " WHERE kind = 'file' AND handle = 'x2'",
                )[0],
                (earlier.cycle_id, "snapshotted"),
            )

            # The candidate that cited it is quarantine metadata: no bytes, no
            # source, no fact.
            self.assertEqual(
                candidate_extracts(workdir, passing.cycle_id),
                [("c2", "x2", "quarantined", "unknown_handle")],
            )
            self.assertEqual(counts(workdir), after_earlier)
            self.assertEqual(passing.applied["findings"], 0)

            # Quiet is prevented: a quarantined candidate forces partial and
            # inconclusive even though the lane itself was clean.
            self.assertEqual(
                (passing.applied["health"], passing.applied["research_outcome"]),
                ("partial", "inconclusive"),
            )
            self.assertEqual(passing.final["response_mode"], "report")

            # The rendered trace shows both halves: this cycle's own extract,
            # and the rejected citation with its reason.
            recorded = trace(workdir, passing.cycle_id)
            self.assertEqual([entry["handle"] for entry in recorded["extracts"]], ["x1"])
            self.assertEqual(
                recorded["quarantined_candidates"],
                [{"candidate_id": "c2", "handle": "x2", "reason": "unknown_handle"}],
            )
            self.assertEqual(recorded["budget_flags"]["quarantined_candidates"], 1)


# ------------------------------------------------------------------
# Spec test 12: the runtime watchdog
# ------------------------------------------------------------------

class TestWatchdogRefusal(unittest.TestCase):
    def test_watchdog_refusal_pass(self):
        """An inactivity watchdog shorter than the child timeout refuses the
        pass visibly: no lease, no cycle, no delegation (spec section 7).
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            self.assertEqual(setting(workdir, "child_timeout_seconds"), "600")
            before = counts(workdir)
            cycles_before = db_query(workdir, "SELECT COUNT(*) FROM cycles")[0][0]
            epoch_before = setting(workdir, "fencing_epoch")

            passing = run_watch_pass(
                workdir, tmp, preflight_fixture="ok", base=2000, watchdog="300",
            )
            self.assertEqual(passing.start_code, 0, msg=passing.started)
            self.assertEqual(passing.status, "refused_config")

            warning = passing.started["warning"]
            self.assertIn("300s", warning)
            self.assertIn("600s", warning)
            self.assertIn("HERMES_CRON_TIMEOUT", warning)
            self.assertIn("No research ran and no state changed.", warning)

            # Refused before anything was taken or written.
            self.assertIsNone(lease_row(workdir))
            self.assertEqual(setting(workdir, "fencing_epoch"), epoch_before)
            self.assertEqual(db_query(workdir, "SELECT COUNT(*) FROM cycles")[0][0], cycles_before)
            self.assertEqual(counts(workdir), before)

            # The only CLI calls were the agent's own preflight: start-run
            # refused before it could delegate anything.
            self.assertEqual(passing.calls, ["cron list --all", f"cron runs {JOB_ID}"])

            # A watchdog of 0 means unlimited, and the same pass then runs.
            allowed = run_watch_pass(
                workdir, tmp, preflight_fixture="ok", base=4000, watchdog="0",
            )
            self.assertEqual(allowed.status, "started")
            self.assertEqual(allowed.final_code, 0, msg=allowed.final)
            self.assertEqual(allowed.applied["findings"], 1)

    def test_watchdog_of_1200_covers_a_1200_second_child(self):
        """The heavy-mode pairing: T=1200 needs H=1200 or unlimited, and the
        lease it opens is 1800 seconds wide (spec sections 5.1 and 7).
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            # Raise the child timeout the way the agent does, on start-run.
            with hermes(tmp, HERMES_SCRIPTS["ok"], HERMES_CRON_TIMEOUT="1200"):
                with env(WATCH_STATE_NOW=at(2000)):
                    code, started = run_cli(
                        "start-run", "--workdir", workdir,
                        "--scheduler-execution-id", CURRENT_EXECUTION,
                        "--child-timeout", "1200",
                    )
            self.assertEqual((code, started["status"]), (0, "started"), msg=started)
            self.assertEqual(setting(workdir, "child_timeout_seconds"), "1200")
            lease = lease_row(workdir)
            self.assertEqual(lease[5], at(2000 + 1200 + 600))   # expires_at
            self.assertEqual(lease[6], at(2000 + 3600))         # deadline_at

            with env(WATCH_STATE_NOW=at(2100), HERMES_CRON_TIMEOUT="600"):
                code, refused = run_cli(
                    "finalize-run", "--workdir", workdir,
                    "--run-token", started["run_token"], "--failed", "--preflight", "ok",
                )
            self.assertEqual((code, refused["status"]), (0, "failed"), msg=refused)

            # H=600 no longer covers T=1200, so the next pass refuses.
            passing = run_watch_pass(
                workdir, tmp, preflight_fixture="ok", base=4000, watchdog="600",
            )
            self.assertEqual(passing.status, "refused_config")
            self.assertIn("1200s", passing.started["warning"])
            self.assertIsNone(lease_row(workdir))


# ------------------------------------------------------------------
# Crash recovery across passes
# ------------------------------------------------------------------

class TestCrashRecovery(unittest.TestCase):
    def test_crash_mid_pass_recovers_next_pass(self):
        """A pass killed between the sealing commit and the rename leaves a
        lane mid-seal and a cycle running. The next pass, once the lease has
        expired, finishes that seal, marks the abandoned cycle, and proceeds.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _, _ = bootstrap(tmp)
            before = counts(workdir)

            crashed = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_B,), preflight_fixture="ok",
                base=2000, ingest_fault="seal_after_db_sealing",
            )
            self.assertEqual(crashed.start_code, 0, msg=crashed.started)
            self.assertEqual(crashed.ingest_code, 1, msg=crashed.ingested)
            self.assertEqual(crashed.ingested["code"], "fault")

            # Transaction A committed: the lane is sealing, its token revoked,
            # the filenames frozen. The rename never happened.
            lane = lane_row(workdir, crashed.lane_id)
            self.assertEqual(lane["seal_state"], "sealing")
            self.assertEqual(lane["join_status"], "joined_success")
            self.assertIsNone(lane["token_hash"])
            incoming = watch_state.incoming_dir(
                workdir, SLUG, crashed.cycle_id, crashed.lane_id
            )
            self.assertTrue(os.path.isdir(incoming))
            self.assertFalse(
                os.path.exists(
                    watch_state.sealed_dir(workdir, SLUG, crashed.cycle_id, crashed.lane_id)
                )
            )
            self.assertEqual(cycle_row(workdir, crashed.cycle_id)["run_status"], "running")
            self.assertEqual(counts(workdir), before)
            crashed_epoch = int(setting(workdir, "fencing_epoch"))

            # The next scheduled pass arrives after the lease window AND the
            # immutable one-hour deadline have both gone by.
            recovered = run_watch_pass(
                workdir, tmp, child_behavior=(PAGE_C,), preflight_fixture="ok",
                base=2000 + 7200,
            )
            self.assertEqual(recovered.start_code, 0, msg=recovered.started)
            self.assertEqual(recovered.status, "started")
            self.assertNotIn("housekeeping_errors", recovered.started)
            self.assertGreater(int(setting(workdir, "fencing_epoch")), crashed_epoch)

            # Housekeeping finished the seal the crash abandoned: the lane is
            # terminal, the directory moved, and the bytes are snapshotted --
            # in a cycle that will never be applied.
            healed = lane_row(workdir, crashed.lane_id)
            self.assertEqual(healed["seal_state"], "sealed")
            self.assertEqual(healed["join_status"], "joined_success")
            self.assertFalse(os.path.exists(incoming))
            self.assertEqual(
                [(row[0], row[1]) for row in file_extracts(workdir, crashed.cycle_id)],
                [("x1", "snapshotted")],
            )

            # The crashed run never learned its outcome, so this pass records
            # the abandonment rather than inventing a delivery result.
            stale = cycle_row(workdir, crashed.cycle_id)
            self.assertEqual(stale["run_status"], "abandoned")
            self.assertIsNone(stale["health"])
            self.assertIsNone(stale["research_outcome"])
            self.assertEqual(stale["applied"], 0)
            self.assertIsNone(stale["digest_path"])

            # And the recovering pass then does its own work normally.
            self.assertNotEqual(recovered.cycle_id, crashed.cycle_id)
            self.assertEqual(recovered.final_code, 0, msg=recovered.final)
            self.assertEqual(recovered.applied["findings"], 1)
            self.assertEqual(
                (recovered.applied["health"], recovered.applied["research_outcome"]),
                ("complete", "findings"),
            )
            self.assertEqual(counts(workdir)["facts"], before["facts"] + 1)
            self.assertEqual(
                citation_number(workdir, URL_C), 2
            )
            self.assertEqual(cycle_row(workdir, recovered.cycle_id)["run_status"], "finalized")
            self.assertIsNone(lease_row(workdir))

            # The abandoned cycle's evidence never leaked into the dossier.
            self.assertIsNone(citation_number(workdir, URL_B))


if __name__ == "__main__":
    unittest.main()
