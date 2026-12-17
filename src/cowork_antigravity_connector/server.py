"""FastMCP bidirectional hub server connecting Claude Cowork and Google Antigravity."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

from cowork_antigravity_connector.runner import detect_backends, run_antigravity
from cowork_antigravity_connector.store import BridgeStore, VALID_CLIENTS


def _other_client(client: str) -> str:
    return "antigravity" if client == "claude_cowork" else "claude_cowork"


def create_server(
    *,
    client_name: str = "claude_cowork",
    db_path: str | None = None,
    artifacts_dir: str | None = None,
) -> MCPServer:
    """Build and configure the MCP v2 bridge server instance."""
    if client_name not in VALID_CLIENTS:
        raise ValueError(f"client_name must be one of {VALID_CLIENTS}, got {client_name!r}")

    store = BridgeStore(db_path=db_path, artifacts_dir=artifacts_dir)
    mcp = MCPServer(
        name="cowork-antigravity-bridge",
        instructions=(
            "Bidirectional local MCP hub connecting Claude Cowork and Google Antigravity. "
            f"This instance is serving client '{client_name}'. "
            "Use task tools to hand off work to the other agent, context tools to share "
            "notes/decisions/URLs, artifact tools to exchange files, and "
            "`run_antigravity_task` for direct synchronous Antigravity execution."
        ),
    )

    # ------------------------------------------------------------------
    # Status & Diagnostics
    # ------------------------------------------------------------------

    @mcp.tool()
    def bridge_status() -> dict[str, Any]:
        """Return bridge health, active client identity, queue counts, and backend availability."""
        return {
            "client": client_name,
            "peer": _other_client(client_name),
            "store": store.stats(),
            "antigravity_backends": detect_backends(),
        }

    # ------------------------------------------------------------------
    # Bidirectional Task Queue
    # ------------------------------------------------------------------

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
        """Queue a task for the peer agent ('antigravity' or 'claude_cowork').

        If `target` is omitted, it defaults to the opposite agent of the caller.
        """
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
        """List tasks in the shared queue.

        Args:
            target: Filter by target ('antigravity', 'claude_cowork', or 'all').
                    Defaults to the current client's inbox if omitted.
            status: Filter by status ('pending', 'in_progress', 'completed', 'failed',
                    'cancelled', or 'all'). Defaults to all statuses.
            limit: Maximum number of tasks to return (1-200).
        """
        resolved_target = target if target is not None else client_name
        tasks = store.list_tasks(target=resolved_target, status=status, limit=limit)
        return {"tasks": tasks, "count": len(tasks), "target": resolved_target}

    @mcp.tool()
    def get_task(task_id: str) -> dict[str, Any]:
        """Fetch full details for a specific task by ID, including linked context values."""
        task = store.get_task(task_id)
        if task is None:
            return {"error": f"Task not found: {task_id}"}
        resolved_context: dict[str, Any] = {}
        for key in task.get("context_keys", []):
            ns, _, k = key.partition(":")
            if k:
                entry = store.get_context(k, namespace=ns)
            else:
                entry = store.get_context(key)
            if entry:
                resolved_context[key] = entry["value"]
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
            )
        except (KeyError, ValueError) as exc:
            return {"error": str(exc)}

    # ------------------------------------------------------------------
    # Shared Context Store
    # ------------------------------------------------------------------

    @mcp.tool()
    def set_context(
        key: str,
        value: str,
        namespace: str = "default",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Store or update a shared context entry visible to both Cowork and Antigravity."""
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
        """List or search shared context entries across Cowork and Antigravity."""
        entries = store.list_context(namespace=namespace, tag=tag, query=query, limit=limit)
        return {"entries": entries, "count": len(entries)}

    @mcp.tool()
    def delete_context(key: str, namespace: str = "default") -> dict[str, Any]:
        """Delete a shared context entry."""
        deleted = store.delete_context(key, namespace=namespace)
        return {"deleted": deleted, "namespace": namespace, "key": key}

    # ------------------------------------------------------------------
    # Shared Artifacts (File Handoff)
    # ------------------------------------------------------------------

    @mcp.tool()
    def save_artifact(
        name: str,
        content: str,
        mime_type: str = "text/markdown",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Save a text/code/markdown artifact in the shared bridge directory."""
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

    # ------------------------------------------------------------------
    # Direct Antigravity Delegation (Synchronous)
    # ------------------------------------------------------------------

    @mcp.tool()
    async def run_antigravity_task(
        prompt: str,
        title: str | None = None,
        workspace_path: str | None = None,
        mode: str = "auto",
        allow_writes: bool = False,
        timeout_seconds: int = 180,
    ) -> dict[str, Any]:
        """Synchronously delegate a prompt directly to Antigravity (SDK or `agy` CLI).

        Also records the run in the shared task queue so both agents have full history.
        Args:
            prompt: The coding or engineering prompt to execute in Antigravity.
            title: Optional short title for the logged task record.
            workspace_path: Optional local repo directory for CLI execution.
            mode: 'auto' (SDK if configured, else `agy` CLI), 'sdk', or 'cli'.
            allow_writes: When using the Python SDK, enables write tools if True.
            timeout_seconds: Execution timeout in seconds (default 180).
        """
        task = store.create_task(
            title=title or f"Direct run: {prompt[:60]}",
            instructions=prompt,
            source=client_name,
            target="antigravity",
            workspace_path=workspace_path,
            metadata={"direct_execution": True, "mode": mode, "allow_writes": allow_writes},
        )
        store.claim_task(task["id"], claimed_by="antigravity")

        run_res = await run_antigravity(
            prompt,
            mode=mode,
            workspace_path=workspace_path,
            allow_writes=allow_writes,
            timeout_seconds=timeout_seconds,
        )

        final_status = "completed" if run_res.ok else "failed"
        final_output = run_res.output if run_res.ok else (run_res.error or "Unknown error")
        updated = store.complete_task(
            task["id"],
            result=final_output,
            summary=f"Direct {run_res.backend} execution ({final_status})",
            status=final_status,
        )
        return {
            "ok": run_res.ok,
            "backend": run_res.backend,
            "task_id": updated["id"],
            "output": run_res.output,
            "tool_calls": run_res.tool_calls,
            "error": run_res.error,
        }

    # ------------------------------------------------------------------
    # MCP Resources
    # ------------------------------------------------------------------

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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bidirectional local MCP hub connecting Claude Cowork and Google Antigravity."
    )
    parser.add_argument(
        "--client",
        choices=VALID_CLIENTS,
        default=os.environ.get("BRIDGE_CLIENT", "claude_cowork"),
        help="Identity of the MCP client connecting to this process (default: claude_cowork).",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("BRIDGE_DB_PATH"),
        help="Path to the shared SQLite database (default: ~/.cowork-antigravity-bridge/bridge.db).",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=os.environ.get("BRIDGE_ARTIFACTS_DIR"),
        help="Path to the shared artifacts directory.",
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
    )
    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
