"""Tests for the bidirectional Claude Cowork <-> Antigravity MCP connector."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cowork_antigravity_connector.runner import RunResult, run_via_cli
from cowork_antigravity_connector.server import create_server
from cowork_antigravity_connector.store import BridgeStore


def test_store_task_lifecycle(tmp_path: Path) -> None:
    store = BridgeStore(db_path=tmp_path / "bridge.db")

    task = store.create_task(
        title="Implement OAuth refresh",
        instructions="Add refresh token rotation to auth.py",
        source="claude_cowork",
        target="antigravity",
        priority="high",
        workspace_path="/tmp/repo",
        context_keys=["spec:auth-v2"],
    )
    assert task["status"] == "pending"
    assert task["source"] == "claude_cowork"
    assert task["target"] == "antigravity"

    pending = store.list_tasks(target="antigravity", status="pending")
    assert len(pending) == 1
    assert pending[0]["id"] == task["id"]

    claimed = store.claim_task(task["id"], claimed_by="antigravity")
    assert claimed["status"] == "in_progress"
    assert claimed["claimed_by"] == "antigravity"

    done = store.complete_task(
        task["id"],
        result="Implemented token rotation and added 4 unit tests.",
        summary="Done",
        artifacts=["auth-diff.md"],
    )
    assert done["status"] == "completed"
    assert done["artifacts"] == ["auth-diff.md"]
    assert done["completed_at"] is not None


def test_store_context_and_artifacts(tmp_path: Path) -> None:
    store = BridgeStore(db_path=tmp_path / "bridge.db")

    entry = store.set_context(
        key="repo_url",
        value="https://github.com/acme/demo",
        updated_by="claude_cowork",
        namespace="project",
        tags=["git", "active"],
    )
    assert entry["namespace"] == "project"
    assert store.get_context("repo_url", namespace="project")["value"] == "https://github.com/acme/demo"

    matches = store.list_context(tag="git", query="acme")
    assert len(matches) == 1

    assert store.delete_context("repo_url", namespace="project") is True
    assert store.get_context("repo_url", namespace="project") is None

    saved = store.save_artifact(
        name="handoff-spec.md",
        content="# Spec\nShip it.",
        created_by="antigravity",
    )
    assert saved["size_bytes"] > 0

    loaded = store.read_artifact("handoff-spec.md")
    assert loaded is not None
    assert loaded["content"] == "# Spec\nShip it."

    # Path traversal must be rejected
    with pytest.raises(ValueError):
        store.save_artifact(name="../escape.txt", content="nope", created_by="antigravity")


@pytest.mark.asyncio
async def test_cli_runner_with_mock_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli = tmp_path / "fake_agy.py"
    fake_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('AGY_OK:' + ' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    monkeypatch.setenv("ANTIGRAVITY_CLI_CMD", str(fake_cli))
    monkeypatch.setenv("ANTIGRAVITY_CLI_ARGS", "--prompt")

    res = await run_via_cli("hello world", workspace_path=str(tmp_path))
    assert res.ok is True
    assert res.backend == "cli"
    assert "AGY_OK:--prompt hello world" in res.output


@pytest.mark.asyncio
async def test_bidirectional_mcp_stdio_roundtrip(tmp_path: Path) -> None:
    """Spawn two real stdio MCP servers (Cowork + Antigravity) sharing one SQLite DB."""
    db_path = tmp_path / "shared.db"
    artifacts_dir = tmp_path / "artifacts"

    cowork_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "claude_cowork",
            "--db",
            str(db_path),
            "--artifacts-dir",
            str(artifacts_dir),
        ],
    )
    agy_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "antigravity",
            "--db",
            str(db_path),
            "--artifacts-dir",
            str(artifacts_dir),
        ],
    )

    # 1. Claude Cowork writes shared context, saves an artifact, and sends a task to Antigravity
    async with stdio_client(cowork_params) as (read, write):
        async with ClientSession(read, write) as cowork:
            await cowork.initialize()
            tools = await cowork.list_tools()
            tool_names = {t.name for t in tools.tools}
            assert "send_task" in tool_names
            assert "run_antigravity_task" in tool_names

            await cowork.call_tool(
                "set_context",
                {"key": "brief", "value": "Build REST endpoint /health", "namespace": "sprint"},
            )
            await cowork.call_tool(
                "save_artifact",
                {"name": "prd.md", "content": "# PRD\nReturn 200 OK."},
            )
            send_res = await cowork.call_tool(
                "send_task",
                {
                    "title": "Add /health endpoint",
                    "instructions": "See prd.md and sprint:brief",
                    "context_keys": ["sprint:brief"],
                },
            )
            created_task = json.loads(send_res.content[0].text)
            assert created_task["source"] == "claude_cowork"
            assert created_task["target"] == "antigravity"
            task_id = created_task["id"]

    # 2. Antigravity reads the task, resolves context & artifact, claims and completes it
    async with stdio_client(agy_params) as (read, write):
        async with ClientSession(read, write) as agy:
            await agy.initialize()
            inbox_res = await agy.call_tool("list_tasks", {"status": "pending"})
            inbox = json.loads(inbox_res.content[0].text)
            assert inbox["count"] == 1
            assert inbox["tasks"][0]["id"] == task_id

            detail_res = await agy.call_tool("get_task", {"task_id": task_id})
            detail = json.loads(detail_res.content[0].text)
            assert detail["resolved_context"]["sprint:brief"] == "Build REST endpoint /health"

            art_res = await agy.call_tool("read_artifact", {"name": "prd.md"})
            art = json.loads(art_res.content[0].text)
            assert "Return 200 OK." in art["content"]

            await agy.call_tool("claim_task", {"task_id": task_id})
            await agy.call_tool(
                "complete_task",
                {
                    "task_id": task_id,
                    "summary": "Added /health endpoint",
                    "result": "Endpoint implemented and tested.",
                },
            )

    # 3. Claude Cowork verifies the completed task result
    async with stdio_client(cowork_params) as (read, write):
        async with ClientSession(read, write) as cowork:
            await cowork.initialize()
            final_res = await cowork.call_tool("get_task", {"task_id": task_id})
            final_task = json.loads(final_res.content[0].text)
            assert final_task["status"] == "completed"
            assert final_task["result"] == "Endpoint implemented and tested."
