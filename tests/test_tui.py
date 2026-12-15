import stat
import sys

import pytest
import tomlkit
import yaml

from ocx import cli, codex_setup, config_edit, discovery, tui


# --- config_edit tests ---


def test_config_edit_preserves_comments_and_symlinks(tmp_path):
    target = tmp_path / "real_config.yaml"
    link = tmp_path / "config.yaml"
    target.write_text(
        "# top comment\n"
        "openai:\n"
        "  enabled: true  # keep gpt\n"
        "\n"
        "providers:\n"
        "  alibaba:\n"
        "    # alibaba comment\n"
        "    base_url: https://alibaba.test/v1\n"
        "    models: auto\n"
    )
    link.symlink_to(target)

    config_edit.upsert_provider(link, "local-vllm", {
        "enabled": True,
        "base_url": "http://127.0.0.1:7788/v1",
        "models": "auto",
        "include": ["DeepSeek"],
    })
    assert link.is_symlink()
    text = target.read_text()
    assert "# top comment" in text
    assert "# alibaba comment" in text
    parsed = yaml.safe_load(text)
    assert parsed["providers"]["local-vllm"]["base_url"] == "http://127.0.0.1:7788/v1"
    assert parsed["providers"]["local-vllm"]["include"] == ["DeepSeek"]

    config_edit.set_provider_enabled(link, "local-vllm", False)
    assert yaml.safe_load(target.read_text())["providers"]["local-vllm"]["enabled"] is False

    config_edit.set_provider_enabled(link, "openai", False)
    updated = target.read_text()
    assert "# keep gpt" in updated
    assert yaml.safe_load(updated)["openai"]["enabled"] is False

    assert config_edit.remove_provider(link, "local-vllm") is True
    after_remove = yaml.safe_load(target.read_text())
    assert "local-vllm" not in after_remove["providers"]
    assert "alibaba" in after_remove["providers"]


def test_config_edit_empty_providers_and_anthropic(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("providers: {}\n")
    config_edit.upsert_provider(cfg, "my-vllm", {"enabled": True, "base_url": "http://127.0.0.1:8000/v1", "models": "auto"})
    assert yaml.safe_load(cfg.read_text())["providers"]["my-vllm"]["base_url"] == "http://127.0.0.1:8000/v1"

    config_edit.set_provider_key_file(cfg, "my-vllm", "~/.config/ocx/keys/my-vllm")
    assert yaml.safe_load(cfg.read_text())["providers"]["my-vllm"]["api_key_file"] == "~/.config/ocx/keys/my-vllm"

    assert config_edit.remove_provider(cfg, "my-vllm") is True
    assert yaml.safe_load(cfg.read_text())["providers"] == {}

    config_edit.upsert_provider(
        cfg,
        "anthropic",
        {"enabled": True, "base_url": "https://api.anthropic.com/v1", "api_key_env": "ANTHROPIC_API_KEY", "models": "auto"},
        top_level_anthropic=True,
    )
    assert yaml.safe_load(cfg.read_text())["anthropic"]["api_key_env"] == "ANTHROPIC_API_KEY"
    config_edit.set_provider_enabled(cfg, "anthropic", False)
    assert yaml.safe_load(cfg.read_text())["anthropic"]["enabled"] is False
    assert config_edit.remove_provider(cfg, "anthropic") is True
    assert "anthropic" not in (yaml.safe_load(cfg.read_text()) or {})


@pytest.mark.parametrize("bad", ["", "a/b", "has space", "openai", "ocx", "-leading"])
def test_validate_provider_name_rejects_invalid(bad):
    with pytest.raises(ValueError):
        config_edit.validate_provider_name(bad)


# --- CLI dispatch tests ---


def test_bare_ocx_opens_tui_on_tty_and_start_otherwise(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    monkeypatch.setattr(cli, "_check_update", lambda: None)

    calls = []
    monkeypatch.setattr(tui, "run_tui", lambda c: calls.append(("tui", c)) or 0)
    monkeypatch.setattr(cli, "cmd_start", lambda c, a: calls.append(("start", str(c.path))) or 0)

    monkeypatch.setattr(cli, "_is_tty", lambda: True)
    assert cli.main(["--config", str(cfg)]) == 0
    assert calls == [("tui", str(cfg))]

    calls.clear()
    monkeypatch.setattr(cli, "_is_tty", lambda: False)
    assert cli.main(["--config", str(cfg)]) == 0
    assert calls == [("start", str(cfg))]


# --- `ocx select` tests ---


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("codex_home: [" + str(tmp_path) + "]\n")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_check_update", lambda: None)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(discovery, "discover", lambda c: discovery.Discovery(
        discovery.OpenAIAuth("chatgpt", email="dev@example.test"), [{"slug": "gpt-test"}], []))
    monkeypatch.setattr(cli, "_health", lambda c, timeout=2: {"service": "ocx", "pid": 1234})
    monkeypatch.setattr(cli, "_spawn_router", lambda c: 1234)
    return cfg, tmp_path


