"""Split an approved plan into backlog items. A script, not an agent.

`factory plan approve` calls `split(plan)` once a person has approved the plan.
It appends the plan's `## Items` to projects/<name>/backlog.md, each tagged with
the plan id, its item number and the items it depends on:

    ## Plan 003-user-accounts: User accounts

    - [ ] Add a users table
      plan: 003-user-accounts
      item: 1
      depends: none
      <the item's details>

`factory run --next` then builds them in order, and only starts an item once
the items it depends on are delivered and in the base branch (jobs.next_ready).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

from .jobs import parse_backlog
from .util import FactoryError, locked, now, read_json, section, sha256, write_json, write_text

ITEM_RE = re.compile(r"^- \[ \] (\d+)\.\s+(.+)$")
DEPENDS_RE = re.compile(r"^depends on:\s*(.*)$", re.I)


def _parse_items(text: str) -> List[dict]:
    """Items under `## Items`: `- [ ] <n>. <title>`, an indented `Depends on:` line, then details."""
    items, current = [], None
    for line in section(text, "Items").splitlines():
        m = ITEM_RE.match(line)
        if m:
            current = {"n": int(m.group(1)), "title": " ".join(m.group(2).split()), "depends": [], "body": []}
            items.append(current)
        elif current is not None and (line.startswith("  ") or not line.strip()):
            current["body"].append(line[2:] if line.startswith("  ") else "")
        elif line.strip() and items:  # an introductory sentence before the first item is fine
            raise FactoryError(f"plan.md `## Items` has a line that isn't part of an item: {line.strip()[:80]!r}")
    for item in items:
        body = item["body"]
        while body and not body[0].strip():
            body.pop(0)
        m = DEPENDS_RE.match(body[0].strip()) if body else None
        if not m:
            raise FactoryError(f"plan item {item['n']} has no `Depends on:` line under its title")
        body.pop(0)
        deps = m.group(1).strip()
        if deps.lower() not in ("", "none"):
            parts = [d for d in re.split(r"[,\s]+", deps) if d]
            if not all(d.isdigit() for d in parts):
                raise FactoryError(f"plan item {item['n']}: `Depends on: {deps}` must list item numbers or none")
            item["depends"] = [int(d) for d in parts]
        item["body"] = "\n".join(body).strip()
    return items


def parse_items(text: str) -> List[dict]:
    """The planner's parser when it's there (one format, one parser), else the equivalent local one."""
    try:
        from .plans import parse_plan_items
    except ImportError:
        items = _parse_items(text)
    else:
        items = parse_plan_items(text)
    validate(items)
    return items


def validate(items: List[dict]) -> None:
    if not items:
        raise FactoryError("plan.md has no items under `## Items`")
    for i, item in enumerate(items, 1):
        if item["n"] != i:
            raise FactoryError(f"plan items must be numbered 1, 2, 3… in order; item {i} is numbered {item['n']}")
        if not item["title"].strip():
            raise FactoryError(f"plan item {i} has no title")
        for d in item["depends"]:
            if not 1 <= d < i:
                raise FactoryError(f"plan item {i} depends on item {d}; an item can only depend on earlier items")


def render(plan_id: str, title: str, items: List[dict]) -> str:
    out = [f"## Plan {plan_id}: {' '.join(title.split()) or plan_id}", ""]
    for item in items:
        deps = ", ".join(str(d) for d in item["depends"]) or "none"
        out += [f"- [ ] {' '.join(item['title'].split())}", f"  plan: {plan_id}", f"  item: {item['n']}",
                f"  depends: {deps}"]
        out += [f"  {line}" if line.strip() else "" for line in item["body"].splitlines()]
    return "\n".join(out) + "\n"


def _plan_title(text: str, plan_id: str) -> str:
    m = re.search(r"^PLAN:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else plan_id


def split(plan) -> str:
    """Append an approved plan's items to the backlog. Refuses anything not approved as it is now."""
    profile, plan_id, plan_dir = plan.profile, plan.id, Path(plan.dir)
    data = plan.data
    plan_md = plan_dir / "plan.md"
    if data.get("state") != "approved" or not data.get("approved_by_person"):
        raise FactoryError(f"plan {plan_id} isn't approved by a person (state {data.get('state')!r})")
    if not data.get("plan_hash") or sha256(plan_md) != data["plan_hash"]:
        raise FactoryError(f"plan {plan_id}: plan.md changed after it was approved; approve it again")
    if data.get("split_at"):
        raise FactoryError(f"plan {plan_id} was already added to the backlog at {data['split_at']}")
    text = plan_md.read_text()
    items = parse_items(text)

    with locked(profile.lock):
        if any(i["plan"] == plan_id for i in parse_backlog(profile)):
            raise FactoryError(f"{profile.backlog} already has items from plan {plan_id}")
        current = profile.backlog.read_text() if profile.backlog.is_file() else "# Backlog\n"
        current = current.rstrip("\n") + "\n\n"
        write_text(profile.backlog, current + render(plan_id, _plan_title(text, plan_id), items))
        data["split_at"] = now()
        data["backlog_items"] = len(items)
        if hasattr(plan, "save"):
            plan.save()
        else:
            on_disk = read_json(plan_dir / "plan.json") if (plan_dir / "plan.json").is_file() else {}
            on_disk.update(split_at=data["split_at"], backlog_items=len(items))
            write_json(plan_dir / "plan.json", on_disk)
    return (f"plan {plan_id}: {len(items)} item(s) added to {profile.backlog}. "
            f"Build them with `bin/factory run --project {profile.name} --next`.")
