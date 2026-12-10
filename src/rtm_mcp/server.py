"""RTM MCP Server.

Exposes Remember The Milk task planning tools via the Model Context Protocol.

Tools:
  list_tasks     - List incomplete RTM tasks (with filter options)
  plan           - Preview task scheduling against calendar availability
  apply          - Write rescheduled due dates to RTM
  capacity       - Show calendar availability per day
  add_task       - Add a task (Smart Add), optionally with a link and a note
  complete_task  - Mark a task complete
  postpone_task  - Push a task's due date back by one day
  update_task    - Change name, priority, due date, estimate or tags
  add_note       - Add a note to a task
  undo           - Undo writes made by the tools above
"""

from __future__ import annotations

import json
from datetime import datetime

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import rtm_client as rtm
from .calendar import (
    compute_capacity,
    get_focus_block,
    get_meeting_buffer,
    get_tz,
    get_work_windows_spec,
)
from .models import ChangeRecord, DayCapacity, PlanResult
from .planner import apply_plan, plan_tasks
from .rtm_client import fetch_tasks_all

mcp = FastMCP(
    "rtm-planner",
    instructions=(
        "This server provides tools to interact with Remember The Milk (RTM) "
        "tasks and plan them against calendar availability. Use 'plan' to "
        "preview scheduling changes before using 'apply' to write them. "
        "The 'capacity' tool shows raw calendar availability without task data. "
        "The 'list_tasks' tool retrieves current tasks from RTM, each with a 'ref' that the "
        "single-task write tools (add_note, complete_task, postpone_task, update_task) take as "
        "task_ref. Every write returns transaction ids that 'undo' can reverse. Tell the user "
        "what you changed after each write."
    ),
)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

_PRI_LABEL = {"1": "P1/high", "2": "P2/medium", "3": "P3/low"}


def _pri(p: str) -> str:
    return _PRI_LABEL.get(p, "none")


def _due_str(due_iso: str) -> str:
    if not due_iso:
        return "no date"
    try:
        tz = get_tz()
        utc_dt = datetime.fromisoformat(due_iso.replace("Z", "+00:00"))
        local_dt = utc_dt.astimezone(tz)
        d = local_dt.date()
        today = datetime.now(tz).date()
        if d < today:
            return f"{d.isoformat()} (OVERDUE)"
        if d == today:
            return f"{d.isoformat()} (today)"
        return d.isoformat()
    except Exception:
        return due_iso[:10] if len(due_iso) >= 10 else due_iso


def _format_capacity(caps: list[DayCapacity]) -> tuple[str, list[dict]]:
    """Format capacity data as (summary_text, json_data)."""
    tz = get_tz()
    lines = [
        f"Calendar capacity ({len(caps)} working days)",
        f"Timezone: {tz.key} | Work windows: {get_work_windows_spec()} "
        f"| Buffer: {get_meeting_buffer()}m | Min focus block: {get_focus_block()}m",
        "",
    ]
    json_days = []

    for cap in caps:
        blocks_str = ", ".join(
            f"{b.start.strftime('%H:%M')}-{b.end.strftime('%H:%M')}" for b in cap.free_blocks
        )
        lines.append(
            f"{cap.day.isoformat()}  meetings: {cap.meeting_count}, free: {cap.free_minutes}m"
        )
        if blocks_str:
            lines.append(f"  blocks: {blocks_str}")

        json_days.append(
            {
                "date": cap.day.isoformat(),
                "free_minutes": cap.free_minutes,
                "meeting_count": cap.meeting_count,
                "free_blocks": [
                    {"start": b.start.isoformat(), "end": b.end.isoformat(), "minutes": b.minutes}
                    for b in cap.free_blocks
                ],
            }
        )

    summary = "\n".join(lines)
    return summary, json_days


