"""Find out which models are actually usable right now.

- ChatGPT models: fetched using the Codex login in $CODEX_HOME (auth.json), falling back
  to models_cache.json if unavailable. Not logged in -> no GPT models.
- Providers: GET {base_url}/models. Unreachable provider or model not served -> dropped.
  Context window: config value, else whatever /models reports (vLLM max_model_len, ...),
  else a conservative default with a warning.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import ui
from .config import ANTHROPIC_CONTEXT, DEFAULT_CONTEXT, DEFAULT_EFFORTS, STATE_DIR, Config, ModelCfg, ProviderCfg

CHATGPT_BASE = "https://chatgpt.com/backend-api/codex"
OPENAI_API_BASE = "https://api.openai.com/v1"
CONTEXT_KEYS = ("context_window", "max_model_len", "context_length", "max_context_length",
                "max_input_tokens", "n_ctx", "n_ctx_train")
MIN_CONTEXT = 32_000  # Codex's system prompt + tool schemas alone take ~20k tokens


@dataclass
class OpenAIAuth:
    mode: str  # "chatgpt" | "apikey" | "none"
    upstream: str | None = None
    account_id: str | None = None
    access_token: str | None = None
    api_key: str | None = None
    email: str | None = None
    expires_at: float | None = None


@dataclass
class Route:
    slug: str
    provider: str
    upstream_model: str
    base_url: str
    wire: str
    context_window: int
    context_source: str
    max_output_tokens: int | None = None
    efforts: list[str] = field(default_factory=lambda: list(DEFAULT_EFFORTS))
    default_effort: str = "medium"
    display_name: str | None = None
    input_modalities: list[str] = field(default_factory=lambda: ["text"])
    discovered_at: float | None = field(default=None, compare=False)


@dataclass
class Discovery:
    openai: OpenAIAuth
    openai_models: list[dict[str, Any]]
    routes: list[Route]
    errors: int = 0
    # Remote providers whose /models probe failed transiently (provider -> short reason).
    transient_failures: dict[str, str] = field(default_factory=dict)


def _is_loopback(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname or ""
    return host in ("localhost", "::1") or host.startswith("127.")


def http_json(method: str, url: str, headers: dict[str, str] | None = None,
              body: Any = None, timeout: float = 10) -> tuple[int, Any]:
    """Tiny JSON HTTP client. Loopback URLs never go through HTTP(S)_PROXY."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "content-type": "application/json", "accept": "application/json", **(headers or {})})
    handlers = [urllib.request.ProxyHandler({})] if _is_loopback(url) else []
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode(errors="replace")[:500]


def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:
        return {}


