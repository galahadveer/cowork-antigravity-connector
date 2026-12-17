#!/usr/bin/env python3
"""Cross-platform installer for the direct Claude <-> Google Antigravity connector.

Installs the Python package into a local virtual environment and safely merges
direct MCP server entries into:
  - Google Antigravity: ~/.gemini/config/mcp_config.json (`claude` server + `ask-claude` skill)
  - Claude Desktop / Cowork: platform-specific claude_desktop_config.json (`antigravity` server)

Automatically discovers installed `agy` and `claude` CLI paths so macOS/Windows/Linux
GUI apps can launch them reliably even with minimal GUI PATH environments.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent
ANTIGRAVITY_SERVER_KEY = "claude"
CLAUDE_SERVER_KEY = "antigravity"
LEGACY_ANTIGRAVITY_KEYS = ("cowork-bridge",)
LEGACY_CLAUDE_KEYS = ("antigravity-bridge",)
SKILL_NAME = "ask-claude"
LEGACY_SKILL_NAMES = ("cowork-bridge",)


def _common_bin_dirs() -> list[Path]:
    home = Path.home()
    dirs = [
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".gemini" / "bin",
        home / ".antigravity" / "bin",
        home / ".gemini" / "antigravity" / "bin",
        home / ".claude" / "local",
        home / ".npm-global" / "bin",
        home / ".volta" / "bin",
        home / ".bun" / "bin",
        home / ".cargo" / "bin",
    ]
    nvm_versions = home / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        for node_dir in sorted(nvm_versions.iterdir(), reverse=True):
            dirs.append(node_dir / "bin")
    return dirs


def detect_cli_path(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in _common_bin_dirs():
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def get_venv_binary(repo_dir: Path, system: str | None = None) -> Path:
    sys_name = system or platform.system()
    if sys_name == "Windows":
        return repo_dir / ".venv" / "Scripts" / "cowork-antigravity-bridge.exe"
    return repo_dir / ".venv" / "bin" / "cowork-antigravity-bridge"


def get_antigravity_mcp_config_path(home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / ".gemini" / "config" / "mcp_config.json"


def get_antigravity_skill_path(home: Path | None = None, skill_name: str = SKILL_NAME) -> Path:
    base = home or Path.home()
    return base / ".gemini" / "config" / "skills" / skill_name / "SKILL.md"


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


def _redact_env(data: dict[str, Any]) -> dict[str, Any]:
    """Copy of a config with sensitive MCP server env values masked for printing."""
    redacted = json.loads(json.dumps(data))
    for entry in (redacted.get("mcpServers") or {}).values():
        if isinstance(entry, dict) and isinstance(entry.get("env"), dict):
            redacted_env: dict[str, Any] = {}
            for k, v in entry["env"].items():
                if v and any(tok in k.upper() for tok in ("KEY", "TOKEN", "SECRET", "PASS")):
                    redacted_env[k] = "***"
                else:
                    redacted_env[k] = v
            entry["env"] = redacted_env
    return redacted


def _backup_path(path: Path) -> Path:
    """Timestamped backup name that never overwrites an earlier backup."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.{stamp}.bak")
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{stamp}-{n}.bak")
        n += 1
    return candidate