def _format_plan(result: PlanResult) -> tuple[str, dict]:
    """Format a PlanResult as (summary_text, json_data)."""
    tz = get_tz()
    lines = [
        f"Schedule preview ({len(result.days)} working days, no changes written)",
        f"Timezone: {tz.key} | Work windows: {get_work_windows_spec()} "
        f"| Buffer: {get_meeting_buffer()}m | Min focus block: {get_focus_block()}m",
        "",
    ]
    json_days = []

    for ds in result.days:
        lines.append(
            f"{ds.day.isoformat()}  "
            f"meetings: {ds.meeting_count}, free: {ds.free_minutes}m, "
            f"fixed(nomove): {ds.fixed_minutes}m, "
            f"planned: {ds.planned_minutes}m, "
            f"leftover: {ds.leftover_minutes}m"
        )

        blocks_str = ", ".join(
            f"{b.start.strftime('%H:%M')}-{b.end.strftime('%H:%M')}" for b in ds.free_blocks
        )
        if blocks_str:
            lines.append(f"  free blocks: {blocks_str}")

        day_json: dict = {
            "date": ds.day.isoformat(),
            "meeting_count": ds.meeting_count,
            "free_minutes": ds.free_minutes,
            "fixed_minutes": ds.fixed_minutes,
            "planned_minutes": ds.planned_minutes,
            "leftover_minutes": ds.leftover_minutes,
            "free_blocks": [
                {"start": b.start.isoformat(), "end": b.end.isoformat(), "minutes": b.minutes}
                for b in ds.free_blocks
            ],
            "fixed_tasks": [],
            "assigned_tasks": [],
        }

        if ds.fixed_tasks:
            lines.append("  Fixed (nomove) tasks:")
            for t in ds.fixed_tasks:
                lines.append(f"    [{_pri(t.priority)}] {t.estimate_min}m  {t.name}")
                day_json["fixed_tasks"].append(
                    {
                        "name": t.name,
                        "priority": t.priority,
                        "estimate_min": t.estimate_min,
                    }
                )

        if ds.assigned_tasks:
            lines.append("  Rescheduled tasks:")
            for a in ds.assigned_tasks:
                delta_s = ""
                if a.delta_days is not None and a.delta_days != 0:
                    sign = "+" if a.delta_days > 0 else ""
                    delta_s = f" ({sign}{a.delta_days}d)"
                elif a.delta_days == 0:
                    delta_s = " (0d)"
                old_s = a.original_due.isoformat() if a.original_due else "?"
                lines.append(
                    f"    [{_pri(a.task.priority)}] {a.task.estimate_min}m  "
                    f"{a.task.name}  "
                    f"was: {old_s} -> {a.assigned_date.isoformat()}{delta_s}"
                )
                day_json["assigned_tasks"].append(
                    {
                        "name": a.task.name,
                        "priority": a.task.priority,
                        "estimate_min": a.task.estimate_min,
                        "original_due": old_s,
                        "new_due": a.assigned_date.isoformat(),
                        "delta_days": a.delta_days,
                    }
                )

        if not ds.fixed_tasks and not ds.assigned_tasks:
            lines.append("  (no tasks fit or no capacity)")

        json_days.append(day_json)

    if result.unscheduled:
        lines.append(
            f"\nNot scheduled within range: {len(result.unscheduled)} tasks "
            f"({result.unscheduled_total_minutes}m total)"
        )

    summary = "\n".join(lines)
    json_data = {
        "days": json_days,
        "unscheduled_count": len(result.unscheduled),
        "unscheduled_total_minutes": result.unscheduled_total_minutes,
        "unscheduled": [
            {"name": t.name, "priority": t.priority, "estimate_min": t.estimate_min}
            for t in result.unscheduled
        ],
    }
    return summary, json_data