def read_openai_auth(codex_home: Path) -> OpenAIAuth:
    path = codex_home / "auth.json"
    try:
        auth = json.loads(path.read_text())
    except (OSError, ValueError):
        return OpenAIAuth(mode="none")
    tokens = auth.get("tokens") or {}
    if tokens.get("access_token"):
        claims = _jwt_claims(tokens["access_token"])
        id_claims = _jwt_claims(tokens.get("id_token") or "")
        acct = tokens.get("account_id") or (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
        return OpenAIAuth(mode="chatgpt", upstream=CHATGPT_BASE, account_id=acct,
                          access_token=tokens["access_token"], email=id_claims.get("email"),
                          expires_at=claims.get("exp"))
    if auth.get("OPENAI_API_KEY"):
        return OpenAIAuth(mode="apikey", upstream=OPENAI_API_BASE, api_key=auth["OPENAI_API_KEY"])
    return OpenAIAuth(mode="none")


def _codex_client_version() -> str:
    try:
        result = subprocess.run(["codex", "--version"], capture_output=True, text=True, timeout=3, check=True)
        if match := re.match(r"codex(?:-cli)?\s+(\d+\.\d+\.\d+)\b", result.stdout.strip()):
            return match[1]
    except (OSError, subprocess.SubprocessError):
        pass
    # shortcut: pinned version on hosts without a working CLI, update if discovery loses models there.
    return "0.177.3"


def _openai_models(cfg: Config, auth: OpenAIAuth, *, report_exclusions: bool = False) -> list[dict[str, Any]]:
    cache = cfg.codex_home / "models_cache.json"
    models: list[dict[str, Any]] = []
    try:
        models = json.loads(cache.read_text()).get("models") or []
    except (OSError, ValueError):
        pass
    if auth.mode == "chatgpt":
        try:
            status, data = http_json("GET", f"{CHATGPT_BASE}/models?client_version={_codex_client_version()}", headers={
                "authorization": f"Bearer {auth.access_token}", "chatgpt-account-id": auth.account_id or ""})
            if status == 200 and isinstance(data, dict) and isinstance(data.get("models"), list):
                models = data["models"]
        except (urllib.error.URLError, OSError, TimeoutError):
            pass  # Keep cached models usable during network failures.
    # Real OpenAI slugs never contain "/"; such entries were cached from another gateway's catalog.
    models = [m for m in models if m.get("visibility", "list") == "list" and m.get("slug") and "/" not in m["slug"]]
    if cfg.openai_include:
        if report_exclusions and (excluded := sorted({m["slug"] for m in models} - set(cfg.openai_include))):
            ui.info("GPT excluded by openai.include: " + ", ".join(excluded))
            ui.info(f"Edit openai.include in {cfg.path} to list them, then run `ocx restart`.")
        models = [m for m in models if m["slug"] in cfg.openai_include]
    if pattern := cfg.openai_exclude_regex:
        models = [m for m in models if not pattern.search(m["slug"])]
    for m in models:
        cap = min([c for c in (cfg.openai_context.get(m["slug"]), cfg.max_context_window) if c] or [0])
        if cap and cap < (m.get("context_window") or cap + 1):
            m["context_window"] = m["max_context_window"] = cap
            if m.get("auto_compact_token_limit"):
                m["auto_compact_token_limit"] = min(m["auto_compact_token_limit"], int(cap * 0.9))
    return models


def _context_from(entry: dict[str, Any]) -> int | None:
    for src in (entry, entry.get("meta") or {}, entry.get("metadata") or {}):
        for k in CONTEXT_KEYS:
            v = src.get(k)
            if isinstance(v, int) and v > 0:
                return v
    return None


def _wire_cache() -> dict[str, str]:
    try:
        return json.loads((STATE_DIR / "wire-cache.json").read_text())
    except (OSError, ValueError):
        return {}


def _detect_wire(p: ProviderCfg, model: str, headers: dict[str, str]) -> str:
    if p.wire_api:
        return p.wire_api
    if "anthropic.com" in p.base_url:
        return "anthropic"
    cache = _wire_cache()
    if p.base_url in cache:
        return cache[p.base_url]
    status, _ = http_json("POST", f"{p.base_url}/responses", headers=headers, timeout=60, body={
        "model": model, "input": "Reply with: ok", "max_output_tokens": 16, "stream": False})
    wire = "chat" if status in (404, 405, 501) else "responses"
    cache[p.base_url] = wire
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "wire-cache.json").write_text(json.dumps(cache, indent=2))
    return wire


def provider_headers(p: ProviderCfg) -> dict[str, str]:
    h = dict(p.headers)
    if p.api_key:
        if p.wire_api == "anthropic":
            h.setdefault("x-api-key", p.api_key)
            h.setdefault("anthropic-version", "2023-06-01")
        else:
            h["authorization"] = f"Bearer {p.api_key}"
    return h


TRANSIENT_HTTP = (429, 500, 502, 503, 504)


def _fetch_models(p: ProviderCfg, headers: dict[str, str]) -> tuple[int, Any]:
    """Fetch `/models`, retrying once on a transient 5xx/429 or fast remote disconnect."""
    url = f"{p.base_url}/models"
    for attempt in range(2):
        try:
            status, data = http_json("GET", url, headers=headers, timeout=10)
        except TimeoutError:
            raise
        except (urllib.error.URLError, OSError) as e:
            if attempt == 0 and not _is_loopback(p.base_url) and not isinstance(getattr(e, "reason", None), TimeoutError):
                time.sleep(0.5)
                continue
            raise
        if status in TRANSIENT_HTTP and attempt == 0:
            time.sleep(0.5)
            continue
        return status, data
    raise AssertionError("unreachable")


def _is_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _matches_pattern(model_id: str, pattern: str) -> bool:
    if _is_glob(pattern):
        return fnmatch.fnmatchcase(model_id.lower(), pattern.lower())
    return pattern in model_id


def _expand_models(p: ProviderCfg, served: dict[str, dict[str, Any]] | None) -> list[ModelCfg]:
    if p.models_auto:
        assert served is not None
        return [ModelCfg(id=mid) for mid in served if not p.include or any(_matches_pattern(mid, pat) for pat in p.include)]
    exact_ids = {m.id for m in p.models if not _is_glob(m.id)}
    wanted: list[ModelCfg] = []
    seen: set[str] = set()
    for m in p.models:
        if not _is_glob(m.id):
            if m.id not in seen:
                seen.add(m.id)
                wanted.append(m)
            continue
        if served is None:
            ui.warn(f"{m.id}: wildcard model pattern needs /models; skipped")
            continue
        for mid in served:
            if mid in seen or mid in exact_ids:
                continue
            if fnmatch.fnmatchcase(mid.lower(), m.id.lower()):
                seen.add(mid)
                wanted.append(replace(m, id=mid, display_name=None))
    return wanted


