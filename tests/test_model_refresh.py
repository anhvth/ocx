import asyncio
import json
import subprocess
import urllib.error

import pytest

from ocx import claude_setup, codex_setup, config, discovery, pi_setup, router


def model_config(tmp_path):
    return config.Config(path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
                         provider_id="ocx", openai_enabled=True, openai_include=[],
                         providers=[])


@pytest.mark.parametrize("failure", [None, 401, 503, "offline", "malformed"])
def test_live_gpt_catalog_replaces_stale_cache(tmp_path, monkeypatch, capsys, failure):
    cfg = model_config(tmp_path)
    cached = {"models": [{"slug": "gpt-old"}]}
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps(cached))
    live = [{"slug": "gpt-6.3-astra", "context_window": 272_000},
            {"slug": "gpt-hidden", "visibility": "hide"}, {"slug": "alibaba/qwen"}]

    def codex_version(cmd, **kwargs):
        assert cmd == ["codex", "--version"]
        return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 0.180.1\n")

    def fetch(method, url, headers):
        assert method == "GET" and url == discovery.CHATGPT_BASE + "/models?client_version=0.180.1"
        assert headers["authorization"] == "Bearer test"
        if failure == "offline":
            raise urllib.error.URLError("offline")
        if failure == "malformed":
            return 200, {"models": None}
        return (failure, {}) if failure else (200, {"models": live})

    monkeypatch.setattr(discovery.subprocess, "run", codex_version)
    monkeypatch.setattr(discovery, "http_json", fetch)
    auth = discovery.OpenAIAuth(mode="chatgpt", access_token="test")
    assert [m["slug"] for m in discovery._openai_models(cfg, auth)] == [
        "gpt-old" if failure else "gpt-6.3-astra"]
    assert json.loads(cache.read_text()) == cached  # Never overwrite Codex's own cache.
    cfg.openai_include = ["gpt-old"]
    if not failure:
        assert discovery._openai_models(cfg, auth, report_exclusions=True) == []
        assert "GPT excluded by openai.include: gpt-6.3-astra" in capsys.readouterr().out


def test_codex_client_version_without_cli(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("codex")

    monkeypatch.setattr(discovery.subprocess, "run", missing)
    assert discovery._codex_client_version() == "0.177.3"


def test_exclude_regex_filters_discovered_models_before_probing(tmp_path, monkeypatch):
    path = tmp_path / "ocx.yaml"
    path.write_text("""\
openai:
  exclude_regex: '-legacy$'
providers:
  local-vllm:
    base_url: http://localhost/v1
    exclude_regex: '(?i)(?:embed|rerank)'
""")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    cfg = config.load(path)
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-old-legacy"}, {"slug": "gpt-new"},
    ]}))
    assert [m["slug"] for m in discovery._openai_models(cfg, discovery.OpenAIAuth("apikey"))] == ["gpt-new"]

    models = ["team/Tokenizer-EMBED", "reranker", "team/Chat-New", "OtherNewModel"]
    monkeypatch.setattr(discovery, "http_json", lambda *a, **k: (200, {"data": [
        {"id": name, "max_model_len": 65_536} for name in models
    ]}))
    probes = []

    def detect_wire(provider, model, headers):
        probes.append(model)
        return "responses"

    monkeypatch.setattr(discovery, "_detect_wire", detect_wire)
    routes, ok = discovery._discover_provider(cfg.providers[0])
    assert ok and probes == models[2:]
    assert [r.slug for r in routes] == ["local-vllm/team/Chat-New", "local-vllm/OtherNewModel"]


@pytest.mark.parametrize("value", ["'['", "[foo, bar]"])
def test_invalid_exclude_regex_is_a_config_error(tmp_path, value):
    path = tmp_path / "ocx.yaml"
    path.write_text(f"openai:\n  exclude_regex: {value}\n")
    with pytest.raises(config.ConfigError, match=r"openai\.exclude_regex"):
        config.load(path)


def test_gpt_only_monitor_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(router, "load_routes", lambda: [])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    monkeypatch.setattr(router, "HEALTH_INTERVAL", 60)
    instance = router.Router(model_config(tmp_path))

    async def check():
        await instance.on_startup(None)
        assert instance.monitor is not None
        await instance.on_cleanup(None)
        await asyncio.gather(instance.monitor, return_exceptions=True)

    asyncio.run(check())


