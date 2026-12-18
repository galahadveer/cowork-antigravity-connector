"""Direct execution backends and detached background job runner for Antigravity <-> Claude.

Allows each AI to spawn a fresh session of the other in plain English and
return the reply directly inside the current chat — while keeping long-running
tool jobs alive in the background so Claude Desktop's MCP tool-call timeout
never kills them.

Antigravity backends (called when Claude invokes `ask_antigravity`):
1. `agy` CLI headless mode (`agy --output-format stream-json -p ...`)
2. `google-antigravity` Python SDK (`pip install google-antigravity` + `GEMINI_API_KEY`)

Claude backends (called when Antigravity invokes `ask_claude`):
1. `claude` CLI headless mode (`claude -p --output-format json ...`)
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
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cowork_antigravity_connector.store import BridgeStore, utc_now_iso

MAX_TIMEOUT_SECONDS = 1800
MAX_WAIT_SECONDS = 55  # Stay safely below Claude Desktop's MCP tool call timeout (~60s)
MAX_DIAGNOSTICS_CHARS = 2500
DEFAULT_CLAUDE_API_MODEL = "claude-sonnet-5-5"
DEFAULT_AGY_ARGS = "--output-format stream-json -p"
DEFAULT_AGY_READONLY_ARGS = "--mode=plan"
DEFAULT_AGY_WRITE_ARGS = "--mode=auto"
DEFAULT_CLAUDE_ARGS = "-p --output-format json"
DEFAULT_CLAUDE_READONLY_ARGS = "--permission-mode plan"
DEFAULT_CLAUDE_WRITE_ARGS = "--permission-mode acceptEdits"

_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}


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


@dataclass
class ParsedCliOutput:
    text: str
    session_id: str | None = None
    error: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    is_stream: bool = False


def _sdk_installed() -> bool:
    try:
        return importlib.util.find_spec("google.antigravity") is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _clamp_timeout(timeout_seconds: int) -> int:
    return max(1, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS))


def clamp_wait_seconds(wait_seconds: int) -> int:
    return max(0, min(int(wait_seconds), MAX_WAIT_SECONDS))


def trim_diagnostics(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    if len(cleaned) <= MAX_DIAGNOSTICS_CHARS:
        return cleaned
    return "...(truncated)...\n" + cleaned[-MAX_DIAGNOSTICS_CHARS:]


def resolve_cwd(workspace_path: str | None, *, allow_writes: bool = False) -> tuple[str | None, str | None]:
    """Resolve working directory for CLI subprocesses.

    GUI apps on macOS (like Claude Desktop) launch MCP stdio servers with
    cwd='/' (the read-only root filesystem). When `workspace_path` is omitted:
    - If `BRIDGE_DEFAULT_WORKSPACE` is set, use it.
    - If `allow_writes=True`, use (and create) `~/AntigravityWorkspace` so new
      files land in a predictable folder instead of `/` or scattering across `~`.
    - Otherwise default to the user's home directory (`~`).
    """
    if workspace_path:
        resolved = Path(workspace_path).expanduser().resolve()
        if not resolved.is_dir():
            return None, f"workspace_path does not exist or is not a directory: {workspace_path}"
        return str(resolved), None

    env_default = os.environ.get("BRIDGE_DEFAULT_WORKSPACE", "").strip()
    if env_default:
        resolved = Path(env_default).expanduser().resolve()
        if allow_writes:
            resolved.mkdir(parents=True, exist_ok=True)
        if resolved.is_dir():
            return str(resolved), None

    if allow_writes:
        default_ws = (Path.home() / "AntigravityWorkspace").resolve()
        default_ws.mkdir(parents=True, exist_ok=True)
        return str(default_ws), None

    return str(Path.home().resolve()), None


def snapshot_workspace(workspace_path: str | None, *, max_depth: int = 2, max_entries: int = 600) -> dict[str, float]:
    """Take a lightweight {rel_path: mtime} snapshot up to max_depth in workspace_path."""
    if not workspace_path:
        return {}
    root = Path(workspace_path)
    if not root.is_dir():
        return {}

    snap: dict[str, float] = {}

    def _walk(current: Path, depth: int) -> None:
        if len(snap) >= max_entries:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if len(snap) >= max_entries:
                return
            name = entry.name
            if name in _SKIP_DIRS or (depth == 0 and name.startswith(".")):
                continue
            try:
                stat = entry.stat()
                rel = str(entry.relative_to(root))
                snap[rel] = stat.st_mtime
                if entry.is_dir() and depth < max_depth:
                    _walk(entry, depth + 1)
            except OSError:
                continue

    _walk(root, 0)
    return snap


def diff_workspace_snapshots(
    workspace_path: str | None,
    before: dict[str, float],
    after: dict[str, float],
) -> list[str]:
    """Return paths created or modified between two workspace snapshots."""
    if not workspace_path:
        return []
    root = Path(workspace_path)
    changed: list[str] = []
    for rel, mtime in after.items():
        if rel not in before or mtime > before[rel] + 1e-6:
            changed.append(str(root / rel))
    return changed[:100]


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


def subprocess_env(resolved_bin: str) -> dict[str, str]:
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


def _extract_error(obj: dict[str, Any]) -> str | None:
    err_val = obj.get("error")
    status = str(obj.get("status") or "").lower()
    is_error = bool(obj.get("is_error")) or status in (
        "error",
        "failed",
        "canceled",
        "cancelled",
        "interrupted",
        "invalid",
    )
    if err_val:
        if isinstance(err_val, dict):
            return str(err_val.get("message") or err_val)
        return str(err_val)
    if is_error:
        for key in ("result", "response", "message"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return f"CLI reported status {status!r}" if status else "CLI reported an error"
    return None


def _extract_session_id(obj: dict[str, Any]) -> str | None:
    sid = (
        obj.get("conversation_id")
        or obj.get("conversationId")
        or obj.get("session_id")
        or obj.get("sessionId")
    )
    return str(sid) if sid else None


def _first_str(obj: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        val = obj.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def parse_cli_output(raw_stdout: str) -> ParsedCliOutput:
    """Parse stdout from `agy` or `claude` in `stream-json`, `json`, or plain `text` mode.

    Handles both the official nested `agy --output-format stream-json` schema:
      - `{"event": "init", "init": {"conversation_id": "..."}}`
      - `{"event": "step_update", "step_update": {"step_type": ..., "state": ..., "text_delta": ..., "tool_name": ..., "tool_info": ...}}`
      - `{"event": "result", "result": {"conversation_id": "...", "status": "SUCCESS", "response": "..."}}`
    as well as flat NDJSON, single JSON envelopes (`agy/claude --output-format json`),
    and plain text output.
    """
    stripped = raw_stdout.strip()
    if not stripped:
        return ParsedCliOutput(text="")

    # 1. Try single JSON object first (e.g. `--output-format json`)
    try:
        single = json.loads(stripped)
    except json.JSONDecodeError:
        single = None

    non_json_lines: list[str] = []
    if isinstance(single, dict):
        if single.get("event") in ("init", "step_update", "result") or single.get("type") in (
            "system",
            "assistant",
            "result",
        ):
            objects = [single]
        else:
            sid = _extract_session_id(single)
            err = _extract_error(single)
            text = _first_str(single, "result", "response", "output", "text") or ""
            return ParsedCliOutput(text=text, session_id=sid, error=err)
    else:
        # 2. Try NDJSON (`stream-json`) line by line
        objects = []
        for line in stripped.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed_line = json.loads(s)
                    if isinstance(parsed_line, dict):
                        objects.append(parsed_line)
                        continue
                except json.JSONDecodeError:
                    pass
            non_json_lines.append(line)

        if not objects:
            return ParsedCliOutput(text=stripped)

    session_id: str | None = None
    final_text: str | None = None
    final_error: str | None = None
    delta_chunks: list[str] = []
    done_responses: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    seen_tools: set[str] = set()

    for obj in objects:
        event = str(obj.get("event") or obj.get("type") or "").lower()
        # Unwrap nested payload under the event key (agy stream-json nests init/step_update/result)
        nested = obj.get(event)
        payload: dict[str, Any] = nested if isinstance(nested, dict) else obj

        sid = _extract_session_id(payload) or _extract_session_id(obj)
        if sid and not session_id:
            session_id = sid

        if event in ("init", "system"):
            continue

        # Terminal `result` event (agy nested `result` dict or flat claude `result` string)
        if event == "result" or ("response" in payload and event != "step_update"):
            err = _extract_error(payload) or _extract_error(obj)
            if not err:
                term_status = str(payload.get("status") or obj.get("status") or "").lower()
                if term_status in ("waiting", "running"):
                    err = f"Antigravity ended in non-terminal status {term_status!r} (likely waiting on input or approval)"
            if err:
                final_error = err
            resp_text = _first_str(payload, "response", "result", "output", "text") or _first_str(
                obj, "response", "result", "output", "text"
            )
            if resp_text:
                final_text = resp_text
            continue

        # `step_update` event (nested under obj["step_update"] in agy stream-json, or flat)
        if (
            event == "step_update"
            or isinstance(obj.get("step_update"), dict)
            or "tool_info" in payload
            or "tool_name" in payload
            or "text_delta" in payload
            or "step" in payload
        ):
            step_obj = (
                obj["step_update"]
                if isinstance(obj.get("step_update"), dict)
                else (payload["step"] if isinstance(payload.get("step"), dict) else payload)
            )
            step_sid = _extract_session_id(step_obj)
            if step_sid and not session_id:
                session_id = step_sid

            # Collect tool calls & any tool errors
            tool_info = step_obj.get("tool_info")
            t_name = (
                (tool_info.get("name") if isinstance(tool_info, dict) else None)
                or step_obj.get("tool_name")
            )
            if t_name:
                t_state = str(step_obj.get("state") or step_obj.get("status") or "").lower()
                t_err = tool_info.get("error") if isinstance(tool_info, dict) else None
                step_idx = step_obj.get("step_index", step_obj.get("id", len(tool_calls)))
                tool_key = f"{step_idx}:{t_name}:{t_state}"
                if tool_key not in seen_tools:
                    seen_tools.add(tool_key)
                    entry: dict[str, Any] = {"name": str(t_name)}
                    if t_state:
                        entry["state"] = t_state
                    if t_err:
                        entry["error"] = (
                            t_err.get("message") if isinstance(t_err, dict) else str(t_err)
                        )
                    tool_calls.append(entry)

            # Collect incremental text_delta chunks (preserve exact whitespace/newlines!)
            delta = step_obj.get("text_delta")
            if isinstance(delta, str) and delta:
                delta_chunks.append(delta)

            # Collect full text on DONE agent_response steps if provided
            step_type = str(step_obj.get("step_type") or step_obj.get("type") or "").lower()
            step_state = str(step_obj.get("state") or step_obj.get("status") or "").upper()
            agent_resp_obj = step_obj.get("agent_response")
            if isinstance(agent_resp_obj, dict):
                resp = _first_str(agent_resp_obj, "response", "text", "content")
                if resp and step_state in ("DONE", "COMPLETED", ""):
                    done_responses.append(resp)
            elif "agent_response" in step_type or "response" in step_type:
                resp = _first_str(step_obj, "response", "text", "content")
                if resp and step_state in ("DONE", "COMPLETED", ""):
                    done_responses.append(resp)

            err = _extract_error(step_obj)
            if err and not final_error:
                final_error = err
            continue

        # claude stream-json: `assistant` events with message.content blocks
        if event == "assistant" and isinstance(obj.get("message"), dict):
            content = obj["message"].get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        done_responses.append(block["text"].strip())
                    elif block.get("type") == "tool_use":
                        tool_calls.append({"name": str(block.get("name") or "tool")})
            continue

        # Generic JSON error line
        err = _extract_error(payload) or _extract_error(obj)
        if err and not final_error:
            final_error = err

    text = final_text or ""
    if not text and done_responses:
        text = "\n\n".join(dict.fromkeys(r for r in done_responses if r)).strip()
    if not text and delta_chunks:
        text = "".join(delta_chunks).strip()
    if not text and non_json_lines:
        text = "\n".join(non_json_lines).strip()

    return ParsedCliOutput(
        text=text,
        session_id=session_id,
        error=final_error,
        tool_calls=tool_calls,
        is_stream=True,
    )


def _build_antigravity_cli_cmd(
    prompt: str,
    *,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
) -> tuple[list[str] | None, str | None, str | None]:
    """Build the `agy` CLI argv list. Returns (cmd, cli_path, error)."""
    cli_bin = os.environ.get("ANTIGRAVITY_CLI_CMD", "agy")
    cli_path = find_binary(cli_bin)
    if not cli_path:
        return (
            None,
            None,
            (
                f"Antigravity CLI ({cli_bin!r}) was not found. "
                "Install the Antigravity CLI and sign in once with `agy`, or set ANTIGRAVITY_CLI_CMD."
            ),
        )

    base_args = shlex.split(os.environ.get("ANTIGRAVITY_CLI_ARGS", DEFAULT_AGY_ARGS))
    if allow_writes:
        write_raw = os.environ.get("ANTIGRAVITY_CLI_WRITE_ARGS", DEFAULT_AGY_WRITE_ARGS).strip()
        mode_args = shlex.split(write_raw) if write_raw else []
    else:
        readonly_raw = os.environ.get(
            "ANTIGRAVITY_CLI_READONLY_ARGS", DEFAULT_AGY_READONLY_ARGS
        ).strip()
        if not readonly_raw:
            return (
                None,
                cli_path,
                (
                    "Refusing a read-only CLI run: ANTIGRAVITY_CLI_READONLY_ARGS is empty. "
                    "Set it (default '--mode=plan') or call again with allow_writes=true."
                ),
            )
        mode_args = shlex.split(readonly_raw)

    session_args = ["--conversation", continue_session_id] if continue_session_id else []
    cmd = [cli_path, *mode_args, *session_args, *base_args, prompt]
    return cmd, cli_path, None


def _build_claude_cli_cmd(
    prompt: str,
    *,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
) -> tuple[list[str] | None, str | None, str | None]:
    """Build the `claude` CLI argv list. Returns (cmd, cli_path, error)."""
    cli_bin = os.environ.get("CLAUDE_CLI_CMD", "claude")
    cli_path = find_binary(cli_bin)
    if not cli_path:
        return (
            None,
            None,
            (
                f"Claude CLI ({cli_bin!r}) was not found. "
                "Install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`) "
                "and run `claude` once to sign in with your Claude subscription, "
                "or set ANTHROPIC_API_KEY."
            ),
        )

    base_args = shlex.split(os.environ.get("CLAUDE_CLI_ARGS", DEFAULT_CLAUDE_ARGS))
    if allow_writes:
        write_raw = os.environ.get("CLAUDE_CLI_WRITE_ARGS", DEFAULT_CLAUDE_WRITE_ARGS).strip()
        mode_args = shlex.split(write_raw) if write_raw else []
    else:
        readonly_raw = os.environ.get(
            "CLAUDE_CLI_READONLY_ARGS", DEFAULT_CLAUDE_READONLY_ARGS
        ).strip()
        if not readonly_raw:
            return (
                None,
                cli_path,
                (
                    "Refusing a read-only Claude CLI run: CLAUDE_CLI_READONLY_ARGS is empty. "
                    "Set it (default '--permission-mode plan') or call again with allow_writes=true."
                ),
            )
        mode_args = shlex.split(readonly_raw)

    session_args = ["--resume", continue_session_id] if continue_session_id else []
    cmd = [cli_path, *mode_args, *session_args, *base_args, prompt]
    return cmd, cli_path, None


# ----------------------------------------------------------------------
# Detached Background Job Lifecycle (Immune to Claude Desktop Tool Timeouts)
# ----------------------------------------------------------------------


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_text_safe(path_str: str | None) -> str:
    if not path_str:
        return ""
    try:
        return Path(path_str).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _elapsed_seconds(started_at: str) -> float:
    try:
        start_dt = datetime.fromisoformat(started_at)
        return round(max(0.0, (datetime.now(timezone.utc) - start_dt).total_seconds()), 1)
    except Exception:
        return 0.0


def format_run_response(run: dict[str, Any], *, target_label: str) -> dict[str, Any]:
    """Convert a SQLite `runs` record into a clean MCP tool response."""
    status = run["status"]
    check_tool = "check_antigravity_job" if run["target"] == "antigravity" else "check_claude_job"

    if status == "running":
        live_out = parse_cli_output(_read_text_safe(run.get("stdout_path")))
        live_err = trim_diagnostics(_read_text_safe(run.get("stderr_path")))
        elapsed = _elapsed_seconds(run["started_at"])
        progress: dict[str, Any] = {
            "elapsed_seconds": elapsed,
            "tool_calls_count": len(live_out.tool_calls),
            "recent_tool_calls": live_out.tool_calls[-8:],
        }
        if live_out.text:
            progress["partial_reply"] = live_out.text[-1200:]
        if live_err:
            progress["recent_stderr"] = live_err[-1000:]
        return {
            "ok": True,
            "status": "running",
            "job_id": run["id"],
            "session_id": live_out.session_id or run.get("session_id"),
            "workspace_path": run.get("workspace_path"),
            "backend": run["backend"],
            "progress": progress,
            "log_paths": {
                "stdout": run.get("stdout_path"),
                "stderr": run.get("stderr_path"),
            },
            "next_step": (
                f"{target_label} is still working in the background. "
                f"Call {check_tool}(job_id='{run['id']}', wait_seconds=45) to keep waiting "
                "for the final result without timing out."
            ),
        }

    duration_s = (
        round(run["duration_ms"] / 1000.0, 2)
        if isinstance(run.get("duration_ms"), (int, float))
        else _elapsed_seconds(run["started_at"])
    )
    ok = status == "completed"
    return {
        "ok": ok,
        "status": status,
        "job_id": run["id"],
        "reply": run.get("reply", ""),
        "session_id": run.get("session_id"),
        "workspace_path": run.get("workspace_path"),
        "created_files": run.get("created_files", []),
        "tool_calls": run.get("tool_calls", []),
        "backend": run["backend"],
        "exit_code": run.get("exit_code"),
        "duration_seconds": duration_s,
        "diagnostics": run.get("diagnostics"),
        "error": run.get("error"),
        "log_paths": {
            "stdout": run.get("stdout_path"),
            "stderr": run.get("stderr_path"),
        },
    }


def start_cli_job(
    store: BridgeStore,
    *,
    target: str,
    client: str,
    prompt: str,
    workspace_path: str | None = None,
    allow_writes: bool = False,
    continue_session_id: str | None = None,
    max_runtime_seconds: int = 1800,
) -> tuple[dict[str, Any] | None, str | None]:
    """Launch `agy` or `claude` inside a detached background worker process.

    Returns (run_record, error_message).
    """
    cwd, cwd_err = resolve_cwd(workspace_path, allow_writes=allow_writes)
    if cwd_err:
        return None, cwd_err

    if target == "antigravity":
        cmd, cli_path, cmd_err = _build_antigravity_cli_cmd(
            prompt,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
        )
        backend = "cli"
    else:
        cmd, cli_path, cmd_err = _build_claude_cli_cmd(
            prompt,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
        )
        backend = "claude_cli"

    if cmd_err or not cmd or not cli_path:
        return None, cmd_err or f"Failed to locate CLI for {target}"

    timeout = _clamp_timeout(max_runtime_seconds)
    run = store.create_run(
        client=client,
        target=target,
        backend=backend,
        prompt=prompt,
        command=cmd,
        workspace_path=cwd,
        allow_writes=allow_writes,
        status="running",
    )

    worker_cmd = [
        sys.executable,
        "-m",
        "cowork_antigravity_connector.job_worker",
        "--db",
        str(store.db_path),
        "--job-id",
        run["id"],
        "--max-runtime",
        str(timeout),
    ]

    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": subprocess_env(cli_path),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if platform.system() == "Windows":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        worker_proc = subprocess.Popen(worker_cmd, **popen_kwargs)
    except Exception as exc:
        err = f"Failed to spawn background worker for {target}: {exc}"
        store.update_run(
            run["id"],
            status="failed",
            error=err,
            finished_at=utc_now_iso(),
            duration_ms=0,
        )
        return None, err

    updated = store.update_run(run["id"], worker_pid=worker_proc.pid)
    return updated or run, None


async def wait_for_job(
    store: BridgeStore,
    job_id: str,
    *,
    wait_seconds: int = 45,
) -> dict[str, Any] | None:
    """Wait up to `wait_seconds` for a detached job to complete; return current record."""
    budget = clamp_wait_seconds(wait_seconds)
    deadline = time.monotonic() + budget

    while True:
        run = store.get_run(job_id)
        if run is None:
            return None
        if run["status"] != "running":
            return run

        # Detect crashed worker so we never stay stuck in "running"
        worker_pid = run.get("worker_pid")
        child_pid = run.get("pid")
        elapsed = _elapsed_seconds(run["started_at"])
        if elapsed > 2.0 and worker_pid and not _pid_alive(worker_pid) and not _pid_alive(child_pid):
            # Re-read once in case worker just committed its final update
            recheck = store.get_run(job_id)
            if recheck and recheck["status"] != "running":
                return recheck
            stderr_text = trim_diagnostics(_read_text_safe(run.get("stderr_path")))
            return store.update_run(
                job_id,
                status="failed",
                diagnostics=stderr_text,
                error=(
                    "Background worker exited unexpectedly before recording a result."
                    + (f" stderr: {stderr_text}" if stderr_text else "")
                ),
                finished_at=utc_now_iso(),
                duration_ms=int(elapsed * 1000),
            )

        if time.monotonic() >= deadline:
            return run
        await asyncio.sleep(0.25)


def cancel_job(store: BridgeStore, job_id: str) -> dict[str, Any] | None:
    """Stop a running background job (and its child process group)."""
    run = store.get_run(job_id)
    if run is None:
        return None
    if run["status"] != "running":
        return run

    for pid in (run.get("pid"), run.get("worker_pid")):
        if not pid or pid <= 0:
            continue
        try:
            if platform.system() != "Windows":
                os.kill(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    elapsed_ms = int(_elapsed_seconds(run["started_at"]) * 1000)
    return store.update_run(
        job_id,
        status="cancelled",
        error="Cancelled by request.",
        finished_at=utc_now_iso(),
        duration_ms=elapsed_ms,
    )


# ----------------------------------------------------------------------
# Antigravity Backends (Direct / Sync Helpers + SDK)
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
    """Execute a prompt synchronously via `agy` CLI (used for direct tests & callers)."""
    cwd, cwd_err = resolve_cwd(workspace_path, allow_writes=allow_writes)
    if cwd_err:
        return RunResult(ok=False, backend="cli", output="", error=cwd_err)

    cmd, cli_path, cmd_err = _build_antigravity_cli_cmd(
        prompt,
        allow_writes=allow_writes,
        continue_session_id=continue_session_id,
    )
    if cmd_err or not cmd or not cli_path:
        return RunResult(ok=False, backend="cli", output="", workspace_path=cwd, error=cmd_err)

    timeout = _clamp_timeout(timeout_seconds)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=subprocess_env(cli_path),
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
    diagnostics = trim_diagnostics(err_text)
    parsed = parse_cli_output(raw_out)

    if proc.returncode != 0 or parsed.error:
        return RunResult(
            ok=False,
            backend="cli",
            output=parsed.text,
            session_id=parsed.session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            tool_calls=parsed.tool_calls,
            error=(
                parsed.error
                or diagnostics
                or parsed.text
                or f"Antigravity CLI ({cli_path}) exited with status {proc.returncode}"
            ),
        )

    if not parsed.text:
        stdout_hint = (
            f" stdout ({len(raw_out)} bytes, tail): {trim_diagnostics(raw_out[-800:])}"
            if raw_out
            else " stdout: empty"
        )
        stderr_hint = f" stderr: {diagnostics}" if diagnostics else " stderr: empty"
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            session_id=parsed.session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            tool_calls=parsed.tool_calls,
            error=(
                f"Antigravity CLI ({cli_path}) exited 0 with an empty reply.{stdout_hint};{stderr_hint}"
            ),
        )

    return RunResult(
        ok=True,
        backend="cli",
        output=parsed.text,
        session_id=parsed.session_id,
        workspace_path=cwd,
        diagnostics=diagnostics,
        tool_calls=parsed.tool_calls,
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

    if mode == "sdk":
        return await run_via_sdk(
            prompt,
            workspace_path=workspace_path,
            system_instructions=system_instructions,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )
    if mode == "cli":
        return await run_via_cli(
            prompt,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
            timeout_seconds=timeout_seconds,
        )

    backends = detect_backends()
    if backends["cli_ready"]:
        return await run_via_cli(
            prompt,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            continue_session_id=continue_session_id,
            timeout_seconds=timeout_seconds,
        )
    if backends["sdk_ready"] and not workspace_path:
        return await run_via_sdk(
            prompt,
            workspace_path=workspace_path,
            system_instructions=system_instructions,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )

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
    """Execute a prompt synchronously via the `claude` CLI."""
    cwd, cwd_err = resolve_cwd(workspace_path, allow_writes=allow_writes)
    if cwd_err:
        return RunResult(ok=False, backend="claude_cli", output="", error=cwd_err)

    cmd, cli_path, cmd_err = _build_claude_cli_cmd(
        prompt,
        allow_writes=allow_writes,
        continue_session_id=continue_session_id,
    )
    if cmd_err or not cmd or not cli_path:
        return RunResult(ok=False, backend="claude_cli", output="", workspace_path=cwd, error=cmd_err)

    timeout = _clamp_timeout(timeout_seconds)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=subprocess_env(cli_path),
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
    diagnostics = trim_diagnostics(err_text)
    parsed = parse_cli_output(raw_out)

    if proc.returncode != 0 or parsed.error:
        return RunResult(
            ok=False,
            backend="claude_cli",
            output=parsed.text,
            session_id=parsed.session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            tool_calls=parsed.tool_calls,
            error=(
                parsed.error
                or diagnostics
                or parsed.text
                or f"Claude CLI ({cli_path}) exited with status {proc.returncode}"
            ),
        )

    if not parsed.text:
        stdout_hint = (
            f" stdout ({len(raw_out)} bytes, tail): {trim_diagnostics(raw_out[-800:])}"
            if raw_out
            else " stdout: empty"
        )
        stderr_hint = f" stderr: {diagnostics}" if diagnostics else " stderr: empty"
        return RunResult(
            ok=False,
            backend="claude_cli",
            output="",
            session_id=parsed.session_id,
            workspace_path=cwd,
            diagnostics=diagnostics,
            tool_calls=parsed.tool_calls,
            error=f"Claude CLI ({cli_path}) exited 0 with an empty reply.{stdout_hint};{stderr_hint}",
        )

    return RunResult(
        ok=True,
        backend="claude_cli",
        output=parsed.text,
        session_id=parsed.session_id,
        workspace_path=cwd,
        diagnostics=diagnostics,
        tool_calls=parsed.tool_calls,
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
