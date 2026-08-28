"""Task 5: candidate-context ranking, atomic apply-cycle, rendered views.

Evidence semantics (spec section 3), the commit step of the cycle flow (spec
section 5.2 steps 4-7), the outcome model (spec section 6), and the context
budgets (spec section 10).

Every scenario runs through the REAL pipeline -- init, topic begin,
register-extract, a child writing its file, ingest-extracts, decisions.json,
apply-cycle -- because apply-cycle's whole job is to admit only evidence that
survived that pipeline.
"""

import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import watch_state

from test_watch_state import add_facts, db_query, env, init_workdir, read_text, run_cli
from test_watch_lanes import begin_topic, ingest, register, write_file

SLUG = "topic-one"
# Tests that pin the clock pin it into the PAST on purpose: the lease is taken
# against the real clock by `topic --action=begin`, so a pinned "now" that
# precedes it can never look expired, whatever time of day the suite runs at.
APPLY_AT = "2020-01-01T00:00:00Z"
BODY = b"an extracted paragraph about the price of X"
OTHER_BODY = b"a later paragraph about the price of X"


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------

def pipeline(tmp, urls=("https://example.com/a",), bodies=None, join="joined_success", seal=True):
    """init -> topic begin -> register -> child writes -> ingest.

    `bodies` maps a URL to the bytes the child writes; a URL with a body of
    None is registered but never written (so it seals `missing`), and b"" is
    written empty (so it seals `invalid`).
    """
    wd, begun = begin_topic(tmp, slug=SLUG)
    bodies = {} if bodies is None else bodies
    handles = {}
    for url in urls:
        code, out = register(wd, begun["lane"]["lane_token"], url)
        assert code == 0, out
        handles[url] = out["handle"]
        body = bodies.get(url, BODY)
        if body is not None:
            write_file(out["path"], body)
    if seal:
        code, out = ingest(
            wd, begun["run_token"], begun["cycle_id"], f"{begun['lane']['lane_id']}={join}"
        )
        assert code == 0, out
    return wd, begun, handles


def candidate(**overrides):
    """A valid `new_fact` candidate; override any field, and set `fact` or
    `existing_fact_id` to None to drop it (JSON null == absent).
    """
    base = {
        "candidate_id": "c1",
        "handle": "x1",
        "source_event": "new_source",
        "belief_effect": "new_fact",
        "url": "https://example.com/a",
        "title": "Example A",
        "evidence_quote": "X costs 10 as of today",
        "fact": {
            "proposition": "price of X",
            "text": "X costs 10",
            "scope": "FR",
            "observed_at": None,
            "published_at": None,
            "effective_from": None,
            "effective_to": None,
        },
        "existing_fact_id": None,
        # No [n]: citations are the helper's to render (apply-cycle refuses a
        # summary_line that types one).
        "summary_line": "X costs 10",
    }
    base.update(overrides)
    return base


def decisions_path(wd, cycle_id, slug=SLUG):
    return os.path.join(watch_state.cycle_dir(wd, slug, cycle_id), "decisions.json")


def write_decisions(wd, begun, candidates, summary="X is watched.", health="complete", **overrides):
    doc = {
        "schema": 1,
        "run_id": begun["run_id"],
        "topic_id": begun["topic_id"],
        "cycle_id": begun["cycle_id"],
        "summary": summary,
        "health": health,
        "candidates": candidates,
    }
    doc.update(overrides)
    return write_decisions_raw(wd, begun["cycle_id"], json.dumps(doc))


def write_decisions_raw(wd, cycle_id, text, slug=SLUG):
    path = decisions_path(wd, cycle_id, slug)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def apply_cycle(wd, run_token, cycle_id, fault=None, now=None):
    with env(WATCH_STATE_FAULT=fault, WATCH_STATE_NOW=now):
        return run_cli(
            "apply-cycle", "--workdir", wd, "--run-token", run_token, "--cycle", str(cycle_id)
        )


def context(wd, run_token, cycle_id, text=None, stdin=None):
    argv = [
        "candidate-context", "--workdir", wd, "--run-token", run_token, "--cycle", str(cycle_id)
    ]
    if text is not None:
        argv += ["--text", text]
    if stdin is not None:
        argv.append("--stdin")
        with mock.patch("sys.stdin", new=StubStdin(stdin)):
            return run_cli(*argv)
    return run_cli(*argv)


class StubStdin:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


def status(wd):
    return run_cli("status", "--workdir", wd)


def counts(wd):
    """Every row class apply-cycle can create, plus the revision it bumps."""
    return {
        "facts": db_query(wd, "SELECT COUNT(*) FROM facts")[0][0],
        "sources": db_query(wd, "SELECT COUNT(*) FROM sources")[0][0],
        "fact_sources": db_query(wd, "SELECT COUNT(*) FROM fact_sources")[0][0],
        "findings": db_query(wd, "SELECT COUNT(*) FROM cycle_findings")[0][0],
        "candidates": db_query(
            wd, "SELECT COUNT(*) FROM cycle_extracts WHERE kind = 'candidate'"
        )[0][0],
        "revision": db_query(wd, "SELECT summary_revision FROM topics")[0][0],
        "applied": db_query(wd, "SELECT applied FROM cycles")[0][0],
    }


def cycle_row(wd, cycle_id):
    row = db_query(
        wd, "SELECT health, research_outcome, applied, budget_flags FROM cycles WHERE id = ?",
        (cycle_id,),
    )[0]
    return {
        "health": row[0], "research_outcome": row[1], "applied": row[2],
        "budget_flags": json.loads(row[3]),
    }


