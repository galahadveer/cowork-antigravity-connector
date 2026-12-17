"""SQLite-backed shared state store for the Claude Cowork <-> Antigravity bridge.

Uses SQLite in WAL mode with busy timeouts so multiple local stdio MCP server
processes (one spawned by Claude Cowork, one by Antigravity) can safely read
and write concurrently.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

VALID_CLIENTS = ("claude_cowork", "antigravity")
VALID_TASK_STATUSES = ("pending", "in_progress", "completed", "failed", "cancelled")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")

_SAFE_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_bridge_dir() -> Path:
    env_dir = os.environ.get("BRIDGE_HOME")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".cowork-antigravity-bridge").resolve()


class BridgeStore:
    """Shared local store for tasks, context entries, and handoff artifacts."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        artifacts_dir: Path | str | None = None,
    ) -> None:
        base_dir = default_bridge_dir()
        self.db_path = Path(db_path).expanduser().resolve() if db_path else base_dir / "bridge.db"
        self.artifacts_dir = (
            Path(artifacts_dir).expanduser().resolve()
            if artifacts_dir
            else self.db_path.parent / "artifacts"
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = (self.db_path.parent / "runs").resolve()
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=15000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    instructions TEXT NOT NULL,
                    source TEXT NOT NULL,
                    target TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    workspace_path TEXT,
                    context_keys TEXT NOT NULL DEFAULT '[]',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    claimed_by TEXT,
                    summary TEXT,
                    result TEXT,
                    artifacts TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_target_status
                    ON tasks(target, status, created_at);

                CREATE TABLE IF NOT EXISTS context_entries (
                    namespace TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    updated_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (namespace, key)
                );

                CREATE TABLE IF NOT EXISTS artifacts (
                    name TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT 'text/markdown',
                    size_bytes INTEGER NOT NULL,
                    task_id TEXT,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    client TEXT NOT NULL,
                    target TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    command TEXT NOT NULL DEFAULT '[]',
                    workspace_path TEXT,
                    allow_writes INTEGER NOT NULL DEFAULT 0,
                    pid INTEGER,
                    worker_pid INTEGER,
                    status TEXT NOT NULL DEFAULT 'running',
                    exit_code INTEGER,
                    session_id TEXT,
                    reply TEXT NOT NULL DEFAULT '',
                    tool_calls TEXT NOT NULL DEFAULT '[]',
                    created_files TEXT NOT NULL DEFAULT '[]',
                    diagnostics TEXT,
                    error TEXT,
                    stdout_path TEXT,
                    stderr_path TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_runs_started_at
                    ON runs(started_at DESC);
                """
            )
            # Migration for databases created by v0.1.0: track who last overwrote an artifact.
            artifact_cols = {r["name"] for r in conn.execute("PRAGMA table_info(artifacts)")}
            if "updated_by" not in artifact_cols:
                conn.execute("ALTER TABLE artifacts ADD COLUMN updated_by TEXT")
                conn.execute("UPDATE artifacts SET updated_by = created_by WHERE updated_by IS NULL")

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "instructions": row["instructions"],
            "source": row["source"],
            "target": row["target"],
            "status": row["status"],
            "priority": row["priority"],
            "workspace_path": row["workspace_path"],
            "context_keys": json.loads(row["context_keys"]),
            "metadata": json.loads(row["metadata"]),
            "claimed_by": row["claimed_by"],
            "summary": row["summary"],
            "result": row["result"],
            "artifacts": json.loads(row["artifacts"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def create_task(
        self,
        *,
        title: str,
        instructions: str,
        source: str,
        target: str,
        priority: str = "normal",
        workspace_path: str | None = None,
        context_keys: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if target not in VALID_CLIENTS:
            raise ValueError(f"target must be one of {VALID_CLIENTS}, got {target!r}")
        if priority not in VALID_PRIORITIES:
            raise ValueError(f"priority must be one of {VALID_PRIORITIES}, got {priority!r}")

        task_id = f"task_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, title, instructions, source, target, status, priority,
                    workspace_path, context_keys, metadata, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    title.strip(),
                    instructions,
                    source,
                    target,
                    priority,
                    workspace_path,
                    json.dumps(context_keys or []),
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row is not None
        return self._row_to_task(row)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def list_tasks(
        self,
        *,
        target: str | None = None,
        source: str | None = None,
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if target and target != "all":
            if target not in VALID_CLIENTS:
                raise ValueError(f"target must be one of {VALID_CLIENTS} or 'all'")
            clauses.append("target = ?")
            params.append(target)
        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)
        if status and status != "all":
            if status not in VALID_TASK_STATUSES:
                raise ValueError(f"status must be one of {VALID_TASK_STATUSES} or 'all'")
            clauses.append("status = ?")
            params.append(status)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 200))
        query = f"""
            SELECT * FROM tasks
            {where}
            ORDER BY
                CASE priority
                    WHEN 'urgent' THEN 0
                    WHEN 'high' THEN 1
                    WHEN 'normal' THEN 2
                    ELSE 3
                END,
                created_at DESC
            LIMIT ?
        """
        params.append(safe_limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_task(r) for r in rows]

    def claim_task(self, task_id: str, claimed_by: str) -> dict[str, Any]:
        """Atomically claim a task.

        Succeeds if the task is pending, or already in progress for the same
        claimant (idempotent re-claim). Two agents racing for one task cannot
        both win: the check and the update are a single UPDATE statement.
        """
        now = utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = 'in_progress', claimed_by = ?, updated_at = ?
                WHERE id = ?
                  AND (status = 'pending'
                       OR (status = 'in_progress' AND claimed_by = ?))
                """,
                (claimed_by, now, task_id, claimed_by),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if cursor.rowcount == 0:
                if row["status"] == "in_progress":
                    raise ValueError(
                        f"Task {task_id} is already claimed by {row['claimed_by']!r}"
                    )
                raise ValueError(
                    f"Cannot claim task {task_id} with status {row['status']!r}"
                )
        return self._row_to_task(row)

    def complete_task(
        self,
        task_id: str,
        *,
        result: str,
        summary: str | None = None,
        artifacts: list[str] | None = None,
        status: str = "completed",
        completed_by: str | None = None,
    ) -> dict[str, Any]:
        """Finish a task.

        Only open tasks (pending / in_progress) can be finished, so a completed
        or cancelled result is never overwritten. If the task has been claimed,
        only the claimant may complete or fail it; either side may cancel.
        """
        if status not in ("completed", "failed", "cancelled"):
            raise ValueError("status must be 'completed', 'failed', or 'cancelled'")
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if row["status"] not in ("pending", "in_progress"):
                raise ValueError(
                    f"Task {task_id} is already {row['status']!r} and cannot be changed"
                )
            if (
                completed_by is not None
                and status != "cancelled"
                and row["claimed_by"] is not None
                and row["claimed_by"] != completed_by
            ):
                raise ValueError(
                    f"Task {task_id} is claimed by {row['claimed_by']!r}; "
                    f"{completed_by!r} cannot mark it {status!r}"
                )
            existing_artifacts = json.loads(row["artifacts"])
            merged_artifacts = list(dict.fromkeys(existing_artifacts + (artifacts or [])))
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = ?, summary = ?, result = ?, artifacts = ?,
                    updated_at = ?, completed_at = ?
                WHERE id = ? AND status IN ('pending', 'in_progress')
                """,
                (
                    status,
                    summary,
                    result,
                    json.dumps(merged_artifacts),
                    now,
                    now,
                    task_id,
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Task {task_id} was closed by another agent")
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert updated is not None
        return self._row_to_task(updated)

    # ------------------------------------------------------------------
    # Shared Context
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_context(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "namespace": row["namespace"],
            "key": row["key"],
            "value": row["value"],
            "tags": json.loads(row["tags"]),
            "updated_by": row["updated_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def set_context(
        self,
        *,
        key: str,
        value: str,
        updated_by: str,
        namespace: str = "default",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        clean_ns = namespace.strip() or "default"
        clean_key = key.strip()
        if not clean_key:
            raise ValueError("key cannot be empty")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO context_entries (
                    namespace, key, value, tags, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET
                    value = excluded.value,
                    tags = excluded.tags,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_ns,
                    clean_key,
                    value,
                    json.dumps(tags or []),
                    updated_by,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM context_entries WHERE namespace = ? AND key = ?",
                (clean_ns, clean_key),
            ).fetchone()
        assert row is not None
        return self._row_to_context(row)

    def get_context(self, key: str, namespace: str = "default") -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM context_entries WHERE namespace = ? AND key = ?",
                (namespace.strip() or "default", key.strip()),
            ).fetchone()
        return self._row_to_context(row) if row else None

    def list_context(
        self,
        *,
        namespace: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace.strip())
        if tag:
            # Filter in SQL so LIMIT applies to matching rows, not to all rows.
            clauses.append("EXISTS (SELECT 1 FROM json_each(context_entries.tags) WHERE value = ?)")
            params.append(tag)
        if query:
            clauses.append("(key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\')")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            params.extend([like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 200))
        sql = f"""
            SELECT * FROM context_entries
            {where}
            ORDER BY updated_at DESC
            LIMIT ?
        """
        params.append(safe_limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_context(r) for r in rows]

    def resolve_context_ref(self, ref: str) -> dict[str, Any] | None:
        """Resolve a task context reference.

        A reference is either `key` (default namespace) or `namespace:key`.
        Keys that themselves contain ':' in the default namespace still resolve,
        because the whole string is tried as a default-namespace key as a fallback.
        """
        ns, sep, key = ref.partition(":")
        if sep and ns and key:
            entry = self.get_context(key, namespace=ns)
            if entry is not None:
                return entry
        return self.get_context(ref)

    def delete_context(self, key: str, namespace: str = "default") -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM context_entries WHERE namespace = ? AND key = ?",
                (namespace.strip() or "default", key.strip()),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Artifacts
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_artifact_name(name: str) -> str:
        clean = name.strip()
        if not _SAFE_ARTIFACT_NAME_RE.match(clean) or ".." in clean:
            raise ValueError(
                f"Invalid artifact name {name!r}. Use letters, digits, '.', '_', or '-' only."
            )
        return clean

    @staticmethod
    def _row_to_artifact(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "name": row["name"],
            "path": row["path"],
            "mime_type": row["mime_type"],
            "size_bytes": row["size_bytes"],
            "task_id": row["task_id"],
            "created_by": row["created_by"],
            "updated_by": row["updated_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def save_artifact(
        self,
        *,
        name: str,
        content: str,
        created_by: str,
        mime_type: str = "text/markdown",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        safe_name = self._validate_artifact_name(name)
        target_path = (self.artifacts_dir / safe_name).resolve()
        if target_path.parent != self.artifacts_dir:
            raise ValueError(f"Invalid artifact path for {name!r}")

        data = content.encode("utf-8")
        # Write to a temp file then rename, so a reader never sees a half-written artifact.
        tmp_path = target_path.with_name(f".{safe_name}.tmp")
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target_path)
        now = utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (
                    name, path, mime_type, size_bytes, task_id,
                    created_by, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    path = excluded.path,
                    mime_type = excluded.mime_type,
                    size_bytes = excluded.size_bytes,
                    task_id = COALESCE(excluded.task_id, artifacts.task_id),
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (
                    safe_name,
                    str(target_path),
                    mime_type,
                    len(data),
                    task_id,
                    created_by,
                    created_by,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM artifacts WHERE name = ?", (safe_name,)
            ).fetchone()
        assert row is not None
        return self._row_to_artifact(row)

    def read_artifact(self, name: str) -> dict[str, Any] | None:
        safe_name = self._validate_artifact_name(name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE name = ?", (safe_name,)
            ).fetchone()
        if row is None:
            return None
        meta = self._row_to_artifact(row)
        # Never trust the stored path: always read from inside artifacts_dir.
        artifact_path = (self.artifacts_dir / safe_name).resolve()
        if artifact_path.parent != self.artifacts_dir:
            raise ValueError(f"Invalid artifact path for {name!r}")
        if not artifact_path.exists():
            raise FileNotFoundError(f"Artifact file missing on disk: {artifact_path}")
        meta["content"] = artifact_path.read_text(encoding="utf-8")
        return meta

    def list_artifacts(self, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 200))
        with self._connect() as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM artifacts WHERE task_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (task_id, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM artifacts ORDER BY updated_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
        return [self._row_to_artifact(r) for r in rows]

    # ------------------------------------------------------------------
    # Direct Run Logs & Background Jobs
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "client": row["client"],
            "target": row["target"],
            "backend": row["backend"],
            "prompt": row["prompt"],
            "command": json.loads(row["command"]),
            "workspace_path": row["workspace_path"],
            "allow_writes": bool(row["allow_writes"]),
            "pid": row["pid"],
            "worker_pid": row["worker_pid"],
            "status": row["status"],
            "exit_code": row["exit_code"],
            "session_id": row["session_id"],
            "reply": row["reply"],
            "tool_calls": json.loads(row["tool_calls"]),
            "created_files": json.loads(row["created_files"]),
            "diagnostics": row["diagnostics"],
            "error": row["error"],
            "stdout_path": row["stdout_path"],
            "stderr_path": row["stderr_path"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
        }

    def create_run(
        self,
        *,
        client: str,
        target: str,
        backend: str,
        prompt: str,
        command: list[str] | None = None,
        workspace_path: str | None = None,
        allow_writes: bool = False,
        status: str = "running",
        job_id: str | None = None,
    ) -> dict[str, Any]:
        run_id = job_id or f"job_{uuid.uuid4().hex[:10]}"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = str(run_dir / "stdout.log")
        stderr_path = str(run_dir / "stderr.log")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    id, client, target, backend, prompt, command, workspace_path,
                    allow_writes, status, stdout_path, stderr_path, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    client,
                    target,
                    backend,
                    prompt,
                    json.dumps(command or []),
                    workspace_path,
                    1 if allow_writes else 0,
                    status,
                    stdout_path,
                    stderr_path,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        assert row is not None
        return self._row_to_run(row)

    def update_run(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "backend",
            "command",
            "workspace_path",
            "pid",
            "worker_pid",
            "status",
            "exit_code",
            "session_id",
            "reply",
            "tool_calls",
            "created_files",
            "diagnostics",
            "error",
            "finished_at",
            "duration_ms",
        }
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Unsupported run field: {key!r}")
            if key in ("command", "tool_calls", "created_files"):
                value = json.dumps(value if value is not None else [])
            updates.append(f"{key} = ?")
            params.append(value)
        if not updates:
            return self.get_run(job_id)

        params.append(job_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(updates)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def get_run(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def list_runs(
        self,
        *,
        target: str | None = None,
        status: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if target:
            clauses.append("target = ?")
            params.append(target)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 100))
        params.append(safe_limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {where} ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_run(r) for r in rows]

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            task_counts: dict[str, dict[str, int]] = {
                c: {s: 0 for s in VALID_TASK_STATUSES} for c in VALID_CLIENTS
            }
            for row in conn.execute(
                "SELECT target, status, COUNT(*) AS cnt FROM tasks GROUP BY target, status"
            ):
                if row["target"] in task_counts and row["status"] in task_counts[row["target"]]:
                    task_counts[row["target"]][row["status"]] = row["cnt"]

            context_count = conn.execute("SELECT COUNT(*) FROM context_entries").fetchone()[0]
            artifact_count = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
            run_count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

        return {
            "db_path": str(self.db_path),
            "artifacts_dir": str(self.artifacts_dir),
            "runs_dir": str(self.runs_dir),
            "tasks": task_counts,
            "context_count": context_count,
            "artifact_count": artifact_count,
            "run_count": run_count,
        }
