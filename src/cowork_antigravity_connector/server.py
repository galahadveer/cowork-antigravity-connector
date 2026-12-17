"""MCP server enabling plain-English direct chat between Claude and Google Antigravity.

By default (direct mode — no bridge or task queues):
- Connected to Claude Desktop / Cowork (`--client claude_cowork`):
  exposes `ask_antigravity` and `check_antigravity_job`. Fast requests finish
  and reply in one call; long tool-using builds run detached in the background
  so Claude Desktop's MCP timeout never cancels them.
- Connected to Google Antigravity (`--client antigravity`):
  exposes `ask_claude` and `check_claude_job` with the exact same fast-or-background
  behavior.

Every direct run is logged to `~/.cowork-antigravity-bridge/bridge.db` (table `runs`)
with stdout/stderr logs in `~/.cowork-antigravity-bridge/runs/<job_id>/`.

Pass `--enable-queue` if you also want the optional SQLite async task queue,
shared context, and artifact handoff tools.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
import time
from typing import Any

from mcp.server.mcpserver import MCPServer

from cowork_antigravity_connector.runner import (
    cancel_job,
    detect_backends,
    detect_claude_backends,
    format_run_response,
    run_claude_via_api,
    run_via_sdk,
    start_cli_job,
    wait_for_job,
)
from cowork_antigravity_connector.store import BridgeStore, VALID_CLIENTS, utc_now_iso


def _other_client(client: str) -> str:
    return "antigravity" if client == "claude_cowork" else "claude_cowork"


def _recent_run_summaries(store: BridgeStore, target: str, limit: int = 5) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for run in store.list_runs(target=target, limit=limit):
        summaries.append(
            {
                "job_id": run["id"],
                "status": run["status"],
                "backend": run["backend"],
                "workspace_path": run["workspace_path"],
                "exit_code": run["exit_code"],
                "duration_ms": run["duration_ms"],
                "started_at": run["started_at"],
                "stdout_path": run["stdout_path"],
                "stderr_path": run["stderr_path"],
                "error": run["error"],
            }
        )
    return summaries


def create_server(
    *,
    client_name: str = "claude_cowork",
    db_path: str | None = None,
    artifacts_dir: str | None = None,
    enable_queue: bool = False,
) -> MCPServer:
    """Build and configure the MCP v2 server instance."""
    if client_name not in VALID_CLIENTS:
        raise ValueError(f"client_name must be one of {VALID_CLIENTS}, got {client_name!r}")

    store = BridgeStore(db_path=db_path, artifacts_dir=artifacts_dir)

    if client_name == "claude_cowork":
        server_name = "antigravity"
        instructions = (
            "Direct connector to Google Antigravity. Whenever the user writes in plain English "
            "asking Antigravity to do something (for example: 'hey Antigravity...', "
            "'ask Antigravity...', 'have Antigravity...'), immediately call `ask_antigravity`. "
            "Fast requests return the reply right away. Longer builds keep running detached in "
            "the background and return status='running' with a job_id — automatically call "
            "`check_antigravity_job(job_id=..., wait_seconds=45)` until it finishes, then present "
            "Antigravity's answer and created file paths directly in this chat."
        )
    else:
        server_name = "claude"
        instructions = (
            "Direct connector to Claude. Whenever the user writes in plain English asking "
            "Claude to do something (for example: 'hey Claude...', 'ask Claude...', "
            "'have Claude...'), immediately call `ask_claude`. Fast requests return Claude's "
            "reply right away. Longer tasks keep running detached in the background and return "
            "status='running' with a job_id — automatically call "
            "`check_claude_job(job_id=..., wait_seconds=45)` until it finishes, then present "
            "Claude's answer directly in this chat."
        )

    mcp = MCPServer(name=server_name, instructions=instructions)

    # ------------------------------------------------------------------
    # Direct Plain-English Chat Tools (Default — Fast or Detached Background)
    # ------------------------------------------------------------------

    if client_name == "claude_cowork":

        @mcp.tool()
        async def ask_antigravity(
            prompt: str,
            workspace_path: str | None = None,
            allow_writes: bool = False,
            continue_session_id: str | None = None,
            wait_seconds: int = 45,
            max_runtime_seconds: int = 1800,
        ) -> dict[str, Any]:
            """Send a plain-English request directly to Google Antigravity in a new chat.

            Runs detached in the background so long builds (videos, apps, refactors) never
            get killed by Claude Desktop's MCP tool-call timeout. Waits up to `wait_seconds`
            (default 45s, max 55s): fast answers return immediately; if still running, returns
            `status="running"` and `job_id` so you can call `check_antigravity_job`.

            Args:
                prompt: What to ask Antigravity to do (plain English).
                workspace_path: Optional local folder/repo path. If omitted, defaults to
                                `~/AntigravityWorkspace` when `allow_writes=true` or `~` otherwise.
                allow_writes: Set true ONLY when the user asks Antigravity to create/edit files
                              or build artifacts. Defaults to false (read-only `--mode=plan`).
                continue_session_id: Optional `session_id` from a previous reply to continue that chat.
                wait_seconds: Seconds to wait during this call before returning `status="running"`
                              (default 45, clamped to 0-55 so Claude Desktop never times out).
                max_runtime_seconds: Hard runtime limit for the detached background job (default 1800).
            """
            backends = detect_backends()
            if backends["cli_ready"]:
                run, err = start_cli_job(
                    store,
                    target="antigravity",
                    client=client_name,
                    prompt=prompt,
                    workspace_path=workspace_path,
                    allow_writes=allow_writes,
                    continue_session_id=continue_session_id,
                    max_runtime_seconds=max_runtime_seconds,
                )
                if err or run is None:
                    return {"ok": False, "status": "failed", "backend": "cli", "error": err}
                latest = await wait_for_job(store, run["id"], wait_seconds=wait_seconds)
                return format_run_response(latest or run, target_label="Antigravity")

            if backends["sdk_ready"] and not workspace_path:
                run = store.create_run(
                    client=client_name,
                    target="antigravity",
                    backend="sdk",
                    prompt=prompt,
                    allow_writes=allow_writes,
                    status="running",
                )
                t0 = time.monotonic()
                res = await run_via_sdk(
                    prompt,
                    workspace_path=workspace_path,
                    allow_writes=allow_writes,
                    timeout_seconds=min(max_runtime_seconds, 55),
                )
                updated = store.update_run(
                    run["id"],
                    status="completed" if res.ok else "failed",
                    reply=res.output,
                    tool_calls=res.tool_calls,
                    error=res.error,
                    finished_at=utc_now_iso(),
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
                return format_run_response(updated or run, target_label="Antigravity")

            return {
                "ok": False,
                "status": "failed",
                "backend": "auto",
                "error": (
                    "Antigravity is not ready on this machine: `agy` CLI was not found"
                    + (
                        " and the Python SDK does not support workspace_path."
                        if workspace_path
                        else " and google-antigravity SDK + GEMINI_API_KEY are not configured."
                    )
                    + " Install the Antigravity CLI (`agy`) and sign in once, then try again."
                ),
            }

        @mcp.tool()
        async def check_antigravity_job(
            job_id: str,
            wait_seconds: int = 45,
            cancel: bool = False,
        ) -> dict[str, Any]:
            """Check progress or wait for a background `ask_antigravity` job to finish.

            Call repeatedly with the `job_id` returned by `ask_antigravity` whenever
            `status == "running"`. Each call waits safely up to `wait_seconds` (max 55s)
            and returns live tool progress, created files, or the final reply.

            Args:
                job_id: The job ID returned by `ask_antigravity`.
                wait_seconds: Seconds to wait for completion before returning current progress (0-55).
                cancel: Set true to stop a running background job.
            """
            if cancel:
                cancelled = cancel_job(store, job_id)
                if cancelled is None:
                    return {"ok": False, "error": f"Job not found: {job_id}"}
                return format_run_response(cancelled, target_label="Antigravity")

            run = await wait_for_job(store, job_id, wait_seconds=wait_seconds)
            if run is None:
                return {"ok": False, "error": f"Job not found: {job_id}"}
            return format_run_response(run, target_label="Antigravity")

        @mcp.tool()
        def connector_status() -> dict[str, Any]:
            """Check whether Google Antigravity is ready and show recent run logs."""
            return {
                "client": client_name,
                "target": "antigravity",
                "antigravity": detect_backends(),
                "db_path": str(store.db_path),
                "runs_dir": str(store.runs_dir),
                "recent_runs": _recent_run_summaries(store, target="antigravity", limit=5),
            }

    else:

        @mcp.tool()
        async def ask_claude(
            prompt: str,
            workspace_path: str | None = None,
            allow_writes: bool = False,
            continue_session_id: str | None = None,
            wait_seconds: int = 45,
            max_runtime_seconds: int = 1800,
        ) -> dict[str, Any]:
            """Send a plain-English request directly to Claude in a new chat.

            Runs detached in the background so long tasks never time out. Waits up to
            `wait_seconds` (default 45s, max 55s): fast answers return immediately; if still
            running, returns `status="running"` and `job_id` so you can call `check_claude_job`.

            Args:
                prompt: What to ask Claude to do (plain English).
                workspace_path: Optional local folder/repo path for Claude to inspect or work in.
                allow_writes: Set true ONLY when the user explicitly asks Claude to edit files
                              or make changes. Defaults to false (read-only `--permission-mode plan`).
                continue_session_id: Optional `session_id` from a previous reply to continue that chat.
                wait_seconds: Seconds to wait during this call before returning `status="running"` (0-55).
                max_runtime_seconds: Hard runtime limit for the detached background job (default 1800).
            """
            backends = detect_claude_backends()
            if backends["cli_ready"]:
                run, err = start_cli_job(
                    store,
                    target="claude_cowork",
                    client=client_name,
                    prompt=prompt,
                    workspace_path=workspace_path,
                    allow_writes=allow_writes,
                    continue_session_id=continue_session_id,
                    max_runtime_seconds=max_runtime_seconds,
                )
                if err or run is None:
                    return {"ok": False, "status": "failed", "backend": "claude_cli", "error": err}
                latest = await wait_for_job(store, run["id"], wait_seconds=wait_seconds)
                return format_run_response(latest or run, target_label="Claude")

            if backends["api_ready"] and not workspace_path:
                run = store.create_run(
                    client=client_name,
                    target="claude_cowork",
                    backend="claude_api",
                    prompt=prompt,
                    allow_writes=allow_writes,
                    status="running",
                )
                t0 = time.monotonic()
                res = await run_claude_via_api(
                    prompt,
                    workspace_path=workspace_path,
                    timeout_seconds=min(max_runtime_seconds, 55),
                )
                updated = store.update_run(
                    run["id"],
                    status="completed" if res.ok else "failed",
                    session_id=res.session_id,
                    reply=res.output,
                    error=res.error,
                    finished_at=utc_now_iso(),
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
                return format_run_response(updated or run, target_label="Claude")

            return {
                "ok": False,
                "status": "failed",
                "backend": "auto",
                "error": (
                    "Claude is not ready on this machine: `claude` CLI was not found"
                    + (
                        " (and workspace_path requires the `claude` CLI)."
                        if workspace_path
                        else " and ANTHROPIC_API_KEY is not set."
                    )
                    + " Install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`) "
                    "and sign in once with `claude`, then try again."
                ),
            }

        @mcp.tool()
        async def check_claude_job(
            job_id: str,
            wait_seconds: int = 45,
            cancel: bool = False,
        ) -> dict[str, Any]:
            """Check progress or wait for a background `ask_claude` job to finish.

            Call repeatedly with the `job_id` returned by `ask_claude` whenever
            `status == "running"`.

            Args:
                job_id: The job ID returned by `ask_claude`.
                wait_seconds: Seconds to wait for completion before returning current progress (0-55).
                cancel: Set true to stop a running background job.
            """
            if cancel:
                cancelled = cancel_job(store, job_id)
                if cancelled is None:
                    return {"ok": False, "error": f"Job not found: {job_id}"}
                return format_run_response(cancelled, target_label="Claude")

            run = await wait_for_job(store, job_id, wait_seconds=wait_seconds)
            if run is None:
                return {"ok": False, "error": f"Job not found: {job_id}"}
            return format_run_response(run, target_label="Claude")

        @mcp.tool()
        def connector_status() -> dict[str, Any]:
            """Check whether Claude is ready and show recent run logs."""
            return {
                "client": client_name,
                "target": "claude",
                "claude": detect_claude_backends(),
                "db_path": str(store.db_path),
                "runs_dir": str(store.runs_dir),
                "recent_runs": _recent_run_summaries(store, target="claude_cowork", limit=5),
            }

    # ------------------------------------------------------------------
    # Optional Async Queue / Shared Context Tools (--enable-queue only)
    # ------------------------------------------------------------------

    if enable_queue:

        @mcp.tool()
        def bridge_status() -> dict[str, Any]:
            """Return queue health, active client identity, counts, and backend availability."""
            return {
                "client": client_name,
                "peer": _other_client(client_name),
                "store": store.stats(),
                "antigravity_backends": detect_backends(),
                "claude_backends": detect_claude_backends(),
            }

        @mcp.tool()
        def send_task(
            title: str,
            instructions: str,
            target: str | None = None,
            priority: str = "normal",
            workspace_path: str | None = None,
            context_keys: list[str] | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            """Queue an asynchronous task for the peer agent ('antigravity' or 'claude_cowork')."""
            resolved_target = target or _other_client(client_name)
            return store.create_task(
                title=title,
                instructions=instructions,
                source=client_name,
                target=resolved_target,
                priority=priority,
                workspace_path=workspace_path,
                context_keys=context_keys,
                metadata=metadata,
            )

        @mcp.tool()
        def list_tasks(
            target: str | None = None,
            status: str | None = None,
            limit: int = 20,
        ) -> dict[str, Any]:
            """List tasks in the optional shared queue."""
            resolved_target = target if target is not None else client_name
            tasks = store.list_tasks(target=resolved_target, status=status, limit=limit)
            return {"tasks": tasks, "count": len(tasks), "target": resolved_target}

        @mcp.tool()
        def get_task(task_id: str) -> dict[str, Any]:
            """Fetch full details for a specific queued task by ID, including linked context values."""
            task = store.get_task(task_id)
            if task is None:
                return {"error": f"Task not found: {task_id}"}
            resolved_context: dict[str, Any] = {}
            missing: list[str] = []
            for key in task.get("context_keys", []):
                entry = store.resolve_context_ref(key)
                if entry:
                    resolved_context[key] = entry["value"]
                else:
                    missing.append(key)
            if missing:
                task["missing_context_keys"] = missing
            task["resolved_context"] = resolved_context
            return task

        @mcp.tool()
        def claim_task(task_id: str) -> dict[str, Any]:
            """Claim a pending task and mark it as `in_progress` for the current client."""
            try:
                return store.claim_task(task_id, claimed_by=client_name)
            except (KeyError, ValueError) as exc:
                return {"error": str(exc)}

        @mcp.tool()
        def complete_task(
            task_id: str,
            result: str,
            summary: str | None = None,
            artifacts: list[str] | None = None,
            status: str = "completed",
        ) -> dict[str, Any]:
            """Complete (or fail/cancel) a task and attach its output for the requesting agent."""
            try:
                return store.complete_task(
                    task_id,
                    result=result,
                    summary=summary,
                    artifacts=artifacts,
                    status=status,
                    completed_by=client_name,
                )
            except (KeyError, ValueError) as exc:
                return {"error": str(exc)}

        @mcp.tool()
        def set_context(
            key: str,
            value: str,
            namespace: str = "default",
            tags: list[str] | None = None,
        ) -> dict[str, Any]:
            """Store or update a shared context entry."""
            return store.set_context(
                key=key,
                value=value,
                updated_by=client_name,
                namespace=namespace,
                tags=tags,
            )

        @mcp.tool()
        def get_context(key: str, namespace: str = "default") -> dict[str, Any]:
            """Read a shared context entry by key and namespace."""
            entry = store.get_context(key, namespace=namespace)
            if entry is None:
                return {"error": f"Context entry not found: {namespace}:{key}"}
            return entry

        @mcp.tool()
        def list_context(
            namespace: str | None = None,
            tag: str | None = None,
            query: str | None = None,
            limit: int = 50,
        ) -> dict[str, Any]:
            """List or search shared context entries."""
            entries = store.list_context(namespace=namespace, tag=tag, query=query, limit=limit)
            return {"entries": entries, "count": len(entries)}

        @mcp.tool()
        def delete_context(key: str, namespace: str = "default") -> dict[str, Any]:
            """Delete a shared context entry."""
            deleted = store.delete_context(key, namespace=namespace)
            return {"deleted": deleted, "namespace": namespace, "key": key}

        @mcp.tool()
        def save_artifact(
            name: str,
            content: str,
            mime_type: str = "text/markdown",
            task_id: str | None = None,
        ) -> dict[str, Any]:
            """Save a text/code/markdown artifact in the shared directory."""
            try:
                return store.save_artifact(
                    name=name,
                    content=content,
                    created_by=client_name,
                    mime_type=mime_type,
                    task_id=task_id,
                )
            except ValueError as exc:
                return {"error": str(exc)}

        @mcp.tool()
        def read_artifact(name: str) -> dict[str, Any]:
            """Read a shared artifact's metadata and content by filename."""
            try:
                artifact = store.read_artifact(name)
            except (ValueError, FileNotFoundError) as exc:
                return {"error": str(exc)}
            if artifact is None:
                return {"error": f"Artifact not found: {name}"}
            return artifact

        @mcp.tool()
        def list_artifacts(task_id: str | None = None, limit: int = 50) -> dict[str, Any]:
            """List shared handoff artifacts, optionally filtered by task_id."""
            artifacts = store.list_artifacts(task_id=task_id, limit=limit)
            return {"artifacts": artifacts, "count": len(artifacts)}

        @mcp.resource("bridge://status")
        def resource_status() -> str:
            return json.dumps(bridge_status(), indent=2)

        @mcp.resource("bridge://tasks/pending")
        def resource_pending_tasks() -> str:
            tasks = store.list_tasks(target=client_name, status="pending", limit=50)
            return json.dumps(tasks, indent=2)

        @mcp.resource("bridge://context")
        def resource_context() -> str:
            entries = store.list_context(limit=100)
            return json.dumps(entries, indent=2)

    return mcp


