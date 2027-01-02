from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from serverpilot import cli, mcp_entry

runner = CliRunner()


def _set_temp_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.fixture(autouse=True)
def resolved_command(monkeypatch: pytest.MonkeyPatch) -> str:
    command = "/opt/serverpilot/bin/serverpilot-mcp"
    monkeypatch.setattr(
        "serverpilot.mcp_entry.shutil.which",
        lambda name: command if name == "serverpilot-mcp" else None,
    )
    return command


def test_cursor_registration_targets_the_client_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    registration = cli._mcp_registration("cursor", resolved_command)

    target = Path(registration["target"])
    assert target == tmp_path / ".cursor" / "mcp.json"
    assert registration["config"]["mcpServers"]["serverpilot"]["command"] == resolved_command


def test_antigravity_registration_targets_client_config_and_follows_shared_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    default_target = Path(cli._mcp_registration("antigravity", resolved_command)["target"])
    assert default_target == tmp_path / ".gemini" / "antigravity" / "mcp_config.json"

    shared = tmp_path / ".gemini" / "config" / "mcp_config.json"
    shared.parent.mkdir(parents=True)
    shared.write_text(json.dumps({"mcpServers": {"other": {"url": "https://example.invalid/mcp"}}}), encoding="utf-8")
    default_target.parent.mkdir(parents=True)
    default_target.symlink_to(shared)

    resolved_target = Path(cli._mcp_registration("antigravity", resolved_command)["target"])
    assert resolved_target == shared


def test_antigravity_registration_prefers_shared_config_dir_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    shared_dir = tmp_path / ".gemini" / "config"
    shared_dir.mkdir(parents=True)

    target = Path(cli._mcp_registration("antigravity", resolved_command)["target"])
    assert target == shared_dir / "mcp_config.json"


def test_antigravity_registration_keeps_regular_legacy_file_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    legacy = tmp_path / ".gemini" / "antigravity" / "mcp_config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("{}", encoding="utf-8")
    (tmp_path / ".gemini" / "config").mkdir(parents=True)

    target = Path(cli._mcp_registration("antigravity", resolved_command)["target"])
    assert target == legacy


def test_gemini_registration_targets_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    registration = cli._mcp_registration("gemini", resolved_command)

    assert Path(registration["target"]) == tmp_path / ".gemini" / "settings.json"
    assert registration["config"]["mcpServers"]["serverpilot"]["command"] == resolved_command


def test_opencode_registration_uses_v2_mcp_servers_and_respects_xdg_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    default_reg = cli._mcp_registration("opencode", resolved_command)
    assert Path(default_reg["target"]) == tmp_path / ".config" / "opencode" / "opencode.json"
    server = default_reg["config"]["mcp"]["servers"]["serverpilot"]
    assert server["type"] == "local"
    assert server["command"] == [resolved_command]
    assert "SERVERPILOT_URL" in server["environment"]

    xdg = tmp_path / "custom-xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    xdg_reg = cli._mcp_registration("opencode", resolved_command)
    assert Path(xdg_reg["target"]) == xdg / "opencode" / "opencode.json"


def test_codex_and_claude_register_through_their_own_cli(resolved_command: str) -> None:
    codex = cli._mcp_registration("codex", resolved_command)
    claude = cli._mcp_registration("claude", resolved_command)

    assert codex["command_line"][:4] == ["codex", "mcp", "add", "serverpilot"]
    assert codex["command_line"][-2:] == ["--", resolved_command]
    # Claude Code's --env takes several values, so the name must come before it.
    assert claude["command_line"][:6] == ["claude", "mcp", "add", "serverpilot", "--scope", "user"]
    assert claude["command_line"][-2:] == ["--", resolved_command]
    assert "--env" in claude["command_line"]