def compatible_route(route: Route, provider: ProviderCfg | None, max_context_window: int | None = None) -> bool:
    """Return True only if a cached route still matches the provider's current config and caps."""
    if provider is None or not provider.enabled or route.base_url != provider.base_url:
        return False
    if provider.wire_api is not None and route.wire != provider.wire_api:
        return False
    if max_context_window and route.context_window > max_context_window:
        return False
    if provider.exclude_regex and provider.exclude_regex.search(route.upstream_model):
        return False
    if provider.models_auto:
        return not provider.include or any(_matches_pattern(route.upstream_model, pat) for pat in provider.include)
    model = next((m for m in provider.models if not _is_glob(m.id) and m.id == route.upstream_model), None)
    matched_glob = False
    if model is None:
        model = next((m for m in provider.models
                      if _is_glob(m.id) and fnmatch.fnmatchcase(route.upstream_model.lower(), m.id.lower())), None)
        matched_glob = model is not None
    if model is None:
        return False
    if model.context_window and route.context_window > int(model.context_window):
        return False
    if model.max_output_tokens is not None and route.max_output_tokens != model.max_output_tokens:
        return False
    if model.reasoning_efforts is not None and route.efforts != model.reasoning_efforts:
        return False
    if model.default_effort is not None and route.default_effort != model.default_effort:
        return False
    if not matched_glob and model.display_name is not None and route.display_name != model.display_name:
        return False
    if model.input_modalities is not None and route.input_modalities != model.input_modalities:
        return False
    return True


def reconcile_transient_routes(cfg: Config, d: Discovery, cached: list[Route],
                               eligible: set[str] | None = None,
                               *, now: float | None = None,
                               grace_seconds: float | None = None) -> set[str]:
    """Keep compatible, non-expired cached routes for providers with transient /models failures."""
    providers = {p.name: p for p in cfg.providers}
    target = set(d.transient_failures) if eligible is None else set(d.transient_failures) & eligible
    if not target:
        return set()
    by_provider: dict[str, list[Route]] = {}
    for r in d.routes:
        by_provider.setdefault(r.provider, []).append(r)
    kept_providers: set[str] = set()
    max_ctx = getattr(cfg, "max_context_window", None)
    check_now = time.time() if now is None else now
    for r in cached:
        if r.provider not in target or not compatible_route(r, providers.get(r.provider), max_ctx):
            continue
        if grace_seconds is not None and r.discovered_at is not None and check_now - r.discovered_at > grace_seconds:
            continue
        by_provider.setdefault(r.provider, []).append(r)
        kept_providers.add(r.provider)
    if kept_providers:
        order = [p.name for p in cfg.providers]
        extra = [name for name in by_provider if name not in order]
        d.routes = [r for name in (*order, *extra) for r in by_provider.get(name, [])]
    return kept_providers


