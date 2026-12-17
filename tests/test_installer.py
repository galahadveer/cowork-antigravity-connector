"""Tests for the cross-platform install.py script."""

from __future__ import annotations

import json
from pathlib import Path

import install


def test_install_merges_existing_configs_and_uninstalls(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    repo_dir = Path(__file__).resolve().parent.parent

    # Seed pre-existing MCP configs to confirm they are preserved
    agy_cfg = install.get_antigravity_mcp_config_path(home=fake_home)
    agy_cfg.parent.mkdir(parents=True, exist_ok=True)
    agy_cfg.write_text(
        json.dumps({"mcpServers": {"existing-server": {"command": "echo"}}}),
        encoding="utf-8",
    )

    claude_cfg = install.get_claude_desktop_config_path(home=fake_home, system="Darwin")
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    claude_cfg.write_text(
        json.dumps({"mcpServers": {"filesystem": {"command": "npx"}}}),
        encoding="utf-8",
    )

    actions = install.run_install(
        repo_dir=repo_dir,
        home=fake_home,
        system="Darwin",
        skip_venv=True,
        gemini_api_key="test-key",
    )

    agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
    assert "existing-server" in agy_data["mcpServers"]
    assert agy_data["mcpServers"]["cowork-bridge"]["args"] == ["--client", "antigravity"]
    assert (agy_cfg.with_suffix(".json.bak")).exists()

    claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert "filesystem" in claude_data["mcpServers"]
    assert claude_data["mcpServers"]["antigravity-bridge"]["args"] == ["--client", "claude_cowork"]
    assert claude_data["mcpServers"]["antigravity-bridge"]["env"] == {"GEMINI_API_KEY": "test-key"}

    skill_path = Path(actions["antigravity_skill"])
    assert skill_path.exists()
    assert "cowork-bridge" in skill_path.read_text(encoding="utf-8")

    removed = install.run_uninstall(home=fake_home, system="Darwin")
    assert removed == {
        "removed_antigravity_mcp": True,
        "removed_claude_mcp": True,
        "removed_antigravity_skill": True,
    }

    # Existing unrelated servers must still be intact
    assert "existing-server" in json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "cowork-bridge" not in json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "filesystem" in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert not skill_path.exists()


def test_windows_config_path_resolution(tmp_path: Path) -> None:
    path = install.get_claude_desktop_config_path(
        home=tmp_path,
        system="Windows",
        appdata=str(tmp_path / "AppData" / "Roaming"),
    )
    assert path == tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