def _format_changes(changes: list[ChangeRecord]) -> tuple[str, list[dict]]:
    """Format apply results as (summary_text, json_data)."""
    if not changes:
        return "No changes were needed (all tasks already on correct dates).", []

    lines = [f"Applied {len(changes)} due-date update(s) to RTM:", ""]
    json_list = []
    for c in changes:
        old_s = c.old_due.isoformat() if c.old_due else "?"
        sign = "+" if c.delta_days > 0 else ""
        lines.append(f"  {c.task_name}: {old_s} -> {c.new_due.isoformat()} ({sign}{c.delta_days}d)")
        json_list.append(
            {
                "name": c.task_name,
                "old_due": old_s,
                "new_due": c.new_due.isoformat(),
                "delta_days": c.delta_days,
            }
        )

    summary = "\n".join(lines)
    return summary, json_list


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------


_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)


@mcp.tool(annotations=_READ_ONLY)
def list_tasks(
    filter: str = "all",
    search: str = "",
) -> str:
    """List incomplete tasks from Remember The Milk.

    Each task includes a 'ref' to pass as task_ref to the write tools, plus its tags and URL.

    Args:
        filter: Which tasks to show. One of:
            "all"     - all incomplete tasks (default)
            "today"   - tasks due today
            "week"    - tasks due within the next week
            "overdue" - tasks past their due date
        search: Optional extra RTM search criteria combined with the filter, e.g.
            'name:report', 'tag:people' or 'list:Work'. Use this to find a task before
            completing or updating it.
    """
    rtm_filters = {
        "all": "status:incomplete",
        "today": "due:today AND status:incomplete",
        "week": 'dueBefore:"1 week" AND status:incomplete',
        "overdue": "dueBefore:today AND status:incomplete",
    }

    if filter not in rtm_filters:
        return json.dumps(
            {
                "error": f"Unknown filter '{filter}'. Use: all, today, week, overdue",
            }
        )

    rtm_filter = rtm_filters[filter]
    if search.strip():
        rtm_filter = f"({rtm_filter}) AND ({search.strip()})"

    try:
        tasks = fetch_tasks_all(rtm_filter)
    except Exception as e:
        return json.dumps({"error": str(e)})

    if not tasks:
        summary = f"No {filter} tasks found."
        return json.dumps({"summary": summary, "tasks": [], "count": 0})

    lines = [f"{len(tasks)} {filter} task(s):", ""]
    for t in tasks:
        est_s = f"{t['estimate_min']}m" if t["estimate_min"] else "no est."
        due_s = _due_str(t["due"])
        lines.append(f"  [{_pri(t['priority'])}] {due_s}  {t['name']}  ({est_s})  ref={t['ref']}")

    summary = "\n".join(lines)
    return json.dumps({"summary": summary, "tasks": tasks, "count": len(tasks)})


@mcp.tool(annotations=_READ_ONLY)
def plan(days: int = 5) -> str:
    """Preview how RTM tasks would be scheduled against calendar availability.

    Reads incomplete tasks (with estimates and due dates) from RTM and your
    calendar's freebusy feed, then fits tasks into available working slots.
    This is read-only -- no changes are written to RTM.

    Tasks tagged 'nomove' keep their current due date. Tasks without
    estimates are excluded. Only tasks with existing due dates are scheduled.

    Args:
        days: Number of working days to plan (default 5, i.e. one work week).
    """
    try:
        result = plan_tasks(days)
    except Exception as e:
        return json.dumps({"error": str(e)})

    if not result.days:
        return json.dumps(
            {
                "summary": (
                    "No schedulable tasks found "
                    "(need incomplete tasks with estimates and due dates)."
                ),
                "days": [],
            }
        )

    summary, json_data = _format_plan(result)
    return json.dumps({"summary": summary, **json_data})


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def apply(days: int = 5, confirm: bool = False) -> str:
    """Apply the planned schedule by writing new due dates to RTM.

    WARNING: This modifies task due dates in Remember The Milk.
    You MUST set confirm=true to proceed. Always run 'plan' first to
    preview changes before applying.

    Args:
        days: Number of working days to schedule (default 5).
        confirm: Safety flag -- must be true to write changes.
    """
    if not confirm:
        return json.dumps(
            {
                "error": "Refused: confirm must be true. Run 'plan' first to preview, "
                "then call apply with confirm=true.",
            }
        )

    try:
        changes = apply_plan(days)
    except Exception as e:
        return json.dumps({"error": str(e)})

    summary, json_data = _format_changes(changes)
    return json.dumps({"summary": summary, "changes": json_data, "count": len(json_data)})


