from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.observability import log_event, text_fingerprint

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https://[^\s\"'<>]+")


@dataclass
class AgyUsageSnapshot:
    available: bool
    remaining_5h_pct: Decimal = Decimal("0")
    remaining_weekly_pct: Decimal = Decimal("0")
    window_5h_reset_at: datetime | None = None
    window_weekly_reset_at: datetime | None = None
    reason: str = ""
    # All quota buckets agy reported, keyed by bucket id
    # (gemini-5h, gemini-weekly, 3p-5h, 3p-weekly, ...):
    # {"remaining_pct": "87.92", "reset_at": iso|None, "group": name}
    buckets: dict[str, dict[str, Any]] | None = None


# user_id becomes a directory name under AGY_PROFILES_ROOT, so it must be a
# single safe path component (real ids are UUIDs). Anything else — "..",
# slashes, absolute paths, NUL — is a path-traversal attempt.
_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def ensure_user_agy_home(user_id: str) -> Path:
    """Create isolated HOME=/data/agy/<user_id> and hard-enforce useG1Credits=false."""
    if not isinstance(user_id, str) or not _USER_ID_RE.fullmatch(user_id) or ".." in user_id:
        raise ValueError(f"Invalid user_id for agy home: {user_id!r}")
    settings = get_settings()
    root = settings.agy_profiles_root.resolve()
    user_home = (root / user_id).resolve()
    if user_home.parent != root:
        raise ValueError(f"Invalid user_id for agy home: {user_id!r}")
    gemini_dir = user_home / ".gemini"
    gemini_dir.mkdir(parents=True, exist_ok=True)

    settings_path = gemini_dir / "settings.json"
    existing: dict[str, Any] = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    existing["useG1Credits"] = False
    settings_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    return user_home


# The agy subprocess runs user-influenced agent workloads, so it must NOT
# inherit the backend's environment: APP_SECRET, ENCRYPTION_KEY,
# DATABASE_URL, OIDC_CLIENT_SECRET etc. would otherwise be one `env` dump
# (or prompt injection) away from leaking. Only this allowlist is copied;
# per-run values may be added exclusively under the VTA_MCP_* prefix.
_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "LANG",
        "LANGUAGE",
        "TERM",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        # Windows basics so local dev keeps working; absent in the container.
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
    }
)


