"""RTM API client.

Handles authentication, signing, and all RTM REST API calls.
Configuration is read from environment variables.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date

from .models import RTMTask

API_URL = "https://api.rememberthemilk.com/services/rest/"

# RTM asks clients to average at most one request per second.
MIN_REQUEST_INTERVAL_S = 1.0
_rate_lock = threading.Lock()
_last_request_at = 0.0

# Timelines are reused for the lifetime of the server process so that writes made in one
# tool call can be undone from another (RTM only undoes transactions within their timeline).
TIMELINE_MAX_AGE_S = 12 * 60 * 60
_session_timeline: tuple[str, float] | None = None


def _get_config() -> tuple[str, str, str]:
    """Return (api_key, shared_secret, auth_token) from env."""
    api_key = os.environ.get("RTM_API_KEY", "")
    secret = os.environ.get("RTM_SHARED_SECRET", "")
    token = os.environ.get("RTM_AUTH_TOKEN", "").strip()

    if not token:
        token_file = os.environ.get("RTM_TOKEN_FILE", "")
        if token_file:
            try:
                with open(os.path.expanduser(token_file)) as f:
                    token = f.read().strip()
            except FileNotFoundError:
                pass

    if not api_key or not secret or not token:
        missing = []
        if not api_key:
            missing.append("RTM_API_KEY")
        if not secret:
            missing.append("RTM_SHARED_SECRET")
        if not token:
            missing.append("RTM_AUTH_TOKEN (or RTM_TOKEN_FILE)")
        raise RuntimeError(
            f"Missing RTM credentials: {', '.join(missing)}. Set them as environment variables."
        )

    return api_key, secret, token


def sign(params: dict, secret: str) -> str:
    """Sign request per RTM API spec (MD5 of secret + sorted key/value pairs)."""
    sorted_params = "".join(f"{k}{v}" for k, v in sorted(params.items()))
    return hashlib.md5((secret + sorted_params).encode()).hexdigest()


def _throttle() -> None:
    """Block until at least MIN_REQUEST_INTERVAL_S has passed since the previous request."""
    global _last_request_at
    with _rate_lock:
        wait = _last_request_at + MIN_REQUEST_INTERVAL_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def api_call(method: str, **extra) -> dict:
    """Make a signed RTM API call and return the parsed JSON response."""
    api_key, secret, token = _get_config()
    _throttle()
    params = {
        "api_key": api_key,
        "format": "json",
        "method": method,
        "auth_token": token,
        **extra,
    }
    params["api_sig"] = sign(params, secret)
    url = API_URL + "?" + urllib.parse.urlencode(params)
    resp = urllib.request.urlopen(url, timeout=30).read()
    return json.loads(resp)


def _check_response(data: dict) -> None:
    """Raise on RTM API error."""
    if data["rsp"]["stat"] != "ok":
        msg = data["rsp"].get("err", {}).get("msg", "Unknown RTM API error")
        raise RuntimeError(msg)


def timeline_create() -> str:
    """Create an RTM timeline (required for write operations)."""
    data = api_call("rtm.timelines.create")
    _check_response(data)
    return str(data["rsp"]["timeline"])


def session_timeline() -> str:
    """Return the timeline shared by write tools, creating or refreshing it when needed."""
    global _session_timeline
    now = time.monotonic()
    if _session_timeline is None or now - _session_timeline[1] > TIMELINE_MAX_AGE_S:
        _session_timeline = (timeline_create(), now)
    return _session_timeline[0]


def task_set_due_date(timeline: str, task: RTMTask, new_due: date) -> dict:
    """Set a task's due date in RTM."""
    data = api_call(
        "rtm.tasks.setDueDate",
        timeline=timeline,
        list_id=task.list_id,
        taskseries_id=task.taskseries_id,
        task_id=task.task_id,
        due=new_due.isoformat(),
        has_due_time="0",
    )
    _check_response(data)
    return data