@mcp.tool(annotations=_READ_ONLY)
def capacity(days: int = 5) -> str:
    """Show calendar availability for upcoming working days.

    Reads the freebusy calendar feed and computes free working time per day,
    accounting for meetings (with buffer), work windows, and minimum focus
    block requirements. Does not look at RTM tasks.

    Args:
        days: Number of working days to show (default 5).
    """
    try:
        caps = compute_capacity(days)
    except Exception as e:
        return json.dumps({"error": str(e)})

    summary, json_days = _format_capacity(caps)
    return json.dumps({"summary": summary, "days": json_days})


# ---------------------------------------------------------------------------
# Single-task write tools
# ---------------------------------------------------------------------------


def _write_response(summary: str, results: list[dict]) -> str:
    """Combine one or more RTM write results into the standard JSON tool output."""
    task = next((r["task"] for r in reversed(results) if "task" in r), None)
    tx_ids = [r["transaction_id"] for r in results if r.get("transaction_id")]
    payload: dict = {
        "summary": summary,
        "transaction_ids": tx_ids,
        "timeline": results[0]["timeline"] if results else "",
        "undoable": all(r.get("undoable") for r in results) if results else False,
    }
    if task:
        payload["task"] = task
    return json.dumps(payload)


def _error(e: Exception, done: list[dict] | None = None) -> str:
    payload: dict = {"error": str(e)}
    if done:
        payload["partial_transaction_ids"] = [d["transaction_id"] for d in done]
        payload["timeline"] = done[0]["timeline"]
    return json.dumps(payload)


@mcp.tool(annotations=_WRITE)
def add_task(name: str, url: str = "", note: str = "", smart_add: bool = True) -> str:
    """Add a task to Remember The Milk.

    With smart_add (default), RTM Smart Add syntax in the name is applied:
    ^due (e.g. ^fri, ^"15 Jan"), !priority (!1-!3), #tag or #List, =estimate (e.g. =30min),
    *repeat (e.g. *weekly). Example: 'Prep 1:1 notes ^thu !2 #people =30min'.
    Add an estimate wherever you can: tasks without one are skipped by 'plan'.

    Args:
        name: Task name, optionally with Smart Add syntax.
        url: Optional link back to the source (Slack thread, email, Linear issue).
        note: Optional note with context, e.g. a short summary of the source.
        smart_add: Set false to store the name literally.
    """
    done: list[dict] = []
    try:
        timeline = rtm.session_timeline()
        done.append(rtm.task_add(timeline, name, parse=smart_add))
        ref = done[0]["task"]["ref"]
        if url:
            done.append(rtm.task_set_url(timeline, ref, url))
        if note:
            done.append(rtm.task_add_note(timeline, ref, note))
    except Exception as e:
        return _error(e, done)

    t = done[-1].get("task") or done[0]["task"]
    summary = f"Added '{t['name']}' (due: {_due_str(t['due'])}, priority: {_pri(t['priority'])})"
    return _write_response(summary, done)


@mcp.tool(annotations=_WRITE)
def complete_task(task_ref: str) -> str:
    """Mark a task complete. Find the task_ref with list_tasks first.

    Args:
        task_ref: The task's ref from list_tasks or add_task.
    """
    try:
        result = rtm.task_complete(rtm.session_timeline(), task_ref)
    except Exception as e:
        return _error(e)
    name = result.get("task", {}).get("name", task_ref)
    return _write_response(f"Completed '{name}'", [result])


