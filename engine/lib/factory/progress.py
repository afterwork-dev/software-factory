"""How far each plan's backlog items have got, for `factory status`.

Read-only. A plan's items are the backlog items that carry `plan: <id>`; each
one's state comes from its job (the `→ <job-id>` on its checked line) or, while
it is unchecked, from jobs.blocked_reason: ready to build, or blocked and why.
"""

from __future__ import annotations

from typing import Dict, List

from . import jobs
from .jobs import ACTIVE, PARKED, jobs_of, parse_backlog
from .profile import Profile

# Display order and labels for the per-plan summary line.
STATES = (
    ("delivered", "delivered"),
    ("running", "running"),
    ("waiting", "waiting for you"),
    ("ready", "ready"),
    ("blocked", "blocked"),
    ("dropped", "rejected or abandoned"),
)
MARKS = {"delivered": "✓", "running": "▶", "waiting": "!", "ready": "·", "blocked": "⏸", "dropped": "✗"}


def _item_state(profile: Profile, item: dict, items: List[dict], by_id: Dict[str, "jobs.Job"]) -> tuple:
    """(state, detail) for one backlog item."""
    if not item["done"]:
        reason = jobs.blocked_reason(profile, item, items)
        return ("blocked", reason) if reason else ("ready", "")
    job = by_id.get(item.get("job") or "")
    if job is None:
        # Checked by hand, or its job folder is gone: count it as done, as --next does.
        return "delivered", "checked off" + (f" ({item['job']} not found)" if item.get("job") else "")
    if job.stage == "delivered":
        return "delivered", job.id
    if job.stage in ACTIVE:
        return "running", f"{job.id} ({job.stage}, round {job.round})"
    if job.stage in PARKED:
        return "waiting", f"{job.id} ({job.stage})"
    return "dropped", f"{job.id} ({job.stage})"


def plan_progress(profile: Profile) -> List[dict]:
    """One entry per plan in the backlog, in the order plans first appear there."""
    every = parse_backlog(profile)
    items = [i for i in every if i.get("plan")]
    if not items:
        return []
    by_id = {j.id: j for j in jobs_of(profile)}
    plans: Dict[str, dict] = {}
    for item in items:
        entry = plans.setdefault(item["plan"], {"plan": item["plan"], "items": [],
                                                "counts": {state: 0 for state, _ in STATES}})
        state, detail = _item_state(profile, item, every, by_id)
        entry["counts"][state] += 1
        title = item["title"]
        if item.get("job") and title.endswith(f" → {item['job']}"):
            title = title[: -len(f" → {item['job']}")]
        entry["items"].append({"item": item.get("item"), "title": title, "state": state, "detail": detail})
    for entry in plans.values():
        entry["total"] = len(entry["items"])
        entry["complete"] = entry["counts"]["delivered"] == entry["total"]
    return list(plans.values())


def format_plan(entry: dict, indent: str = "  ") -> List[str]:
    counts = entry["counts"]
    parts = [f"{counts[state]} {label}" for state, label in STATES[1:] if counts[state]]
    head = f"{indent}plan {entry['plan']}: {counts['delivered']}/{entry['total']} delivered"
    if entry["complete"]:
        head += ", complete"
    elif parts:
        head += ", " + ", ".join(parts)
    lines = [head]
    for it in entry["items"]:
        num = f"{it['item']}." if it["item"] is not None else "-"
        line = f"{indent}  {MARKS[it['state']]} {num:<3} {it['title']}"
        if it["detail"]:
            line += f"  [{it['detail']}]"
        lines.append(line)
    return lines