def test_every_client_receives_the_same_broker_url(resolved_command: str) -> None:
    # A client registered without the broker URL silently falls back to a
    # default that the other clients were told explicitly.
    entry = cli._mcp_server_entry(resolved_command)
    url = entry["env"]["SERVERPILOT_URL"]

    for client in cli.MCP_CLIENTS:
        registration = cli._mcp_registration(client, resolved_command)
        rendered = json.dumps(registration, ensure_ascii=False)
        assert url in rendered, client


def test_config_write_is_atomic_and_leaves_no_debris(tmp_path: Path, resolved_command: str) -> None:
    target = tmp_path / "mcp.json"
    target.write_text(json.dumps({"mcpServers": {"other": {"command": "/usr/bin/other"}}}), encoding="utf-8")

    cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    assert [path.name for path in tmp_path.iterdir()] == ["mcp.json"]
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["other"] == {
        "command": "/usr/bin/other"
    }


def test_install_keeps_other_servers_and_unrelated_keys(tmp_path: Path, resolved_command: str) -> None:
    target = tmp_path / "mcp.json"
    target.write_text(
        json.dumps({"mcpServers": {"other": {"command": "/usr/bin/other"}}, "theme": "dark"}),
        encoding="utf-8",
    )

    cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    document = json.loads(target.read_text(encoding="utf-8"))
    assert document["theme"] == "dark"
    assert document["mcpServers"]["other"] == {"command": "/usr/bin/other"}
    assert document["mcpServers"]["serverpilot"]["command"] == resolved_command


def test_install_creates_the_config_when_the_client_has_none(tmp_path: Path, resolved_command: str) -> None:
    target = tmp_path / "nested" / "mcp.json"

    cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    document = json.loads(target.read_text(encoding="utf-8"))
    assert list(document["mcpServers"]) == ["serverpilot"]


@pytest.mark.parametrize("content", ["{not json", "[]", '{"mcpServers": []}', '{"mcpServers": "bad"}'])
def test_install_refuses_to_overwrite_an_unreadable_config(
    tmp_path: Path, resolved_command: str, content: str
) -> None:
    target = tmp_path / "mcp.json"
    target.write_text(content, encoding="utf-8")

    with pytest.raises(typer.Exit):
        cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    assert target.read_text(encoding="utf-8") == content


def test_antigravity_dangling_arbitrary_symlink_is_not_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    legacy = tmp_path / ".gemini" / "antigravity" / "mcp_config.json"
    legacy.parent.mkdir(parents=True)
    legacy.symlink_to(tmp_path / "missing-outside.json")

    target = Path(cli._mcp_registration("antigravity", resolved_command)["target"])
    assert target == legacy
    result = runner.invoke(cli.app, ["mcp", "install", "--client", "antigravity"])
    assert result.exit_code == 1
    assert "refusing to replace symlink" in result.output
    assert legacy.is_symlink()
    assert not (tmp_path / ".gemini" / "config" / "mcp_config.json").exists()


def test_install_refuses_to_overwrite_non_utf8_config(
    tmp_path: Path, resolved_command: str
) -> None:
    target = tmp_path / "mcp.json"
    raw = b"\xff\xfe\x00not-utf8"
    target.write_bytes(raw)

    with pytest.raises(typer.Exit):
        cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    assert target.read_bytes() == raw


def test_install_refuses_to_replace_an_arbitrary_symlink(
    tmp_path: Path, resolved_command: str
) -> None:
    real_file = tmp_path / "outside.json"
    real_file.write_text('{"keep": true}\n', encoding="utf-8")
    link = tmp_path / "mcp.json"
    link.symlink_to(real_file)

    with pytest.raises(typer.Exit):
        cli._write_mcp_servers_config(link, cli._mcp_server_entry(resolved_command))

    assert link.is_symlink()
    assert real_file.read_text(encoding="utf-8") == '{"keep": true}\n'


