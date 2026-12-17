#!/usr/bin/env python3
"""Cross-platform installer for the Claude Cowork <-> Google Antigravity MCP connector.

Installs the Python package into a local virtual environment and safely merges
MCP server entries into:
  - Google Antigravity: ~/.gemini/config/mcp_config.json (+ cowork-bridge skill)
  - Claude Desktop / Cowork: platform-specific claude_desktop_config.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent
ANTIGRAVITY_SERVER_KEY = "cowork-bridge"
CLAUDE_SERVER_KEY = "antigravity-bridge"
SKILL_NAME = "cowork-bridge"


def get_venv_binary(repo_dir: Path, system: str | None = None) -> Path:
    sys_name = system or platform.system()
    if sys_name == "Windows":
        return repo_dir / ".venv" / "Scripts" / "cowork-antigravity-bridge.exe"
    return repo_dir / ".venv" / "bin" / "cowork-antigravity-bridge"


def get_antigravity_mcp_config_path(home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / ".gemini" / "config" / "mcp_config.json"


def get_antigravity_skill_path(home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md"


def get_claude_desktop_config_path(
    home: Path | None = None,
    system: str | None = None,
    appdata: str | None = None,
) -> Path:
    base = home or Path.home()
    sys_name = system or platform.system()
    if sys_name == "Darwin":
        return base / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys_name == "Windows":
        app_dir = appdata or os.environ.get("APPDATA")
        if app_dir:
            return Path(app_dir) / "Claude" / "claude_desktop_config.json"
        return base / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    return base / ".config" / "Claude" / "claude_desktop_config.json"


def _load_json_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}, found {type(data).__name__}")
    return data


def _write_json_config(path: Path, data: dict[str, Any], *, dry_run: bool = False) -> None:
    formatted = json.dumps(data, indent=2) + "\n"
    if dry_run:
        print(f"[dry-run] Would write {path}:\n{formatted}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
    path.write_text(formatted, encoding="utf-8")


def merge_mcp_server(
    config_path: Path,
    server_key: str,
    server_entry: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    data = _load_json_config(config_path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"'mcpServers' in {config_path} must be a JSON object")
    servers[server_key] = server_entry
    _write_json_config(config_path, data, dry_run=dry_run)
    return data


def remove_mcp_server(
    config_path: Path,
    server_key: str,
    *,
    dry_run: bool = False,
) -> bool:
    if not config_path.exists():
        return False
    data = _load_json_config(config_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or server_key not in servers:
        return False
    del servers[server_key]
    _write_json_config(config_path, data, dry_run=dry_run)
    return True


def install_venv(repo_dir: Path, *, with_sdk: bool = False, dry_run: bool = False) -> Path:
    venv_dir = repo_dir / ".venv"
    extras = ".[antigravity]" if with_sdk else "."
    uv_bin = shutil.which("uv")

    if uv_bin:
        cmds = [
            [uv_bin, "venv", str(venv_dir)],
            [uv_bin, "pip", "install", "--python", str(venv_dir), "-e", extras],
        ]
    else:
        py_in_venv = (
            venv_dir / "Scripts" / "python.exe"
            if platform.system() == "Windows"
            else venv_dir / "bin" / "python"
        )
        cmds = [
            [sys.executable, "-m", "venv", str(venv_dir)],
            [str(py_in_venv), "-m", "pip", "install", "-e", extras],
        ]

    for cmd in cmds:
        if dry_run:
            print(f"[dry-run] Would run: {' '.join(cmd)}")
        else:
            print(f"Running: {' '.join(cmd)}")
            subprocess.run(cmd, cwd=str(repo_dir), check=True)

    return get_venv_binary(repo_dir)


def install_skill(repo_dir: Path, home: Path | None = None, *, dry_run: bool = False) -> Path:
    src = repo_dir / "configs" / "antigravity-skill" / "SKILL.md"
    dst = get_antigravity_skill_path(home=home)
    if dry_run:
        print(f"[dry-run] Would copy {src} -> {dst}")
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return dst


def run_install(
    *,
    repo_dir: Path = REPO_DIR,
    home: Path | None = None,
    system: str | None = None,
    with_sdk: bool = False,
    gemini_api_key: str | None = None,
    skip_venv: bool = False,
    skip_antigravity: bool = False,
    skip_claude: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if skip_venv:
        binary = get_venv_binary(repo_dir, system=system)
    else:
        binary = install_venv(repo_dir, with_sdk=with_sdk, dry_run=dry_run)

    actions: dict[str, Any] = {"binary": str(binary)}

    if not skip_antigravity:
        agy_cfg = get_antigravity_mcp_config_path(home=home)
        agy_entry: dict[str, Any] = {
            "command": str(binary),
            "args": ["--client", "antigravity"],
        }
        merge_mcp_server(agy_cfg, ANTIGRAVITY_SERVER_KEY, agy_entry, dry_run=dry_run)
        skill_dst = install_skill(repo_dir, home=home, dry_run=dry_run)
        actions["antigravity_config"] = str(agy_cfg)
        actions["antigravity_skill"] = str(skill_dst)

    if not skip_claude:
        claude_cfg = get_claude_desktop_config_path(home=home, system=system)
        claude_entry: dict[str, Any] = {
            "command": str(binary),
            "args": ["--client", "claude_cowork"],
        }
        if gemini_api_key:
            claude_entry["env"] = {"GEMINI_API_KEY": gemini_api_key}
        merge_mcp_server(claude_cfg, CLAUDE_SERVER_KEY, claude_entry, dry_run=dry_run)
        actions["claude_config"] = str(claude_cfg)

    if not dry_run and not skip_venv and binary.exists():
        subprocess.run([str(binary), "--help"], check=True, stdout=subprocess.DEVNULL)
        actions["verified"] = True

    return actions


def run_uninstall(
    *,
    home: Path | None = None,
    system: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    agy_cfg = get_antigravity_mcp_config_path(home=home)
    claude_cfg = get_claude_desktop_config_path(home=home, system=system)
    skill_path = get_antigravity_skill_path(home=home)

    removed_agy = remove_mcp_server(agy_cfg, ANTIGRAVITY_SERVER_KEY, dry_run=dry_run)
    removed_claude = remove_mcp_server(claude_cfg, CLAUDE_SERVER_KEY, dry_run=dry_run)
    removed_skill = False
    if skill_path.exists():
        if dry_run:
            print(f"[dry-run] Would remove {skill_path}")
        else:
            skill_path.unlink()
        removed_skill = True

    return {
        "removed_antigravity_mcp": removed_agy,
        "removed_claude_mcp": removed_claude,
        "removed_antigravity_skill": removed_skill,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install the Claude Cowork <-> Antigravity local MCP connector."
    )
    parser.add_argument(
        "--with-sdk",
        action="store_true",
        help="Also install the google-antigravity Python SDK for direct synchronous delegation.",
    )
    parser.add_argument(
        "--gemini-api-key",
        default=os.environ.get("GEMINI_API_KEY"),
        help="Optional GEMINI_API_KEY to pass to the Claude Cowork MCP server entry.",
    )
    parser.add_argument(
        "--skip-antigravity",
        action="store_true",
        help="Skip configuring ~/.gemini/config/mcp_config.json and the Antigravity skill.",
    )
    parser.add_argument(
        "--skip-claude",
        action="store_true",
        help="Skip configuring Claude Desktop / Cowork's claude_desktop_config.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing files or installing packages.",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove connector entries from Antigravity and Claude Desktop configs.",
    )
    args = parser.parse_args()

    if args.uninstall:
        result = run_uninstall(dry_run=args.dry_run)
        print(json.dumps(result, indent=2))
        return

    result = run_install(
        with_sdk=args.with_sdk,
        gemini_api_key=args.gemini_api_key,
        skip_antigravity=args.skip_antigravity,
        skip_claude=args.skip_claude,
        dry_run=args.dry_run,
    )
    print("\nInstallation complete:")
    print(json.dumps(result, indent=2))
    print("\nNext step: restart Claude Desktop (Cowork) and reload Antigravity MCP servers.")


if __name__ == "__main__":
    main()
