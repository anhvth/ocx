import pytest
import tomlkit

from ocx import cli, codex_setup, discovery, tui


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"codex_home: [{tmp_path}]\n")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_check_update", lambda: None)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(discovery, "load_routes", lambda: [])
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


def test_chooser_selects_ocx_openai_off_and_status(env, monkeypatch, capsys):
    cfg, home = env
    toml_path = home / "config.toml"
    toml_path.write_text('model_provider = "openai"\n')

    calls = []
    monkeypatch.setattr(cli, "cmd_start", lambda c, a: calls.append("start") or 0)
    monkeypatch.setattr(cli, "cmd_off", lambda c, a: calls.append("off") or 0)
    monkeypatch.setattr(cli, "cmd_status", lambda c, a: calls.append("status") or 0)

    # Currently OpenAI -> default cursor is OCX (index 0) -> ENTER starts OCX
    keys = iter(["ENTER"])
    assert tui.run_chooser(str(cfg), key_reader=lambda: next(keys)) == 0
    assert calls == ["start"]

    # Switch to OCX in config.toml -> default cursor is OpenAI (index 1) -> ENTER selects OpenAI
    toml_path.write_text('model_provider = "ocx"\nmodel_catalog_json = "x"\n')
    keys = iter(["ENTER"])
    assert tui.run_chooser(str(cfg), key_reader=lambda: next(keys)) == 0
    assert tomlkit.parse(toml_path.read_text())["model_provider"] == "openai"

    # Number shortcut '3' -> Off; '4' -> Status; 'q' -> cancel
    assert tui.run_chooser(str(cfg), key_reader=lambda: "3") == 0
    assert tui.run_chooser(str(cfg), key_reader=lambda: "4") == 0
    assert tui.run_chooser(str(cfg), key_reader=lambda: "q") == 0
    assert calls == ["start", "off", "status"]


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
