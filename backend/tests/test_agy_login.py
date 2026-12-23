"""agy PTY login regressions.

Production symptom: POST /api/agy/login/start and /code both returned
HTTP 200, yet the UI showed "failed" with no reason. Causes: the endpoints
always answer 200 (status is in the body), submit_code matched substrings
("Logged in"/"Success"/literal "EOF") instead of reading to EOF + exit
code, returned a truncated pexpect exception dump as `detail`, and the
frontend never rendered `detail`.
"""

from __future__ import annotations

import asyncio

import pytest

from app.agy_bridge import bridge


class FakeChild:
    """Minimal pexpect.spawn stand-in for submit_code."""

    def __init__(self, output: str, exitstatus: int | None, timed_out: bool = False):
        self._output = output
        self.exitstatus = exitstatus
        self._timed_out = timed_out
        self.before = ""
        self.after = None
        self.sent: list[str] = []
        self.closed = False

    def sendline(self, line: str) -> None:
        self.sent.append(line)

    def expect(self, patterns, timeout=None):
        self.before = self._output
        return 1 if self._timed_out else 0  # [EOF, TIMEOUT]

    def close(self, force=False) -> None:
        self.closed = True


def _manager_with_child(monkeypatch, child: FakeChild, status_code: int):
    manager = bridge.AgyPtyLoginManager()
    manager._sessions["user-1"] = (child, asyncio.get_event_loop().time())

    async def fake_run(user_id, args, timeout_seconds=20, **kwargs):
        assert args == ["login", "--status"]
        return status_code, "", ""

    monkeypatch.setattr(bridge, "_run_agy_subprocess", fake_run)
    return manager


@pytest.mark.asyncio
async def test_failed_exchange_reports_agy_error_and_redacts_code(monkeypatch):
    code = "4/0SECRETCODE"
    child = FakeChild(
        f"{code}\r\nError: token exchange failed: invalid_grant\r\n",
        exitstatus=1,
    )
    manager = _manager_with_child(monkeypatch, child, status_code=1)

    result = await manager.submit_code("user-1", code)

    assert result["status"] == "failed"
    assert "exit 1" in result["message"]
    assert "token exchange failed" in result["detail"]
    assert code not in result["detail"]
    assert child.closed


@pytest.mark.asyncio
async def test_success_requires_exit_zero_and_status_check(monkeypatch):
    child = FakeChild("Logged in as david@example.com.\r\n", exitstatus=0)
    manager = _manager_with_child(monkeypatch, child, status_code=0)

    result = await manager.submit_code("user-1", "4/0code")

    assert result["status"] == "connected"


@pytest.mark.asyncio
async def test_exit_zero_but_no_stored_session_is_failed(monkeypatch):
    # e.g. token exchange OK but credential save failed (keyring): agy may
    # still print something success-like; --status is the source of truth.
    child = FakeChild("logged in, but couldn't save your credentials\r\n", exitstatus=0)
    manager = _manager_with_child(monkeypatch, child, status_code=1)

    result = await manager.submit_code("user-1", "4/0code")

    assert result["status"] == "failed"
    assert "couldn't save" in result["detail"]


@pytest.mark.asyncio
async def test_timeout_with_stored_session_is_connected(monkeypatch):
    child = FakeChild("Logged in as david@example.com.\r\n", exitstatus=None, timed_out=True)
    manager = _manager_with_child(monkeypatch, child, status_code=0)

    result = await manager.submit_code("user-1", "4/0code")

    assert result["status"] == "connected"


@pytest.mark.asyncio
async def test_no_session_and_empty_code(monkeypatch):
    manager = bridge.AgyPtyLoginManager()
    assert (await manager.submit_code("nobody", "x"))["status"] == "error"

    child = FakeChild("", exitstatus=None)
    manager = _manager_with_child(monkeypatch, child, status_code=1)
    result = await manager.submit_code("user-1", "   ")
    assert result["status"] == "failed"
    assert child.sent == []


def test_clean_pty_output_strips_ansi_and_redacts():
    raw = "\x1b[31mError: boom\x1b[0m\r\n4/0SECRET\r\n"
    cleaned = bridge._clean_pty_output(raw, secret="4/0SECRET")
    assert "Error: boom" in cleaned
    assert "4/0SECRET" not in cleaned
    assert "\x1b" not in cleaned