def _discover_provider_detail(p: ProviderCfg) -> tuple[list[Route], bool, str | None]:
    headers = provider_headers(p)
    ui.head(f"{p.name}  ({p.base_url}, key: {p.api_key_source})")
    loopback = _is_loopback(p.base_url)
    try:
        status, data = _fetch_models(p, headers)
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        if loopback:
            ui.info(f"not running locally ({p.base_url}); skipped")
            return [], True, None
        reason = str(getattr(e, "reason", e))
        ui.warn(f"unreachable ({reason}): {p.name} models not listed")
        return [], False, f"unreachable ({reason})"
    served: dict[str, dict[str, Any]] | None = None
    if status in (401, 403):
        ui.warn(f"authentication failed (HTTP {status}); check the api key ({p.api_key_source}): {p.name} models not listed")
        return [], False, None
    if status == 200 and isinstance(data, dict) and isinstance(data.get("data"), list):
        served = {str(m.get("id")): m for m in data["data"] if m.get("id")}
    elif status == 404:
        ui.warn("provider has no /models endpoint; trusting the configured model list")
    else:
        ui.warn(f"/models returned HTTP {status} ({str(data)[:200]}): {p.name} models not listed")
        transient = f"HTTP {status}" if status in TRANSIENT_HTTP and not loopback else None
        return [], False, transient

    if p.models_auto and served is None:
        ui.err("models: auto needs a /models endpoint; list the models explicitly")
        return [], False, None
    wanted = _expand_models(p, served)

    routes: list[Route] = []
    for m in wanted:
        if p.exclude_regex and p.exclude_regex.search(m.id):
            continue
        if served is not None and m.id not in served:
            ui.warn(f"{m.id}: not served by the provider; not listed")
            continue
        try:
            wire = _detect_wire(p, m.id, headers)
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            ui.warn(f"{m.id}: probe failed ({e}); not listed")
            continue
        entry = served.get(m.id, {}) if served else {}
        listed = _context_from(entry) if served else None
        if m.context_window:
            ctx, src = int(m.context_window), "config"
            if listed and listed < ctx:
                ui.warn(f"{m.id}: config context {ui.fmt_tokens(ctx)} > provider-reported {ui.fmt_tokens(listed)}; using {ui.fmt_tokens(listed)}")
                ctx, src = listed, "provider"
        elif listed:
            ctx, src = listed, "provider /models"
        elif wire == "anthropic":
            ctx, src = ANTHROPIC_CONTEXT, "anthropic default"
        else:
            ctx, src = DEFAULT_CONTEXT, "default"
            ui.warn(f"{m.id}: context window unknown; using {ui.fmt_tokens(ctx)} (set context_window in the config)")
        if ctx < MIN_CONTEXT:
            ui.warn(f"{m.id}: context {ui.fmt_tokens(ctx)} is below the ~{ui.fmt_tokens(MIN_CONTEXT)} Codex needs for its own prompt; not listed")
            continue
        deepseek_v41 = p.name == "local-vllm" and m.id.lower().startswith("deepseek-ai/deepseek-v4.1")
        efforts = m.reasoning_efforts or (
            ["low", "high", "xhigh", "max"]
            if deepseek_v41
            else list(DEFAULT_EFFORTS)
        )
        default = m.default_effort or ("medium" if "medium" in efforts else "high" if deepseek_v41 and "high" in efforts else efforts[-1])
        max_out, display, modalities = m.max_output_tokens, m.display_name, m.input_modalities
        if wire == "anthropic":
            # Anthropic /models reports max_tokens (output) and display_name; Claude takes images.
            if max_out is None and isinstance(entry.get("max_tokens"), int):
                max_out = entry["max_tokens"]
            display = display or entry.get("display_name")
            modalities = modalities or ["text", "image"]
        routes.append(Route(
            slug=f"{p.name}/{m.id}", provider=p.name, upstream_model=m.id, base_url=p.base_url,
            wire=wire, context_window=ctx, context_source=src, max_output_tokens=max_out,
            efforts=efforts, default_effort=default, display_name=display,
            input_modalities=modalities or ["text"], discovered_at=time.time(),
        ))
        ui.ok(f"{p.name}/{m.id}  ctx {ui.fmt_tokens(ctx)} ({src})  wire {wire}")
    return routes, True, None


def _discover_provider(p: ProviderCfg) -> tuple[list[Route], bool]:
    routes, ok, _ = _discover_provider_detail(p)
    return routes, ok


def discover(cfg: Config) -> Discovery:
    errors = 0
    ui.head(f"Codex home: {cfg.codex_home}")
    auth = read_openai_auth(cfg.codex_home)
    openai_models: list[dict[str, Any]] = []
    if not cfg.openai_enabled:
        ui.info("ChatGPT models disabled in config")
    elif auth.mode == "none":
        ui.warn("not logged in to Codex (no auth.json): GPT models skipped. Run `codex login` or sign in in the Codex app.")
    else:
        openai_models = _openai_models(cfg, auth, report_exclusions=True)
        who = auth.email or auth.account_id or "API key"
        if auth.mode == "chatgpt" and auth.expires_at and auth.expires_at < time.time():
            ui.info("access token expired; Codex refreshes it on the next request")
        if openai_models:
            ui.ok(f"ChatGPT ({auth.mode}, {who}): {len(openai_models)} models: " + ", ".join(m["slug"] for m in openai_models))
        else:
            ui.warn("no GPT models available after discovery and configured filters; run `ocx status` for details")

    routes: list[Route] = []
    transient_failures: dict[str, str] = {}
    for p in cfg.providers:
        if not p.enabled:
            continue
        r, ok, transient = _discover_provider_detail(p)
        routes += r
        if not ok:
            errors += 1
        if transient is not None:
            transient_failures[p.name] = transient
    cap = cfg.max_context_window
    capped = [r.slug for r in routes if cap and r.context_window > cap]
    for r in routes:
        if r.slug in capped:
            r.context_window, r.context_source = cap, f"{r.context_source}, capped"
    if capped:
        ui.info(f"max_context_window {ui.fmt_tokens(cap)}: capped {len(capped)} model(s)")
    return Discovery(openai=auth, openai_models=openai_models, routes=routes, errors=errors,
                     transient_failures=transient_failures)


def save_routes(routes: list[Route]) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / "routes.json"
    content = json.dumps([asdict(r) for r in routes], indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix="routes-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def load_routes() -> list[Route]:
    try:
        return [Route(**r) for r in json.loads((STATE_DIR / "routes.json").read_text())]
    except (OSError, ValueError, TypeError):
        return []
