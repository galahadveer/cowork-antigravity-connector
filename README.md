# Claude ↔ Google Antigravity Direct Connector

Talk directly between **Claude** (Claude Desktop / Cowork) and **Google Antigravity** in **plain English** — no commands, no queues, no switching windows, and **no timeouts on long builds**.

- **In Claude**, just write: *"Hey Antigravity, build an animated explainer video in ~/Movies/whatsapp-sunset-video"*
  → Launches a detached Antigravity session (`agy --output-format stream-json -p`). Fast answers return right away; multi-minute builds keep running safely in the background while Claude checks `check_antigravity_job` until done, then returns the reply and created file paths right in the same chat.
- **In Antigravity**, just write: *"Hey Claude, turn this feature summary into a crisp launch email."*
  → Launches a detached Claude session (`claude -p --output-format json`) and returns Claude's answer right in the same Antigravity chat.

## How It Works

Each app gets two tiny tools (`ask_*` + `check_*_job`) plus `connector_status`:

```
Claude Desktop / Cowork ── ask_antigravity / check_antigravity_job ──► detached job_worker ──► agy --output-format stream-json -p
Google Antigravity      ── ask_claude      / check_claude_job      ──► detached job_worker ──► claude -p --output-format json
```

- **Immune to Claude Desktop's MCP timeout:** Every CLI call runs inside a detached background process (`start_new_session=True`) writing directly to `~/.cowork-antigravity-bridge/runs/<job_id>/{stdout,stderr}.log`. `ask_*` and `check_*_job` wait up to 45s per call (capped at 55s), so long multi-minute builds are never cancelled.
- **Tool-using runs never silently vanish:** `agy` runs in `--output-format stream-json` mode, capturing `conversation_id` (`session_id`), live tool calls, streamed `agent_response` text, created/modified files, and `stderr` diagnostics. Empty replies with exit code 0 fail loudly with full diagnostics and log paths.
- **Persistent run history:** Every run is recorded in `~/.cowork-antigravity-bridge/bridge.db` (`runs` table) with command, exit code, duration, `session_id`, `created_files`, and log paths.
- **Safe default workspace:** Never runs in macOS `/`. When `workspace_path` is omitted, write runs default to `~/AntigravityWorkspace` (auto-created) and read-only runs default to `~` (override with `BRIDGE_DEFAULT_WORKSPACE`).

---

## Quick Setup (macOS / Linux / Windows)

### 1. Make sure both CLIs are installed and signed in once

- **Antigravity CLI (`agy`)** — install Antigravity CLI and run `agy` once to sign in.
- **Claude CLI (`claude`)** — uses your existing Claude subscription (no extra API billing):
  ```bash
  curl -fsSL https://claude.ai/install.sh | bash
  claude
  ```

### 2. Install or update the connector

```bash
git clone https://github.com/galahadveer/cowork-antigravity-connector.git
cd cowork-antigravity-connector
python3 install.py
```

*(Already cloned? Run `cd ~/cowork-antigravity-connector && git pull && python3 install.py`.)*

### 3. Restart both apps

- Fully quit and reopen **Claude Desktop** (`Cmd + Q` on macOS).
- Restart **Antigravity** (local session on **This computer**).

### Useful installer flags

- `python3 install.py --dry-run` — preview changes without modifying files
- `python3 install.py --with-sdk` — also install `google-antigravity` Python SDK fallback
- `python3 install.py --gemini-api-key KEY` — store key in Claude Desktop MCP config (plain text; never read from env automatically)
- `python3 install.py --anthropic-api-key KEY` — store key in Antigravity MCP config as API fallback (plain text; never read from env automatically)
- `python3 install.py --enable-queue` — also enable optional async SQLite task queue / context / artifact tools
- `python3 install.py --uninstall` — cleanly remove connector entries and skill

---

## Security & Headless Permissions

Treat this connector as a local, single-user tool:

- **Read-only by default.** Both `ask_antigravity` and `ask_claude` run read-only (`--mode=plan` on `agy`, `--permission-mode plan` on `claude`) unless `allow_writes=true` is explicitly passed.
- **Antigravity CLI write permissions:** When `allow_writes=true`, `agy` runs with `--mode=auto` (override via `ANTIGRAVITY_CLI_WRITE_ARGS`). On business/Workspace accounts where `auto` mode isn't available, `agy` falls back to `default` mode and soft-denies shell commands in headless mode (which now appear clearly in `diagnostics`). In that case, configure scoped `permissions.allow` rules in `~/.gemini/antigravity-cli/settings.json` or set `ANTIGRAVITY_CLI_WRITE_ARGS="--mode=accept-edits"`.
- **HTTP mode needs a token.** If you run `--transport streamable-http`, the server refuses to start unless `BRIDGE_AUTH_TOKEN` is set to a secret of at least 32 characters (`Authorization: Bearer <token>`). Keep it bound to `127.0.0.1`.
- **API keys.** Keys passed via `--gemini-api-key` or `--anthropic-api-key` are written in plain text to the MCP config. Prefer signing in with `agy` and `claude` CLIs instead.

---

## Development & Tests

```bash
uv pip install -e ".[dev]"
.venv/bin/pytest -v
```