def _write_json_config(path: Path, data: dict[str, Any], *, dry_run: bool = False) -> None:
    formatted = json.dumps(data, indent=2) + "\n"
    if dry_run:
        print(f"[dry-run] Would write {path}:\n{json.dumps(_redact_env(data), indent=2)}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = _backup_path(path)
        shutil.copy2(path, backup)
        print(f"Backed up {path} -> {backup}")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(formatted, encoding="utf-8")
    os.replace(tmp, path)


def merge_mcp_server(
    config_path: Path,
    server_key: str,
    server_entry: dict[str, Any],
    *,
    remove_keys: tuple[str, ...] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    data = _load_json_config(config_path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"'mcpServers' in {config_path} must be a JSON object")
    for old_key in remove_keys:
        servers.pop(old_key, None)
    servers[server_key] = server_entry
    _write_json_config(config_path, data, dry_run=dry_run)
    return data


def remove_mcp_server(
    config_path: Path,
    server_keys: tuple[str, ...],
    *,
    dry_run: bool = False,
) -> bool:
    if not config_path.exists():
        return False
    data = _load_json_config(config_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    removed = False
    for key in server_keys:
        if key in servers:
            del servers[key]
            removed = True
    if not removed:
        return False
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


def _remove_skill_file(skill_path: Path, *, dry_run: bool = False) -> bool:
    if not skill_path.exists():
        return False
    if dry_run:
        print(f"[dry-run] Would remove {skill_path}")
        return True
    skill_path.unlink()
    try:
        skill_path.parent.rmdir()
    except OSError:
        pass
    return True


def install_skill(repo_dir: Path, home: Path | None = None, *, dry_run: bool = False) -> Path:
    src = repo_dir / "configs" / "antigravity-skill" / "SKILL.md"
    dst = get_antigravity_skill_path(home=home)
    for legacy in LEGACY_SKILL_NAMES:
        _remove_skill_file(get_antigravity_skill_path(home=home, skill_name=legacy), dry_run=dry_run)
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
    anthropic_api_key: str | None = None,
    enable_queue: bool = False,
    skip_venv: bool = False,
    skip_antigravity: bool = False,
    skip_claude: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if skip_venv:
        binary = get_venv_binary(repo_dir, system=system)
    else:
        binary = install_venv(repo_dir, with_sdk=with_sdk, dry_run=dry_run)

    agy_cli = detect_cli_path("agy")
    claude_cli = detect_cli_path("claude")

    actions: dict[str, Any] = {
        "binary": str(binary),
        "detected_agy_cli": agy_cli,
        "detected_claude_cli": claude_cli,
    }

    extra_args = ["--enable-queue"] if enable_queue else []

    if not skip_antigravity:
        agy_cfg = get_antigravity_mcp_config_path(home=home)
        agy_env: dict[str, str] = {}
        if claude_cli:
            agy_env["CLAUDE_CLI_CMD"] = claude_cli
        if anthropic_api_key:
            agy_env["ANTHROPIC_API_KEY"] = anthropic_api_key
        agy_entry: dict[str, Any] = {
            "command": str(binary),
            "args": ["--client", "antigravity", *extra_args],
        }
        if agy_env:
            agy_entry["env"] = agy_env
        merge_mcp_server(
            agy_cfg,
            ANTIGRAVITY_SERVER_KEY,
            agy_entry,
            remove_keys=LEGACY_ANTIGRAVITY_KEYS,
            dry_run=dry_run,
        )
        skill_dst = install_skill(repo_dir, home=home, dry_run=dry_run)
        actions["antigravity_config"] = str(agy_cfg)
        actions["antigravity_skill"] = str(skill_dst)

    if not skip_claude:
        claude_cfg = get_claude_desktop_config_path(home=home, system=system)
        claude_env: dict[str, str] = {}
        if agy_cli:
            claude_env["ANTIGRAVITY_CLI_CMD"] = agy_cli
        if gemini_api_key:
            claude_env["GEMINI_API_KEY"] = gemini_api_key
        claude_entry: dict[str, Any] = {
            "command": str(binary),
            "args": ["--client", "claude_cowork", *extra_args],
        }
        if claude_env:
            claude_entry["env"] = claude_env
        merge_mcp_server(
            claude_cfg,
            CLAUDE_SERVER_KEY,
            claude_entry,
            remove_keys=LEGACY_CLAUDE_KEYS,
            dry_run=dry_run,
        )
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

    removed_agy = remove_mcp_server(
        agy_cfg, (ANTIGRAVITY_SERVER_KEY, *LEGACY_ANTIGRAVITY_KEYS), dry_run=dry_run
    )
    removed_claude = remove_mcp_server(
        claude_cfg, (CLAUDE_SERVER_KEY, *LEGACY_CLAUDE_KEYS), dry_run=dry_run
    )
    removed_skill = False
    for name in (SKILL_NAME, *LEGACY_SKILL_NAMES):
        if _remove_skill_file(get_antigravity_skill_path(home=home, skill_name=name), dry_run=dry_run):
            removed_skill = True

    return {
        "removed_antigravity_mcp": removed_agy,
        "removed_claude_mcp": removed_claude,
        "removed_antigravity_skill": removed_skill,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install the direct plain-English Claude <-> Antigravity MCP connector."
    )
    parser.add_argument(
        "--with-sdk",
        action="store_true",
        help="Also install the google-antigravity Python SDK as a fallback backend.",
    )
    parser.add_argument(
        "--gemini-api-key",
        default=None,
        help=(
            "Optional GEMINI_API_KEY to store in the Claude Desktop MCP entry. "
            "Only written when passed explicitly; stored in plain text."
        ),
    )
    parser.add_argument(
        "--anthropic-api-key",
        default=None,
        help=(
            "Optional ANTHROPIC_API_KEY to store in the Antigravity MCP entry as an API fallback. "
            "Only written when passed explicitly; stored in plain text."
        ),
    )
    parser.add_argument(
        "--enable-queue",
        action="store_true",
        help="Also enable the optional async SQLite task queue / context / artifact tools.",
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
        anthropic_api_key=args.anthropic_api_key,
        enable_queue=args.enable_queue,
        skip_antigravity=args.skip_antigravity,
        skip_claude=args.skip_claude,
        dry_run=args.dry_run,
    )
    if (args.gemini_api_key or args.anthropic_api_key) and not args.dry_run:
        print("\nWarning: API keys passed on the command line were written in plain text to the MCP config.")

    print("\nInstallation complete:")
    print(json.dumps(result, indent=2))

    if not result.get("detected_agy_cli"):
        print(
            "\nNote: Antigravity CLI (`agy`) was not found on PATH yet.\n"
            "  For Claude -> Antigravity direct chat, install the Antigravity CLI and run `agy` once to sign in."
        )
    if not result.get("detected_claude_cli") and not args.anthropic_api_key:
        print(
            "\nNote: Claude CLI (`claude`) was not found on PATH yet.\n"
            "  For Antigravity -> Claude direct chat (using your existing Claude subscription), run:\n"
            "    curl -fsSL https://claude.ai/install.sh | bash\n"
            "  then run `claude` once to sign in, and re-run `python3 install.py`."
        )

    print(
        "\nNext step: fully quit and reopen Claude Desktop (Cmd+Q) and restart Antigravity.\n"
        "Then just type in plain English:\n"
        '  - In Claude:      "Hey Antigravity, explain what is in ~/my-project"\n'
        '  - In Antigravity: "Hey Claude, draft a 3-bullet launch email for this feature"'
    )


if __name__ == "__main__":
    main()
