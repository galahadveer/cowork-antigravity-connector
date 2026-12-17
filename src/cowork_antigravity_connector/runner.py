"""Direct execution backends for seamless Antigravity <-> Claude delegation.

Allows each AI to spawn a fresh session of the other in plain English and
return the reply directly inside the current chat — no queues or bridge steps.

Antigravity backends (called when Claude invokes `ask_antigravity`):
1. `agy` CLI headless mode (`agy -p ... --output-format json`) — uses your signed-in Antigravity account
2. `google-antigravity` Python SDK (`pip install google-antigravity` + `GEMINI_API_KEY`)

Claude backends (called when Antigravity invokes `ask_claude`):
1. `claude` CLI headless mode (`claude -p ... --output-format json`) — uses your signed-in Claude subscription
2. Anthropic Messages API fallback (`ANTHROPIC_API_KEY`)

Write access
------------
`allow_writes` is False (read-only) by default on every backend:
* Antigravity SDK: write capabilities are only enabled when `allow_writes=True`.
* Antigravity CLI (`agy`): uses `--mode=plan` (read-only) by default when
  `allow_writes=False` (override via `ANTIGRAVITY_CLI_READONLY_ARGS`), and
  `--mode=auto` when `allow_writes=True` (override via `ANTIGRAVITY_CLI_WRITE_ARGS`).
* Claude CLI (`claude`): uses `--permission-mode plan` when `allow_writes=False`
  (override via `CLAUDE_CLI_READONLY_ARGS`), and `--permission-mode acceptEdits`
  when `allow_writes=True` (override via `CLAUDE_CLI_WRITE_ARGS`).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import platform
import shlex
import shutil
import signal
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_TIMEOUT_SECONDS = 1800
MAX_DIAGNOSTICS_CHARS = 2000
DEFAULT_CLAUDE_API_MODEL = "claude-sonnet-5-5"
DEFAULT_AGY_ARGS = "--output-format json -p"
DEFAULT_AGY_READONLY_ARGS = "--mode=plan"
DEFAULT_AGY_WRITE_ARGS = "--mode=auto"
DEFAULT_CLAUDE_ARGS = "-p --output-format json"
DEFAULT_CLAUDE_READONLY_ARGS = "--permission-mode plan"
DEFAULT_CLAUDE_WRITE_ARGS = "--permission-mode acceptEdits"


@dataclass
class RunResult:
    ok: bool
    backend: str
    output: str
    session_id: str | None = None
    workspace_path: str | None = None
    diagnostics: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def _sdk_installed() -> bool:
    # find_spec on a dotted name imports the parent package first, which raises
    # ModuleNotFoundError when `google` itself is absent. Treat that as "not installed".
    try:
        return importlib.util.find_spec("google.antigravity") is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _clamp_timeout(timeout_seconds: int) -> int:
    return max(1, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS))


def _trim_diagnostics(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    if len(cleaned) <= MAX_DIAGNOSTICS_CHARS:
        return cleaned
    return "...(truncated)...\n" + cleaned[-MAX_DIAGNOSTICS_CHARS:]


def _resolve_cwd(workspace_path: str | None) -> tuple[str | None, str | None]:
    """Resolve working directory for CLI subprocesses.

    GUI apps on macOS (like Claude Desktop) launch MCP stdio servers with
    cwd='/' (the read-only root filesystem). Defaulting to $BRIDGE_DEFAULT_WORKSPACE
    or the user's home directory prevents CLIs from running in '/'.
    """
    if workspace_path:
        resolved = Path(workspace_path).expanduser().resolve()
        if not resolved.is_dir():
            return None, f"workspace_path does not exist or is not a directory: {workspace_path}"
        return str(resolved), None

    env_default = os.environ.get("BRIDGE_DEFAULT_WORKSPACE", "").strip()
    if env_default:
        resolved = Path(env_default).expanduser().resolve()
        if resolved.is_dir():
            return str(resolved), None

    return str(Path.home().resolve()), None


def _common_bin_dirs() -> list[Path]:
    """Common CLI directories missed by minimal macOS/Linux/Windows GUI app PATHs."""
    home = Path.home()
    dirs = [
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".gemini" / "bin",
        home / ".antigravity" / "bin",
        home / ".gemini" / "antigravity" / "bin",
        home / ".claude" / "local",
        home / ".npm-global" / "bin",
        home / ".volta" / "bin",
        home / ".bun" / "bin",
        home / ".cargo" / "bin",
    ]
    nvm_versions = home / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        for node_dir in sorted(nvm_versions.iterdir(), reverse=True):
            dirs.append(node_dir / "bin")
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            dirs.append(Path(appdata) / "npm")
        if localappdata:
            dirs.append(Path(localappdata) / "Programs" / "antigravity")
    return dirs


def find_binary(name_or_path: str) -> str | None:
    """Locate an executable on PATH or common user/Homebrew install directories."""
    if not name_or_path:
        return None
    direct = shutil.which(name_or_path)
    if direct:
        return direct
    candidate_path = Path(name_or_path).expanduser()
    if candidate_path.is_file() and os.access(candidate_path, os.X_OK):
        return str(candidate_path.resolve())

    if os.sep not in name_or_path and (os.altsep is None or os.altsep not in name_or_path):
        names = [name_or_path]
        if platform.system() == "Windows" and not name_or_path.lower().endswith((".exe", ".cmd")):
            names = [f"{name_or_path}.exe", f"{name_or_path}.cmd", name_or_path]
        for directory in _common_bin_dirs():
            for fname in names:
                probe = directory / fname
                if probe.is_file() and os.access(probe, os.X_OK):
                    return str(probe)
    return None


def _subprocess_env(resolved_bin: str) -> dict[str, str]:
    """Ensure child CLIs see common macOS/Linux bin dirs on PATH."""
    env = os.environ.copy()
    bin_dir = str(Path(resolved_bin).parent)
    extra = [bin_dir, *(str(d) for d in _common_bin_dirs() if d.is_dir())]
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for item in extra:
        if item not in parts:
            parts.append(item)
    env["PATH"] = os.pathsep.join(parts)
    return env


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    """Ask a timed-out CLI process to stop cleanly, then force-kill if needed."""
    try:
        if platform.system() != "Windows":
            proc.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
                return
            except asyncio.TimeoutError:
                pass
        proc.kill()
        await proc.wait()
    except ProcessLookupError:
        pass


def _parse_cli_json_output(raw_stdout: str) -> tuple[str, str | None, str | None]:
    """Extract (text, session_id, json_error) from CLI JSON output, with plain-text fallback."""
    stripped = raw_stdout.strip()
    if not stripped:
        return "", None, None

    parsed: Any = None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        # Handle CLIs that emit extra log lines before a trailing JSON object
        for line in reversed(stripped.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if parsed is None:
            return stripped, None, None

    if isinstance(parsed, dict):
        session_id = (
            parsed.get("session_id")
            or parsed.get("conversation_id")
            or parsed.get("conversationId")
        )
        sid = str(session_id) if session_id else None

        err_val = parsed.get("error")
        is_error = bool(parsed.get("is_error")) or parsed.get("status") in ("error", "failed")
        json_error: str | None = None
        if err_val:
            if isinstance(err_val, dict):
                json_error = str(err_val.get("message") or err_val)
            else:
                json_error = str(err_val)
        elif is_error:
            json_error = str(parsed.get("result") or parsed.get("response") or "CLI reported an error")

        text = (
            parsed.get("result")
            or parsed.get("response")
            or parsed.get("output")
            or parsed.get("text")
        )
        if isinstance(text, str):
            return text.strip(), sid, json_error
        return "", sid, json_error

    return stripped, None, None


# ----------------------------------------------------------------------
# Antigravity Backends
# ----------------------------------------------------------------------


def detect_backends() -> dict[str, Any]:
    """Check which Antigravity direct-execution backends are available."""
    sdk_installed = _sdk_installed()
    gemini_key_set = bool(os.environ.get("GEMINI_API_KEY"))
    cli_bin = os.environ.get("ANTIGRAVITY_CLI_CMD", "agy")
    cli_path = find_binary(cli_bin)
    readonly_args = os.environ.get("ANTIGRAVITY_CLI_READONLY_ARGS", DEFAULT_AGY_READONLY_ARGS)
    return {
        "sdk_installed": sdk_installed,
        "gemini_api_key_set": gemini_key_set,
        "sdk_ready": sdk_installed and gemini_key_set,
        "cli_command": cli_bin,
        "cli_path": cli_path,
        "cli_ready": cli_path is not None,
        "cli_readonly_supported": bool(readonly_args.strip()),
    }


async def run_via_sdk(
    prompt: str,
    *,
    workspace_path: str | None = None,
    system_instructions: str | None = None,
    allow_writes: bool = False,
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt using the `google-antigravity` Python SDK."""
    if workspace_path:
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error=(
                "workspace_path is not supported by the SDK backend. "
                "Use mode='cli' (or 'auto', which picks the CLI when a workspace is given)."
            ),
        )

    try:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig  # type: ignore
    except ImportError:
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error=(
                "google-antigravity Python SDK is not installed. "
                "Install it with: pip install google-antigravity"
            ),
        )

    if not os.environ.get("GEMINI_API_KEY"):
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error="GEMINI_API_KEY environment variable is not set for the Antigravity SDK.",
        )

    async def _execute() -> RunResult:
        kwargs: dict[str, Any] = {}
        if system_instructions:
            kwargs["system_instructions"] = system_instructions
        if allow_writes:
            kwargs["capabilities"] = CapabilitiesConfig()

        config = LocalAgentConfig(**kwargs)
        chunks: list[str] = []
        recorded_calls: list[dict[str, Any]] = []

        async with Agent(config) as agent:
            response = await agent.chat(prompt)

            async def _collect_tokens() -> None:
                async for token in response:
                    chunks.append(str(token))

            async def _collect_tools() -> None:
                tool_stream = getattr(response, "tool_calls", None)
                if tool_stream is None:
                    return
                async for call in tool_stream:
                    recorded_calls.append(
                        {
                            "name": getattr(call, "name", str(call)),
                            "args": getattr(call, "args", None),
                        }
                    )

            await asyncio.gather(_collect_tokens(), _collect_tools())

        return RunResult(
            ok=True,
            backend="sdk",
            output="".join(chunks).strip(),
            tool_calls=recorded_calls,
        )

    timeout = _clamp_timeout(timeout_seconds)
    try:
        return await asyncio.wait_for(_execute(), timeout=timeout)
    except asyncio.TimeoutError:
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error=f"Antigravity SDK execution timed out after {timeout}s.",
        )
    except Exception as exc:
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error=f"Antigravity SDK error: {exc}",
        )


