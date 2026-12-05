"""`factory run --next --until-empty`: work through the backlog, one job at a time.

Each job still gets its own Claude Code session running /factory:run, exactly
as `factory run --job <id>` would start it, but non-interactive (`claude -p`)
so the session ends when the job stops or is done. Then the script, not a
model, looks at the job and decides what happens next:

- delivered        take the next ready backlog item (of the plan, with --plan)
- needs-info,
  needs-human,
  rejected,
  abandoned        stop: a person has to look first
- still active     the session ended early; resume the same job, at most
                   MAX_SESSIONS_PER_JOB times, and stop at once when a session
                   made no progress at all

It also stops when nothing is left to do, or when every remaining item waits
on something (a dependency that isn't delivered and merged yet, see
jobs.next_ready). It never starts a second job while one is running, never
approves anything, and never answers for a person.
"""

from __future__ import annotations

import subprocess
from typing import Callable, List, Optional

from . import jobs
from .jobs import ACTIVE, Job, active_jobs, parse_backlog
from .profile import Profile
from .step import step
from .util import FactoryError

MAX_SESSIONS_PER_JOB = 3

# Runs one Claude Code session for a job and returns its exit code. cli.py passes
# the real one; tests pass a fake that plays the agents.
SessionRunner = Callable[[Job], int]


def _pending(profile: Profile, plan: Optional[str]) -> List[dict]:
    return [i for i in parse_backlog(profile) if not i["done"] and (plan is None or i.get("plan") == plan)]


def _in_scope(job: Job, plan: Optional[str]) -> bool:
    return plan is None or (job.data.get("plan") or {}).get("id") == plan


def _progress_mark(job: Job) -> tuple:
    return (job.stage, job.round, job.data.get("updated"))


def _next_job(profile: Profile, plan: Optional[str], say: Callable[[str], None]) -> Optional[Job]:
    """The job to work on next, or None (after saying why) when the loop should end."""
    running = active_jobs(profile)
    if running:
        job = running[0]
        if not _in_scope(job, plan):
            say(f"{job.id} is in progress ({job.stage}) and isn't part of plan {plan}. The factory runs one job "
                f"at a time: finish it with `bin/factory run --project {profile.name} --job {job.id}`, then run this again.")
            return None
        say(f"{job.id}: resuming ({job.stage})")
        return job
    if not _pending(profile, plan):
        say("done: no unchecked items left" +(f" in plan {plan}" if plan else " in the backlog") + ".")
        return None
    try:
        job = jobs.create_next(profile, plan=plan) if plan else jobs.create_next(profile)
    except jobs.NothingReady as e:
        say(f"stopped: nothing is ready to build.\n{e}")
        return None
    say(f"{job.id}: created from the backlog")
    return job


def until_empty(profile: Profile, run_session: SessionRunner, plan: Optional[str] = None,
                max_jobs: Optional[int] = None, say: Callable[[str], None] = print) -> int:
    """Build backlog items one after another until one needs a person or none is ready.

    Returns 0 when it stopped because there was nothing (ready) left, 1 when a job
    needs a person or a session failed to move its job along.
    """
    if plan is not None and not any(i.get("plan") == plan for i in parse_backlog(profile)):
        raise FactoryError(f"the backlog of {profile.name} has no items from plan {plan!r}")
    started = 0
    while True:
        job = _next_job(profile, plan, say)
        if job is None:
            return 0
        sessions = 0
        while job.stage in ACTIVE:
            if sessions >= MAX_SESSIONS_PER_JOB:
                say(f"stopped: {job.id} is still in {job.stage} after {sessions} sessions. "
                    f"Look at {job.dir / 'events.log'}, then `bin/factory run --project {profile.name} --job {job.id}`.")
                return 1
            before = _progress_mark(job)
            code = run_session(job)
            sessions += 1
            job = jobs.load_job(profile, job.id)
            if job.stage in ACTIVE and _progress_mark(job) == before:
                say(f"stopped: the session for {job.id} exited ({code}) without moving it on from {job.stage}. "
                    f"Resume it with `bin/factory run --project {profile.name} --job {job.id}`.")
                return 1
        action = step(job)
        say(action.get("tell_user") or action["summary"])
        if job.stage != "delivered":
            say(f"stopped: {job.id} is {job.stage}; it needs you before the factory goes on. "
                f"Run this command again afterwards to continue.")
            return 1
        started += 1
        if max_jobs is not None and started >= max_jobs:
            say(f"stopped after {started} delivered job(s) (--max-jobs {max_jobs}).")
            return 0


def session_runner(command_for: Callable[[Job], List[str]], cwd) -> SessionRunner:
    """A SessionRunner that runs `claude -p` for the job and waits for it to exit."""
    def run(job: Job) -> int:
        cmd = command_for(job)
        try:
            return subprocess.run(cmd, cwd=cwd).returncode
        except OSError as e:
            raise FactoryError(f"couldn't start Claude Code: {e}")
    return run
