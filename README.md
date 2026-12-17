# Claude ↔ Google Antigravity Direct Connector

Talk directly between **Claude** (Claude Desktop / Cowork) and **Google Antigravity** in **plain English** — no commands, no queues, no switching windows.

- **In Claude**, just write: *"Hey Antigravity, check my repo and explain how auth works."*
  → Automatically spins up a fresh Antigravity session and returns Antigravity's answer right in the same Claude chat.
- **In Antigravity**, just write: *"Hey Claude, turn this feature summary into a crisp launch email."*
  → Automatically spins up a fresh Claude session and returns Claude's answer right in the same Antigravity chat.

## How It Works

Each app connects to one local MCP tool (`ask_antigravity` in Claude, `ask_claude` in Antigravity):

```
Claude Desktop / Cowork  ── ask_antigravity ──►  agy -p (new session)  ──► reply back in same Claude chat
Google Antigravity       ── ask_claude      ──►  claude -p (new session) ──► reply back in same Antigravity chat
```

- **Claude → Antigravity** uses the Antigravity CLI (`agy -p`, signed in with your Antigravity account) and falls back to the `google-antigravity` Python SDK (`GEMINI_API_KEY`).
- **Antigravity → Claude** uses the official Claude CLI (`claude -p`, signed in with your Claude Pro/Max/Ultra/Team subscription) and falls back to the Anthropic Messages API (`ANTHROPIC_API_KEY`).
- Follow-up turns can optionally pass `continue_session_id` to continue the previous session; omitting it always creates a brand-new chat.

---

## Quick Setup (macOS / Linux / Windows)

### 1. Make sure both CLIs are installed and signed in once

- **Antigravity CLI (`agy`)** — install Antigravity CLI and run `agy` once to sign in.
- **Claude CLI (`claude`)** — uses your existing Claude subscription (no extra API billing):
  ```bash
  curl -fsSL https://claude.ai/install.sh | bash
  claude
  ```

### 2. Install the connector

```bash
git clone https://github.com/galahadveer/cowork-antigravity-connector.git
cd cowork-antigravity-connector
python3 install.py
```

`install.py` automatically:
1. Creates `.venv` and installs the connector.
2. Detects the full paths to `agy` and `claude` so macOS/Windows GUI apps always find them.
3. Safely merges `claude` into `~/.gemini/config/mcp_config.json` and installs the `ask-claude` skill.
4. Safely merges `antigravity` into Claude Desktop's `claude_desktop_config.json` (creating timestamped `.bak` backups first).

### 3. Restart both apps

- Fully quit and reopen **Claude Desktop** (`Cmd + Q` on macOS).
- Restart **Antigravity** (local session on **This computer**).

Then just talk naturally:
- In Claude: *"Hey Antigravity, summarize the files in ~/code/my-app"*
- In Antigravity: *"Hey Claude, write a 5-bullet executive brief based on this diff"*

### Useful installer flags

- `python3 install.py --dry-run` — preview changes without modifying files
- `python3 install.py --with-sdk` — also install `google-antigravity` Python SDK fallback
- `python3 install.py --gemini-api-key KEY` — store key in Claude Desktop MCP config (plain text; never read from env automatically)
- `python3 install.py --anthropic-api-key KEY` — store key in Antigravity MCP config as API fallback (plain text; never read from env automatically)
- `python3 install.py --enable-queue` — also enable optional async SQLite task queue / context / artifact tools
- `python3 install.py --uninstall` — cleanly remove connector entries and skill

---

## Security

Treat this connector as a local, single-user tool:

- **Read-only by default.** Both `ask_antigravity` and `ask_claude` run read-only (`--mode=plan` on `agy`, `--permission-mode plan` on `claude`) unless `allow_writes=true` is explicitly passed. Override flags with `ANTIGRAVITY_CLI_READONLY_ARGS`, `ANTIGRAVITY_CLI_WRITE_ARGS`, `CLAUDE_CLI_READONLY_ARGS`, or `CLAUDE_CLI_WRITE_ARGS`.
- **HTTP mode needs a token.** If you run `--transport streamable-http`, the server refuses to start unless `BRIDGE_AUTH_TOKEN` is set to a secret of at least 32 characters (`Authorization: Bearer <token>`). Keep it bound to `127.0.0.1`.
- **API keys.** Keys passed via `--gemini-api-key` or `--anthropic-api-key` are written in plain text to the MCP config. Prefer signing in with `agy` and `claude` CLIs instead.

---

## Development & Tests

```bash
uv pip install -e ".[dev]"
.venv/bin/pytest -v
```
