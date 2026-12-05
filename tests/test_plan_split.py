"""Tests for splitting an approved plan into backlog items, and for --next waiting on dependencies.

Run with:
    python3 -m unittest discover -s tests -v
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "lib"))

from factory import brief, cli, jobs, plan_split  # noqa: E402
from factory.step import step  # noqa: E402
from factory.util import FactoryError, read_json, sha256, write_json  # noqa: E402

from test_factory import Sandbox, sh  # noqa: E402

PLAN = """PLAN: Calculator basics
ITEMS: 3

## Goal
More operations.

## Items
- [ ] 1. Add subtract
  Depends on: none
  Return a - b.

  Keep it in calc.py.
- [ ] 2. Add multiply
  Depends on: 1
  Return a * b.
- [ ] 3. Add divide
  Depends on: 1, 2
  Raise on zero.

## Risks
None.
"""


class Plans(Sandbox):
    def setUp(self):
        super().setUp()
        (self.pdir / "backlog.md").write_text("# Backlog\n\n- [ ] Unrelated item\n  Its details.\n")

    def make_plan(self, plan_id="001-calculator-basics", text=PLAN, state="approved", by_person=True):
        d = self.pdir / "plans" / plan_id
        d.mkdir(parents=True, exist_ok=True)
        (d / "plan.md").write_text(text)
        data = {"id": plan_id, "state": state, "approved_by_person": by_person, "plan_hash": sha256(d / "plan.md")}
        write_json(d / "plan.json", data)
        return SimpleNamespace(profile=self.profile, id=plan_id, dir=d, data=data)

    def deliver_by_hand(self, job, merge=True):
        """What a delivery leaves behind: a commit on the job's branch, the job delivered, maybe merged."""
        (job.worktree / f"{job.id}.txt").write_text("done\n")
        sh(job.worktree, "git", "add", ".")
        sh(job.worktree, "git", "commit", "-q", "-m", job.title)
        head = sh(job.worktree, "git", "rev-parse", "HEAD")
        if merge:
            sh(self.repo, "git", "merge", "-q", "--no-ff", "-m", f"Merge {job.branch}", job.branch)
        job.data["delivery"] = {"method": "handoff", "commit": head}
        job.set_stage("delivered", "test")
        return job

    # -- split

    def test_split_appends_tagged_items_after_existing_ones(self):
        plan = self.make_plan()
        out = plan_split.split(plan)
        self.assertIn("3 item(s) added", out)
        text = (self.pdir / "backlog.md").read_text()
        self.assertTrue(text.startswith("# Backlog\n\n- [ ] Unrelated item\n  Its details.\n\n## Plan 001-"))
        self.assertIn("- [ ] Add divide\n  plan: 001-calculator-basics\n  item: 3\n  depends: 1, 2\n  Raise on zero.",
                      text)
        items = jobs.parse_backlog(self.profile)
        self.assertEqual([(i["title"], i["plan"], i["item"], i["depends"]) for i in items], [
            ("Unrelated item", None, None, []),
            ("Add subtract", "001-calculator-basics", 1, []),
            ("Add multiply", "001-calculator-basics", 2, [1]),
            ("Add divide", "001-calculator-basics", 3, [1, 2]),
        ])
        self.assertEqual(items[1]["body"], "Return a - b.\n\nKeep it in calc.py.")
        saved = read_json(plan.dir / "plan.json")
        self.assertEqual(saved["backlog_items"], 3)
        self.assertTrue(saved["split_at"])

    def test_split_refuses_unapproved_changed_or_repeated_plans(self):
        for kwargs in ({"state": "proposed"}, {"by_person": False}):
            with self.assertRaises(FactoryError):
                plan_split.split(self.make_plan(**kwargs))
        plan = self.make_plan()
        (plan.dir / "plan.md").write_text(PLAN + "\n- [ ] 4. Sneaked in\n  Depends on: none\n")
        with self.assertRaisesRegex(FactoryError, "changed after it was approved"):
            plan_split.split(plan)
        plan = self.make_plan()
        plan_split.split(plan)
        with self.assertRaisesRegex(FactoryError, "already"):
            plan_split.split(plan)
        plan.data.pop("split_at")
        with self.assertRaisesRegex(FactoryError, "already has items"):
            plan_split.split(plan)
        self.assertEqual((self.pdir / "backlog.md").read_text().count("## Plan "), 1)

    def test_split_refuses_malformed_items(self):
        bad = {
            "no items": "PLAN: x\n\n## Items\n\n## Risks\nNone.\n",
            "forward dependency": "## Items\n- [ ] 1. A\n  Depends on: 2\n- [ ] 2. B\n  Depends on: none\n",
            "self dependency": "## Items\n- [ ] 1. A\n  Depends on: 1\n",
            "numbering": "## Items\n- [ ] 1. A\n  Depends on: none\n- [ ] 3. B\n  Depends on: 1\n",
            "missing depends": "## Items\n- [ ] 1. A\n  Details.\n",
            "stray line": "## Items\n- [ ] 1. A\n  Depends on: none\nUnindented prose.\n",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(FactoryError):
                plan_split.split(self.make_plan(text=text))
        self.assertNotIn("## Plan", (self.pdir / "backlog.md").read_text())

    def test_item_details_cannot_forge_metadata(self):
        text = "## Items\n- [ ] 1. A\n  Depends on: none\n  plan: other\n  depends: 7\n"
        plan_split.split(self.make_plan(text=text))
        item = jobs.parse_backlog(self.profile)[1]
        self.assertEqual((item["plan"], item["depends"]), ("001-calculator-basics", []))
        self.assertEqual(item["body"], "plan: other\ndepends: 7")

    # -- --next and dependencies

    def test_next_waits_for_dependencies_to_land(self):
        plan_split.split(self.make_plan())
        first = jobs.create_next(self.profile)
        self.assertEqual(first.title, "Unrelated item")
        self.assertIsNone(first.data["plan"])
        self.deliver_by_hand(first)

        sub = jobs.create_next(self.profile)
        self.assertEqual(sub.title, "Add subtract")
        self.assertEqual(sub.data["plan"], {"id": "001-calculator-basics", "item": 1, "depends": []})
        self.assertIn("item 1 of plan 001-calculator-basics", sub.data["source"])

        sub.set_stage("needs-human", "test")  # parked, not active: --next may run, but item 2 waits
        with self.assertRaisesRegex(jobs.NothingReady, f"Add multiply: waits for item 1: job {sub.id} is needs-human"):
            jobs.create_next(self.profile)

        self.deliver_by_hand(sub, merge=False)
        with self.assertRaisesRegex(jobs.NothingReady, "isn't in main yet"):
            jobs.create_next(self.profile)

        sh(self.repo, "git", "merge", "-q", "--no-ff", "-m", "merge", sub.branch)
        mul = jobs.create_next(self.profile)
        self.assertEqual((mul.title, mul.data["plan"]["depends"]), ("Add multiply", [1]))
        self.deliver_by_hand(mul)
        self.assertEqual(jobs.create_next(self.profile).title, "Add divide")
        with self.assertRaisesRegex(FactoryError, "no unchecked items"):
            jobs.create_next(self.profile)

    def test_an_unblocked_item_can_skip_ahead_and_plan_filter(self):
        text = "## Items\n- [ ] 1. A\n  Depends on: none\n- [ ] 2. B\n  Depends on: 1\n- [ ] 3. C\n  Depends on: none\n"
        plan_split.split(self.make_plan(text=text))
        (self.pdir / "backlog.md").write_text((self.pdir / "backlog.md").read_text().replace(
            "- [ ] Unrelated item", "- [x] Unrelated item → 000-old"))
        a = jobs.create_next(self.profile, plan="001-calculator-basics")
        a.set_stage("abandoned", "test")
        self.assertEqual(jobs.create_next(self.profile).title, "C")
        with self.assertRaises(jobs.NothingReady):
            jobs.create_next(self.profile, plan="001-calculator-basics")
        with self.assertRaisesRegex(FactoryError, "no unchecked items"):
            jobs.create_next(self.profile, plan="999-none")

    def test_merged_pull_request_counts_even_when_squashed(self):
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "gh").write_text(f"#!{sys.executable}\nimport sys, json\n"
                                 "assert sys.argv[1:3] == ['pr', 'view']\n"
                                 "print(json.dumps({'mergedAt': '2026-12-05T10:00:00Z'}))\n")
        (fake / "gh").chmod(0o755)
        os.environ["PATH"] = f"{fake}:{os.environ['PATH']}"
        plan_split.split(self.make_plan())
        jobs.create_next(self.profile).set_stage("abandoned", "test")  # the unrelated item
        sub = self.deliver_by_hand(jobs.create_next(self.profile), merge=False)
        sub.data["delivery"].update(method="github-pr", pr_url="https://github.com/acme/app/pull/1")
        sub.save()
        self.assertEqual(jobs.create_next(self.profile).title, "Add multiply")
        self.assertEqual(jobs.load_job(self.profile, sub.id).data["delivery"]["merged_at"], "2026-12-05T10:00:00Z")

    def test_queue_shows_blocked_items(self):
        plan_split.split(self.make_plan())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["queue", "--project", "app"])
        text = out.getvalue()
        self.assertIn("Add multiply [plan 001-calculator-basics #2] (blocked: waits for item 1 (Add subtract))", text)
        self.assertIn("--next", text)

    # -- intake keeps the plan's size

    def test_intake_is_told_and_a_rescoped_plan_item_goes_to_a_person(self):
        plan_split.split(self.make_plan())
        jobs.create_next(self.profile).set_stage("abandoned", "test")
        job = jobs.create_next(self.profile)
        a = step(job)
        text = self.brief_text(a)
        self.assertIn("item 1 of plan `001-calculator-basics`", text)
        self.assertIn("RESCOPED: no", text)
        self.assertIn("plans/001-calculator-basics/plan.md", text)
        self.write(job.file("intake.md"), "DECISION: ACCEPT\nRISK: low\nSURFACES: none\nRESCOPED: yes\n\n"
                                          "## Scope\nHalf.\n")
        a = step(job)
        self.assertEqual((job.stage, a["action"]), ("needs-human", "stop"))
        self.assertIn("approved plan 001-calculator-basics", job.data["needs_human"]["reason"])

    def test_plain_jobs_have_no_plan_section(self):
        job = self.new_job()
        self.assertIsNone(job.data["plan"])
        self.assertEqual(brief.plan_section(job), "")
        self.assertNotIn("Part of an approved plan", self.brief_text(step(job)))


if __name__ == "__main__":
    unittest.main()
