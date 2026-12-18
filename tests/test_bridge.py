"""Tests for the direct Claude <-> Antigravity MCP connector and optional queue store."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cowork_antigravity_connector.runner import run_claude_via_cli, run_via_cli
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
        completed_by="antigravity",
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

    with pytest.raises(ValueError):
        store.save_artifact(name="../escape.txt", content="nope", created_by="antigravity")


@pytest.mark.asyncio
async def test_antigravity_cli_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('AGY_OK:' + ' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    monkeypatch.setenv("ANTIGRAVITY_CLI_CMD", str(fake_agy))
    monkeypatch.setenv("ANTIGRAVITY_CLI_ARGS", "-p")
    monkeypatch.delenv("ANTIGRAVITY_CLI_READONLY_ARGS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLI_WRITE_ARGS", raising=False)

    # Default read-only uses --mode=plan
    readonly = await run_via_cli("hello world", workspace_path=str(tmp_path))
    assert readonly.ok is True
    assert readonly.backend == "cli"
    assert "AGY_OK:--mode=plan -p hello world" in readonly.output

    # Explicitly setting ANTIGRAVITY_CLI_READONLY_ARGS to empty refuses read-only runs
    monkeypatch.setenv("ANTIGRAVITY_CLI_READONLY_ARGS", "   ")
    refused = await run_via_cli("hello world", workspace_path=str(tmp_path))
    assert refused.ok is False
    assert "ANTIGRAVITY_CLI_READONLY_ARGS" in (refused.error or "")

    # Writable run passes --mode=auto and supports conversation continuation
    writable = await run_via_cli(
        "edit file",
        workspace_path=str(tmp_path),
        allow_writes=True,
        continue_session_id="conv-123",
    )
    assert writable.ok is True
    assert "AGY_OK:--mode=auto --conversation conv-123 -p edit file" in writable.output


@pytest.mark.asyncio
async def test_cli_empty_output_json_error_and_home_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Exit 0 with empty stdout + stderr notice MUST fail loudly instead of returning ok=True
    silent_cli = tmp_path / "silent_agy.py"
    silent_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('Permission denied: run_command requires approval', file=sys.stderr)\n",
        encoding="utf-8",
    )
    silent_cli.chmod(0o755)
    monkeypatch.setenv("ANTIGRAVITY_CLI_CMD", str(silent_cli))
    monkeypatch.delenv("ANTIGRAVITY_CLI_ARGS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLI_READONLY_ARGS", raising=False)

    res = await run_via_cli("make a video")
    assert res.ok is False
    assert res.workspace_path == str(Path.home().resolve())
    assert "Permission denied" in (res.diagnostics or "")
    assert "empty reply" in (res.error or "").lower()

    # 2. JSON error envelope MUST fail loudly even if exit code is 0
    err_json_cli = tmp_path / "err_json_agy.py"
    err_json_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'status': 'error', 'error': 'Authentication required', 'conversation_id': 'c1'}))\n",
        encoding="utf-8",
    )
    err_json_cli.chmod(0o755)
    monkeypatch.setenv("ANTIGRAVITY_CLI_CMD", str(err_json_cli))

    err_res = await run_via_cli("hello")
    assert err_res.ok is False
    assert err_res.session_id == "c1"
    assert "Authentication required" in (err_res.error or "")


@pytest.mark.asyncio
async def test_claude_cli_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'result': 'CLAUDE_OK:' + ' '.join(sys.argv[1:]), 'session_id': 'sess-99'}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    monkeypatch.setenv("CLAUDE_CLI_CMD", str(fake_claude))
    monkeypatch.delenv("CLAUDE_CLI_ARGS", raising=False)
    monkeypatch.delenv("CLAUDE_CLI_READONLY_ARGS", raising=False)
    monkeypatch.delenv("CLAUDE_CLI_WRITE_ARGS", raising=False)

    readonly = await run_claude_via_cli("draft an email", workspace_path=str(tmp_path))
    assert readonly.ok is True
    assert readonly.backend == "claude_cli"
    assert readonly.session_id == "sess-99"
    assert "--permission-mode plan" in readonly.output
    assert "draft an email" in readonly.output

    writable = await run_claude_via_cli(
        "fix typo",
        workspace_path=str(tmp_path),
        allow_writes=True,
        continue_session_id="sess-99",
    )
    assert writable.ok is True
    assert "--permission-mode acceptEdits" in writable.output
    assert "--resume sess-99" in writable.output


def test_claim_is_exclusive_and_closed_tasks_are_final(tmp_path: Path) -> None:
    store = BridgeStore(db_path=tmp_path / "bridge.db")
    task = store.create_task(
        title="t", instructions="i", source="claude_cowork", target="antigravity"
    )

    store.claim_task(task["id"], claimed_by="antigravity")
    store.claim_task(task["id"], claimed_by="antigravity")  # idempotent re-claim
    with pytest.raises(ValueError, match="already claimed"):
        store.claim_task(task["id"], claimed_by="claude_cowork")

    with pytest.raises(ValueError, match="claimed by"):
        store.complete_task(task["id"], result="x", completed_by="claude_cowork")

    store.complete_task(task["id"], result="done", completed_by="antigravity")
    with pytest.raises(ValueError, match="already 'completed'"):
        store.complete_task(task["id"], result="overwrite", completed_by="antigravity")
    assert store.get_task(task["id"])["result"] == "done"

    t2 = store.create_task(title="t2", instructions="i", source="antigravity", target="claude_cowork")
    store.claim_task(t2["id"], claimed_by="claude_cowork")
    cancelled = store.complete_task(
        t2["id"], result="no longer needed", status="cancelled", completed_by="antigravity"
    )
    assert cancelled["status"] == "cancelled"


def test_context_tag_filter_respects_limit_and_query_escaping(tmp_path: Path) -> None:
    store = BridgeStore(db_path=tmp_path / "bridge.db")
    store.set_context(key="tagged", value="v", updated_by="antigravity", tags=["keep"])
    for i in range(10):
        store.set_context(key=f"noise{i}", value="v", updated_by="antigravity")

    hits = store.list_context(tag="keep", limit=1)
    assert [e["key"] for e in hits] == ["tagged"]

    store.set_context(key="100%_done", value="v", updated_by="antigravity")
    store.set_context(key="100xxdone", value="v", updated_by="antigravity")
    assert [e["key"] for e in store.list_context(query="100%_")] == ["100%_done"]


def test_context_refs_with_colons_and_artifact_authorship(tmp_path: Path) -> None:
    store = BridgeStore(db_path=tmp_path / "bridge.db")
    store.set_context(key="api", value="ns-value", updated_by="antigravity", namespace="sprint")
    store.set_context(key="url:prod", value="default-value", updated_by="antigravity")

    assert store.resolve_context_ref("sprint:api")["value"] == "ns-value"
    assert store.resolve_context_ref("url:prod")["value"] == "default-value"
    assert store.resolve_context_ref("nope:missing") is None

    store.save_artifact(name="spec.md", content="v1", created_by="claude_cowork")
    second = store.save_artifact(name="spec.md", content="v2", created_by="antigravity")
    assert second["created_by"] == "claude_cowork"
    assert second["updated_by"] == "antigravity"
    assert store.read_artifact("spec.md")["content"] == "v2"


def test_detect_backends_without_google_package(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util as iu

    from cowork_antigravity_connector import runner

    def _raise(name: str, *args: object, **kwargs: object) -> None:
        raise ModuleNotFoundError("No module named 'google'")

    monkeypatch.setattr(iu, "find_spec", _raise)
    status = runner.detect_backends()
    assert status["sdk_installed"] is False
    assert status["sdk_ready"] is False


@pytest.mark.asyncio
async def test_http_auth_middleware_rejects_missing_or_wrong_token() -> None:
    from cowork_antigravity_connector.server import BearerTokenMiddleware

    reached: list[bool] = []

    async def inner(scope, receive, send):  # type: ignore[no-untyped-def]
        reached.append(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerTokenMiddleware(inner, "s" * 40)

    async def call(headers: list[tuple[bytes, bytes]]) -> int:
        sent: list[dict] = []

        async def send(msg):  # type: ignore[no-untyped-def]
            sent.append(msg)

        async def receive():  # type: ignore[no-untyped-def]
            return {"type": "http.request", "body": b""}

        await app({"type": "http", "headers": headers}, receive, send)
        return sent[0]["status"]

    assert await call([]) == 401
    assert await call([(b"authorization", b"Bearer wrong")]) == 401
    assert reached == []
    assert await call([(b"authorization", b"Bearer " + b"s" * 40)]) == 200
    assert reached == [True]


def test_parse_agy_stream_json_tool_using_runs() -> None:
    from cowork_antigravity_connector.runner import parse_cli_output

    ndjson = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "conv-stream-42"}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_index": 1,
                    "status": "DONE",
                    "tool_info": {"name": "run_command", "parameters": {"cmd": "pwd"}},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_index": 2,
                    "step_type": "agent_response",
                    "status": "ACTIVE",
                    "text_delta": "Found folder ",
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_index": 2,
                    "step_type": "agent_response",
                    "status": "ACTIVE",
                    "text_delta": "whatsapp-sunset-video.",
                }
            ),
            # Simulate a tool-using run where terminal result has empty response
            json.dumps({"event": "result", "conversation_id": "conv-stream-42", "response": ""}),
        ]
    )
    parsed = parse_cli_output(ndjson)
    assert parsed.session_id == "conv-stream-42"
    assert parsed.text == "Found folder whatsapp-sunset-video."
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0]["name"] == "run_command"
    assert parsed.error is None


def test_parse_official_nested_agy_stream_json() -> None:
    """Verify exact nested payload keys from agy --output-format stream-json docs."""
    from cowork_antigravity_connector.runner import parse_cli_output

    ndjson = "\n".join(
        [
            json.dumps({"event": "init", "init": {"conversation_id": "nested-conv-7"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "nested-conv-7",
                        "step_index": 0,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "find_by_name",
                        "tool_info": {"name": "find_by_name", "parameters": {"pattern": "*"}},
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "nested-conv-7",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Hello ",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "nested-conv-7",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "world!",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "nested-conv-7",
                        "status": "SUCCESS",
                        "response": "Hello world! Full summary here.",
                    },
                }
            ),
        ]
    )
    parsed = parse_cli_output(ndjson)
    assert parsed.session_id == "nested-conv-7"
    assert parsed.text == "Hello world! Full summary here."
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0]["name"] == "find_by_name"
    assert parsed.error is None

    # Also verify non-terminal WAITING result reports a clear error
    waiting = json.dumps(
        {
            "event": "result",
            "result": {"conversation_id": "nested-conv-8", "status": "WAITING", "response": ""},
        }
    )
    parsed_wait = parse_cli_output(waiting)
    assert parsed_wait.session_id == "nested-conv-8"
    assert parsed_wait.error is not None
    assert "waiting" in parsed_wait.error.lower()


@pytest.mark.asyncio
async def test_direct_plain_english_mcp_both_directions(tmp_path: Path) -> None:
    """Verify default direct mode exposes clean ask_* + check_*_job tools and logs runs."""
    db_path = tmp_path / "direct.db"
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'agy-1'}))\n"
        "print(json.dumps({'event': 'result', 'response': 'Hello from Antigravity!', 'conversation_id': 'agy-1'}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'result': 'Hello from Claude!', 'session_id': 'claude-1'}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    base_env = dict(os.environ)

    # 1. Claude Desktop -> Antigravity
    claude_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "claude_cowork",
            "--db",
            str(db_path),
        ],
        env={**base_env, "ANTIGRAVITY_CLI_CMD": str(fake_agy)},
    )
    async with stdio_client(claude_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tool_names = {t.name for t in (await session.list_tools()).tools}
            assert tool_names == {"ask_antigravity", "check_antigravity_job", "connector_status"}

            res = await session.call_tool("ask_antigravity", {"prompt": "say hi"})
            payload = json.loads(res.content[0].text)
            assert payload["ok"] is True
            assert payload["status"] == "completed"
            assert payload["reply"] == "Hello from Antigravity!"
            assert payload["session_id"] == "agy-1"
            assert payload["job_id"].startswith("job_")
            assert Path(payload["log_paths"]["stdout"]).exists()

            status = json.loads((await session.call_tool("connector_status", {})).content[0].text)
            assert len(status["recent_runs"]) == 1
            assert status["recent_runs"][0]["job_id"] == payload["job_id"]

    # 2. Antigravity -> Claude
    agy_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "antigravity",
            "--db",
            str(db_path),
        ],
        env={**base_env, "CLAUDE_CLI_CMD": str(fake_claude)},
    )
    async with stdio_client(agy_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tool_names = {t.name for t in (await session.list_tools()).tools}
            assert tool_names == {"ask_claude", "check_claude_job", "connector_status"}

            res = await session.call_tool("ask_claude", {"prompt": "say hi"})
            payload = json.loads(res.content[0].text)
            assert payload["ok"] is True
            assert payload["status"] == "completed"
            assert payload["reply"] == "Hello from Claude!"
            assert payload["session_id"] == "claude-1"


@pytest.mark.asyncio
async def test_detached_background_job_survives_poll_and_tracks_created_files(
    tmp_path: Path,
) -> None:
    """Long tool-using build returns status='running' immediately and finishes detached."""
    db_path = tmp_path / "bg.db"
    workspace = tmp_path / "movies"
    workspace.mkdir()

    slow_agy = tmp_path / "slow_agy.py"
    slow_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, time\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'video-sess-1'}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_index': 1, 'status': 'DONE', "
        "'tool_info': {'name': 'write_to_file'}}), flush=True)\n"
        "time.sleep(1.5)\n"
        "out_dir = pathlib.Path('whatsapp-sunset-video')\n"
        "out_dir.mkdir(exist_ok=True)\n"
        "(out_dir / 'pitch.mp4').write_bytes(b'MP4DATA')\n"
        "print(json.dumps({'event': 'result', 'conversation_id': 'video-sess-1', "
        "'response': 'Rendered pitch.mp4 successfully.'}), flush=True)\n",
        encoding="utf-8",
    )
    slow_agy.chmod(0o755)

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "claude_cowork",
            "--db",
            str(db_path),
        ],
        env={**dict(os.environ), "ANTIGRAVITY_CLI_CMD": str(slow_agy)},
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # wait_seconds=0 simulates hitting the short wait limit before job completes
            started = json.loads(
                (
                    await session.call_tool(
                        "ask_antigravity",
                        {
                            "prompt": "Make the video",
                            "workspace_path": str(workspace),
                            "allow_writes": True,
                            "wait_seconds": 0,
                        },
                    )
                ).content[0].text
            )
            assert started["ok"] is True
            assert started["status"] == "running"
            job_id = started["job_id"]

            # Poll until done via check_antigravity_job
            finished = json.loads(
                (
                    await session.call_tool(
                        "check_antigravity_job",
                        {"job_id": job_id, "wait_seconds": 15},
                    )
                ).content[0].text
            )
            assert finished["ok"] is True
            assert finished["status"] == "completed"
            assert finished["reply"] == "Rendered pitch.mp4 successfully."
            assert finished["session_id"] == "video-sess-1"
            assert any("pitch.mp4" in p for p in finished["created_files"])
            assert finished["tool_calls"][0]["name"] == "write_to_file"

    # Verify persistent run log in SQLite bridge.db
    store = BridgeStore(db_path=db_path)
    logged = store.get_run(job_id)
    assert logged is not None
    assert logged["status"] == "completed"
    assert logged["exit_code"] == 0
    assert logged["duration_ms"] >= 1000


@pytest.mark.asyncio
async def test_detached_background_job_can_be_cancelled(tmp_path: Path) -> None:
    db_path = tmp_path / "cancel.db"
    hanging_agy = tmp_path / "hang_agy.py"
    hanging_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import time\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    hanging_agy.chmod(0o755)

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "claude_cowork",
            "--db",
            str(db_path),
        ],
        env={**dict(os.environ), "ANTIGRAVITY_CLI_CMD": str(hanging_agy)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            started = json.loads(
                (
                    await session.call_tool(
                        "ask_antigravity", {"prompt": "hang", "wait_seconds": 0}
                    )
                ).content[0].text
            )
            assert started["status"] == "running"
            cancelled = json.loads(
                (
                    await session.call_tool(
                        "check_antigravity_job",
                        {"job_id": started["job_id"], "cancel": True},
                    )
                ).content[0].text
            )
            assert cancelled["status"] == "cancelled"
            assert cancelled["ok"] is False


@pytest.mark.asyncio
async def test_optional_queue_mode_stdio_roundtrip(tmp_path: Path) -> None:
    """Optional --enable-queue flag keeps async handoff working if explicitly opted in."""
    db_path = tmp_path / "shared.db"
    artifacts_dir = tmp_path / "artifacts"

    cowork_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cowork_antigravity_connector.server",
            "--client",
            "claude_cowork",
            "--enable-queue",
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
            "--enable-queue",
            "--db",
            str(db_path),
            "--artifacts-dir",
            str(artifacts_dir),
        ],
    )

    async with stdio_client(cowork_params) as (read, write):
        async with ClientSession(read, write) as cowork:
            await cowork.initialize()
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
                    "context_keys": ["sprint:brief", "missing:key"],
                },
            )
            task_id = json.loads(send_res.content[0].text)["id"]

    async with stdio_client(agy_params) as (read, write):
        async with ClientSession(read, write) as agy:
            await agy.initialize()
            inbox = json.loads((await agy.call_tool("list_tasks", {"status": "pending"})).content[0].text)
            assert inbox["count"] == 1
            assert inbox["tasks"][0]["id"] == task_id

            detail = json.loads((await agy.call_tool("get_task", {"task_id": task_id})).content[0].text)
            assert detail["resolved_context"]["sprint:brief"] == "Build REST endpoint /health"
            assert detail["missing_context_keys"] == ["missing:key"]

            await agy.call_tool("claim_task", {"task_id": task_id})
            await agy.call_tool(
                "complete_task",
                {
                    "task_id": task_id,
                    "summary": "Added /health endpoint",
                    "result": "Endpoint implemented and tested.",
                },
            )

    async with stdio_client(cowork_params) as (read, write):
        async with ClientSession(read, write) as cowork:
            await cowork.initialize()
            final_task = json.loads((await cowork.call_tool("get_task", {"task_id": task_id})).content[0].text)
            assert final_task["status"] == "completed"
            assert final_task["result"] == "Endpoint implemented and tested."