def _parse_estimate_to_min(s: str) -> int | None:
    """Parse RTM estimate strings into minutes.

    Handles: "30m", "1h", "1h30m", "1:30", "90", "90m",
    PT30M, PT1H, PT1H30M (ISO-8601 durations).
    """
    if not s:
        return None
    s = str(s).strip().lower()

    # ISO-8601 durations: PT30M, PT1H, PT1H30M
    m = re.fullmatch(r"pt(?:(\d+)h)?(?:(\d+)m)?", s)
    if m and (m.group(1) or m.group(2)):
        h = int(m.group(1) or 0)
        mi = int(m.group(2) or 0)
        return h * 60 + mi

    # 1:30
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))

    # 1h30m / 1h / 30m
    m = re.fullmatch(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", s)
    if m and (m.group(1) or m.group(2)):
        return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)

    # digits alone => minutes
    if re.fullmatch(r"\d+", s):
        return int(s)

    # "2 hours", "30 mins" etc.
    m = re.fullmatch(r"(\d+)\s*(hour|hours|hr|hrs)", s)
    if m:
        return int(m.group(1)) * 60
    m = re.fullmatch(r"(\d+)\s*(min|mins|minute|minutes)", s)
    if m:
        return int(m.group(1))

    return None


def fetch_tasks(rtm_filter: str) -> list[RTMTask]:
    """Fetch tasks from RTM matching the given filter string.

    Only returns tasks that have time estimates. Tasks without estimates
    are excluded because they can't be scheduled.
    """
    data = api_call("rtm.tasks.getList", filter=rtm_filter)
    _check_response(data)

    tasks: list[RTMTask] = []
    lists_data = data["rsp"].get("tasks", {}).get("list", [])
    if not isinstance(lists_data, list):
        lists_data = [lists_data] if lists_data else []

    for lst in lists_data:
        list_id = str(lst.get("id", ""))
        taskseries = lst.get("taskseries", [])
        if not isinstance(taskseries, list):
            taskseries = [taskseries]
        for ts in taskseries:
            taskseries_id = str(ts.get("id", ""))
            name = ts.get("name", "")
            created_iso = str(ts.get("created", ""))

            tags_raw = (ts.get("tags") or {}).get("tag", [])
            if isinstance(tags_raw, str):
                tags = {tags_raw}
            elif isinstance(tags_raw, list):
                tags = {str(x) for x in tags_raw}
            else:
                tags = set()

            task_list = ts.get("task", [])
            if not isinstance(task_list, list):
                task_list = [task_list]

            for task in task_list:
                if task.get("completed"):
                    continue
                est = task.get("estimate", "")
                est_min = _parse_estimate_to_min(est)
                if est_min is None:
                    continue
                tasks.append(
                    RTMTask(
                        name=name,
                        priority=str(task.get("priority", "N")),
                        estimate_min=int(est_min),
                        due_iso=str(task.get("due", "")),
                        created_iso=created_iso,
                        tags=frozenset(tags),
                        list_id=list_id,
                        taskseries_id=taskseries_id,
                        task_id=str(task.get("id", "")),
                    )
                )

    return tasks


def fetch_tasks_all(rtm_filter: str) -> list[dict]:
    """Fetch tasks from RTM matching the filter, including those without estimates.

    Returns lightweight dicts suitable for display (not RTMTask objects).
    """
    data = api_call("rtm.tasks.getList", filter=rtm_filter)
    _check_response(data)

    tasks: list[dict] = []
    lists_data = data["rsp"].get("tasks", {}).get("list", [])
    if not isinstance(lists_data, list):
        lists_data = [lists_data] if lists_data else []

    for lst in lists_data:
        list_id = str(lst.get("id", ""))
        taskseries = lst.get("taskseries", [])
        if not isinstance(taskseries, list):
            taskseries = [taskseries]
        for ts in taskseries:
            tags_raw = (ts.get("tags") or {}).get("tag", [])
            tags = sorted({str(x) for x in _as_list(tags_raw)})
            task_list = ts.get("task", [])
            if not isinstance(task_list, list):
                task_list = [task_list]
            for task in task_list:
                if task.get("completed"):
                    continue
                est_raw = task.get("estimate", "")
                est_min = _parse_estimate_to_min(est_raw)
                tasks.append(
                    {
                        "ref": make_task_ref(
                            list_id, str(ts.get("id", "")), str(task.get("id", ""))
                        ),
                        "name": ts.get("name", ""),
                        "priority": str(task.get("priority", "N")),
                        "due": str(task.get("due", "")),
                        "estimate": est_raw,
                        "estimate_min": est_min,
                        "tags": tags,
                        "url": ts.get("url", ""),
                    }
                )

    tasks.sort(key=lambda x: (x["due"] or "z", x["priority"]))
    return tasks


# ---------------------------------------------------------------------------
# Task references and single-task writes
# ---------------------------------------------------------------------------


