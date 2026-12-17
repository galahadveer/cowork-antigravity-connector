---
name: cowork-bridge
description: Use when the user asks to check tasks from Claude Cowork, hand off work to Claude Cowork, or read/write shared context and artifacts across the Cowork-Antigravity MCP bridge.
---

# Claude Cowork ↔ Antigravity Bridge Workflow

When collaborating with Claude Cowork via the `cowork-bridge` MCP server:

## Picking Up Tasks from Claude Cowork
1. Call `list_tasks(target="antigravity", status="pending")` to see queued tasks.
2. Call `get_task(task_id=...)` to read full instructions and any resolved `context_keys`.
3. If the task references shared files, read them with `read_artifact(name=...)`.
4. Call `claim_task(task_id=...)` before starting work.
5. When finished, save any large report/diff with `save_artifact(...)` and call `complete_task(task_id=..., summary=..., result=..., artifacts=[...])`.

## Handing Off Work to Claude Cowork
1. Store any reusable notes, URLs, or decisions via `set_context(key=..., value=..., namespace=...)`.
2. Save larger specs, release notes, or summaries via `save_artifact(name=..., content=...)`.
3. Queue the task with `send_task(title=..., instructions=..., target="claude_cowork", context_keys=[...])`.
