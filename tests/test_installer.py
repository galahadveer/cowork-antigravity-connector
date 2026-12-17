"""Tests for the cross-platform install.py script."""

from __future__ import annotations

import json
from pathlib import Path

import install


def test_install_merges_existing_configs_migrates_legacy_and_uninstalls(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    repo_dir = Path(__file__).resolve().parent.parent

    # Seed pre-existing MCP configs (including legacy bridge entries that should be cleaned up)
    agy_cfg = install.get_antigravity_mcp_config_path(home=fake_home)
    agy_cfg.parent.mkdir(parents=True, exist_ok=True)
    agy_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "existing-server": {"command": "echo"},
                    "cowork-bridge": {"command": "old"},
                }
            }
        ),
        encoding="utf-8",
    )

    legacy_skill = install.get_antigravity_skill_path(home=fake_home, skill_name="cowork-bridge")
    legacy_skill.parent.mkdir(parents=True, exist_ok=True)
    legacy_skill.write_text("old skill", encoding="utf-8")

    claude_cfg = install.get_claude_desktop_config_path(home=fake_home, system="Darwin")
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    claude_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "filesystem": {"command": "npx"},
                    "antigravity-bridge": {"command": "old"},
                }
            }
        ),
        encoding="utf-8",
    )

    actions = install.run_install(
        repo_dir=repo_dir,
        home=fake_home,
        system="Darwin",
        skip_venv=True,
        gemini_api_key="test-gemini-key",
        anthropic_api_key="test-anthropic-key",
    )

    agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
    assert "existing-server" in agy_data["mcpServers"]
    assert "cowork-bridge" not in agy_data["mcpServers"]
    assert agy_data["mcpServers"]["claude"]["args"] == ["--client", "antigravity"]
    assert agy_data["mcpServers"]["claude"]["env"]["ANTHROPIC_API_KEY"] == "test-anthropic-key"
    assert not legacy_skill.exists()

    claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert "filesystem" in claude_data["mcpServers"]
    assert "antigravity-bridge" not in claude_data["mcpServers"]
    assert claude_data["mcpServers"]["antigravity"]["args"] == ["--client", "claude_cowork"]
    assert claude_data["mcpServers"]["antigravity"]["env"]["GEMINI_API_KEY"] == "test-gemini-key"

    backups = list(agy_cfg.parent.glob("mcp_config.json.*.bak"))
    assert len(backups) == 1

    # A second install must keep the first timestamped backup rather than overwrite it.
    install.run_install(
        repo_dir=repo_dir,
        home=fake_home,
        system="Darwin",
        skip_venv=True,
    )
    assert len(list(agy_cfg.parent.glob("mcp_config.json.*.bak"))) == 2

    skill_path = Path(actions["antigravity_skill"])
    assert skill_path.exists()
    assert "ask-claude" in skill_path.read_text(encoding="utf-8")

    removed = install.run_uninstall(home=fake_home, system="Darwin")
    assert removed == {
        "removed_antigravity_mcp": True,
        "removed_claude_mcp": True,
        "removed_antigravity_skill": True,
    }

    assert "existing-server" in json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "claude" not in json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "filesystem" in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "antigravity" not in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert not skill_path.exists()


def test_redact_env_masks_secrets_but_keeps_paths() -> None:
    sample = {
        "mcpServers": {
            "antigravity": {
                "env": {
                    "ANTIGRAVITY_CLI_CMD": "/opt/homebrew/bin/agy",
                    "GEMINI_API_KEY": "secret-value",
                }
            }
        }
    }
    redacted = install._redact_env(sample)
    assert redacted["mcpServers"]["antigravity"]["env"]["ANTIGRAVITY_CLI_CMD"] == "/opt/homebrew/bin/agy"
    assert redacted["mcpServers"]["antigravity"]["env"]["GEMINI_API_KEY"] == "***"


def test_windows_config_path_resolution(tmp_path: Path) -> None:
    path = install.get_claude_desktop_config_path(
        home=tmp_path,
        system="Windows",
        appdata=str(tmp_path / "AppData" / "Roaming"),
    )
    assert path == tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