def make_task_ref(list_id: str, taskseries_id: str, task_id: str) -> str:
    """Build the compact 'list/series/task' reference that tools use to address a task."""
    return f"{list_id}/{taskseries_id}/{task_id}"


def parse_task_ref(ref: str) -> dict[str, str]:
    """Split a task reference into the three ids RTM needs for task writes."""
    parts = [p.strip() for p in str(ref).split("/")]
    if len(parts) != 3 or not all(parts):
        raise ValueError(
            f"Invalid task_ref '{ref}'. Expected 'list_id/taskseries_id/task_id' "
            "as returned by list_tasks or add_task."
        )
    return {"list_id": parts[0], "taskseries_id": parts[1], "task_id": parts[2]}


def _as_list(value) -> list:
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def _write_result(data: dict, timeline: str) -> dict:
    """Extract the transaction and affected task from an RTM write response."""
    _check_response(data)
    rsp = data["rsp"]
    tx = rsp.get("transaction") or {}
    result: dict = {
        "transaction_id": str(tx.get("id", "")),
        "undoable": str(tx.get("undoable", "0")) == "1",
        "timeline": timeline,
    }
    lst = rsp.get("list")
    if isinstance(lst, dict):
        series = _as_list(lst.get("taskseries"))
        if series:
            ts = series[0]
            tasks = _as_list(ts.get("task"))
            if tasks:
                t = tasks[-1]
                result["task"] = {
                    "ref": make_task_ref(
                        str(lst.get("id", "")), str(ts.get("id", "")), str(t.get("id", ""))
                    ),
                    "name": ts.get("name", ""),
                    "priority": str(t.get("priority", "N")),
                    "due": str(t.get("due", "")),
                    "estimate": t.get("estimate", ""),
                    "completed": bool(t.get("completed")),
                }
    return result


def _task_write(method: str, timeline: str, ref: str, **extra) -> dict:
    data = api_call(method, timeline=timeline, **parse_task_ref(ref), **extra)
    return _write_result(data, timeline)


def task_add(timeline: str, name: str, parse: bool = True) -> dict:
    """Add a task. With parse=True, RTM Smart Add syntax in the name is applied."""
    extra = {"parse": "1"} if parse else {}
    return _write_result(api_call("rtm.tasks.add", timeline=timeline, name=name, **extra), timeline)


def task_complete(timeline: str, ref: str) -> dict:
    return _task_write("rtm.tasks.complete", timeline, ref)


def task_postpone(timeline: str, ref: str) -> dict:
    return _task_write("rtm.tasks.postpone", timeline, ref)


def task_set_name(timeline: str, ref: str, name: str) -> dict:
    return _task_write("rtm.tasks.setName", timeline, ref, name=name)


def task_set_priority(timeline: str, ref: str, priority: str) -> dict:
    if priority not in {"1", "2", "3", "N"}:
        raise ValueError("priority must be one of '1', '2', '3' or 'N'")
    return _task_write("rtm.tasks.setPriority", timeline, ref, priority=priority)


def task_set_estimate(timeline: str, ref: str, estimate: str) -> dict:
    return _task_write("rtm.tasks.setEstimate", timeline, ref, estimate=estimate)


def task_set_due_text(timeline: str, ref: str, due: str) -> dict:
    """Set a due date from natural language (e.g. 'fri', '15 Jan'); empty clears it."""
    extra = {"due": due, "parse": "1"} if due else {}
    return _task_write("rtm.tasks.setDueDate", timeline, ref, **extra)


def task_set_url(timeline: str, ref: str, url: str) -> dict:
    return _task_write("rtm.tasks.setURL", timeline, ref, url=url)


def task_add_tags(timeline: str, ref: str, tags: str) -> dict:
    return _task_write("rtm.tasks.addTags", timeline, ref, tags=tags)


def task_remove_tags(timeline: str, ref: str, tags: str) -> dict:
    return _task_write("rtm.tasks.removeTags", timeline, ref, tags=tags)


def task_add_note(timeline: str, ref: str, text: str, title: str = "") -> dict:
    return _task_write("rtm.tasks.notes.add", timeline, ref, note_title=title, note_text=text)


def transaction_undo(timeline: str, transaction_id: str) -> None:
    """Undo a single transaction. Only works within the timeline it was created in."""
    _check_response(
        api_call("rtm.transactions.undo", timeline=timeline, transaction_id=transaction_id)
    )