def test_select_direct_and_idempotent(isolated_env, capsys):
    cfg, home = isolated_env
    toml_path = home / "config.toml"
    toml_path.write_text('model_provider = "openai"\n')

    # Already OpenAI -> idempotent no-op
    assert cli.main(["--config", str(cfg), "select", "openai"]) == 0
    assert "already uses OpenAI" in capsys.readouterr().out

    # Switch to OCX
    assert cli.main(["--config", str(cfg), "select", "ocx"]) == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "ocx"

    # Already OCX -> idempotent no-op
    assert cli.main(["--config", str(cfg), "select", "ocx"]) == 0
    assert "already uses ocx" in capsys.readouterr().out

    # Switch back to OpenAI
    assert cli.main(["--config", str(cfg), "select", "openai"]) == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "openai"


def test_select_interactive_picker(isolated_env):
    cfg, home = isolated_env
    toml_path = home / "config.toml"
    toml_path.write_text('model_provider = "openai"\n')

    # Initial cursor is on OCX when currently OpenAI -> pressing ENTER switches to OCX
    keys = iter(["ENTER"])
    assert tui.run_select(str(cfg), None, key_reader=lambda: next(keys)) == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "ocx"

    # Pressing ESC cancels without changing config
    keys = iter(["ESC"])
    assert tui.run_select(str(cfg), None, key_reader=lambda: next(keys)) == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "ocx"


# --- `ocx add` tests ---


def test_add_non_interactive_flags(isolated_env):
    cfg, _ = isolated_env
    assert cli.main([
        "--config", str(cfg),
        "add", "my-vllm",
        "--url", "http://127.0.0.1:8000/v1",
        "--include", "DeepSeek,Qwen",
        "--no-start",
    ]) == 0
    data = yaml.safe_load(cfg.read_text())
    assert data["providers"]["my-vllm"] == {
        "enabled": True,
        "base_url": "http://127.0.0.1:8000/v1",
        "models": "auto",
        "include": ["DeepSeek", "Qwen"],
    }


def test_add_interactive_guided_saves_secret_0600(isolated_env, tmp_path, monkeypatch, capsys):
    cfg, _ = isolated_env
    key_file = tmp_path / "keys" / "openrouter.key"
    monkeypatch.setattr(discovery, "http_json", lambda *a, **k: (200, {"data": [{"id": "deepseek/r1"}]}))
    monkeypatch.setattr(tui.getpass, "getpass", lambda prompt: "sk-or-secret-9876")

    # Select preset #4 (OpenRouter), then auth #2 (API key file)
    keys = iter(["4", "2"])
    answers = iter([
        "openrouter",                     # provider name
        "https://openrouter.ai/api/v1",   # base_url
        str(key_file),                    # key file path
        "",                               # anthropic_url (skip)
        "auto",                           # models
        "",                               # include filter
        "n",                              # don't run ocx start now
    ])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert tui.run_add(str(cfg), None, key_reader=lambda: next(keys)) == 0
    out = capsys.readouterr().out
    assert "sk-or-secret" not in out
    assert "9876" in out
    assert key_file.read_text().strip() == "sk-or-secret-9876"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    parsed = yaml.safe_load(cfg.read_text())
    assert parsed["providers"]["openrouter"]["base_url"] == "https://openrouter.ai/api/v1"
    assert parsed["providers"]["openrouter"]["api_key_file"] == str(key_file)


# --- Interactive TUI navigation & provider management tests ---


def test_providers_menu_space_toggles_enabled(isolated_env, monkeypatch):
    cfg, _ = isolated_env
    cfg.write_text(
        f"codex_home: [{cfg.parent}]\n"
        "providers:\n"
        "  local-vllm:\n"
        "    enabled: false\n"
        "    base_url: http://127.0.0.1:7788/v1\n"
        "    models: auto\n"
    )
    # Move down from openai to local-vllm, press SPACE to toggle on, press ESC to exit, answer 'n' to apply
    keys = iter(["DOWN", "SPACE", "ESC"])
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert tui.run_providers_menu(str(cfg), key_reader=lambda: next(keys)) == 0
    assert yaml.safe_load(cfg.read_text())["providers"]["local-vllm"]["enabled"] is True


def test_run_tui_handles_broken_config_and_quits(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"codex_home: [{tmp_path}]\n"
        "providers:\n"
        "  alibaba:\n"
        "    base_url: https://example.test/v1\n"
        f"    api_key_file: {tmp_path}/missing-key\n"
        "    models: auto\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_health", lambda c, timeout=2: None)
    monkeypatch.setattr(discovery, "load_routes", lambda: [])

    keys = iter(["q"])
    assert tui.run_tui(str(cfg), key_reader=lambda: next(keys)) == 0
    out = capsys.readouterr().out
    assert "ocx " in out
    assert "missing-key" in out or "does not exist" in out
    assert "Switch Codex" in out
