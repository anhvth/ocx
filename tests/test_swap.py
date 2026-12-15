import pytest
import tomlkit

from ocx import cli, codex_setup, discovery


@pytest.fixture
def swap(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_check_update", lambda: None)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(discovery, "discover", lambda cfg: discovery.Discovery(
        discovery.OpenAIAuth("chatgpt"), [{"slug": "gpt-test"}], []))
    return lambda: cli.main(["--config", str(cfg), "swap"])


@pytest.mark.parametrize("running", [True, False])
def test_swap(swap, tmp_path, monkeypatch, running):
    path = tmp_path / "config.toml"
    original = ('model_provider = "ocx"\nmodel = "gpt-test"\nopenai_base_url = "http://proxy"\n'
                'model_catalog_json = "custom"\n[model_providers.ocx]\nname = "ocx"\n'
                '[extra]\nkeep = true\n')
    path.write_text(original)
    starts = []
    monkeypatch.setattr(cli, "_health", lambda cfg: {"service": "ocx"} if running else None)
    monkeypatch.setattr(cli, "_spawn_router", lambda cfg: starts.append(cfg))
    assert swap() == 0
    doc = tomlkit.parse(path.read_text())
    assert doc["model_provider"] == "openai"
    assert "openai_base_url" not in doc and "model_catalog_json" not in doc
    assert "ocx" in doc["model_providers"]
    assert not starts
    assert swap() == 0
    assert len(starts) == int(not running)
    doc = tomlkit.parse(path.read_text())
    assert doc["model_provider"] == "ocx"
    assert doc["model_catalog_json"] == str(codex_setup.CATALOG)
    assert doc["extra"]["keep"] and doc["model"] == "gpt-test"
    assert original in [p.read_text() for p in tmp_path.glob("config.toml.bak-*")]


def test_swap_preserves_other_provider(swap, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('model_provider = "other"')
    assert swap() == 1
    assert path.read_text() == 'model_provider = "other"'


def test_swap_routed_model(swap, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('model_provider = "ocx"\nmodel = "vendor/model"')
    assert swap() == 0
    assert "model" not in tomlkit.parse(path.read_text())