@pytest.mark.skipif(
    os.name != "posix",
    reason="Windows has no POSIX mode bits for chmod to preserve",
)
def test_install_preserves_existing_json_config_mode(
    tmp_path: Path, resolved_command: str
) -> None:
    target = tmp_path / "settings.json"
    target.write_text("{}\n", encoding="utf-8")
    target.chmod(0o640)

    cli._write_mcp_servers_config(target, cli._mcp_server_entry(resolved_command))

    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_cli_mcp_install_antigravity_preserves_symlink_and_other_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    shared = tmp_path / ".gemini" / "config" / "mcp_config.json"
    shared.parent.mkdir(parents=True)
    shared.write_text(
        json.dumps({"mcpServers": {"other": {"url": "https://example.invalid/mcp"}}}),
        encoding="utf-8",
    )
    link = tmp_path / ".gemini" / "antigravity" / "mcp_config.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(shared)

    result = runner.invoke(cli.app, ["mcp", "install", "--client", "antigravity"])

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert link.resolve() == shared.resolve()
    document = json.loads(shared.read_text(encoding="utf-8"))
    assert document["mcpServers"]["other"] == {"url": "https://example.invalid/mcp"}
    assert document["mcpServers"]["serverpilot"]["command"] == resolved_command


def test_cli_mcp_install_gemini_merges_into_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    settings = tmp_path / ".gemini" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "theme": "Default",
                "mcpServers": {"other": {"command": "other-mcp", "args": ["serve"]}},
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(cli.app, ["mcp", "install", "--client", "gemini"])

    assert result.exit_code == 0, result.output
    document = json.loads(settings.read_text(encoding="utf-8"))
    assert document["theme"] == "Default"
    assert document["mcpServers"]["other"] == {"command": "other-mcp", "args": ["serve"]}
    assert document["mcpServers"]["serverpilot"]["command"] == resolved_command


