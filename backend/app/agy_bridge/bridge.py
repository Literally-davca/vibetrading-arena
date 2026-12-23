from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.config import get_settings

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
    # (no OS keyring in the container), and the CLI must never self-update
    # itself out from under the pinned image.
    env["GEMINI_FORCE_FILE_STORAGE"] = "true"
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
    if shutil.which("agy") is None:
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
        return (
            proc.returncode if proc.returncode is not None else 1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )
    except asyncio.TimeoutError:
        _kill_process_tree(proc)
        await proc.wait()
        return 124, "", f"AGY_TIMEOUT after {timeout_seconds}s"


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def get_agy_usage(user_id: str) -> AgyUsageSnapshot:
    """Query `agy usage --json` in the user's isolated HOME."""
    code, stdout, stderr = await _run_agy_subprocess(user_id, ["usage", "--json"], timeout_seconds=20)
    if code != 0:
        return AgyUsageSnapshot(available=False, reason=stderr.strip() or f"exit={code}")

    try:
        data = json.loads(stdout)
        rem_5h = Decimal(str(data.get("remaining_5h_pct", data.get("window_5h", {}).get("remaining_pct", 0))))
        rem_wk = Decimal(str(data.get("remaining_weekly_pct", data.get("weekly", {}).get("remaining_pct", 0))))
        reset_5h = _parse_iso_utc(data.get("reset_5h_at") or data.get("window_5h", {}).get("reset_at"))
        reset_wk = _parse_iso_utc(data.get("reset_weekly_at") or data.get("weekly", {}).get("reset_at"))
        return AgyUsageSnapshot(
            available=True,
            remaining_5h_pct=rem_5h,
            remaining_weekly_pct=rem_wk,
            window_5h_reset_at=reset_5h,
            window_weekly_reset_at=reset_wk,
        )
    except Exception as exc:
        return AgyUsageSnapshot(available=False, reason=f"Invalid agy usage JSON: {exc}")


async def run_agy_headless(
    user_id: str,
    prompt: str,
    mcp_token: str,
    json_schema: dict[str, Any] | None = None,
    timeout_seconds: int = 120,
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
        return False, "", stderr.strip() or f"agy exited with {code}"
    return True, stdout.strip(), "agy-default"


class AgyPtyLoginManager:
    """Manages interactive `agy login --no-browser` PTY sessions per user for web modal auth."""

    def __init__(self) -> None:
        self._sessions: dict[str, Any] = {}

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

        def _spawn() -> tuple[Any, str]:
            child = pexpect.spawn(
                "agy",
                ["login", "--no-browser"],
                env=env,
                encoding="utf-8",
                timeout=20,
            )
            output = ""
            try:
                child.expect(_URL_RE, timeout=15)
                output = (child.before or "") + (child.after or "")
            except Exception:
                output = child.before or ""
            return child, output

        child, output = await asyncio.to_thread(_spawn)
        self._sessions[user_id] = child
        match = _URL_RE.search(output)
        return {
            "status": "awaiting_code" if match else "started",
            "oauth_url": match.group(0) if match else None,
            "raw_output": output[-500:],
        }

    async def submit_code(self, user_id: str, code: str) -> dict[str, Any]:
        child = self._sessions.get(user_id)
        if child is None:
            return {"status": "error", "message": "Žádná aktivní přihlašovací session pro agy."}

        def _send() -> tuple[bool, str]:
            try:
                child.sendline(code.strip())
                child.expect([r"Logged in", r"Success", r"EOF"], timeout=25)
                out = (child.before or "") + (str(child.after) if child.after else "")
                return True, out
            except Exception as exc:
                return False, str(exc)
            finally:
                try:
                    child.close(force=True)
                except Exception:
                    pass

        ok, out = await asyncio.to_thread(_send)
        self._sessions.pop(user_id, None)
        return {"status": "connected" if ok else "failed", "detail": out[-500:]}

    def close_session(self, user_id: str) -> None:
        child = self._sessions.pop(user_id, None)
        if child is not None:
            try:
                child.close(force=True)
            except Exception:
                pass


agy_login_manager = AgyPtyLoginManager()