class BearerTokenMiddleware:
    """Minimal ASGI middleware that requires `Authorization: Bearer <token>`.

    Lifespan events pass straight through so the MCP session manager still
    starts and stops normally.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        supplied = b""
        for name, value in scope.get("headers", []):
            if name.lower() == b"authorization":
                supplied = value
                break
        if not hmac.compare_digest(supplied, self._expected):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = b'{"error":"unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def run_http(mcp: MCPServer, *, host: str, port: int, token: str) -> None:
    """Serve over streamable HTTP behind a bearer-token check."""
    app_factory = getattr(mcp, "streamable_http_app", None)
    if app_factory is None:
        raise SystemExit(
            "This version of the mcp package does not expose streamable_http_app(); "
            "cannot add authentication, so refusing to start HTTP mode."
        )
    import uvicorn  # installed as a dependency of mcp

    uvicorn.run(BearerTokenMiddleware(app_factory(), token), host=host, port=port)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Direct plain-English MCP connector between Claude and Google Antigravity."
    )
    parser.add_argument(
        "--client",
        choices=VALID_CLIENTS,
        default=os.environ.get("BRIDGE_CLIENT", "claude_cowork"),
        help="Which AI app is connecting to this server (default: claude_cowork).",
    )
    parser.add_argument(
        "--enable-queue",
        action="store_true",
        default=os.environ.get("BRIDGE_ENABLE_QUEUE", "").lower() in ("1", "true", "yes"),
        help="Also expose optional async task queue, context, and artifact tools.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("BRIDGE_DB_PATH"),
        help="Path to the SQLite run/queue database (default: ~/.cowork-antigravity-bridge/bridge.db).",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=os.environ.get("BRIDGE_ARTIFACTS_DIR"),
        help="Path to the optional shared artifacts directory.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.environ.get("BRIDGE_TRANSPORT", "stdio"),
        help="MCP transport to use (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
        help="Bind host for streamable-http transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BRIDGE_PORT", "8765")),
        help="Bind port for streamable-http transport (default: 8765).",
    )
    args = parser.parse_args()

    mcp = create_server(
        client_name=args.client,
        db_path=args.db,
        artifacts_dir=args.artifacts_dir,
        enable_queue=args.enable_queue,
    )
    if args.transport == "streamable-http":
        token = os.environ.get("BRIDGE_AUTH_TOKEN", "").strip()
        if len(token) < 32:
            print(
                "Refusing to start HTTP mode without authentication.\n"
                "Set BRIDGE_AUTH_TOKEN to a random secret of at least 32 characters, e.g.\n"
                "  export BRIDGE_AUTH_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')\n"
                "and send it from clients as 'Authorization: Bearer <token>'.\n"
                "Note: one HTTP server serves one --client identity; run a second server "
                "on another port for the other agent.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        run_http(mcp, host=args.host, port=args.port, token=token)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