def test_monitor_syncs_gpt_changes_without_route_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(router, "load_routes", lambda: [])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    monkeypatch.setattr(discovery, "save_routes", lambda routes: None)
    catalog_path = tmp_path / "catalog.json"
    monkeypatch.setattr(codex_setup, "CATALOG", catalog_path)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    catalog_path.write_text(json.dumps({"models": [{"slug": "gpt-old"}]}))
    rounds = [
        [{"slug": "gpt-old"}, {"slug": "gpt-6.2-sol", "context_window": 128_000}],
        [{"slug": "gpt-6.2-sol", "context_window": 256_000}],
        [{"slug": "gpt-6.2-sol", "context_window": 512_000}],
    ]
    results = iter(rounds + [rounds[-1]])
    monkeypatch.setattr(router, "_quiet_discover", lambda cfg: (
        discovery.Discovery(discovery.OpenAIAuth("chatgpt"), next(results), []), ""))
    synced = []
    claude_synced = []
    monkeypatch.setattr(pi_setup, "apply_pi_config", lambda cfg, d: synced.append(d.openai_models))
    monkeypatch.setattr(claude_setup, "apply_claude_config", lambda cfg, d: claude_synced.append(d.openai_models))
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(router.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(router.Router(model_config(tmp_path)).watch_providers())
    assert synced == rounds  # The unchanged fourth round must not rewrite Pi settings.
    assert claude_synced == rounds  # Claude settings stay in sync too, with no churn when unchanged.
    assert json.loads(catalog_path.read_text())["models"] == rounds[-1]


def test_discover_provider_retries_once_on_transient_models_failure(monkeypatch):
    monkeypatch.setattr(discovery.time, "sleep", lambda _: None)
    monkeypatch.setattr(discovery, "_detect_wire", lambda *a: "responses")
    remote = config.ProviderCfg(name="alibaba", base_url="https://remote.example/v1",
                                models=[config.ModelCfg(id="deepseek-v4.1-flash-1214", context_window=128_000)])
    calls = 0

    def flaky_503(*a, **k):
        nonlocal calls
        calls += 1
        return (503, "upstream connect error") if calls == 1 else (200, {"data": [{"id": "deepseek-v4.1-flash-1214"}]})

    monkeypatch.setattr(discovery, "http_json", flaky_503)
    routes, ok = discovery._discover_provider(remote)
    assert ok and calls == 2 and [r.slug for r in routes] == ["alibaba/deepseek-v4.1-flash-1214"]

    # Non-loopback connection reset also retries once.
    calls = 0

    def flaky_reset(*a, **k):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("connection reset")
        return 200, {"data": [{"id": "deepseek-v4.1-flash-1214"}]}

    monkeypatch.setattr(discovery, "http_json", flaky_reset)
    routes, ok = discovery._discover_provider(remote)
    assert ok and calls == 2 and [r.slug for r in routes] == ["alibaba/deepseek-v4.1-flash-1214"]

    # Auth failures, timeouts, and offline loopback servers do not retry.
    for provider, effect, expected_ok in [
        (remote, lambda *a, **k: (401, "unauthorized"), False),
        (remote, lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")), False),
        (config.ProviderCfg(name="local-vllm", base_url="http://127.0.0.1:7788/v1"),
         lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("connection refused")), True),
    ]:
        calls = 0

        def run(*a, **k):
            nonlocal calls
            calls += 1
            return effect(*a, **k)

        monkeypatch.setattr(discovery, "http_json", run)
        routes, ok = discovery._discover_provider(provider)
        assert routes == [] and ok is expected_ok and calls == 1


def test_discover_classifies_transient_vs_permanent_and_loopback_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery.time, "sleep", lambda _: None)
    cfg = config.Config(
        path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
        provider_id="ocx", openai_enabled=False, openai_include=[],
        providers=[
            config.ProviderCfg(name="remote-503", base_url="https://r503.example/v1", models_auto=True),
            config.ProviderCfg(name="remote-401", base_url="https://r401.example/v1", models_auto=True),
            config.ProviderCfg(name="remote-auto-404", base_url="https://r404.example/v1", models_auto=True),
            config.ProviderCfg(name="remote-bad-json", base_url="https://rbad.example/v1", models_auto=True),
            config.ProviderCfg(name="local-503", base_url="http://127.0.0.1:7788/v1", models_auto=True),
            config.ProviderCfg(name="local-down", base_url="http://127.0.0.1:7789/v1", models_auto=True),
        ],
    )

    def fetch(method, url, **k):
        if "r503" in url:
            return 503, "upstream connect error"
        if "r401" in url:
            return 401, "unauthorized"
        if "r404" in url:
            return 404, "not found"
        if "rbad" in url:
            return 200, {"data": None}
        if "7788" in url:
            return 503, "warming up"
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(discovery, "http_json", fetch)
    result = discovery.discover(cfg)
    assert result.routes == []
    assert result.errors == 5
    # Only remote transient failures are eligible for route retention.
    assert result.transient_failures == {"remote-503": "HTTP 503"}