def topic_dir(wd, slug=SLUG):
    return os.path.join(wd, "topics", slug)


def view(wd, name, slug=SLUG):
    return os.path.join(topic_dir(wd, slug), name)


def cycle_view(wd, cycle_id, name, slug=SLUG):
    return os.path.join(watch_state.cycle_dir(wd, slug, cycle_id), name)


def add_fact(wd, topic_id, proposition, text, scope="", status_="active"):
    conn = watch_state.open_db(wd)
    try:
        return conn.execute(
            "INSERT INTO facts (topic_id, proposition, text, scope, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, '2026-08-27T09:00:00Z')",
            (topic_id, proposition, text, scope, status_),
        ).lastrowid
    finally:
        conn.close()


# ------------------------------------------------------------------
# candidate-context
# ------------------------------------------------------------------

class TestCandidateContext(unittest.TestCase):
    def test_ranks_by_token_overlap_with_ties_by_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            topic_id = begun["topic_id"]
            unrelated = add_fact(wd, topic_id, "zulu", "yankee")
            tie_low = add_fact(wd, topic_id, "alpha", "beta")
            tie_high = add_fact(wd, topic_id, "alpha", "beta")
            best = add_fact(wd, topic_id, "alpha beta", "gamma")

            code, out = context(wd, begun["run_token"], begun["cycle_id"], "Alpha  beta gamma")
            self.assertEqual(code, 0, out)
            ids = [fact["id"] for fact in out["facts"]]
            # 3 shared tokens beats 2; the two equal scores order by fact id.
            self.assertEqual(ids, [best, tie_low, tie_high])
            self.assertNotIn(unrelated, ids)
            self.assertFalse(out["truncated"])
            self.assertFalse(out["over_budget"])

    def test_returns_active_and_historical_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            active = add_fact(wd, begun["topic_id"], "alpha", "beta")
            historical = add_fact(wd, begun["topic_id"], "alpha", "beta", status_="superseded")

            code, out = context(wd, begun["run_token"], begun["cycle_id"], "alpha beta")
            self.assertEqual(code, 0, out)
            self.assertEqual([fact["id"] for fact in out["facts"]], [active, historical])
            self.assertEqual(
                [fact["status"] for fact in out["facts"]], ["active", "superseded"]
            )
            self.assertEqual(
                sorted(out["facts"][0]),
                ["effective_from", "effective_to", "id", "proposition", "scope", "status", "text"],
            )

    def test_caps_at_twenty_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            add_facts(wd, begun["topic_id"], 25, text="alpha")

            code, out = context(wd, begun["run_token"], begun["cycle_id"], "alpha")
            self.assertEqual(code, 0, out)
            self.assertEqual(len(out["facts"]), 20)
            self.assertTrue(out["truncated"])
            self.assertEqual([fact["id"] for fact in out["facts"]], list(range(1, 21)))

    def test_truncates_at_the_fact_boundary_that_crosses_the_token_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            for _ in range(6):
                add_fact(wd, begun["topic_id"], "alpha", "alpha " * 300)

            code, out = context(wd, begun["run_token"], begun["cycle_id"], "alpha")
            self.assertEqual(code, 0, out)
            self.assertTrue(out["truncated"])
            self.assertLess(len(out["facts"]), 6)
            spent = sum(
                watch_state.estimate_tokens(json.dumps(fact, sort_keys=True))
                for fact in out["facts"]
            )
            self.assertLessEqual(spent, watch_state.CANDIDATE_CONTEXT_TOKENS)

    def test_accented_facts_are_charged_their_utf8_size(self):
        """The reply is UTF-8 JSON, so an accented fact costs what it weighs.

        Charged as \\uXXXX escapes, one of these facts alone eats 2,041 of the
        2,500-token cap and the second one is dropped -- a phantom over-budget
        that only ever fires on non-English topics.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            for _ in range(2):
                add_fact(wd, begun["topic_id"], "prix", "\u00e9" * 1000)

            code, out = context(wd, begun["run_token"], begun["cycle_id"], "prix")
            self.assertEqual(code, 0, out)
            self.assertEqual(len(out["facts"]), 2)
            self.assertFalse(out["truncated"])

            escaped = sum(
                watch_state.estimate_tokens(
                    json.dumps(fact, sort_keys=True, ensure_ascii=True)
                )
                for fact in out["facts"]
            )
            self.assertGreater(escaped, watch_state.CANDIDATE_CONTEXT_TOKENS)

    def test_stdin_carries_the_candidate_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            match = add_fact(wd, begun["topic_id"], "alpha", "beta")

            code, out = context(wd, begun["run_token"], begun["cycle_id"], stdin="alpha beta")
            self.assertEqual(code, 0, out)
            self.assertEqual([fact["id"] for fact in out["facts"]], [match])

    def test_refuses_empty_text_and_foreign_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            code, out = context(wd, begun["run_token"], begun["cycle_id"], "   ")
            self.assertEqual((code, out["code"]), (1, "missing_text"))

            code, out = context(wd, begun["run_token"], begun["cycle_id"] + 99, "alpha")
            self.assertEqual((code, out["code"]), (1, "unknown_cycle"))

            code, out = context(wd, "f" * 32, begun["cycle_id"], "alpha")
            self.assertEqual((code, out["code"]), (1, "stale_token"))

    def test_aggregate_budget_persists_over_budget_and_forces_partial_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            # ~600 tokens per fact: four fit under the 2,500-token per-call cap,
            # so five calls cross the 12,000-token per-topic aggregate.
            for _ in range(8):
                add_fact(wd, begun["topic_id"], "alpha", "alpha " * 300)

            flags = []
            for _ in range(12):
                code, out = context(wd, begun["run_token"], begun["cycle_id"], "alpha")
                self.assertEqual(code, 0, out)
                flags.append(out["over_budget"])
                if len(flags) >= 2 and flags[-1] and flags[-2]:
                    break
            self.assertFalse(flags[0], "one call cannot spend the whole topic budget")
            self.assertTrue(flags[-1], "repeated calls must exhaust the aggregate budget")
            # Once crossed it stays crossed: the flag is persisted, not derived
            # from the current call.
            self.assertTrue(flags[-2])

            row = cycle_row(wd, begun["cycle_id"])
            self.assertTrue(row["budget_flags"]["context_over_budget"])
            self.assertGreaterEqual(
                row["budget_flags"]["context_tokens_used"],
                watch_state.TOPIC_CONTEXT_TOKEN_BUDGET,
            )

            # Nothing to report, every lane healthy: only the blown context
            # budget stands between this cycle and a quiet pass, and spec
            # section 10 says it never silently labels the cycle quiet.
            write_decisions(wd, begun, [candidate(belief_effect="irrelevant", fact=None)])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["health"], "partial")
            self.assertEqual(out["research_outcome"], "inconclusive")


# ------------------------------------------------------------------
# apply-cycle: validation refusals
# ------------------------------------------------------------------

class TestApplyValidation(unittest.TestCase):
    def refuse(self, wd, begun, expected_code, candidates=None, raw=None, **doc):
        if raw is None:
            write_decisions(wd, begun, candidates if candidates is not None else [candidate()], **doc)
        else:
            write_decisions_raw(wd, begun["cycle_id"], raw)
        before = counts(wd)
        code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
        self.assertEqual(code, 1, out)
        self.assertEqual(out["code"], expected_code, out)
        self.assertEqual(counts(wd), before, f"{expected_code} mutated state")
        return out

    def test_document_level_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            cycle_id = begun["cycle_id"]

            # No file at all.
            before = counts(wd)
            code, out = apply_cycle(wd, begun["run_token"], cycle_id)
            self.assertEqual((code, out["code"]), (1, "no_decisions"))
            self.assertEqual(counts(wd), before)

            self.refuse(wd, begun, "invalid_json", raw="{not json")
            self.refuse(wd, begun, "invalid_json", raw='["a list"]')
            self.refuse(wd, begun, "decisions_too_large", raw=json.dumps({"pad": "x" * 300000}))
            self.refuse(wd, begun, "unknown_field", extra="nope")
            self.refuse(wd, begun, "schema_mismatch", schema=2)
            self.refuse(wd, begun, "id_mismatch", run_id="0" * 32)
            self.refuse(wd, begun, "id_mismatch", topic_id=99)
            self.refuse(wd, begun, "id_mismatch", cycle_id=99)
            self.refuse(wd, begun, "invalid_health", health="great")
            self.refuse(wd, begun, "summary_too_long", summary="mot " * 500)
            self.refuse(wd, begun, "invalid_summary", summary=7)
            self.refuse(wd, begun, "invalid_candidate", raw=json.dumps({
                "schema": 1, "run_id": begun["run_id"], "topic_id": begun["topic_id"],
                "cycle_id": cycle_id, "summary": "s", "health": "complete",
                "candidates": {"c1": "x"},
            }))
            self.refuse(
                wd, begun, "too_many_candidates",
                candidates=[candidate(candidate_id=f"c{n}") for n in range(13)],
            )

    def test_candidate_level_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            fact = candidate()["fact"]

            self.refuse(wd, begun, "unknown_field", candidates=[candidate(confidence=0.5)])
            self.refuse(
                wd, begun, "invalid_candidate",
                candidates=[candidate(), candidate(handle="x1")],
            )
            self.refuse(wd, begun, "invalid_candidate", candidates=[candidate(candidate_id=7)])
            self.refuse(wd, begun, "invalid_candidate", candidates=[candidate(summary_line="")])
            # Citations belong to the helper: a typed [n] refuses the whole file.
            self.refuse(
                wd, begun, "summary_line_has_citation",
                candidates=[candidate(summary_line="X costs 10 [1]")],
            )
            self.refuse(
                wd, begun, "summary_line_has_citation",
                candidates=[candidate(), candidate(candidate_id="c2", summary_line="see [12]")],
            )
            self.refuse(wd, begun, "invalid_source_event", candidates=[candidate(source_event="new")])
            self.refuse(wd, begun, "invalid_belief_effect", candidates=[candidate(belief_effect="x")])
            self.refuse(
                wd, begun, "quote_too_long", candidates=[candidate(evidence_quote="q" * 501)]
            )
            self.refuse(
                wd, begun, "invalid_timestamp",
                candidates=[candidate(fact=dict(fact, observed_at="yesterday"))],
            )
            self.refuse(
                wd, begun, "invalid_period",
                candidates=[candidate(fact=dict(
                    fact, effective_from="2026-08-27T00:00:00Z",
                    effective_to="2026-08-26T00:00:00Z",
                ))],
            )
            self.refuse(wd, begun, "fact_required", candidates=[candidate(fact=None)])
            self.refuse(
                wd, begun, "fact_required",
                candidates=[candidate(fact=dict(fact, proposition="  "))],
            )
            self.refuse(
                wd, begun, "unexpected_fact",
                candidates=[candidate(belief_effect="irrelevant")],
            )
            self.refuse(
                wd, begun, "existing_fact_required",
                candidates=[candidate(belief_effect="confirmation", fact=None)],
            )
            self.refuse(
                wd, begun, "unexpected_existing_fact", candidates=[candidate(existing_fact_id=1)]
            )
            self.refuse(
                wd, begun, "unknown_fact",
                candidates=[candidate(belief_effect="confirmation", fact=None, existing_fact_id=999)],
            )

    def test_confirmation_cannot_reference_a_historical_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            historical = add_fact(wd, begun["topic_id"], "alpha", "beta", status_="superseded")
            self.refuse(
                wd, begun, "unknown_fact",
                candidates=[candidate(
                    belief_effect="confirmation", fact=None, existing_fact_id=historical
                )],
            )

    def test_phase1_refuses_correction_conflict_supersession(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            for effect in ("correction", "conflict", "supersession"):
                out = self.refuse(
                    wd, begun, "phase1_effect",
                    candidates=[candidate(belief_effect=effect, fact=None)],
                )
                self.assertIn("inconclusive", out["error"])

    def test_refuses_a_cycle_whose_lanes_are_not_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp, seal=False)
            self.refuse(wd, begun, "lanes_not_sealed")

    def test_refuses_a_foreign_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"] + 99)
            self.assertEqual((code, out["code"]), (1, "unknown_cycle"))
            code, out = apply_cycle(wd, "f" * 32, begun["cycle_id"])
            self.assertEqual((code, out["code"]), (1, "stale_token"))


# ------------------------------------------------------------------
# apply-cycle: committed effects
# ------------------------------------------------------------------

class TestApplyEffects(unittest.TestCase):
    def test_new_fact_creates_fact_source_citation(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()], summary="X is watched closely.")
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["status"], "applied")
            self.assertEqual(out["findings"], 1)
            self.assertEqual(out["health"], "complete")
            self.assertEqual(out["research_outcome"], "findings")
            self.assertEqual(out["render"], "ok")

            fact = db_query(
                wd, "SELECT id, topic_id, proposition, text, scope, status, version, last_confirmed"
                " FROM facts"
            )[0]
            self.assertEqual(fact[2:8], ("price of X", "X costs 10", "FR", "active", 1, None))

            source = db_query(
                wd, "SELECT id, citation_number, canonical_url, title, baseline_hash,"
                " baseline_text_z, first_fetch_at, last_success_at FROM sources"
            )[0]
            self.assertEqual(source[1], 1)
            self.assertEqual(source[2], "https://example.com/a")
            self.assertEqual(source[3], "Example A")
            extract = db_query(
                wd, "SELECT content_hash, snapshot_z FROM cycle_extracts WHERE handle = 'x1'"
            )[0]
            self.assertEqual(source[4], extract[0])
            self.assertEqual(bytes(source[5]), bytes(extract[1]))
            self.assertTrue(source[6] and source[7])

            relation = db_query(
                wd, "SELECT fact_id, source_id, source_version_hash, evidence_quote FROM fact_sources"
            )[0]
            self.assertEqual(relation[0], fact[0])
            self.assertEqual(relation[1], source[0])
            self.assertEqual(relation[2], extract[0])
            self.assertEqual(relation[3], "X costs 10 as of today")

            finding = db_query(
                wd, "SELECT source_event, belief_effect, display_label, fact_id, citations,"
                " summary_line FROM cycle_findings"
            )[0]
            self.assertEqual(finding[:4], ("new_source", "new_fact", "discovered", fact[0]))
            self.assertEqual(json.loads(finding[4]), [source[0]])
            self.assertEqual(finding[5], "X costs 10")

            self.assertEqual(
                db_query(wd, "SELECT summary, summary_revision FROM topics")[0],
                ("X is watched closely.", 1),
            )

            dossier = read_text(view(wd, "dossier.md"))
            self.assertTrue(dossier.startswith("<!-- revision: 1 -->"))
            self.assertIn("X is watched closely.", dossier)
            self.assertIn("X costs 10", dossier)
            self.assertIn("[1]", dossier)
            sources_md = read_text(view(wd, "sources.md"))
            self.assertIn("[1] Example A - https://example.com/a", sources_md)

    def test_confirmation_updates_last_confirmed_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            fact_id = add_fact(wd, begun["topic_id"], "price of X", "X costs 10", scope="FR")
            columns = (
                "id, topic_id, proposition, text, scope, status, observed_at, published_at,"
                " effective_from, effective_to, version, last_confirmed, status_changed_at,"
                " replaced_by, created_at"
            )
            before = db_query(wd, f"SELECT {columns} FROM facts")[0]

            write_decisions(wd, begun, [candidate(
                belief_effect="confirmation", fact=None, existing_fact_id=fact_id,
                summary_line="still 10",
            )])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"], now=APPLY_AT)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["findings"], 0)
            self.assertEqual(out["research_outcome"], "quiet")
            self.assertEqual(out["health"], "complete")

            after = db_query(wd, f"SELECT {columns} FROM facts")[0]
            differing = [
                name.strip() for name, old, new in zip(columns.split(","), before, after) if old != new
            ]
            self.assertEqual(differing, ["last_confirmed"])
            self.assertEqual(after[11], APPLY_AT)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM cycle_findings")[0][0], 0)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM fact_sources")[0][0], 0)
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM sources")[0][0], 0)

    def test_irrelevant_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate(belief_effect="irrelevant", fact=None)])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["findings"], 0)
            self.assertEqual((out["health"], out["research_outcome"]), ("complete", "quiet"))
            row = counts(wd)
            self.assertEqual(
                (row["facts"], row["sources"], row["fact_sources"], row["findings"]), (0, 0, 0, 0)
            )

    def test_inconclusive_prevents_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(
                wd, begun,
                [candidate(belief_effect="inconclusive", fact=None)],
                health="partial",
            )
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual((out["health"], out["research_outcome"]), ("partial", "inconclusive"))
            self.assertEqual(counts(wd)["facts"], 0)

    def test_findings_survive_an_inconclusive_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [
                candidate(),
                candidate(candidate_id="c2", belief_effect="inconclusive", fact=None),
            ])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            # A reportable effect committed, so the pass has findings even
            # though one candidate could not be classified.
            self.assertEqual((out["findings"], out["research_outcome"]), (1, "findings"))

    def test_display_label_matrix(self):
        expected = {
            "new_source": "discovered",
            "new_item": "published",
            "content_change": "modified",
            "no_source_change": "noted",
        }
        for source_event, label in expected.items():
            with self.subTest(source_event=source_event):
                with tempfile.TemporaryDirectory() as tmp:
                    wd, begun, _ = pipeline(tmp)
                    write_decisions(wd, begun, [candidate(source_event=source_event)])
                    code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
                    self.assertEqual(code, 0, out)
                    self.assertEqual(
                        db_query(wd, "SELECT display_label FROM cycle_findings")[0][0], label
                    )

    def test_two_candidates_share_one_source_and_citation_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            fact = candidate()["fact"]
            write_decisions(wd, begun, [
                candidate(),
                candidate(
                    candidate_id="c2",
                    fact=dict(fact, proposition="stock of X", text="X is in stock"),
                    summary_line="X is in stock",
                ),
            ])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["findings"], 2)
            self.assertEqual(
                db_query(wd, "SELECT id, citation_number FROM sources"), [(1, 1)]
            )
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM fact_sources")[0][0], 2)

    def test_two_sources_cite_distinct_numbers_in_delta_and_digest(self):
        """The helper owns [n] end to end: apply stores source ids, delta.md
        and digest.md render the numbers, and sources.md resolves them.
        """
        with tempfile.TemporaryDirectory() as tmp:
            urls = ("https://example.com/a", "https://example.com/b")
            wd, begun, handles = pipeline(
                tmp, urls=urls, bodies={urls[0]: BODY, urls[1]: OTHER_BODY}
            )
            fact = candidate()["fact"]
            write_decisions(wd, begun, [
                candidate(),
                candidate(
                    candidate_id="c2", handle=handles[urls[1]], url=urls[1], title="Example B",
                    fact=dict(fact, proposition="stock of X", text="X is in stock"),
                    summary_line="X is in stock",
                ),
            ])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["citations"], {"c1": [1], "c2": [2]})

            delta = read_text(cycle_view(wd, begun["cycle_id"], "delta.md"))
            self.assertIn("- [discovered] X costs 10 [1]", delta)
            self.assertIn("- [discovered] X is in stock [2]", delta)

            sources_md = read_text(view(wd, "sources.md"))
            self.assertIn("[1] Example A - https://example.com/a", sources_md)
            self.assertIn("[2] Example B - https://example.com/b", sources_md)

            code, out = run_cli(
                "topic", "--workdir", wd, "--action", "activate",
                "--run-token", begun["run_token"], "--topic", str(begun["topic_id"]),
            )
            self.assertEqual(code, 0, out)
            code, final = run_cli("finalize-run", "--workdir", wd, "--run-token", begun["run_token"])
            self.assertEqual(code, 0, final)
            digest = read_text(final["digest_path"])
            self.assertIn("- [discovered] X costs 10 [1]", digest)
            self.assertIn("- [discovered] X is in stock [2]", digest)
            self.assertIn("- [discovered] X costs 10 [1]", final["response_text"])

    def test_second_cycle_reuses_the_source_and_never_overwrites_its_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = "https://example.com/a"
            wd, begun, _ = pipeline(tmp, urls=(url,))
            write_decisions(wd, begun, [candidate()])
            self.assertEqual(apply_cycle(wd, begun["run_token"], begun["cycle_id"])[0], 0)
            first_baseline = db_query(wd, "SELECT baseline_hash, baseline_text_z FROM sources")[0]

            code, out = run_cli(
                "topic", "--workdir", wd, "--action", "activate",
                "--run-token", begun["run_token"], "--topic", str(begun["topic_id"]),
            )
            self.assertEqual(code, 0, out)
            code, out = run_cli(
                "finalize-run", "--workdir", wd, "--run-token", begun["run_token"]
            )
            self.assertEqual(code, 0, out)

            code, second = run_cli("start-run", "--workdir", wd)
            self.assertEqual(code, 0, second)
            code, reg = register(wd, second["lane"]["lane_token"], url)
            self.assertEqual(code, 0, reg)
            write_file(reg["path"], OTHER_BODY)
            code, out = ingest(
                wd, second["run_token"], second["cycle_id"],
                f"{second['lane']['lane_id']}=joined_success",
            )
            self.assertEqual(code, 0, out)

            second_begun = {
                "run_id": second["run_id"], "topic_id": second["topic"]["id"],
                "cycle_id": second["cycle_id"], "run_token": second["run_token"],
            }
            fact = candidate()["fact"]
            write_decisions(wd, second_begun, [candidate(
                source_event="content_change",
                fact=dict(fact, proposition="price of Y", text="Y costs 20"),
                summary_line="Y costs 20",
            )])
            code, out = apply_cycle(wd, second["run_token"], second["cycle_id"])
            self.assertEqual(code, 0, out)

            sources = db_query(wd, "SELECT id, citation_number, baseline_hash, baseline_text_z FROM sources")
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0][1], 1)
            self.assertEqual(sources[0][2], first_baseline[0])
            self.assertEqual(bytes(sources[0][3]), bytes(first_baseline[1]))
            self.assertEqual(db_query(wd, "SELECT COUNT(*) FROM facts")[0][0], 2)
            self.assertEqual(db_query(wd, "SELECT summary_revision FROM topics")[0][0], 2)


# ------------------------------------------------------------------
# apply-cycle: quarantined candidates and the outcome model
# ------------------------------------------------------------------

class TestApplyQuarantine(unittest.TestCase):
    def assert_quarantined(self, wd, candidate_id, handle, reason):
        rows = db_query(
            wd, "SELECT handle, filename, canonical_url, reason, state FROM cycle_extracts"
            " WHERE kind = 'candidate'"
        )
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0][0], handle)
        self.assertEqual(rows[0][1], candidate_id)
        self.assertEqual(rows[0][3], reason)
        self.assertEqual(rows[0][4], "quarantined")

    def test_invalid_snapshot_never_creates_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = "https://example.com/a"
            wd, begun, _ = pipeline(tmp, urls=(url,), bodies={url: b""})
            self.assertEqual(
                db_query(wd, "SELECT state FROM cycle_extracts WHERE handle = 'x1'")[0][0],
                "invalid",
            )

            write_decisions(wd, begun, [candidate()])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            # The lane joined and every extract it returned is invalid: spec
            # section 6's "Backend returned only invalid extracts".
            self.assertEqual((out["health"], out["research_outcome"]), ("failed", "inconclusive"))
            self.assertEqual(out["findings"], 0)
            row = counts(wd)
            self.assertEqual((row["sources"], row["facts"], row["findings"]), (0, 0, 0))
            self.assert_quarantined(wd, "c1", "x1", "extract_invalid")

    def test_missing_extract_quarantines_the_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = "https://example.com/a"
            wd, begun, _ = pipeline(tmp, urls=(url,), bodies={url: None})
            self.assertEqual(
                db_query(wd, "SELECT state FROM cycle_extracts WHERE handle = 'x1'")[0][0],
                "missing",
            )
            write_decisions(wd, begun, [candidate()])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            # Nothing admissible came back from a lane that was asked for a
            # file, so no lane produced valid evidence and the child's work
            # did not survive.
            self.assertEqual((out["health"], out["research_outcome"]), ("failed", "inconclusive"))
            self.assert_quarantined(wd, "c1", "x1", "extract_missing")

    def test_unknown_handle_quarantined_prevents_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [
                candidate(candidate_id="c1", handle="x9"),
                candidate(candidate_id="c2", belief_effect="irrelevant", fact=None),
            ])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["findings"], 0)
            self.assertEqual((out["health"], out["research_outcome"]), ("partial", "inconclusive"))
            self.assert_quarantined(wd, "c1", "x9", "unknown_handle")
            self.assertEqual(counts(wd)["facts"], 0)

    def test_absent_handle_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate(handle=None)])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual((out["health"], out["research_outcome"]), ("partial", "inconclusive"))
            self.assert_quarantined(wd, "c1", None, "no_handle")

    def test_unjoined_lane_with_a_degraded_extract_is_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp, join="unjoined")
            write_decisions(wd, begun, [candidate()])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            # The lane DID produce a file, and sealing unjoined quarantined it:
            # no admissible extract plus at least one degraded one is `failed`.
            # A discarded lane with nothing registered at all is `partial`
            # instead -- that is the dispatched case, covered end to end in
            # test_watch_cron.py's outcome matrix.
            self.assertEqual((out["health"], out["research_outcome"]), ("failed", "inconclusive"))
            self.assertEqual(counts(wd)["facts"], 0)

    def test_decisions_health_is_a_floor_not_a_ceiling(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()], health="partial")
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["health"], "partial")
            self.assertEqual(out["research_outcome"], "findings")


# ------------------------------------------------------------------
# apply-cycle: atomicity and idempotency
# ------------------------------------------------------------------

class TestApplyAtomicity(unittest.TestCase):
    def test_reapply_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            code, first = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, first)
            after_first = counts(wd)

            code, second = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, second)
            self.assertEqual(second["status"], "noop")
            self.assertEqual(second["findings"], first["findings"])
            self.assertEqual(second["health"], first["health"])
            self.assertEqual(second["research_outcome"], first["research_outcome"])
            self.assertEqual(counts(wd), after_first)

    def test_noop_ignores_a_rewritten_decisions_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            self.assertEqual(apply_cycle(wd, begun["run_token"], begun["cycle_id"])[0], 0)
            after_first = counts(wd)

            # An applied cycle is terminal: a second, different decisions.json
            # is neither validated nor applied.
            write_decisions_raw(wd, begun["cycle_id"], "{not json at all")
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["status"], "noop")
            self.assertEqual(counts(wd), after_first)

    def test_apply_fault_exposes_old_or_new_never_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            before = counts(wd)

            code, out = apply_cycle(
                wd, begun["run_token"], begun["cycle_id"], fault="apply_mid"
            )
            self.assertEqual(code, 1, out)
            self.assertEqual(out["code"], "fault")
            self.assertEqual(counts(wd), before)
            self.assertEqual(counts(wd)["applied"], 0)
            self.assertFalse(os.path.exists(view(wd, "dossier.md")))

            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["status"], "applied")
            row = counts(wd)
            self.assertEqual(
                (row["facts"], row["sources"], row["findings"], row["revision"], row["applied"]),
                (1, 1, 1, 1, 1),
            )

    def test_render_failure_does_not_roll_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            with mock.patch.object(watch_state, "_write_view", side_effect=OSError("no space")):
                code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["status"], "applied")
            self.assertEqual(out["render"], "stale")
            self.assertEqual(counts(wd)["facts"], 1)
            self.assertFalse(os.path.exists(view(wd, "dossier.md")))

            # The next command regenerates what the failed render owed.
            code, out = status(wd)
            self.assertEqual(code, 0, out)
            self.assertTrue(read_text(view(wd, "dossier.md")).startswith("<!-- revision: 1 -->"))

    def test_a_partial_render_heals_every_view(self):
        """The second view write dies, so sources.md is at the new revision
        and everything after it is not. dossier.md is written LAST precisely
        so it can never claim a revision its siblings cannot back.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            real_write_view = watch_state._write_view
            calls = []

            def flaky(path, content):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError("no space")
                return real_write_view(path, content)

            with mock.patch.object(watch_state, "_write_view", side_effect=flaky):
                code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual((out["status"], out["render"]), ("applied", "stale"))
            self.assertTrue(read_text(view(wd, "sources.md")).startswith("<!-- revision: 1 -->"))
            self.assertFalse(os.path.exists(view(wd, "dossier.md")))

            code, out = status(wd)
            self.assertEqual(code, 0, out)
            for name in ("sources.md", "facts-history.md", "dossier.md"):
                self.assertTrue(
                    read_text(view(wd, name)).startswith("<!-- revision: 1 -->"), name
                )
            self.assertIn("https://example.com/a", read_text(view(wd, "sources.md")))

            # status knows no cycle; the replayed apply owns the cycle views.
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual((code, out["status"], out["render"]), (0, "noop", "ok"))
            self.assertIn(
                "[discovered] X costs 10 [1]",
                read_text(cycle_view(wd, begun["cycle_id"], "delta.md")),
            )
            trace = json.loads(read_text(cycle_view(wd, begun["cycle_id"], "trace.json")))
            self.assertEqual(trace["revision"], 1)

    def test_a_total_render_failure_heals_delta_and_trace_on_the_replayed_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            with mock.patch.object(watch_state, "_write_view", side_effect=OSError("no space")):
                code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual((code, out["render"]), (0, "stale"))

            delta = cycle_view(wd, begun["cycle_id"], "delta.md")
            trace = cycle_view(wd, begun["cycle_id"], "trace.json")
            self.assertEqual(status(wd)[0], 0)
            # status refreshed the topic views and left the cycle views owed.
            self.assertTrue(read_text(view(wd, "dossier.md")).startswith("<!-- revision: 1 -->"))
            self.assertFalse(os.path.exists(delta))
            self.assertFalse(os.path.exists(trace))

            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual((code, out["status"], out["render"]), (0, "noop", "ok"))
            self.assertIn("[discovered] X costs 10 [1]", read_text(delta))
            self.assertEqual(json.loads(read_text(trace))["revision"], 1)

    def test_short_writes_still_produce_complete_views(self):
        """os.write is allowed to write less than it was handed; a view that
        stopped at the first short write would be a torn file claiming a
        revision it does not hold.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            real_write = os.write

            def short_write(descriptor, data):
                return real_write(descriptor, data[:7])

            with mock.patch("watch_state.os.write", side_effect=short_write):
                code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["render"], "ok")

            dossier = read_text(view(wd, "dossier.md"))
            self.assertTrue(dossier.startswith("<!-- revision: 1 -->"))
            self.assertIn("X costs 10", dossier)
            self.assertTrue(dossier.endswith("\n"))
            self.assertIn("[1] Example A", read_text(view(wd, "sources.md")))
            self.assertEqual(
                json.loads(read_text(cycle_view(wd, begun["cycle_id"], "trace.json")))["revision"],
                1,
            )
            # No temp file survives a successful rename.
            self.assertEqual(
                [name for name in os.listdir(topic_dir(wd)) if name.endswith(".tmp")], []
            )


# ------------------------------------------------------------------
# Rendering
# ------------------------------------------------------------------

class TestRender(unittest.TestCase):
    def applied(self, tmp, candidates=None, summary="X is watched."):
        wd, begun, _ = pipeline(tmp)
        write_decisions(wd, begun, candidates or [candidate()], summary=summary)
        code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
        assert code == 0, out
        return wd, begun

    def test_every_view_is_written_private_with_a_revision_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = self.applied(tmp)
            paths = [
                view(wd, "dossier.md"), view(wd, "sources.md"), view(wd, "facts-history.md"),
                cycle_view(wd, begun["cycle_id"], "delta.md"),
            ]
            for path in paths:
                self.assertTrue(read_text(path).startswith("<!-- revision: 1 -->"), path)
            trace = cycle_view(wd, begun["cycle_id"], "trace.json")
            for path in paths + [trace]:
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)

            body = json.loads(read_text(trace))
            self.assertEqual(body["revision"], 1)
            self.assertEqual(body["cycle_id"], begun["cycle_id"])
            self.assertEqual(body["health"], "complete")
            self.assertEqual(body["research_outcome"], "findings")
            self.assertEqual(list(body["lanes"].values()), ["sealed"])
            self.assertEqual([e["state"] for e in body["extracts"]], ["snapshotted"])
            self.assertIn("budget_flags", body)

    def test_trace_counts_quarantined_files_and_lists_candidates_apart(self):
        """quarantined is about extracted FILES. An uncitable candidate is a
        quarantine row too, and counting it here would double-report it
        against quarantined_candidates.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp, seal=False)
            stray = os.path.join(
                watch_state.incoming_dir(
                    wd, SLUG, begun["cycle_id"], begun["lane"]["lane_id"]
                ),
                "stray.md",
            )
            write_file(stray, b"bytes nobody registered")
            code, out = ingest(
                wd, begun["run_token"], begun["cycle_id"],
                f"{begun['lane']['lane_id']}=joined_success",
            )
            self.assertEqual(code, 0, out)
            self.assertEqual(out["quarantined"], 1)

            write_decisions(wd, begun, [
                candidate(),
                candidate(candidate_id="c2", handle="x9", summary_line="cites nothing"),
            ])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"])
            self.assertEqual(code, 0, out)
            self.assertEqual(
                db_query(
                    wd, "SELECT COUNT(*) FROM cycle_extracts WHERE state = 'quarantined'"
                )[0][0],
                2,
            )

            trace = json.loads(read_text(cycle_view(wd, begun["cycle_id"], "trace.json")))
            self.assertEqual(trace["quarantined"], 1)
            self.assertEqual(
                trace["quarantined_candidates"],
                [{"candidate_id": "c2", "handle": "x9", "reason": "unknown_handle"}],
            )

    def test_trace_omits_run_status(self):
        """finalize-run flips run_status without bumping summary_revision, so
        a trace carrying it would go stale with nothing to detect it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = self.applied(tmp)
            trace = json.loads(read_text(cycle_view(wd, begun["cycle_id"], "trace.json")))
            self.assertNotIn("run_status", trace)
            self.assertEqual(
                sorted(trace),
                [
                    "applied", "budget_flags", "cycle_id", "extracts", "health", "lanes",
                    "quarantined", "quarantined_candidates", "research_outcome", "revision",
                    "run_id", "topic_id",
                ],
            )

    def test_a_stale_sibling_alone_regenerates_the_set(self):
        """dossier.md is not the only witness: its [n] marks resolve against
        sources.md, so a sources.md left a revision behind is a stale view
        even when the dossier is current.
        """
        with tempfile.TemporaryDirectory() as tmp:
            wd, _ = self.applied(tmp)
            with open(view(wd, "sources.md"), "w", encoding="utf-8") as handle:
                handle.write("<!-- revision: 0 -->\nlost\n")

            code, out = status(wd)
            self.assertEqual(code, 0, out)
            sources_md = read_text(view(wd, "sources.md"))
            self.assertTrue(sources_md.startswith("<!-- revision: 1 -->"))
            self.assertIn("[1] Example A - https://example.com/a", sources_md)

    def test_delta_renders_this_cycles_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = self.applied(tmp)
            delta = read_text(cycle_view(wd, begun["cycle_id"], "delta.md"))
            self.assertIn("[discovered] X costs 10 [1]", delta)

    def test_history_renders_an_empty_section_in_phase_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _ = self.applied(tmp)
            history = read_text(view(wd, "facts-history.md"))
            self.assertIn("Fact history", history)
            self.assertIn("No historical facts", history)

    def test_sources_line_carries_first_and_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            write_decisions(wd, begun, [candidate()])
            code, out = apply_cycle(wd, begun["run_token"], begun["cycle_id"], now=APPLY_AT)
            self.assertEqual(code, 0, out)
            line = [
                line for line in read_text(view(wd, "sources.md")).splitlines()
                if line.startswith("[1]")
            ][0]
            self.assertEqual(
                line,
                f"[1] Example A - https://example.com/a"
                f" (first fetch {APPLY_AT}, last success {APPLY_AT})",
            )

    def test_dossier_caps_active_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = self.applied(tmp)
            add_facts(wd, begun["topic_id"], watch_state.DOSSIER_MAX_FACTS + 5, text="filler")
            code, out = status(wd)  # revision unchanged, so no regeneration yet
            self.assertEqual(code, 0, out)
            conn = watch_state.open_db(wd)
            try:
                watch_state.render_topic(conn, wd, begun["topic_id"], begun["cycle_id"])
            finally:
                conn.close()
            rendered = read_text(view(wd, "dossier.md"))
            self.assertEqual(rendered.count("\n- "), watch_state.DOSSIER_MAX_FACTS)
            self.assertIn(f"Truncated at {watch_state.DOSSIER_MAX_FACTS}", rendered)

    def test_stale_view_regenerates(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun = self.applied(tmp)
            dossier = view(wd, "dossier.md")
            os.remove(dossier)
            with open(view(wd, "sources.md"), "w", encoding="utf-8") as handle:
                handle.write("<!-- revision: 0 -->\ncorrupted\n")

            code, out = status(wd)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["topics"][0]["revision"], 1)
            self.assertEqual(out["topics"][0]["dossier"], dossier)
            self.assertTrue(read_text(dossier).startswith("<!-- revision: 1 -->"))
            self.assertIn("https://example.com/a", read_text(view(wd, "sources.md")))

    def test_fresh_views_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, _ = self.applied(tmp)
            dossier = view(wd, "dossier.md")
            before = os.stat(dossier).st_mtime_ns
            os.utime(dossier, ns=(before - 10**9, before - 10**9))
            stamped = os.stat(dossier).st_mtime_ns

            self.assertEqual(status(wd)[0], 0)
            self.assertEqual(os.stat(dossier).st_mtime_ns, stamped)

    def test_status_renders_a_topic_that_has_never_been_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            wd, begun, _ = pipeline(tmp)
            code, out = status(wd)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["topics"][0]["revision"], 0)
            self.assertTrue(read_text(view(wd, "dossier.md")).startswith("<!-- revision: 0 -->"))


if __name__ == "__main__":
    unittest.main()
