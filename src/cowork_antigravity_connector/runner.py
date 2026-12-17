"""Direct Antigravity execution backend for synchronous task delegation.

Supports two backends so Claude Cowork can directly invoke Antigravity when
desired (in addition to asynchronous handoff through the shared task queue):

1. `google-antigravity` Python SDK (`pip install google-antigravity` + `GEMINI_API_KEY`)
2. `agy` CLI fallback (if `agy` is installed and authenticated on the host)
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class RunResult:
    ok: bool
    backend: str
    output: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def detect_backends() -> dict[str, Any]:
    """Check which Antigravity direct-execution backends are available."""
    sdk_installed = importlib.util.find_spec("google.antigravity") is not None
    gemini_key_set = bool(os.environ.get("GEMINI_API_KEY"))
    cli_bin = os.environ.get("ANTIGRAVITY_CLI_CMD", "agy")
    cli_path = shutil.which(cli_bin)
    return {
        "sdk_installed": sdk_installed,
        "gemini_api_key_set": gemini_key_set,
        "sdk_ready": sdk_installed and gemini_key_set,
        "cli_command": cli_bin,
        "cli_path": cli_path,
        "cli_ready": cli_path is not None,
    }


async def run_via_sdk(
    prompt: str,
    *,
    system_instructions: str | None = None,
    allow_writes: bool = False,
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt using the `google-antigravity` Python SDK."""
    try:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig  # type: ignore
    except ImportError as exc:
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

    try:
        return await asyncio.wait_for(_execute(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        return RunResult(
            ok=False,
            backend="sdk",
            output="",
            error=f"Antigravity SDK execution timed out after {timeout_seconds}s.",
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
    timeout_seconds: int = 180,
) -> RunResult:
    """Execute a prompt using the `agy` CLI subprocess."""
    cli_bin = os.environ.get("ANTIGRAVITY_CLI_CMD", "agy")
    cli_path = shutil.which(cli_bin)
    if not cli_path:
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            error=(
                f"Antigravity CLI ({cli_bin!r}) was not found on PATH. "
                "Install the Antigravity CLI or set ANTIGRAVITY_CLI_CMD."
            ),
        )

    cwd: str | None = None
    if workspace_path:
        resolved = Path(workspace_path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_dir():
            return RunResult(
                ok=False,
                backend="cli",
                output="",
                error=f"workspace_path does not exist or is not a directory: {workspace_path}",
            )
        cwd = str(resolved)

    extra_args = shlex.split(os.environ.get("ANTIGRAVITY_CLI_ARGS", "-p"))
    cmd = [cli_path, *extra_args, prompt]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            error=f"Antigravity CLI timed out after {timeout_seconds}s.",
        )
    except Exception as exc:
        return RunResult(
            ok=False,
            backend="cli",
            output="",
            error=f"Failed to run Antigravity CLI: {exc}",
        )

    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return RunResult(
            ok=False,
            backend="cli",
            output=out_text,
            error=err_text or f"CLI exited with status {proc.returncode}",
        )
    return RunResult(ok=True, backend="cli", output=out_text)


async def run_antigravity(
    prompt: str,
    *,
    mode: str = "auto",
    workspace_path: str | None = None,
    system_instructions: str | None = None,
    allow_writes: bool = False,
    timeout_seconds: int = 180,
) -> RunResult:
    """Run an Antigravity agent using the requested backend ('auto', 'sdk', or 'cli')."""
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
            system_instructions=system_instructions,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )
    if mode == "cli":
        return await run_via_cli(
            prompt,
            workspace_path=workspace_path,
            timeout_seconds=timeout_seconds,
        )

    # auto mode: prefer SDK if ready, otherwise try CLI
    backends = detect_backends()
    if backends["sdk_ready"]:
        return await run_via_sdk(
            prompt,
            system_instructions=system_instructions,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )
    if backends["cli_ready"]:
        return await run_via_cli(
            prompt,
            workspace_path=workspace_path,
            timeout_seconds=timeout_seconds,
        )

    return RunResult(
        ok=False,
        backend="auto",
        output="",
        error=(
            "Neither the Antigravity Python SDK (google-antigravity + GEMINI_API_KEY) "
            "nor the `agy` CLI is available on this machine. "
            "Use `send_task(target='antigravity', ...)` to queue work for an active "
            "Antigravity App/IDE session instead."
        ),
    )