def test_cached_route_validation_rejects_endpoint_and_config_drift(tmp_path, monkeypatch):
    from aiohttp.test_utils import make_mocked_request

    stale = discovery.Route(slug="alibaba/deepseek-v4.1-flash-1214", provider="alibaba",
                            upstream_model="deepseek-v4.1-flash-1214",
                            base_url="https://old.example/v1", wire="responses",
                            context_window=128_000, context_source="config")
    # Same provider name, new endpoint + new credential: stale cached route must never load or be sent new key.
    rotated = config.ProviderCfg(name="alibaba", base_url="https://new.example/v1", api_key="new-secret",
                                 models=[config.ModelCfg(id="deepseek-v4.1-flash-1214")])
    cfg = config.Config(path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
                        provider_id="ocx", openai_enabled=False, openai_include=[], providers=[rotated])
    monkeypatch.setattr(router, "load_routes", lambda: [stale])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    instance = router.Router(cfg)
    assert instance.routes == {}

    # Even if a mismatched route were injected in memory, routed() refuses to send credentials to the old URL.
    instance.routes[stale.slug] = stale
    req = make_mocked_request("POST", "/v1/responses")
    resp = asyncio.run(instance.routed(req, "v1/responses", {"model": stale.slug, "input": "hi"}))
    assert resp.status == 500

    # Other config drift: disabled, wire_api mismatch, lowered context cap, removed effort, include, explicit list.
    matching = discovery.Route(slug="alibaba/m1", provider="alibaba", upstream_model="m1",
                               base_url="https://new.example/v1", wire="responses",
                               context_window=128_000, context_source="config",
                               efforts=["low", "medium", "high"], default_effort="medium")
    assert discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models_auto=True))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models_auto=True, enabled=False))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models_auto=True, wire_api="chat"))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models_auto=True), max_context_window=64_000)
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models_auto=True, include=["m2"]))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1", models=[config.ModelCfg(id="m2")]))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1",
        models=[config.ModelCfg(id="m1", reasoning_efforts=["low", "high"])]))
    assert not discovery.compatible_route(matching, config.ProviderCfg(
        name="alibaba", base_url="https://new.example/v1",
        models=[config.ModelCfg(id="m1", context_window=64_000)]))


