"""Detached background job worker for long-running Antigravity / Claude CLI tasks.

Spawned by `runner.start_cli_job()` in its own OS session (`start_new_session=True`),
redirecting CLI stdout and stderr directly to persistent log files under
`~/.cowork-antigravity-bridge/runs/<job_id>/`. Even if the parent MCP client
(such as Claude Desktop) cancels a tool call due to its own timeout, this worker
keeps running the CLI to completion and records the final parsed result in SQLite.
"""

from __future__ import annotations

import argparse
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path

from cowork_antigravity_connector.runner import (
    diff_workspace_snapshots,
    parse_cli_output,
    snapshot_workspace,
    trim_diagnostics,
)
from cowork_antigravity_connector.store import BridgeStore, utc_now_iso


def _stop_child(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if platform.system() != "Windows":
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                pass
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def execute_job(db_path: str, job_id: str, max_runtime: int) -> int:
    store = BridgeStore(db_path=db_path)
    run = store.get_run(job_id)
    if run is None:
        return 1

    cmd: list[str] = run["command"]
    cwd = run.get("workspace_path") or str(Path.home().resolve())
    stdout_path = Path(run["stdout_path"])
    stderr_path = Path(run["stderr_path"])
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)

    before_snap = snapshot_workspace(cwd)
    started_mono = time.monotonic()
    cancelled = False
    child_holder: list[subprocess.Popen[bytes]] = []

    def _on_term(_signum: int, _frame: object) -> None:
        nonlocal cancelled
        cancelled = True
        if child_holder:
            _stop_child(child_holder[0])

    signal.signal(signal.SIGTERM, _on_term)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, _on_term)

    try:
        with open(stdout_path, "wb") as out_f, open(stderr_path, "wb") as err_f:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
            )
            child_holder.append(proc)
            store.update_run(job_id, pid=proc.pid, worker_pid=os.getpid())

            timed_out = False
            try:
                exit_code = proc.wait(timeout=max(1, max_runtime))
            except subprocess.TimeoutExpired:
                timed_out = True
                _stop_child(proc)
                exit_code = proc.returncode if proc.returncode is not None else -1
    except Exception as exc:
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        store.update_run(
            job_id,
            status="failed",
            error=f"Failed to launch CLI process: {exc}",
            finished_at=utc_now_iso(),
            duration_ms=duration_ms,
        )
        return 1

    duration_ms = int((time.monotonic() - started_mono) * 1000)
    after_snap = snapshot_workspace(cwd)
    created_files = diff_workspace_snapshots(cwd, before_snap, after_snap)

    raw_out = stdout_path.read_text(encoding="utf-8", errors="replace")
    raw_err = stderr_path.read_text(encoding="utf-8", errors="replace")
    diagnostics = trim_diagnostics(raw_err)
    parsed = parse_cli_output(raw_out)

    if cancelled:
        status = "cancelled"
        error = "Cancelled by request."
        reply = parsed.text
    elif timed_out:
        status = "timed_out"
        error = f"CLI timed out after {max_runtime}s."
        reply = parsed.text
    elif exit_code != 0 or parsed.error:
        status = "failed"
        reply = parsed.text
        error = (
            parsed.error
            or diagnostics
            or parsed.text
            or f"CLI exited with status {exit_code}"
        )
    elif not parsed.text:
        # Never report success with an empty reply unless files were created (still surface warning!)
        if created_files:
            target_name = "Antigravity" if run["target"] == "antigravity" else "Claude"
            status = "completed"
            reply = (
                f"{target_name} finished without a text summary, but created/updated "
                f"{len(created_files)} file(s): {', '.join(created_files[:10])}"
            )
            error = None
        else:
            status = "failed"
            reply = ""
            tool_summary = ""
            if parsed.tool_calls:
                names = ", ".join(tc.get("name", "tool") for tc in parsed.tool_calls[:10])
                tool_summary = f" Tools called: [{names}]."
            if raw_out.strip():
                stdout_preview = trim_diagnostics(raw_out.strip()[-800:])
                stdout_hint = f" stdout ({len(raw_out)} bytes, tail): {stdout_preview}"
            else:
                stdout_hint = " stdout: empty"
            stderr_hint = f" stderr: {diagnostics}" if diagnostics else " stderr: empty"
            error = (
                f"CLI ({cmd[0]}) exited 0 with an empty reply.{tool_summary}"
                f"{stdout_hint};{stderr_hint}. "
                f"Check full logs at {stdout_path} and {stderr_path}."
            )
    else:
        status = "completed"
        reply = parsed.text
        error = None

    store.update_run(
        job_id,
        status=status,
        exit_code=exit_code,
        session_id=parsed.session_id,
        reply=reply,
        tool_calls=parsed.tool_calls,
        created_files=created_files,
        diagnostics=diagnostics,
        error=error,
        finished_at=utc_now_iso(),
        duration_ms=duration_ms,
    )
    return 0 if status == "completed" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Detached CLI job worker.")
    parser.add_argument("--db", required=True, help="Path to SQLite bridge.db")
    parser.add_argument("--job-id", required=True, help="Run ID in runs table")
    parser.add_argument("--max-runtime", type=int, default=1800, help="Hard timeout in seconds")
    args = parser.parse_args()
    sys.exit(execute_job(args.db, args.job_id, args.max_runtime))


if __name__ == "__main__":
    main()
