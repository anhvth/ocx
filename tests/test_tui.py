import json

import pytest
import tomlkit

from ocx import cli, codex_setup, config, discovery, tui


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"codex_home: [{tmp_path}]\n")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_check_update", lambda: None)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)
    (tmp_path / "catalog.json").write_text(json.dumps({
        "models": [{"slug": "gpt-test"}, {"slug": "alibaba/qwen4-max"}],
    }))
    monkeypatch.setattr(discovery, "load_routes", lambda: [
        discovery.Route("alibaba/qwen4-max", "alibaba", "qwen4-max", "https://a.test/v1", "responses", 300_000, "config"),
    ])
    monkeypatch.setattr(cli, "_health", lambda c, timeout=2: {"service": "ocx", "pid": 1234})
    return cfg, tmp_path


def test_bare_ocx_opens_chooser_on_tty_and_start_otherwise(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    monkeypatch.setattr(cli, "_check_update", lambda: None)
    calls = []
    monkeypatch.setattr(tui, "run_chooser", lambda c: calls.append(("chooser", c)) or 0)
    monkeypatch.setattr(cli, "cmd_start", lambda c, a: calls.append(("start", str(c.path))) or 0)

    monkeypatch.setattr(cli, "_is_tty", lambda: True)
    assert cli.main(["--config", str(cfg)]) == 0
    assert calls == [("chooser", str(cfg))]

    calls.clear()
    monkeypatch.setattr(cli, "_is_tty", lambda: False)
    assert cli.main(["--config", str(cfg)]) == 0
    assert calls == [("start", str(cfg))]


def test_chooser_switches_model_without_restarting_router(env, monkeypatch, capsys):
    cfg, home = env
    toml_path = home / "config.toml"
    toml_path.write_text(
        f'model_provider = "ocx"\nmodel = "gpt-test"\nmodel_catalog_json = "{home}/catalog.json"\n'
    )
    restarts = []
    monkeypatch.setattr(cli, "cmd_start", lambda c, a: restarts.append(1) or 0)

    # Pressing ENTER on already-active gpt-test is an instant no-op (no restart!)
    assert tui.run_chooser(str(cfg), key_reader=lambda: "ENTER") == 0
    assert not restarts
    assert "Already using gpt-test" in capsys.readouterr().out

    # Pressing '3' picks alibaba/qwen4-max -> updates config.toml model directly, no router restart!
    assert tui.run_chooser(str(cfg), key_reader=lambda: "3") == 0
    assert not restarts
    assert tomlkit.parse(toml_path.read_text())["model"] == "alibaba/qwen4-max"
    assert "Codex → alibaba/qwen4-max" in capsys.readouterr().out

    # Pressing '1' switches Codex to OpenAI native
    assert tui.run_chooser(str(cfg), key_reader=lambda: "1") == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "openai"
    assert "Codex → OpenAI (native)" in capsys.readouterr().out


def test_chooser_actions_refresh_off_status_compact(env, monkeypatch, capsys):
    cfg, home = env
    (home / "config.toml").write_text('model_provider = "openai"\n')
    calls = []

    def fake_start(c, a):
        calls.append("start")
        print("verbose start log line that should be hidden")
        return 0

    def fake_off(c, a):
        calls.append("off")
        print("verbose off log line that should be hidden")
        return 0

    monkeypatch.setattr(cli, "cmd_start", fake_start)
    monkeypatch.setattr(cli, "cmd_off", fake_off)
    monkeypatch.setattr(cli, "cmd_status", lambda c, a: calls.append("status") or 0)

    assert tui.run_chooser(str(cfg), key_reader=lambda: "r") == 0
    out = capsys.readouterr().out
    assert "OCX refreshed" in out and "verbose start log" not in out

    assert tui.run_chooser(str(cfg), key_reader=lambda: "o") == 0
    out = capsys.readouterr().out
    assert "OCX stopped" in out and "verbose off log" not in out

    assert tui.run_chooser(str(cfg), key_reader=lambda: "s") == 0
    assert tui.run_chooser(str(cfg), key_reader=lambda: "q") == 0
    assert calls == ["start", "off", "status"]


def test_loopback_unreachable_provider_is_quietly_skipped(monkeypatch, capsys):
    def fail(*a, **k):
        raise OSError("Connection refused")

    monkeypatch.setattr(discovery, "http_json", fail)
    local = config.ProviderCfg(name="local-vllm", base_url="http://127.0.0.1:7788/v1")
    routes, ok = discovery._discover_provider(local)
    assert routes == [] and ok is True
    assert "⚠" not in capsys.readouterr().out

    remote = config.ProviderCfg(name="remote", base_url="https://remote.example/v1")
    routes, ok = discovery._discover_provider(remote)
    assert routes == [] and ok is False
    assert "⚠" in capsys.readouterr().out


def test_chooser_handles_broken_config_gracefully(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"codex_home: [{tmp_path}]\n"
        "providers:\n"
        "  alibaba:\n"
        "    base_url: https://example.test/v1\n"
        f"    api_key_file: {tmp_path}/missing-key\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_health", lambda c, timeout=2: None)
    monkeypatch.setattr(discovery, "load_routes", lambda: [])

    assert tui.run_chooser(str(cfg), key_reader=lambda: "q") == 0
    out = capsys.readouterr().out
    assert "missing-key" in out
    assert "Choose what to use" in out