def test_monitor_keeps_transient_routes_with_grace_and_drops_on_auth_or_expiry(tmp_path, monkeypatch):
    def route(provider, model, base_url):
        return discovery.Route(slug=f"{provider}/{model}", provider=provider, upstream_model=model,
                               base_url=base_url, wire="responses",
                               context_window=128_000, context_source="config")

    alibaba = route("alibaba", "deepseek-v4.1-flash-1214", "https://alibaba.example/v1")
    local = route("local-vllm", "local-model", "http://127.0.0.1:7788/v1")
    cfg = config.Config(
        path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
        provider_id="ocx", openai_enabled=False, openai_include=[],
        providers=[
            config.ProviderCfg(name="alibaba", base_url="https://alibaba.example/v1", models_auto=True),
            config.ProviderCfg(name="local-vllm", base_url="http://127.0.0.1:7788/v1", models_auto=True),
        ],
    )
    monkeypatch.setattr(router, "load_routes", lambda: [alibaba, local])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    monkeypatch.setattr(router, "HEALTH_INTERVAL", 0)
    monkeypatch.setattr(router, "ROUTE_GRACE_SECONDS", 600)
    catalog_path = tmp_path / "catalog.json"
    monkeypatch.setattr(codex_setup, "CATALOG", catalog_path)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    codex_setup.write_catalog(codex_setup.build_catalog(
        discovery.Discovery(discovery.OpenAIAuth("none"), [], [alibaba, local])))

    saved, synced, claude_synced, logs = [], [], [], []
    monkeypatch.setattr(discovery, "save_routes", lambda routes: saved.append([r.slug for r in routes]))
    monkeypatch.setattr(pi_setup, "apply_pi_config", lambda c, d: synced.append([r.slug for r in d.routes]))
    monkeypatch.setattr(claude_setup, "apply_claude_config", lambda c, d: claude_synced.append([r.slug for r in d.routes]))
    monkeypatch.setattr(router, "_log", logs.append)

    clock = [1000.0]
    monkeypatch.setattr(router.time, "time", lambda: clock[0])
    monkeypatch.setattr(discovery.time, "time", lambda: clock[0])

    rounds = [
        # 1. alibaba 503 -> routes kept in original order, no file churn.
        (1060.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [local], errors=1,
                                     transient_failures={"alibaba": "HTTP 503"}),
         "⚠ /models returned HTTP 503: alibaba models not listed\n"),
        # 2. alibaba still 503 -> still kept, no duplicate warning spam.
        (1120.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [local], errors=1,
                                     transient_failures={"alibaba": "HTTP 503"}),
         "⚠ /models returned HTTP 503: alibaba models not listed\n"),
        # 3. alibaba recovers with same models -> recovery logged, still no file churn.
        (1180.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [alibaba, local]), ""),
        # 4. local-vllm stops (not transient) -> local-vllm dropped, alibaba stays.
        (1240.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [alibaba]), ""),
        # 5. alibaba 503 then 401 -> 503 kept, 401 immediately drops routes AND logs auth warning.
        (1300.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [], errors=1,
                                     transient_failures={"alibaba": "HTTP 503"}),
         "⚠ /models returned HTTP 503: alibaba models not listed\n"),
        (1360.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [], errors=1,
                                     transient_failures={}),
         "⚠ authentication failed (HTTP 401): alibaba models not listed\n"),
    ]
    results = iter(rounds)

    def fake_discover(_cfg):
        ts, d, out = next(results)
        clock[0] = ts
        return d, out

    monkeypatch.setattr(router, "_quiet_discover", fake_discover)
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > len(rounds):
            raise asyncio.CancelledError

    monkeypatch.setattr(router.asyncio, "sleep", tick)
    instance = router.Router(cfg)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(instance.watch_providers())

    assert instance.routes == {}
    assert saved == [[alibaba.slug], []]
    assert synced == [[alibaba.slug], []]
    assert claude_synced == [[alibaba.slug], []]
    assert any("alibaba: /models reachable again" in line for line in logs)
    assert any("authentication failed (HTTP 401)" in line for line in logs)
    assert sum("keeping existing routes" in line for line in logs) == 2  # round 1 and round 5 only

    # Separate check: grace expiry drops routes after ROUTE_GRACE_SECONDS, even across a restart.
    clock[0] = 2000.0
    logs.clear()
    saved.clear()
    aged = route("alibaba", "deepseek-v4.1-flash-1214", "https://alibaba.example/v1")
    aged.discovered_at = 2000.0
    monkeypatch.setattr(router, "load_routes", lambda: [aged])
    codex_setup.write_catalog(codex_setup.build_catalog(
        discovery.Discovery(discovery.OpenAIAuth("none"), [], [aged])))
    # Simulate a manual restart at t=2500s during the same outage: discovered_at must stay 2000.0, not reset.
    clock[0] = 2500.0
    expiring = router.Router(cfg)
    assert expiring._last_ok["alibaba"] == 2000.0
    expiry_rounds = iter([
        (2650.0, discovery.Discovery(discovery.OpenAIAuth("none"), [], [], errors=1,
                                     transient_failures={"alibaba": "HTTP 503"}),
         "⚠ /models returned HTTP 503: alibaba models not listed\n"),
    ])

    def fake_expiry_discover(_cfg):
        ts, d, out = next(expiry_rounds)
        clock[0] = ts
        return d, out

    monkeypatch.setattr(router, "_quiet_discover", fake_expiry_discover)
    ticks = 0

    async def tick_once(_):
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(router.asyncio, "sleep", tick_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(expiring.watch_providers())
    assert expiring.routes == {}
    assert saved == [[]]
    assert any("dropping cached routes" in line for line in logs)


def test_cmd_start_stops_previous_router_before_writing_and_reconciles_live_refresh(tmp_path, monkeypatch):
    import argparse
    import time
    from concurrent.futures import ThreadPoolExecutor
    from ocx import cli

    now = time.time()
    alibaba = discovery.Route(slug="alibaba/deepseek-v4.1-flash-1214", provider="alibaba",
                              upstream_model="deepseek-v4.1-flash-1214",
                              base_url="https://alibaba.example/v1", wire="responses",
                              context_window=128_000, context_source="config", discovered_at=now)
    cfg = config.Config(
        path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
        provider_id="ocx", openai_enabled=True, openai_include=[],
        providers=[config.ProviderCfg(name="alibaba", base_url="https://alibaba.example/v1", models_auto=True)],
        refresh_interval_hours=0.0,
    )
    events = []
    monkeypatch.setattr(router, "HEALTH_INTERVAL", None)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)
    discovery.save_routes([alibaba])
    monkeypatch.setattr(cli, "_health", lambda c: {"service": "ocx", "pid": 42, "routes": [alibaba.slug]})
    monkeypatch.setattr(discovery, "discover", lambda c: discovery.Discovery(
        discovery.OpenAIAuth("chatgpt"), [{"slug": "gpt-6.2-sol"}], [],
        errors=1, transient_failures={"alibaba": "HTTP 503"}))
    monkeypatch.setattr(cli, "_stop_router", lambda c, quiet=False: events.append("stop") or True)
    monkeypatch.setattr(cli, "_spawn_router", lambda c: events.append("spawn") or 99)
    monkeypatch.setattr(cli, "_restart_stale_codex", lambda *a: None)
    monkeypatch.setattr(claude_setup, "apply_claude_config", lambda *a: events.append("claude"))
    monkeypatch.setattr(pi_setup, "apply_pi_config", lambda *a: events.append("pi"))
    orig_save = discovery.save_routes

    def tracked_save(routes):
        events.append(("save_routes", [r.slug for r in routes]))
        return orig_save(routes)

    monkeypatch.setattr(discovery, "save_routes", tracked_save)
    assert cli.cmd_start(cfg, argparse.Namespace(cmd="start")) == 0
    # Client configs run first; then stop previous router -> save final routes -> spawn new router.
    assert events.index("claude") < events.index("stop")
    assert events.index("pi") < events.index("stop")
    assert events.index("stop") < events.index(("save_routes", [alibaba.slug])) < events.index("spawn")

    # A malformed Codex config raises BEFORE stopping the running router.
    events.clear()
    (tmp_path / "config.toml").write_text("not = [valid toml")
    with pytest.raises(Exception):
        cli.cmd_start(cfg, argparse.Namespace(cmd="start"))
    assert "stop" not in events
    (tmp_path / "config.toml").unlink()

    # Expired cached route is NOT kept on Refresh.
    events.clear()
    expired = discovery.Route(**{**alibaba.__dict__, "discovered_at": now - router.ROUTE_GRACE_SECONDS - 60})
    orig_save([expired])
    assert cli.cmd_start(cfg, argparse.Namespace(cmd="start")) == 0
    assert ("save_routes", []) in events

    # Cold start (router not running) must NOT retain routes from an older routes.json.
    events.clear()
    orig_save([alibaba])
    monkeypatch.setattr(cli, "_health", lambda c: None)
    assert cli.cmd_start(cfg, argparse.Namespace(cmd="start")) == 0
    assert ("save_routes", []) in events

    # Concurrent save_routes calls use unique temp files and never collide.
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: orig_save([alibaba]), range(32)))
    assert [r.slug for r in discovery.load_routes()] == [alibaba.slug]