async def run_via_cli(
    prompt: str,
    *,
    workspace_path: str | None = None,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt in a new (or resumed) Antigravity session via `agy` CLI."""
    cli_bin = os.environ.get("ANTIGRAVITY_CLI_CMD", "agy")
    cli_path = find_binary(cli_bin)
    if not cli_path:
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            error=(
                f"Antigravity CLI ({cli_bin!r}) was not found. "
                "Install the Antigravity CLI and sign in once with `agy`, or set ANTIGRAVITY_CLI_CMD."
            ),
        )

    cwd, cwd_err = _resolve_cwd(workspace_path)
    if cwd_err:
        return RunResult(ok=False, backend="cli", output="", error=cwd_err)

    base_args = shlex.split(os.environ.get("ANTIGRAVITY_CLI_ARGS", DEFAULT_AGY_ARGS))
    if allow_writes:
        write_raw = os.environ.get("ANTIGRAVITY_CLI_WRITE_ARGS", DEFAULT_AGY_WRITE_ARGS).strip()
        mode_args = shlex.split(write_raw) if write_raw else []
    else:
        readonly_raw = os.environ.get(
            "ANTIGRAVITY_CLI_READONLY_ARGS", DEFAULT_AGY_READONLY_ARGS
        ).strip()
        if not readonly_raw:
            return RunResult(
                ok=False,
                backend="cli",
                output="",
                workspace_path=cwd,
                error=(
                    "Refusing a read-only CLI run: ANTIGRAVITY_CLI_READONLY_ARGS is empty. "
                    "Set it (default '--mode=plan') or call again with allow_writes=true."
                ),
            )
        mode_args = shlex.split(readonly_raw)

    session_args: list[str] = []
    if continue_session_id:
        session_args = ["--conversation", continue_session_id]

    cmd = [cli_path, *mode_args, *session_args, *base_args, prompt]
    timeout = _clamp_timeout(timeout_seconds)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=_subprocess_env(cli_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            workspace_path=cwd,
            error=f"Failed to run Antigravity CLI ({cli_path}): {exc}",
        )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_proc(proc)
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            workspace_path=cwd,
            error=f"Antigravity CLI timed out after {timeout}s.",
        )

    raw_out = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    diagnostics = _trim_diagnostics(err_text)
    out_text, session_id, json_error = _parse_cli_json_output(raw_out)

    if proc.returncode != 0 or json_error:
        return RunResult(
            ok=False,
            backend="cli",
            output=out_text,
            session_id=session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            error=(
                json_error
                or diagnostics
                or out_text
                or f"Antigravity CLI ({cli_path}) exited with status {proc.returncode}"
            ),
        )

    if not out_text:
        detail = f" stderr: {diagnostics}" if diagnostics else " (no stdout or stderr produced)"
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            session_id=session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            error=(
                f"Antigravity CLI ({cli_path}) exited 0 with an empty reply.{detail} "
                "Verify `agy -p \"hello\"` works in Terminal and check that `agy` points to the "
                "Antigravity CLI (not a GUI launcher) and is signed in."
            ),
        )

    return RunResult(
        ok=True,
        backend="cli",
        output=out_text,
        session_id=session_id,
        workspace_path=cwd,
        diagnostics=diagnostics,
    )


async def run_antigravity(
    prompt: str,
    *,
    mode: str = "auto",
    workspace_path: str | None = None,
    system_instructions: str | None = None,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
    timeout_seconds: int = 180,
) -> RunResult:
    """Run Antigravity using the requested backend ('auto', 'cli', or 'sdk')."""
    if mode not in ("auto", "sdk", "cli"):
        return RunResult(
            ok=False,
            backend=mode,
            output="",
            error="mode must be one of 'auto', 'sdk', or 'cli'.",
        )

    async def _sdk() -> RunResult:
        return await run_via_sdk(
            prompt,
            workspace_path=workspace_path,
            system_instructions=system_instructions,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )

    async def _cli() -> RunResult:
        return await run_via_cli(
            prompt,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
            timeout_seconds=timeout_seconds,
        )

    if mode == "sdk":
        return await _sdk()
    if mode == "cli":
        return await _cli()

    backends = detect_backends()
    if backends["cli_ready"]:
        return await _cli()
    if backends["sdk_ready"] and not workspace_path:
        return await _sdk()

    return RunResult(
        ok=False,
        backend="auto",
        output="",
        error=(
            "Antigravity is not ready on this machine: `agy` CLI was not found"
            + (
                " and the Python SDK does not support workspace_path."
                if workspace_path
                else " and google-antigravity SDK + GEMINI_API_KEY are not configured."
            )
            + " Install the Antigravity CLI (`agy`) and sign in once, then try again."
        ),
    )


# ----------------------------------------------------------------------
# Claude Backends (Antigravity -> Claude direct chat)
# ----------------------------------------------------------------------


def detect_claude_backends() -> dict[str, Any]:
    """Check which Claude direct-execution backends are available."""
    cli_bin = os.environ.get("CLAUDE_CLI_CMD", "claude")
    cli_path = find_binary(cli_bin)
    api_key_set = bool(os.environ.get("ANTHROPIC_API_KEY"))
    return {
        "cli_command": cli_bin,
        "cli_path": cli_path,
        "cli_ready": cli_path is not None,
        "anthropic_api_key_set": api_key_set,
        "api_ready": api_key_set,
    }


async def run_claude_via_cli(
    prompt: str,
    *,
    workspace_path: str | None = None,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt in a new (or resumed) Claude session via the `claude` CLI."""
    cli_bin = os.environ.get("CLAUDE_CLI_CMD", "claude")
    cli_path = find_binary(cli_bin)
    if not cli_path:
        return RunResult(
            ok=False,
            backend="claude_cli",
            output="",
            error=(
                f"Claude CLI ({cli_bin!r}) was not found. "
                "Install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`) "
                "and run `claude` once to sign in with your Claude subscription, "
                "or set ANTHROPIC_API_KEY."
            ),
        )

    cwd, cwd_err = _resolve_cwd(workspace_path)
    if cwd_err:
        return RunResult(ok=False, backend="claude_cli", output="", error=cwd_err)

    base_args = shlex.split(os.environ.get("CLAUDE_CLI_ARGS", DEFAULT_CLAUDE_ARGS))
    if allow_writes:
        write_raw = os.environ.get("CLAUDE_CLI_WRITE_ARGS", DEFAULT_CLAUDE_WRITE_ARGS).strip()
        mode_args = shlex.split(write_raw) if write_raw else []
    else:
        readonly_raw = os.environ.get(
            "CLAUDE_CLI_READONLY_ARGS", DEFAULT_CLAUDE_READONLY_ARGS
        ).strip()
        if not readonly_raw:
            return RunResult(
                ok=False,
                backend="claude_cli",
                output="",
                workspace_path=cwd,
                error=(
                    "Refusing a read-only Claude CLI run: CLAUDE_CLI_READONLY_ARGS is empty. "
                    "Set it (default '--permission-mode plan') or call again with allow_writes=true."
                ),
            )
        mode_args = shlex.split(readonly_raw)

    session_args: list[str] = []
    if continue_session_id:
        session_args = ["--resume", continue_session_id]

    cmd = [cli_path, *mode_args, *session_args, *base_args, prompt]
    timeout = _clamp_timeout(timeout_seconds)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=_subprocess_env(cli_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:
        return RunResult(
            ok=False,
            backend="claude_cli",
            output="",
            workspace_path=cwd,
            error=f"Failed to run Claude CLI ({cli_path}): {exc}",
        )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_proc(proc)
        return RunResult(
            ok=False,
            backend="claude_cli",
            output="",
            workspace_path=cwd,
            error=f"Claude CLI timed out after {timeout}s.",
        )

    raw_out = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    diagnostics = _trim_diagnostics(err_text)
    out_text, session_id, json_error = _parse_cli_json_output(raw_out)

    if proc.returncode != 0 or json_error:
        return RunResult(
            ok=False,
            backend="claude_cli",
            output=out_text,
            session_id=session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            error=(
                json_error
                or diagnostics
                or out_text
                or f"Claude CLI ({cli_path}) exited with status {proc.returncode}"
            ),
        )

    if not out_text:
        detail = f" stderr: {diagnostics}" if diagnostics else " (no stdout or stderr produced)"
        return RunResult(
            ok=False,
            backend="claude_cli",
            output="",
            session_id=session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            error=(
                f"Claude CLI ({cli_path}) exited 0 with an empty reply.{detail} "
                "Verify `claude -p \"hello\"` works in Terminal and is signed in."
            ),
        )

    return RunResult(
        ok=True,
        backend="claude_cli",
        output=out_text,
        session_id=session_id,
        workspace_path=cwd,
        diagnostics=diagnostics,
    )


async def run_claude_via_api(
    prompt: str,
    *,
    workspace_path: str | None = None,
    system_instructions: str | None = None,
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt via the Anthropic Messages API when ANTHROPIC_API_KEY is set."""
    if workspace_path:
        return RunResult(
            ok=False,
            backend="claude_api",
            output="",
            error=(
                "workspace_path requires the `claude` CLI backend (the raw API cannot read local files). "
                "Install Claude Code CLI (`curl -fsSL https://claude.ai/install.sh | bash`)."
            ),
        )

    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        return RunResult(
            ok=False,
            backend="claude_api",
            output="",
            error="ANTHROPIC_API_KEY environment variable is not set.",
        )

    base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
    model = os.environ.get("CLAUDE_MODEL", DEFAULT_CLAUDE_API_MODEL)
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": int(os.environ.get("CLAUDE_MAX_TOKENS", "4096")),
        "messages": [{"role": "user", "content": prompt}],
    }
    if system_instructions:
        payload["system"] = system_instructions

    timeout = _clamp_timeout(timeout_seconds)

    def _call() -> dict[str, Any]:
        req = urllib.request.Request(
            f"{base_url}/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = await asyncio.wait_for(asyncio.to_thread(_call), timeout=timeout + 2)
    except asyncio.TimeoutError:
        return RunResult(
            ok=False,
            backend="claude_api",
            output="",
            error=f"Anthropic API request timed out after {timeout}s.",
        )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        return RunResult(
            ok=False,
            backend="claude_api",
            output="",
            error=f"Anthropic API HTTP {exc.code}: {body}",
        )
    except Exception as exc:
        return RunResult(
            ok=False,
            backend="claude_api",
            output="",
            error=f"Anthropic API error: {exc}",
        )

    parts = [
        block.get("text", "")
        for block in data.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return RunResult(
        ok=True,
        backend="claude_api",
        output="\n".join(p for p in parts if p).strip(),
        session_id=data.get("id"),
    )


async def run_claude(
    prompt: str,
    *,
    mode: str = "auto",
    workspace_path: str | None = None,
    system_instructions: str | None = None,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
    timeout_seconds: int = 180,
) -> RunResult:
    """Run Claude using the requested backend ('auto', 'cli', or 'api')."""
    if mode not in ("auto", "cli", "api"):
        return RunResult(
            ok=False,
            backend=mode,
            output="",
            error="mode must be one of 'auto', 'cli', or 'api'.",
        )

    if mode == "cli":
        return await run_claude_via_cli(
            prompt,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
            timeout_seconds=timeout_seconds,
        )
    if mode == "api":
        return await run_claude_via_api(
            prompt,
            workspace_path=workspace_path,
            system_instructions=system_instructions,
            timeout_seconds=timeout_seconds,
        )

    backends = detect_claude_backends()
    if backends["cli_ready"]:
        return await run_claude_via_cli(
            prompt,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
            timeout_seconds=timeout_seconds,
        )
    if backends["api_ready"] and not workspace_path:
        return await run_claude_via_api(
            prompt,
            workspace_path=workspace_path,
            system_instructions=system_instructions,
            timeout_seconds=timeout_seconds,
        )

    return RunResult(
        ok=False,
        backend="auto",
        output="",
        error=(
            "Claude is not ready on this machine: `claude` CLI was not found"
            + (
                " (and workspace_path requires the `claude` CLI)."
                if workspace_path
                else " and ANTHROPIC_API_KEY is not set."
            )
            + " Install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`) "
            "and sign in once with `claude`, then try again."
        ),
    )
