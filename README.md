# rtm-mcp

An MCP server that connects [Remember The Milk](https://www.rememberthemilk.com/) task management with your calendar availability. It lets AI assistants (Claude Desktop, OpenCode, etc.) view and manage your tasks, check your free time, and reschedule due dates so work fits into the time you actually have.

## What it does

You have tasks in RTM with estimates and due dates. You have meetings in your calendar. This server bridges the two:

- **Lists tasks** from RTM with priority, due date, and estimate info
- **Computes free capacity** from your calendar's freebusy feed, respecting configurable work windows, meeting buffers, and minimum focus blocks
- **Plans a schedule** by fitting tasks into available slots across the next N working days
- **Applies the plan** by writing updated due dates back to RTM
- **Manages individual tasks**: add (with Smart Add, a source link and a note), complete, postpone, update and annotate, with undo

The scheduling algorithm prioritises by task priority (P1 > P2 > P3), then creation date (oldest first), then estimate size (shortest first). Tasks tagged `nomove` stay pinned to their current date. Weekends are skipped. Tasks without time estimates are excluded from planning.

## Tools

| Tool | Description | Writes to RTM? |
|------|-------------|:--------------:|
| `list_tasks` | List incomplete tasks (filter: all, today, week, overdue; optional RTM `search`) with a `ref` per task | No |
| `capacity` | Show free working time per day from calendar | No |
| `plan` | Preview task scheduling against calendar slots | No |
| `apply` | Write rescheduled due dates to RTM (requires `confirm=true`) | **Yes** |
| `add_task` | Add a task using Smart Add (`^due !priority #tag =estimate`), optionally with a URL and a note | **Yes** |
| `complete_task` | Mark a task complete | **Yes** |
| `postpone_task` | Push a task's due date back by one day | **Yes** |
| `update_task` | Change name, priority, due date, estimate, or add/remove tags | **Yes** |
| `add_note` | Add a note to a task | **Yes** |
| `undo` | Undo writes made by the single-task tools | **Yes** |

All tools return JSON with a `summary` text field for human-readable output alongside structured data.

### Task references and undo

`list_tasks` and `add_task` return a `ref` for each task (`list_id/taskseries_id/task_id`). The
single-task tools take it as `task_ref`. Every write returns `transaction_ids` and a `timeline`;
pass them to `undo` to reverse the change. RTM only undoes transactions within the timeline they
were made in, so the server reuses one timeline per process (refreshed after 12 hours) and undo
works for changes made since the server last started.

There are deliberately no delete or list-management tools.

Requests are throttled to one per second, as RTM's API terms ask.

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- An RTM API key, shared secret, and auth token ([RTM API docs](https://www.rememberthemilk.com/services/api/))
- A calendar freebusy ICS feed URL (e.g. from Fastmail, Google Calendar, etc.)

## Installation

```bash
git clone https://github.com/adintegra/rtm-mcp.git
cd rtm-mcp
uv sync
```

## Configuration

All configuration is via environment variables:

| Variable | Required | Default | Description |
|----------|:--------:|---------|-------------|
| `RTM_API_KEY` | Yes | | RTM API key |
| `RTM_SHARED_SECRET` | Yes | | RTM shared secret |
| `RTM_AUTH_TOKEN` | Yes* | | RTM auth token |
| `RTM_TOKEN_FILE` | Yes* | | Path to file containing auth token (alternative to `RTM_AUTH_TOKEN`) |
| `RTM_CALENDAR_ICS_URL` | Yes | | URL to your freebusy `.ics` feed |
| `RTM_TZ` | No | `Europe/Zurich` | Your timezone (IANA format) |
| `RTM_WORK_WINDOWS` | No | `09:00-12:00,13:30-18:00` | Comma-separated time ranges defining working hours |
| `RTM_MEETING_BUFFER_MIN` | No | `10` | Minutes of buffer around each meeting |
| `RTM_FOCUS_BLOCK_MIN` | No | `30` | Minimum free block size (shorter gaps are ignored) |

*Provide either `RTM_AUTH_TOKEN` or `RTM_TOKEN_FILE`, not both.

## Claude Desktop setup

Add to `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "rtm-planner": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/rtm-mcp", "rtm-mcp"],
      "env": {
        "RTM_API_KEY": "your-api-key",
        "RTM_SHARED_SECRET": "your-shared-secret",
        "RTM_AUTH_TOKEN": "your-auth-token",
        "RTM_CALENDAR_ICS_URL": "https://your-freebusy-feed-url/calendar.ics",
        "RTM_TZ": "Europe/Zurich"
      }
    }
  }
}
```

Restart Claude Desktop after editing. The server will appear in the MCP tools list.

## Usage examples

Once connected, you can ask your AI assistant things like:

- "Show me my tasks for this week"
- "What does my calendar availability look like for the next 10 days?"
- "Plan my tasks for the next two weeks"
- "That plan looks good -- apply it"
- "Add a task to review the release PR by Friday, 45 minutes, link this Slack thread"
- "Mark the questionnaire task as done"
- "Undo that"

The `apply` tool has a safety flag (`confirm`) that must be explicitly set to `true`. The tool description instructs the AI to always run `plan` first and confirm with you before applying. Single-task writes don't need a flag but are reversible with `undo`, and are annotated as non-destructive writes so MCP clients can still ask for approval.

## Running standalone

You can also run the server directly for testing:

```bash
# Start the MCP server (stdio transport)
uv run rtm-mcp
```

Or verify the tools are registered:

```bash
uv run python -c "
import asyncio
from rtm_mcp.server import mcp
for t in asyncio.run(mcp.list_tools()):
    print(f'  {t.name}')
"
```

## Development

```bash
uv sync                       # install runtime + dev dependencies
uv run pytest                 # run the tests (no network or RTM account needed)
uv run ruff check .           # lint
uv run ruff format .          # format
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow. Security issues: see
[SECURITY.md](SECURITY.md).

> **Note:** the `mcp` dependency is pinned to `>=1.27,<2`. mcp 2.x renames `FastMCP` to
> `MCPServer` and changes other APIs; the migration has not been done yet.

## Architecture

```
src/rtm_mcp/
  server.py        MCP server entry point (FastMCP, stdio transport)
  rtm_client.py    RTM REST API client (signing, auth, throttling, timelines, task writes)
  calendar.py      ICS feed parsing, interval arithmetic, capacity computation
  planner.py       Scheduling algorithm (plan + apply)
  models.py        Data structures (RTMTask, DayCapacity, PlanResult, etc.)
```

The codebase is structured as a clean separation of concerns:

**`models.py`** defines pure data structures with no logic or I/O. Everything else passes these around.

**`rtm_client.py`** handles all communication with the RTM REST API. It implements the MD5-based request signing that RTM requires, throttles requests to one per second, fetches and parses task lists, and provides write operations via timelines (due dates, add, complete, postpone, properties, tags, notes and undo). It has no knowledge of calendars or scheduling.

**`calendar.py`** handles the calendar side. It fetches an ICS freebusy feed, parses VEVENT blocks (handling RFC 5545 line folding, timezone conversion, and both UTC and floating datetime formats), then provides interval arithmetic (merge, subtract) to compute free working slots. Configuration for work windows, meeting buffers, and minimum focus blocks lives here.

**`planner.py`** ties the two together. It fetches tasks from RTM and busy intervals from the calendar, then runs a greedy bin-packing algorithm: for each working day, compute available capacity, subtract fixed (`nomove`) tasks, then fill remaining capacity with tasks sorted by priority and age. `plan_tasks()` returns structured results; `apply_plan()` writes the changes back to RTM.

**`server.py`** is the thin MCP layer. It instantiates a `FastMCP` server with ten tools, each of which calls into the modules above and formats the results as JSON with a human-readable `summary` field. No business logic lives here -- it's purely tool definitions and output formatting.

### Design decisions

- **No external dependencies beyond `mcp`**. The RTM client uses only `urllib` and `hashlib` from the standard library. The ICS parser is hand-rolled (no `icalendar` dependency) since we only need VEVENT start/end times.
- **Stdio transport**. This is the standard for local MCP servers used by Claude Desktop and similar tools. No HTTP server, no port management.
- **Environment-based configuration**. Credentials and settings are passed via env vars, which integrates naturally with the Claude Desktop `mcpServers` config and avoids config files with secrets on disk.
- **Safety on writes**. The bulk `apply` tool requires an explicit `confirm=true` parameter and its description tells the AI to preview first. Single-task writes return transaction ids for `undo`, and nothing can delete tasks or lists.

## Origin

This project started as a personal CLI tool for scheduling RTM tasks around calendar availability,
and was refactored into a reusable MCP server.

## License

[MIT](LICENSE)