@mcp.tool(annotations=_WRITE)
def postpone_task(task_ref: str) -> str:
    """Postpone a task: pushes its due date back by one day (RTM's postpone).

    Args:
        task_ref: The task's ref from list_tasks or add_task.
    """
    try:
        result = rtm.task_postpone(rtm.session_timeline(), task_ref)
    except Exception as e:
        return _error(e)
    t = result.get("task", {})
    summary = f"Postponed '{t.get('name', task_ref)}' to {_due_str(t.get('due', ''))}"
    return _write_response(summary, [result])


@mcp.tool(annotations=_WRITE)
def update_task(
    task_ref: str,
    name: str | None = None,
    priority: str | None = None,
    due: str | None = None,
    estimate: str | None = None,
    add_tags: str = "",
    remove_tags: str = "",
) -> str:
    """Update one or more properties of a task. Only the arguments you pass are changed.

    Args:
        task_ref: The task's ref from list_tasks or add_task.
        name: New task name.
        priority: '1' (high), '2', '3' (low) or 'N' (none).
        due: Natural-language due date such as 'fri', 'tomorrow' or '15 Jan';
            an empty string clears the due date.
        estimate: Time estimate such as '30 min' or '1 hour 30 min'.
        add_tags: Comma-separated tags to add.
        remove_tags: Comma-separated tags to remove.
    """
    steps = []
    if name is not None:
        steps.append(("name", lambda tl: rtm.task_set_name(tl, task_ref, name)))
    if priority is not None:
        steps.append(("priority", lambda tl: rtm.task_set_priority(tl, task_ref, priority)))
    if due is not None:
        steps.append(("due date", lambda tl: rtm.task_set_due_text(tl, task_ref, due)))
    if estimate is not None:
        steps.append(("estimate", lambda tl: rtm.task_set_estimate(tl, task_ref, estimate)))
    if add_tags.strip():
        steps.append(("tags added", lambda tl: rtm.task_add_tags(tl, task_ref, add_tags)))
    if remove_tags.strip():
        steps.append(("tags removed", lambda tl: rtm.task_remove_tags(tl, task_ref, remove_tags)))

    if not steps:
        return json.dumps({"error": "Nothing to update: pass at least one property."})

    done: list[dict] = []
    try:
        rtm.parse_task_ref(task_ref)
        timeline = rtm.session_timeline()
        for _, step in steps:
            done.append(step(timeline))
    except Exception as e:
        return _error(e, done)

    t = done[-1].get("task", {})
    changed = ", ".join(label for label, _ in steps)
    summary = f"Updated '{t.get('name', task_ref)}': {changed}"
    return _write_response(summary, done)


@mcp.tool(annotations=_WRITE)
def add_note(task_ref: str, text: str, title: str = "") -> str:
    """Add a note to a task, e.g. context, decisions or a summary of a thread.

    Args:
        task_ref: The task's ref from list_tasks or add_task.
        text: Note body.
        title: Optional note title.
    """
    try:
        result = rtm.task_add_note(rtm.session_timeline(), task_ref, text, title)
    except Exception as e:
        return _error(e)
    return _write_response("Added note", [result])


@mcp.tool(annotations=_WRITE)
def undo(transaction_ids: list[str], timeline: str = "") -> str:
    """Undo writes made by add_task, complete_task, postpone_task, update_task or add_note.

    Pass the transaction_ids (and timeline) returned by the write. Transactions are undone
    newest first. RTM can only undo transactions within the timeline they were made in, so
    this works for writes made since the server last started.

    Args:
        transaction_ids: Transaction ids from a previous write tool result.
        timeline: The timeline from that result. Defaults to the current session timeline.
    """
    if not transaction_ids:
        return json.dumps({"error": "No transaction ids given."})
    undone: list[str] = []
    try:
        tl = timeline or rtm.session_timeline()
        for tx in reversed(transaction_ids):
            rtm.transaction_undo(tl, tx)
            undone.append(tx)
    except Exception as e:
        return json.dumps({"error": str(e), "undone": undone})
    return json.dumps({"summary": f"Undid {len(undone)} change(s)", "undone": undone})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    """Run the MCP server (stdio transport)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