def test_healthy_ticks_do_not_churn_pi_and_refresh_discovered_at_for_grace(tmp_path, monkeypatch):
    def fresh_route(provider, model, base_url, ts):
        return discovery.Route(slug=f"{provider}/{model}", provider=provider, upstream_model=model,
                               base_url=base_url, wire="responses", context_window=128_000,
                               context_source="config", discovered_at=ts)

    cfg = config.Config(
        path=None, codex_home=tmp_path, listen_host="127.0.0.1", listen_port=0,
        provider_id="ocx", openai_enabled=False, openai_include=[],
        providers=[
            config.ProviderCfg(name="alibaba", base_url="https://alibaba.example/v1", models_auto=True),
            config.ProviderCfg(name="other", base_url="https://other.example/v1", models_auto=True),
        ],
    )
    clock = [1000.0]
    monkeypatch.setattr(router.time, "time", lambda: clock[0])
    monkeypatch.setattr(discovery.time, "time", lambda: clock[0])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    monkeypatch.setattr(router, "HEALTH_INTERVAL", 0)
    monkeypatch.setattr(router, "ROUTE_GRACE_SECONDS", 600)
    monkeypatch.setattr(codex_setup, "STATE_DIR", tmp_path)
    monkeypatch.setattr(codex_setup, "CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "STATE_DIR", tmp_path)

    initial_a = fresh_route("alibaba", "m1", "https://alibaba.example/v1", 1000.0)
    initial_b = fresh_route("other", "m2", "https://other.example/v1", 1000.0)
    discovery.save_routes([initial_a, initial_b])
    codex_setup.write_catalog(codex_setup.build_catalog(
        discovery.Discovery(discovery.OpenAIAuth("none"), [], [initial_a, initial_b])))

    synced, logs = [], []
    monkeypatch.setattr(pi_setup, "apply_pi_config", lambda c, d: synced.append(len(d.routes)))
    monkeypatch.setattr(claude_setup, "apply_claude_config", lambda c, d: synced.append(len(d.routes)))
    monkeypatch.setattr(router, "_log", logs.append)

    rounds = [
        # 1. t=1060: both healthy with fresh timestamps; other enters 503.
        (1060.0, lambda ts: (discovery.Discovery(
            discovery.OpenAIAuth("none"), [], [fresh_route("alibaba", "m1", "https://alibaba.example/v1", ts)],
            errors=1, transient_failures={"other": "HTTP 503"}),
            "⚠ /models returned HTTP 503: other models not listed\n")),
        # 2. t=1120: alibaba healthy with newer ts, other still 503 -> zero Pi churn, zero duplicate warnings.
        (1120.0, lambda ts: (discovery.Discovery(
            discovery.OpenAIAuth("none"), [], [fresh_route("alibaba", "m1", "https://alibaba.example/v1", ts)],
            errors=1, transient_failures={"other": "HTTP 503"}),
            "⚠ /models returned HTTP 503: other models not listed\n")),
        # 3. t=1500: both healthy after > ROUTE_GRACE_SECONDS/2 -> routes.json silently refreshed, still zero Pi churn.
        (1500.0, lambda ts: (discovery.Discovery(
            discovery.OpenAIAuth("none"), [], [
                fresh_route("alibaba", "m1", "https://alibaba.example/v1", ts),
                fresh_route("other", "m2", "https://other.example/v1", ts),
            ]), "")),
        # 4. t=1700 (> 1000 + 600 grace from startup): alibaba hits a fresh 503 -> MUST still be retained!
        (1700.0, lambda ts: (discovery.Discovery(
            discovery.OpenAIAuth("none"), [], [fresh_route("other", "m2", "https://other.example/v1", ts)],
            errors=1, transient_failures={"alibaba": "HTTP 503"}),
            "⚠ /models returned HTTP 503: alibaba models not listed\n")),
    ]
    results = iter(rounds)

    def fake_discover(_cfg):
        ts, make = next(results)
        clock[0] = ts
        return make(ts)

    monkeypatch.setattr(router, "_quiet_discover", fake_discover)
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > len(rounds):
            raise asyncio.CancelledError

    monkeypatch.setattr(router.asyncio, "sleep", tick)
    instance = router.Router(cfg)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(instance.watch_providers())

    assert synced == []
    assert sum("other models not listed" in line for line in logs) == 1
    assert set(instance.routes) == {"alibaba/m1", "other/m2"}
    assert instance.routes["alibaba/m1"].discovered_at == 1500.0
    # Persisted routes.json was also refreshed at t=1500 so cmd_start at t=1700 retains alibaba/m1.
    persisted = {r.slug: r for r in discovery.load_routes()}
    assert persisted["alibaba/m1"].discovered_at == 1500.0
    d = discovery.Discovery(discovery.OpenAIAuth("none"), [], [], errors=1,
                            transient_failures={"alibaba": "HTTP 503"})
    kept = discovery.reconcile_transient_routes(
        cfg, d, list(persisted.values()), {"alibaba"}, now=1700.0, grace_seconds=600)
    assert kept == {"alibaba"} and [r.slug for r in d.routes] == ["alibaba/m1"]


def test_refresh_interval_hours_config_and_router_default(tmp_path, monkeypatch):
    monkeypatch.setattr(router, "load_routes", lambda: [])
    monkeypatch.setattr(router, "router_token", lambda: "test")
    monkeypatch.setattr(router, "HEALTH_INTERVAL", None)

    path = tmp_path / "ocx.yaml"
    path.write_text("openai:\n  enabled: true\n")
    cfg = config.load(path)
    assert cfg.refresh_interval_hours == 6.0
    assert router.Router(cfg).refresh_interval() == 6 * 3600

    path.write_text("refresh_interval_hours: 1.5\n")
    cfg = config.load(path)
    assert cfg.refresh_interval_hours == 1.5
    assert router.Router(cfg).refresh_interval() == 5400.0

    # Env override wins when explicitly set.
    monkeypatch.setattr(router, "HEALTH_INTERVAL", 45.0)
    assert router.Router(cfg).refresh_interval() == 45.0

    # Zero disables the background monitor.
    monkeypatch.setattr(router, "HEALTH_INTERVAL", None)
    path.write_text("refresh_interval_hours: 0\n")
    disabled = router.Router(config.load(path))

    async def check_disabled():
        await disabled.on_startup(None)
        assert getattr(disabled, "monitor", None) is None
        await disabled.on_cleanup(None)

    asyncio.run(check_disabled())


@pytest.mark.parametrize("value", ["-1", "'6'", "true", ".inf", ".nan"])
def test_invalid_refresh_interval_hours_is_a_config_error(tmp_path, value):
    path = tmp_path / "ocx.yaml"
    path.write_text(f"refresh_interval_hours: {value}\n")
    with pytest.raises(config.ConfigError, match="refresh_interval_hours"):
        config.load(path)


def test_glob_patterns_in_models_and_include_match_new_releases(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "_detect_wire", lambda *a: "responses")
    served = [
        {"id": "qwen4-max"},
        {"id": "qwen-4-plus"},
        {"id": "qwen3.8-max"},
        {"id": "glm-5.3"},
        {"id": "glm-5.4"},
        {"id": "deepseek-v4.1-flash-1214"},
        {"id": "deepseek-v4.2-pro"},
        {"id": "wan3.0-video"},
    ]
    monkeypatch.setattr(discovery, "http_json", lambda *a, **k: (200, {"data": served}))

    # Explicit models list with globs inherits family metadata, keeps exact-entry precedence,
    # avoids duplicates, and respects exclude_regex before probing.
    path = tmp_path / "ocx.yaml"
    path.write_text("""\
providers:
  alibaba:
    base_url: https://example.test/v1
    exclude_regex: '^glm-5\\.3$'
    models:
      - qwen4*: {context_window: 300000, input_modalities: [text, image]}
      - qwen-4*: {context_window: 300000, input_modalities: [text, image]}
      - qwen3.8-max: {context_window: 983616, max_output_tokens: 131072, display_name: Qwen 3.8 Max}
      - glm*: {context_window: 1048576, max_output_tokens: 131072, display_name: Ignored On Glob}
      - deepseek-v4.1-flash-1214: {context_window: 1048576, max_output_tokens: 393216}
      - deepseek*: {context_window: 500000, max_output_tokens: 65536}
      - nonexistent-family*: {context_window: 128000}
""")
    cfg = config.load(path)
    routes, ok = discovery._discover_provider(cfg.providers[0])
    assert ok
    by_slug = {r.slug: r for r in routes}
    assert list(by_slug) == [
        "alibaba/qwen4-max",
        "alibaba/qwen-4-plus",
        "alibaba/qwen3.8-max",
        "alibaba/glm-5.4",
        "alibaba/deepseek-v4.1-flash-1214",
        "alibaba/deepseek-v4.2-pro",
    ]
    assert by_slug["alibaba/qwen4-max"].input_modalities == ["text", "image"]
    assert by_slug["alibaba/glm-5.4"].context_window == 1_048_576
    assert by_slug["alibaba/glm-5.4"].max_output_tokens == 131_072
    assert by_slug["alibaba/glm-5.4"].display_name is None
    assert by_slug["alibaba/qwen3.8-max"].display_name == "Qwen 3.8 Max"
    # Exact entry wins over later glob for deepseek-v4.1-flash-1214.
    assert by_slug["alibaba/deepseek-v4.1-flash-1214"].max_output_tokens == 393_216
    assert by_slug["alibaba/deepseek-v4.2-pro"].max_output_tokens == 65_536
    # Cached routes discovered via globs pass compatible_route validation.
    assert all(discovery.compatible_route(r, cfg.providers[0]) for r in routes)

    # models: auto + include supports both globs and plain substrings.
    auto_provider = config.ProviderCfg(
        name="alibaba", base_url="https://example.test/v1", models_auto=True,
        include=["qwen-4*", "glm*", "deepseek*", "qwen4"],
    )
    auto_routes, ok = discovery._discover_provider(auto_provider)
    assert ok
    assert [r.upstream_model for r in auto_routes] == [
        "qwen4-max", "qwen-4-plus", "glm-5.3", "glm-5.4", "deepseek-v4.1-flash-1214", "deepseek-v4.2-pro",
    ]
    assert all(discovery.compatible_route(r, auto_provider) for r in auto_routes)


def test_six_hour_refresh_picks_up_new_release_and_syncs_all_clients(tmp_path, monkeypatch):
    from types import SimpleNamespace

    state = tmp_path / "state"
    codex_home = tmp_path / "codex"
    claude_home = tmp_path / "claude"
    pi_home = tmp_path / "pi"
    for d in (state, codex_home, claude_home, pi_home):
        d.mkdir()

    monkeypatch.setattr(config, "STATE_DIR", state)
    monkeypatch.setattr(config, "TOKEN_FILE", state / "token")
    monkeypatch.setattr(discovery, "STATE_DIR", state)
    monkeypatch.setattr(codex_setup, "STATE_DIR", state)
    monkeypatch.setattr(codex_setup, "CATALOG", state / "model-catalog.json")
    monkeypatch.setattr(claude_setup, "CLAUDE_HOME", claude_home)
    monkeypatch.setattr(claude_setup, "SETTINGS", claude_home / "settings.json")
    monkeypatch.setattr(claude_setup, "DESKTOP", tmp_path / "no-desktop")
    monkeypatch.setattr(claude_setup, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setattr(router, "HEALTH_INTERVAL", None)
    monkeypatch.setattr(discovery, "_detect_wire", lambda *a: "responses")

    # Existing Claude user settings + startup model must survive auto-refresh.
    (claude_home / "settings.json").write_text(json.dumps({"theme": "dark", "model": "claude-sonnet-5-5"}))

    cfg = config.Config(
        path=None, codex_home=codex_home, listen_host="127.0.0.1", listen_port=11111,
        provider_id="ocx", openai_enabled=False, openai_include=[],
        providers=[config.ProviderCfg(
            name="alibaba", base_url="https://example.test/v1",
            anthropic_url="https://example.test/anthropic/v1",
            models=[
                config.ModelCfg(id="qwen4*", context_window=300_000, input_modalities=["text", "image"]),
                config.ModelCfg(id="glm*", context_window=500_000, max_output_tokens=131_072),
                config.ModelCfg(id="deepseek*", context_window=500_000, max_output_tokens=393_216),
            ],
        )],
    )

    # Initial state before glm-5.4 release.
    upstream_models = [{"id": "qwen4-max"}, {"id": "glm-5.3"}, {"id": "deepseek-v4.1-flash-1214"}]
    monkeypatch.setattr(discovery, "http_json", lambda *a, **k: (200, {"data": list(upstream_models)}))
    initial = discovery.discover(cfg)
    discovery.save_routes(initial.routes)
    codex_setup.write_catalog(codex_setup.build_catalog(initial))
    claude_setup.apply_claude_config(cfg, initial)
    pi_setup.apply_pi_config(cfg, initial)

    # Provider releases glm-5.4 and deepseek-v4.2-flash.
    upstream_models.extend([{"id": "glm-5.4"}, {"id": "deepseek-v4.2-flash"}])

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(router.asyncio, "sleep", fake_sleep)
    instance = router.Router(cfg)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(instance.watch_providers())

    assert sleeps == [6 * 3600, 6 * 3600]
    expected_slugs = [
        "alibaba/qwen4-max", "alibaba/glm-5.3", "alibaba/glm-5.4",
        "alibaba/deepseek-v4.1-flash-1214", "alibaba/deepseek-v4.2-flash",
    ]
    assert list(instance.routes) == expected_slugs
    assert [r.slug for r in discovery.load_routes()] == expected_slugs
    assert [m["slug"] for m in json.loads((state / "model-catalog.json").read_text())["models"]] == expected_slugs

    claude_settings = json.loads((claude_home / "settings.json").read_text())
    assert claude_settings["theme"] == "dark" and claude_settings["model"] == "claude-sonnet-5-5"
    assert [o["model"] for o in claude_settings["modelPicker"]["options"]] == expected_slugs

    pi_models = json.loads((pi_home / "models.json").read_text())["providers"]["ocx"]["models"]
    assert [m["id"] for m in pi_models] == expected_slugs
