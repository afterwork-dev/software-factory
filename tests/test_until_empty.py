"""Tests for `factory run --until-empty` and plan progress in `factory status`.

Claude Code sessions are replaced by a fake that plays the agents for one job.
Run with:
    python3 -m unittest discover -s tests -v
"""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "lib"))

from factory import cli, jobs, loop  # noqa: E402
from factory.delivery import deliver  # noqa: E402
from factory.progress import format_plan, plan_progress  # noqa: E402
from factory.step import step  # noqa: E402
from factory.util import FactoryError  # noqa: E402

from test_factory import Sandbox, sh  # noqa: E402

PLAN = """# Backlog

- [ ] Add one
  plan: 001-math
  item: 1
  depends: none
  The first piece.
- [ ] Add two
  plan: 001-math
  item: 2
  depends: 1
- [ ] Add three
  plan: 001-math
  item: 3
  depends: 2
- [ ] Unrelated chore
  Not part of any plan.
"""


class PlanSandbox(Sandbox):
    delivery = {"method": "local-merge", "strategy": "merge"}

    def setUp(self):
        super().setUp()
        (self.pdir / "backlog.md").write_text(PLAN)
        self.sessions = []  # (job id, stage when the session started)
        self.outcomes = {}  # job number -> "deliver" | "escalate" | "nothing" | "partial"
        self.said = []

    # -- a fake Claude Code session: plays the agents for one job

    def session(self, job):
        self.sessions.append((job.id, job.stage))
        outcome = self.outcomes.get(int(job.id[:3]), "deliver")
        if outcome == "nothing":
            return 1
        name = f"f{job.id[:3]}"
        if job.stage == "intake":
            self.to_review(job, name=name, op="+")
            if outcome == "partial":
                return 0  # the session ended halfway, with the job still active
        self.review(job, "code")
        step(job)
        self.decide(job, "ESCALATE" if outcome == "escalate" else "APPROVE")
        action = step(job)
        if action["action"] == "run":
            deliver(job)
        return 0

    def until_empty(self, **kwargs):
        return loop.until_empty(self.profile, self.session, say=self.said.append, **kwargs)

    def backlog(self):
        return (self.pdir / "backlog.md").read_text()



class UntilEmpty(PlanSandbox):
    def test_builds_a_plan_in_order_until_empty(self):
        self.assertEqual(self.until_empty(plan="001-math"), 0)
        self.assertEqual([s[0][:3] for s in self.sessions], ["001", "002", "003"])
        delivered = [j for j in jobs.jobs_of(self.profile) if j.stage == "delivered"]
        self.assertEqual([j.title for j in delivered], ["Add one", "Add two", "Add three"])
        self.assertEqual([j.data["plan"]["item"] for j in delivered], [1, 2, 3])
        self.assertIn("def f003", sh(self.repo, "git", "show", "main:calc.py"))
        self.assertIn("- [ ] Unrelated chore", self.backlog(), "--plan leaves other items alone")
        self.assertIn("done: no unchecked items left in plan 001-math.", self.said)

    def test_without_plan_takes_the_whole_backlog(self):
        self.assertEqual(self.until_empty(), 0)
        self.assertEqual(len(self.sessions), 4)
        self.assertNotIn("- [ ]", self.backlog())

    def test_stops_when_a_job_needs_a_person(self):
        self.outcomes[2] = "escalate"
        self.assertEqual(self.until_empty(plan="001-math"), 1)
        self.assertEqual([s[0][:3] for s in self.sessions], ["001", "002"])
        self.assertIn("- [ ] Add three", self.backlog(), "the next item isn't claimed")
        self.assertTrue(any("needs you" in s for s in self.said), self.said)

        self.assertEqual(jobs.find("2", self.profile.name).stage, "needs-human")

    def test_resumes_a_job_whose_session_ended_early(self):
        self.outcomes[1] = "partial"
        # The first session leaves job 001 in review; the loop resumes it in a second session.
        calls = []

        def session(job):
            calls.append(job.stage)
            if len(calls) == 2:
                self.outcomes[1] = "deliver"
            return self.session(job)

        self.assertEqual(loop.until_empty(self.profile, session, plan="001-math", max_jobs=1,
                                          say=self.said.append), 0)
        self.assertEqual(calls, ["intake", "review"])
        self.assertEqual(jobs.find("1", self.profile.name).stage, "delivered")

    def test_stops_when_a_session_makes_no_progress(self):
        self.outcomes[1] = "nothing"
        self.assertEqual(self.until_empty(plan="001-math"), 1)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(jobs.find("1", self.profile.name).stage, "intake")
        self.assertTrue(any("without moving it on" in s for s in self.said), self.said)

    def test_max_jobs(self):
        self.assertEqual(self.until_empty(plan="001-math", max_jobs=2), 0)
        self.assertEqual(len(self.sessions), 2)
        self.assertIn("- [ ] Add three", self.backlog())

    def test_resumes_the_running_job_first(self):
        job = jobs.create_next(self.profile, plan="001-math")
        self.assertEqual(self.until_empty(plan="001-math", max_jobs=1), 0)
        self.assertEqual(self.sessions, [(job.id, "intake")])

    def test_running_job_outside_the_plan_blocks(self):
        self.new_job("Something else")
        self.assertEqual(self.until_empty(plan="001-math"), 0)
        self.assertEqual(self.sessions, [])
        self.assertTrue(any("isn't part of plan 001-math" in s for s in self.said), self.said)

    def test_unknown_plan(self):
        with self.assertRaises(FactoryError):
            self.until_empty(plan="999-nope")


