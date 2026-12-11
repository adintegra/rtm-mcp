"""Shared test fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin configuration so tests don't depend on the developer's environment."""
    for var in (
        "RTM_API_KEY",
        "RTM_SHARED_SECRET",
        "RTM_AUTH_TOKEN",
        "RTM_TOKEN_FILE",
        "RTM_CALENDAR_ICS_URL",
        "RTM_MEETING_BUFFER_MIN",
        "RTM_FOCUS_BLOCK_MIN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RTM_TZ", "UTC")
    monkeypatch.setenv("RTM_WORK_WINDOWS", "09:00-12:00,13:00-17:00")


@pytest.fixture(autouse=True)
def _reset_rtm_client_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable request throttling and clear the cached timeline between tests."""
    from rtm_mcp import rtm_client

    monkeypatch.setattr(rtm_client, "MIN_REQUEST_INTERVAL_S", 0.0)
    monkeypatch.setattr(rtm_client, "_last_request_at", 0.0)
    monkeypatch.setattr(rtm_client, "_session_timeline", None)