def test_cli_mcp_config_all_covers_all_clients_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)

    result = runner.invoke(cli.app, ["mcp", "config", "--client", "all"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)["data"]
    assert [item["client"] for item in payload] == list(cli.MCP_CLIENTS)
    assert {"codex", "claude", "cursor", "antigravity", "gemini", "opencode"} <= {
        item["client"] for item in payload
    }
    assert list(tmp_path.iterdir()) == []


def test_cli_mcp_install_opencode_merges_v2_servers_drops_legacy_dup_and_preserves_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "anthropic/claude-sonnet-5-5",
                "mcp": {
                    "serverpilot": {"type": "local", "command": ["old-serverpilot-mcp"]},
                    "codegraph": {"type": "local", "command": ["codegraph", "serve", "--mcp"]},
                    "servers": {
                        "other": {"type": "remote", "url": "https://example.invalid/mcp"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(cli.app, ["mcp", "install", "--client", "opencode"])

    assert result.exit_code == 0, result.output
    document = json.loads(config.read_text(encoding="utf-8"))
    assert document["model"] == "anthropic/claude-sonnet-5-5"
    assert "serverpilot" not in document["mcp"]
    assert document["mcp"]["codegraph"] == {"type": "local", "command": ["codegraph", "serve", "--mcp"]}
    assert document["mcp"]["servers"]["other"] == {"type": "remote", "url": "https://example.invalid/mcp"}
    assert document["mcp"]["servers"]["serverpilot"]["type"] == "local"
    assert document["mcp"]["servers"]["serverpilot"]["command"] == [resolved_command]
    assert "SERVERPILOT_URL" in document["mcp"]["servers"]["serverpilot"]["environment"]


def test_cli_mcp_install_opencode_creates_schema_and_warns_on_jsonc_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    jsonc = tmp_path / ".config" / "opencode" / "opencode.jsonc"
    jsonc.parent.mkdir(parents=True)
    jsonc.write_text('{\n  // hand-edited\n  "mcp": { "serverpilot": { "disabled": true } }\n}\n', encoding="utf-8")

    result = runner.invoke(cli.app, ["mcp", "install", "--client", "opencode"])

    assert result.exit_code == 0, result.output
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    assert document["$schema"] == mcp_entry.OPENCODE_CONFIG_SCHEMA
    assert document["mcp"]["servers"]["serverpilot"]["command"] == [resolved_command]
    assert "opencode.jsonc" in result.output


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", '{"mcp": []}', '{"mcp": {"servers": []}}', '{"mcp": {"servers": "bad"}}'],
)
def test_opencode_install_refuses_malformed_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_command: str, content: str
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(content, encoding="utf-8")

    result = runner.invoke(cli.app, ["mcp", "install", "--client", "opencode"])

    assert result.exit_code == 1
    assert config.read_text(encoding="utf-8") == content


def test_cli_mcp_policy_install_deduplicates_shared_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_temp_home(monkeypatch, tmp_path)
    shared = tmp_path / ".gemini" / "GEMINI.md"
    calls: list[str] = []

    def fake_destination(client: str) -> Path | None:
        if client in ("antigravity", "gemini"):
            return shared
        return None

    def fake_install(client: str, policy: str) -> Path:
        calls.append(client)
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(policy, encoding="utf-8")
        return shared

    monkeypatch.setattr(cli, "policy_destination", fake_destination)
    monkeypatch.setattr(cli, "install_policy", fake_install)

    result = runner.invoke(cli.app, ["mcp", "policy", "--install", "--client", "all"])

    assert result.exit_code == 0, result.output
    assert calls == ["antigravity"]
    assert f"[antigravity] installed: {shared}" in result.stdout
    assert f"[gemini] installed: {shared}" in result.stdout


def test_missing_entry_point_reports_how_to_get_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("serverpilot.mcp_entry.shutil.which", lambda name: None)
    monkeypatch.setattr("serverpilot.mcp_entry.Path.is_file", lambda self: False)

    with pytest.raises(typer.Exit):
        cli._mcp_command()


def test_allowing_tools_keeps_everything_else_in_the_settings_file(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark", "permissions": {"defaultMode": "auto", "allow": ["Read"]}}))

    assert mcp_entry.allow_in_claude(settings) is True
    written = json.loads(settings.read_text())
    assert written["theme"] == "dark"
    assert written["permissions"]["defaultMode"] == "auto"
    assert written["permissions"]["allow"] == ["Read", "mcp__serverpilot"]
    assert mcp_entry.allow_in_claude(settings) is False
    assert json.loads(settings.read_text())["permissions"]["allow"].count("mcp__serverpilot") == 1


def test_allowing_tools_creates_a_missing_settings_file(tmp_path: Path) -> None:
    settings = tmp_path / ".claude" / "settings.json"
    assert mcp_entry.allow_in_claude(settings) is True
    assert json.loads(settings.read_text()) == {"permissions": {"allow": ["mcp__serverpilot"]}}


@pytest.mark.parametrize("content", ["{broken", "[]", '{"permissions": []}', '{"permissions": {"allow": "x"}}'])
def test_unreadable_settings_are_refused_rather_than_replaced(tmp_path: Path, content: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(content)
    with pytest.raises(ValueError):
        mcp_entry.allow_in_claude(settings)
    assert settings.read_text() == content


def test_install_changes_no_permission_unless_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(mcp_entry, "claude_settings_path", lambda: settings)
    monkeypatch.setattr(cli, "claude_settings_path", lambda: settings)
    monkeypatch.setattr(cli, "allow_in_claude", lambda: mcp_entry.allow_in_claude(settings))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    cli._offer_claude_allow(None)
    cli._offer_claude_allow(False)
    assert not settings.exists()
    cli._offer_claude_allow(True)
    assert json.loads(settings.read_text())["permissions"]["allow"] == ["mcp__serverpilot"]


def test_reinstalling_still_reaches_the_permission_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Someone already registered must be able to allow the tools afterwards."""

    settings = tmp_path / "settings.json"
    monkeypatch.setattr(cli, "allow_in_claude", lambda: mcp_entry.allow_in_claude(settings))
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 1, stdout="", stderr="MCP server serverpilot already exists in user config",
    ))
    cli.mcp_install(client="claude", allow_tools=True)
    assert json.loads(settings.read_text())["permissions"]["allow"] == ["mcp__serverpilot"]