def _build_isolated_env(user_home: Path, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _ENV_ALLOWLIST or key.startswith("LC_")
    }
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = str(user_home)
    env["TZ"] = "UTC"
    # Credentials must live as files inside the isolated per-user HOME
    # (no OS keyring / Secret Service in the container), and the CLI must
    # never self-update itself out from under the pinned image. The real
    # switch is AGY_CLI_FORCE_FILE_TOKEN_STORAGE (verified against the
    # agy 1.6.3 binary); without it `agy login` tries the OS keyring and
    # cannot persist the token in a headless container.
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    if extra_env:
        for key, value in extra_env.items():
            if key.startswith("VTA_MCP_"):
                env[key] = value
            else:
                logger.warning("Refusing non-VTA_MCP_* extra_env key for agy: %s", key)
    return env


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the entire process group on Unix to prevent zombie processes/PTY leaks."""
    if proc.returncode is not None:
        return
    try:
        if sys.platform != "win32" and proc.pid:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except Exception as exc:
        logger.warning("Failed killing process group for pid=%s: %s", proc.pid, exc)


async def _run_agy_subprocess(
    user_id: str,
    args: list[str],
    timeout_seconds: int = 90,
    extra_env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    operation = args[0] if args and args[0].isalpha() else "headless"
    started = time.monotonic()
    log_event(
        logger,
        "AGY_SUBPROCESS_STARTED",
        user_id=user_id,
        operation=operation,
        timeout_seconds=timeout_seconds,
        stdin=text_fingerprint(stdin_text or ""),
        mcp_env_keys=sorted(extra_env or {}),
    )
    if shutil.which("agy") is None:
        log_event(
            logger,
            "AGY_SUBPROCESS_FINISHED",
            "error",
            user_id=user_id,
            operation=operation,
            exit_code=127,
            duration_ms=round((time.monotonic() - started) * 1000),
            detail="agy binary not found in PATH",
        )
        return 127, "", "AGY_UNAVAILABLE: agy binary not found in PATH"

    user_home = ensure_user_agy_home(user_id)
    env = _build_isolated_env(user_home, extra_env)

    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True

    proc = await asyncio.create_subprocess_exec("agy", *args, **kwargs)
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(stdin_text.encode("utf-8") if stdin_text else None),
            timeout=timeout_seconds,
        )
        exit_code = proc.returncode if proc.returncode is not None else 1
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        log_event(
            logger,
            "AGY_SUBPROCESS_FINISHED",
            "ok" if exit_code == 0 else "error",
            user_id=user_id,
            operation=operation,
            pid=proc.pid,
            exit_code=exit_code,
            duration_ms=round((time.monotonic() - started) * 1000),
            stdout=text_fingerprint(stdout),
            stderr=text_fingerprint(stderr),
        )
        return exit_code, stdout, stderr
    except asyncio.TimeoutError:
        _kill_process_tree(proc)
        await proc.wait()
        log_event(
            logger,
            "AGY_SUBPROCESS_FINISHED",
            "error",
            user_id=user_id,
            operation=operation,
            pid=proc.pid,
            exit_code=124,
            timeout_seconds=timeout_seconds,
            duration_ms=round((time.monotonic() - started) * 1000),
            detail="agy subprocess timed out and was killed",
        )
        return 124, "", f"AGY_TIMEOUT after {timeout_seconds}s"

def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def parse_agy_usage(stdout: str) -> AgyUsageSnapshot:
    """Parse real `agy usage --json` output.

    The actual shape (agy >= 1.5.22) is NOT flat percentages; it is::

        {"status": "SUCCESS", "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-5h", "window": "5h",
                 "remaining_fraction": 0.92, "reset_time": "...Z"},
                {"id": "gemini-weekly", "window": "weekly",
                 "remaining_fraction": 0.74, "reset_time": "...Z"}]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-5h", ...}, {"id": "3p-weekly", ...}]}]}}}

    Free/Plus plans report only the weekly bucket. Unused pools report
    reset_time at the Unix epoch. The old parser looked for invented
    flat keys (``remaining_5h_pct`` ...), never found them, and silently
    defaulted both windows to 0% — so the reserve-floor check blocked
    agy permanently and every run fell back to OpenRouter. Unknown
    shapes now fail closed as unavailable (with the top-level keys in
    the reason) instead of pretending the quota is exhausted.
    """
    try:
        data = json.loads(stdout)
    except Exception as exc:
        return AgyUsageSnapshot(available=False, reason=f"Invalid agy usage JSON: {exc}")
    if not isinstance(data, dict):
        return AgyUsageSnapshot(available=False, reason="agy usage JSON is not an object")

    buckets: dict[str, dict[str, Any]] = {}
    groups = (
        ((data.get("command") or {}).get("data") or {}).get("groups")
        if isinstance(data.get("command"), dict)
        else None
    )
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict) or not bucket.get("id"):
                    continue
                frac = bucket.get("remaining_fraction")
                if frac is None:
                    continue
                try:
                    pct = (Decimal(str(frac)) * 100).quantize(Decimal("0.01"))
                except Exception:
                    continue
                pct = max(Decimal("0"), min(Decimal("100"), pct))
                reset = _parse_iso_utc(bucket.get("reset_time") or bucket.get("reset_at"))
                if reset is not None and reset.year <= 1970:
                    reset = None  # unused pool reports the epoch
                buckets[str(bucket["id"])] = {
                    "remaining_pct": str(pct),
                    "reset_at": reset.isoformat() if reset else None,
                    "group": str(group.get("name") or ""),
                    "window": str(bucket.get("window") or ""),
                }

    if not buckets:
        # Legacy flat shape (never shipped by agy, kept for tests/tools).
        if "remaining_5h_pct" in data or "remaining_weekly_pct" in data:
            return AgyUsageSnapshot(
                available=True,
                remaining_5h_pct=Decimal(str(data.get("remaining_5h_pct", 0))),
                remaining_weekly_pct=Decimal(str(data.get("remaining_weekly_pct", 0))),
                window_5h_reset_at=_parse_iso_utc(data.get("reset_5h_at")),
                window_weekly_reset_at=_parse_iso_utc(data.get("reset_weekly_at")),
            )
        return AgyUsageSnapshot(
            available=False,
            reason=f"Unrecognized agy usage format (keys: {sorted(data)[:8]})",
        )

    def pick(*ids: str) -> dict[str, Any] | None:
        for i in ids:
            if i in buckets:
                return buckets[i]
        return None

    # Headless runs use agy's default (Gemini) model, so the Gemini pool
    # is the one that gates the arena. Fall back to the tightest bucket
    # of each window if a future agy renames the pools.
    five = pick("gemini-5h") or min(
        (b for b in buckets.values() if b["window"] == "5h"),
        key=lambda b: Decimal(b["remaining_pct"]), default=None,
    )
    weekly = pick("gemini-weekly") or min(
        (b for b in buckets.values() if b["window"] == "weekly"),
        key=lambda b: Decimal(b["remaining_pct"]), default=None,
    )
    if weekly is None:
        return AgyUsageSnapshot(
            available=False, reason=f"agy usage has no weekly bucket ({sorted(buckets)})",
            buckets=buckets,
        )
    # Weekly-only plans (Free/Plus) have no 5h bucket: the weekly limit
    # is the only gate, so mirror it instead of reporting 0%.
    if five is None:
        five = weekly
    return AgyUsageSnapshot(
        available=True,
        remaining_5h_pct=Decimal(five["remaining_pct"]),
        remaining_weekly_pct=Decimal(weekly["remaining_pct"]),
        window_5h_reset_at=_parse_iso_utc(five["reset_at"]),
        window_weekly_reset_at=_parse_iso_utc(weekly["reset_at"]),
        buckets=buckets,
    )


_USAGE_CACHE: dict[str, tuple[float, AgyUsageSnapshot]] = {}
_USAGE_CACHE_TTL_SECONDS = 60.0


async def get_agy_usage(user_id: str, *, force: bool = False) -> AgyUsageSnapshot:
    """Query `agy usage --json` in the user's isolated HOME (60s cache).

    The subprocess takes ~3s; the quotas endpoint and every agent cycle
    used to pay that on each load. Post-call accounting passes
    ``force=True`` so quota deltas stay real.
    """
    now = time.monotonic()
    cached = _USAGE_CACHE.get(user_id)
    if not force and cached and now - cached[0] < _USAGE_CACHE_TTL_SECONDS:
        return cached[1]
    code, stdout, stderr = await _run_agy_subprocess(user_id, ["usage", "--json"], timeout_seconds=20)
    if code != 0:
        snap = AgyUsageSnapshot(available=False, reason=stderr.strip() or f"exit={code}")
    else:
        snap = parse_agy_usage(stdout)
        if not snap.available:
            log_event(
                logger, "AGY_USAGE_PARSE_FAILED", "error",
                user_id=user_id, detail=snap.reason,
                stdout=text_fingerprint(stdout),
            )
    _USAGE_CACHE[user_id] = (now, snap)
    return snap


def unwrap_agy_envelope(stdout: str) -> tuple[bool, str]:
    """Extract the model payload from `agy --output-format json` stdout.

    agy does NOT print the decision itself; it prints one envelope::

        {"conversation_id": ..., "status": "SUCCESS",
         "response": "<decision JSON as string>",
         "structured_output": {<decision object>},   # with --json-schema
         "usage": {..., "total_tokens": 23085}}

    Returning the envelope verbatim made the Grounding Gate validate the
    envelope as an AgentDecisionSchema and fail with "action: Field
    required" on every agy run (David's 2026-12-23 log) — the decision
    was inside, never looked at. Prefer structured_output, fall back to
    the response string. Non-envelope stdout passes through unchanged.
    """
    text = (stdout or "").strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return True, text
    if not isinstance(data, dict):
        return True, text
    is_envelope = "conversation_id" in data and (
        "structured_output" in data or "response" in data or "usage" in data
    )
    if not is_envelope:
        return True, text
    status = str(data.get("status") or "").upper()
    if status in ("ERROR", "FAILED", "FAILURE") or data.get("error"):
        return False, str(data.get("error") or f"agy status {status}")
    structured = data.get("structured_output")
    if isinstance(structured, dict) and structured:
        return True, json.dumps(structured, ensure_ascii=False)
    if isinstance(structured, str) and structured.strip():
        return True, structured.strip()
    response = data.get("response")
    if isinstance(response, str) and response.strip():
        return True, response.strip()
    if isinstance(response, dict) and response:
        return True, json.dumps(response, ensure_ascii=False)
    return False, "agy envelope had no structured_output/response payload"


async def run_agy_headless(
    user_id: str,
    prompt: str,
    mcp_token: str,
    json_schema: dict[str, Any] | None = None,
    timeout_seconds: int = 120,
    usage_sink: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """Run headless agy with per-run MCP token passed strictly via subprocess env."""
    settings = get_settings()
    args = ["--output-format", "json"]
    if json_schema is not None:
        args.extend(["--json-schema", json.dumps(json_schema)])

    extra_env = {
        "VTA_MCP_URL": settings.internal_mcp_url,
        "VTA_MCP_TOKEN": mcp_token,
    }
    code, stdout, stderr = await _run_agy_subprocess(
        user_id=user_id,
        args=args,
        timeout_seconds=timeout_seconds,
        extra_env=extra_env,
        stdin_text=prompt,
    )
    if code != 0:
        if usage_sink is not None:
            # The call happened and burned quota even though it failed;
            # record it (tokens unknown, price quota-included) so the
            # telemetry never shows 0 calls for real runs (patch 8).
            from app.agent_economics import parse_provider_usage

            usage_sink.append(parse_provider_usage("agy", "agy-default", {}))
        return False, "", stderr.strip() or f"agy exited with {code}"
    if usage_sink is not None:
        # Envelope usage (tokens) for the run-cost report; agy price is
        # quota-included/unknown, never invented as zero (patch 6).
        try:
            _data = json.loads(stdout)
        except (json.JSONDecodeError, ValueError):
            _data = {}
        from app.agent_economics import parse_provider_usage

        usage_sink.append(
            parse_provider_usage("agy", "agy-default", _data if isinstance(_data, dict) else {})
        )
    ok, payload = unwrap_agy_envelope(stdout)
    if not ok:
        log_event(logger, "AGY_ENVELOPE_ERROR", "error", user_id=user_id, detail=payload)
        return False, payload, "agy-default"
    return True, payload, "agy-default"


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_LOGIN_SESSION_TTL_SECONDS = 600


def _clean_pty_output(raw: str, secret: str | None = None) -> str:
    """Make raw PTY output safe/readable for the UI and logs.

    Strips ANSI escapes and CRs and redacts the pasted authorization code
    (the PTY echoes it back). The previous implementation returned
    ``str(pexpect_exception)`` truncated to 500 chars, which buried the
    actual agy error (and could echo the code) in a pexpect dump that the
    frontend did not even render.
    """
    text = _ANSI_RE.sub("", raw or "").replace("\r", "")
    if secret:
        text = text.replace(secret.strip(), "<code>")
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned = "\n".join(line for line in lines if line.strip())
    return cleaned[-800:]


class AgyPtyLoginManager:
    """Manages interactive `agy login --no-browser` PTY sessions per user for web modal auth.

    The HTTP endpoints always answer 200; success/failure is in the body's
    ``status`` field. A login counts as connected only when the agy process
    exits 0 AND `agy login --status` confirms a stored session — matching
    substrings like "Logged in"/"Success" in PTY output (the old approach)
    misreports both ways: agy prints e.g. "Logged in as <email>." on success
    but on failure prints "Error: ..." and exits 1, which pexpect surfaces
    as an EOF exception, not as matched text.
    """

    def __init__(self) -> None:
        # user_id -> (pexpect child, monotonic start time)
        self._sessions: dict[str, tuple[Any, float]] = {}

    async def start_login(self, user_id: str) -> dict[str, Any]:
        if shutil.which("agy") is None:
            return {
                "status": "unavailable",
                "oauth_url": None,
                "message": "agy CLI není v tomto kontejneru nainstalováno. Můžeš arénu provozovat čistě přes OpenRouter Free.",
            }

        self.close_session(user_id)
        user_home = ensure_user_agy_home(user_id)
        env = _build_isolated_env(user_home)

        if sys.platform == "win32":
            return {
                "status": "unsupported_os",
                "oauth_url": None,
                "message": "Interaktivní PTY login běží v Linux Docker kontejneru na VPS.",
            }

        import pexpect  # type: ignore

        def _spawn() -> tuple[Any, str, bool]:
            child = pexpect.spawn(
                "agy",
                ["login", "--no-browser"],
                env=env,
                encoding="utf-8",
                timeout=20,
                dimensions=(40, 200),
            )
            output = ""
            exited = False
            # Read until the code prompt (URL is printed before it), EOF
            # (agy died, e.g. keyring/config error) or timeout.
            for _ in range(4):
                try:
                    idx = child.expect(
                        [r"Paste the authorization code", pexpect.EOF, pexpect.TIMEOUT],
                        timeout=15,
                    )
                except Exception:
                    exited = True
                    break
                output += (child.before or "") + (
                    child.after if isinstance(child.after, str) else ""
                )
                if idx == 0:
                    break
                if idx == 1:
                    exited = True
                    break
                if _URL_RE.search(output):
                    break
            return child, output, exited

        child, output, exited = await asyncio.to_thread(_spawn)
        match = _URL_RE.search(output)
        if exited or not match:
            detail = _clean_pty_output(output)
            try:
                child.close(force=True)
            except Exception:
                pass
            logger.warning("agy login start failed for user %s: %s", user_id, detail)
            return {
                "status": "failed",
                "oauth_url": None,
                "message": "agy login se nepodařilo spustit.",
                "detail": detail,
            }
        self._sessions[user_id] = (child, asyncio.get_running_loop().time())
        return {
            "status": "awaiting_code",
            "oauth_url": match.group(0),
            "raw_output": _clean_pty_output(output),
        }

    async def submit_code(self, user_id: str, code: str) -> dict[str, Any]:
        entry = self._sessions.pop(user_id, None)
        if entry is None:
            return {"status": "error", "message": "Žádná aktivní přihlašovací session pro agy."}
        child, started_at = entry
        code = (code or "").strip()
        if not code:
            self.close_session(user_id)
            try:
                child.close(force=True)
            except Exception:
                pass
            return {"status": "failed", "message": "Prázdný autorizační kód.", "detail": ""}
        if asyncio.get_running_loop().time() - started_at > _LOGIN_SESSION_TTL_SECONDS:
            try:
                child.close(force=True)
            except Exception:
                pass
            return {
                "status": "failed",
                "message": "Přihlašovací session vypršela, spusť login znovu.",
                "detail": "",
            }

        import pexpect  # type: ignore

        def _send() -> tuple[str, int | None, bool]:
            """Send the code, read to EOF; return (output, exitstatus, timed_out)."""
            output = ""
            timed_out = False
            try:
                child.sendline(code)
                idx = child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=60)
                output = child.before or ""
                timed_out = idx == 1
            except Exception as exc:  # pexpect EOF/TIMEOUT as exceptions, spawn errors
                output = (child.before or "") if getattr(child, "before", None) else str(exc)
            finally:
                try:
                    child.close(force=True)
                except Exception:
                    pass
            return output, getattr(child, "exitstatus", None), timed_out

        output, exitstatus, timed_out = await asyncio.to_thread(_send)
        detail = _clean_pty_output(output, secret=code)

        # Definitive check: does agy itself see a stored session now?
        status_code, _status_out, _status_err = await _run_agy_subprocess(
            user_id, ["login", "--status"], timeout_seconds=20
        )
        if status_code == 0 and (exitstatus == 0 or timed_out):
            return {"status": "connected", "message": "agy je připojené.", "detail": detail}

        if timed_out:
            message = "agy login neodpověděl včas (token exchange timeout)."
        elif exitstatus not in (0, None):
            message = f"agy login selhal (exit {exitstatus})."
        else:
            message = "agy login nedokončil uložení přihlášení."
        logger.warning(
            "agy login failed for user %s exit=%s status_check=%s: %s",
            user_id,
            exitstatus,
            status_code,
            detail,
        )
        return {"status": "failed", "message": message, "detail": detail}

    def close_session(self, user_id: str) -> None:
        entry = self._sessions.pop(user_id, None)
        if entry is not None:
            child = entry[0] if isinstance(entry, tuple) else entry
            try:
                child.close(force=True)
            except Exception:
                pass


agy_login_manager = AgyPtyLoginManager()