class UntilEmptyHandoff(Sandbox):
    """With handoff nothing lands in base, so a dependent item has to wait for a person."""

    def setUp(self):
        super().setUp()
        (self.pdir / "backlog.md").write_text(PLAN)

    def test_stops_when_the_next_item_waits_on_an_unmerged_dependency(self):
        ran = []

        def session(job):
            ran.append(job.id)
            self.to_review(job, name=f"f{job.id[:3]}", op="+")
            self.review(job, "code")
            step(job)
            self.decide(job)
            step(job)
            deliver(job)
            return 0

        said = []
        self.assertEqual(loop.until_empty(self.profile, session, plan="001-math", say=said.append), 0)
        self.assertEqual(len(ran), 1)
        self.assertTrue(any(s.startswith("stopped: nothing is ready") for s in said), said)

        lines = format_plan(plan_progress(self.profile)[0])
        self.assertIn("plan 001-math: 1/3 delivered, 2 blocked", lines[0])
        self.assertTrue(lines[2].lstrip().startswith("⏸ 2."), lines)


class Progress(PlanSandbox):
    def test_states(self):
        self.outcomes[2] = "escalate"
        self.until_empty(plan="001-math")
        [entry] = plan_progress(self.profile)
        self.assertEqual([i["state"] for i in entry["items"]], ["delivered", "waiting", "blocked"])
        self.assertFalse(entry["complete"])
        lines = format_plan(entry)
        self.assertEqual(lines[0], "  plan 001-math: 1/3 delivered, 1 waiting for you, 1 blocked")
        self.assertIn("002-add-two (needs-human)", lines[2])

    def test_ready_and_running(self):
        [entry] = plan_progress(self.profile)
        self.assertEqual([i["state"] for i in entry["items"]], ["ready", "blocked", "blocked"])
        jobs.create_next(self.profile, plan="001-math")
        [entry] = plan_progress(self.profile)
        self.assertEqual(entry["items"][0]["state"], "running")
        self.assertIn("(intake, round 0)", entry["items"][0]["detail"])

    def test_status_shows_plans_and_hides_complete_ones(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status", "--project", "app"])
        self.assertIn("plan 001-math: 0/3 delivered, 1 ready, 2 blocked", out.getvalue())

        self.until_empty(plan="001-math")
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status", "--project", "app"])
        self.assertNotIn("plan 001-math", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status", "--project", "app", "--all"])
        self.assertIn("plan 001-math: 3/3 delivered, complete", out.getvalue())

    def test_no_plans_no_lines(self):
        (self.pdir / "backlog.md").write_text("# Backlog\n\n- [ ] Plain item\n")
        self.assertEqual(plan_progress(self.profile), [])


class Arguments(Sandbox):
    def run_cli(self, *argv):
        err = io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli.main(list(argv))
        return code, err.getvalue()

    def test_until_empty_takes_no_request(self):
        code, err = self.run_cli("run", "--project", "app", "--until-empty", "Do a thing")
        self.assertEqual(code, 1)
        self.assertIn("takes its work from the backlog", err)

    def test_plan_needs_until_empty(self):
        code, err = self.run_cli("run", "--project", "app", "--plan", "001-math", "--next")
        self.assertEqual(code, 1)
        self.assertIn("only apply with --until-empty", err)

    def test_session_command_is_non_interactive(self):
        import os
        os.environ["FACTORY_CLAUDE_BIN"] = "/bin/true"
        profile = self.profile
        job = jobs.create(profile, "Add subtract")
        cmd = cli.claude_command(cli.run_prompt(profile, job), "run", [], ["-p", "--permission-mode", "acceptEdits"])
        self.assertEqual(cmd[-2:], ["--", f"/factory:run --project app --job {job.id}"])
        self.assertIn("-p", cmd)


if __name__ == "__main__":
    unittest.main()
