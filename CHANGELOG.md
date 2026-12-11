# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- Test suite, ruff linting/formatting and GitHub Actions CI.
- `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md` and issue/PR templates.
- Single-task write tools: `add_task` (Smart Add, optional URL and note), `complete_task`,
  `postpone_task`, `update_task` and `add_note`, plus `undo` for their transactions.
- `list_tasks` returns a `ref`, tags and URL for each task, and accepts an optional RTM `search`.
- Request throttling to one call per second and a reusable per-process timeline.
- MCP tool annotations (read-only, write, destructive) on all tools.

### Fixed
- Due dates without a UTC offset were converted via the machine's local timezone, so dates
  could shift by a day (e.g. on a Mac in Europe/Zurich). Bare dates are now kept as-is and
  naive datetimes are treated as UTC.
- Test suite (75 tests, no network required) covering ICS parsing, interval arithmetic,
  capacity computation, the RTM client and the planner.
- Ruff linting and formatting configuration.
- GitHub Actions CI (lint + tests on Python 3.11-3.13) with actions pinned to commit SHAs.
- `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md`, issue/PR templates and this changelog.
- Package metadata in `pyproject.toml` (readme, license, authors, keywords, classifiers, URLs)
  and a `dev` dependency group.

### Changed
- Pinned `mcp` to `>=1.27,<2` (mcp 2.x removes `mcp.server.fastmcp`) and refreshed locked
  dependencies (`mcp` 1.27.0 -> 1.30.0).
- Applied `ruff format` across the code base and removed unused imports (no behaviour change).
- README: added a Development section, fixed the clone URL, replaced the tool-listing snippet
  with the public `list_tools()` API, and reworded the Origin section.

## [0.1.0]

- Initial MCP server with `list_tasks`, `capacity`, `plan` and `apply` tools.
