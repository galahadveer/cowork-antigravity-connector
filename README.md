# Claude Cowork ↔ Google Antigravity Connector

A bidirectional local **Model Context Protocol (MCP)** hub in Python that connects **Claude Cowork** (Claude Desktop) and **Google Antigravity** (App, IDE, or `agy` CLI).

## How It Works

Both Claude Cowork and Antigravity connect to the same local Python MCP server (`cowork-antigravity-bridge`). Each client runs its own `stdio` process with its identity (`--client claude_cowork` or `--client antigravity`), backed by a shared **SQLite WAL database** and **artifacts directory** (`~/.cowork-antigravity-bridge/`).

```
┌──────────────────┐         stdio MCP          ┌─────────────────────────────┐
│  Claude Cowork   │◄──────────────────────────►│ cowork-antigravity-bridge   │
│ (Claude Desktop) │                            │   (--client claude_cowork)  │
└──────────────────┘                            └──────────────┬──────────────┘
                                                               │
                                                SQLite WAL + shared artifacts/
                                                (~/.cowork-antigravity-bridge/)
                                                               │
┌──────────────────┐         stdio MCP          ┌──────────────▼──────────────┐
│   Antigravity    │◄──────────────────────────►│ cowork-antigravity-bridge   │
│ (App / IDE / CLI)│                            │    (--client antigravity)   │
└──────────────────┘                            └─────────────────────────────┘
```

### Capabilities

- **Bidirectional Task Handoff**: `send_task`, `list_tasks`, `get_task`, `claim_task`, `complete_task`
- **Shared Context / Memory**: `set_context`, `get_context`, `list_context`, `delete_context` (namespaced & tagged)
- **Shared Artifacts (File Handoff)**: `save_artifact`, `read_artifact`, `list_artifacts`
- **Direct Antigravity Execution (Optional)**: `run_antigravity_task` lets Claude Cowork synchronously delegate a prompt to Antigravity via the `google-antigravity` Python SDK or `agy` CLI and automatically logs the run in the shared task history.
- **MCP Resources**: `bridge://status`, `bridge://tasks/pending`, `bridge://context`
- **Optional Streamable HTTP Mode**: Run `--transport streamable-http --port 8765` if you prefer a single local HTTP server (or want to expose it behind an HTTPS tunnel for remote Claude Cowork Custom Connectors).

---

## Installation

### One-Command Automated Setup (Recommended)

Run the cross-platform installer on the machine where Claude Desktop (Cowork) and Antigravity are installed:

```bash
cd cowork-antigravity-connector
python3 install.py
```

This creates `.venv`, installs the package, installs the `cowork-bridge` Antigravity skill, and safely merges the MCP entries into both `~/.gemini/config/mcp_config.json` and Claude Desktop's `claude_desktop_config.json` (creating `.bak` backups first).

Useful flags:
- `python3 install.py --dry-run` — preview changes without modifying files
- `python3 install.py --with-sdk` — also install `google-antigravity` for direct synchronous delegation
- `python3 install.py --uninstall` — cleanly remove the connector entries

### Manual Installation

```bash
cd cowork-antigravity-connector
uv venv
uv pip install -e .
```

Optional: enable direct synchronous execution via the Antigravity Python SDK:

```bash
uv pip install -e ".[antigravity]"
export GEMINI_API_KEY="your_api_key_here"
```

---

## Configuration

### 1. Connect Google Antigravity

Merge `configs/antigravity_mcp_config.json` into **`~/.gemini/config/mcp_config.json`** (replace `/ABSOLUTE/PATH/TO/cowork-antigravity-connector` with your actual path):

```json
{
  "mcpServers": {
    "cowork-bridge": {
      "command": "/ABSOLUTE/PATH/TO/cowork-antigravity-connector/.venv/bin/cowork-antigravity-bridge",
      "args": ["--client", "antigravity"]
    }
  }
}
```

Optional: copy `configs/antigravity-skill/` into `~/.gemini/config/skills/cowork-bridge/` (or `.agents/skills/cowork-bridge/` in your repo) so Antigravity automatically knows the handoff conventions.

### 2. Connect Claude Cowork (Claude Desktop)

Merge `configs/claude_desktop_config.json` into your Claude Desktop MCP configuration:

- **macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows**: `%APPDATA%\Claude\claude_desktop_config.json`
- **Linux**: `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "antigravity-bridge": {
      "command": "/ABSOLUTE/PATH/TO/cowork-antigravity-connector/.venv/bin/cowork-antigravity-bridge",
      "args": ["--client", "claude_cowork"],
      "env": {
        "GEMINI_API_KEY": ""
      }
    }
  }
}
```

Restart Claude Desktop so Cowork loads the local MCP server.

---

## Example Workflows

1. **Cowork → Antigravity (Async Handoff)**
   - In Claude Cowork: *"Save the Q4 API spec as an artifact `api-spec.md` and send a high-priority task to Antigravity to implement the `/v2/reports` endpoint in `/Users/me/code/backend`."*
   - In Antigravity: *"Check my pending tasks from Cowork, read `api-spec.md`, implement the endpoint, and mark the task complete with a summary."*
2. **Antigravity → Cowork (Research / Docs / Comms Handoff)**
   - In Antigravity: *"Save the release diff summary as `release-v1.4.md` and send a task to Claude Cowork to draft the customer changelog and slide deck."*
   - In Claude Cowork: *"Check my pending tasks from Antigravity and draft the changelog from `release-v1.4.md`."*
3. **Cowork → Antigravity (Direct Synchronous Run)**
   - In Claude Cowork: *"Use `run_antigravity_task` to analyze `/Users/me/code/backend` and explain how auth middleware works."*

---

## Development & Tests

```bash
uv pip install -e ".[dev]"
.venv/bin/pytest -v
```
