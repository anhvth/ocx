"""The local router Codex and Claude talk to (http://127.0.0.1:<port>).

Codex (OpenAI Responses, /v1/responses):
  a configured provider model -> that provider (sanitized); everything else -> ChatGPT's Codex
  backend (or api.openai.com for API-key logins) with Codex's own login.
Claude Code / Claude Desktop (Anthropic Messages, /v1/messages):
  claude-* -> api.anthropic.com with the client's own login (or this machine's, for Desktop);
  <provider>/<model> -> that provider's native Messages endpoint; gpt-* -> ChatGPT, translated.

Every request must carry the router token (~/.local/state/ocx/token) as
x-ocx-token, a Bearer token or x-api-key; Codex may instead present its own login.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import json
import os
import re
import time
import uuid
from collections import deque
from typing import Any

import aiohttp
from aiohttp import web

from . import __version__, ui
from .anthropic_adapter import from_messages, to_messages
from .chat_adapter import from_chat, sse_events, to_chat
from .config import (ANTHROPIC_BASE, DEFAULT_PROVIDER_ID, DEFAULT_REFRESH_INTERVAL_HOURS,
                     TOKEN_HEADERS, Config, router_token)
from .messages_adapter import Translator, fold_system_messages, to_responses
from .landing import render_landing
from .updates import latest_version, version_parts
from .usage import fetch_codex_usage
from .token_usage import TokenUsage
from .discovery import (_is_loopback, compatible_route, load_routes, provider_headers,
                        read_openai_auth, reconcile_transient_routes)
from .transforms import (compact_v1_output, compaction_body, encode_summary, is_compaction_request,
                         response_text, sanitize_request, user_texts)

CLAUDE_MODELS = [("claude-opus-5-5", "Claude Opus 5.5"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
                 ("claude-haiku-5-5", "Claude Haiku 5.5"), ("claude-fable-5-1", "Claude Fable 5.1")]
HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "accept-encoding",
       "proxy-connection", "proxy-authorization", "upgrade", "te", "trailer", "content-encoding"}
# Provider snapshots end in a date, e.g. `deepseek-v4.1-flash-1214` (2026-12-14).
SNAPSHOT_ID = re.compile(r"^(?P<base>.+?)-(?P<date>\d{4})$")


def _log(msg: str) -> None:
    if " -> " in msg and not msg.lstrip().startswith(("✓", "⚠", "✗")):
        code = msg.rsplit(" -> ", 1)[1][:3]
        msg = ("✓ " if code.startswith("2") else "✗ ") + msg
    # router.log is meant for `tail -f`, so status lines are always colored there
    print(ui.paint(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"), flush=True)


def _error(status: int, message: str, etype: str = "ocx_error") -> web.Response:
    return web.json_response({"error": {"message": message, "type": etype}}, status=status)


def _aerror(status: int, message: str, etype: str = "api_error") -> web.Response:
    """Error in Anthropic's shape, so Claude clients show the message."""
    return web.json_response({"type": "error", "error": {"type": etype, "message": message}}, status=status)


def _same(a: str | None, b: str | None) -> bool:
    return bool(a and b) and hmac.compare_digest(a.encode(), b.encode())


class Router:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.providers = {p.name: p for p in cfg.providers}
        max_ctx = getattr(cfg, "max_context_window", None)
        self.routes = {r.slug: r for r in load_routes()
                       if compatible_route(r, self.providers.get(r.provider), max_ctx)}
        self.token = router_token()
        self.message_usage: deque[dict[str, Any]] = deque(maxlen=100)
        self.message_count = 0
        self.direct: aiohttp.ClientSession | None = None
        self.proxied: aiohttp.ClientSession | None = None
        self.update_available: str | None = None
        self.update_monitor: asyncio.Task | None = None
        now = time.time()
        self._last_ok: dict[str, float] = {}
        for r in self.routes.values():
            ts = r.discovered_at if r.discovered_at is not None else now
            self._last_ok[r.provider] = max(self._last_ok.get(r.provider, ts), ts)
        self._last_saved: float = now
        self._failed_reasons: dict[str, str] = {}

    def refresh_interval(self) -> float:
        if HEALTH_INTERVAL is not None:
            return float(HEALTH_INTERVAL)
        return getattr(self.cfg, "refresh_interval_hours", DEFAULT_REFRESH_INTERVAL_HOURS) * 3600

    async def on_startup(self, _app: web.Application) -> None:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=900)
        self.direct = aiohttp.ClientSession(trust_env=False, timeout=timeout, auto_decompress=True)
        self.proxied = aiohttp.ClientSession(trust_env=True, timeout=timeout, auto_decompress=True)
        self.update_monitor = asyncio.create_task(self.watch_updates())
        if (self.cfg.providers or self.cfg.openai_enabled) and self.refresh_interval() > 0:
            self.monitor = asyncio.create_task(self.watch_providers())

    async def on_cleanup(self, _app: web.Application) -> None:
        if getattr(self, "monitor", None):
            self.monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.monitor
        if self.update_monitor:
            self.update_monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.update_monitor
        for s in (self.direct, self.proxied):
            if s:
                await s.close()

    async def watch_updates(self) -> None:
        await asyncio.sleep(5)  # Let the router start serving before checking GitHub.
        while True:
            latest = await asyncio.to_thread(latest_version)
            if latest is not None:
                available = latest if version_parts(latest) > version_parts(__version__) else None
                if available and available != self.update_available:
                    _log(f"⚠ ocx {available} is available; run `ocx update`")
                self.update_available = available
            await asyncio.sleep(24 * 60 * 60)

    async def watch_providers(self) -> None:
        """Re-discover periodically, including new GPT models and changed model metadata.

        Codex reads the catalog when an app-server/CLI session starts, so the change shows up in the
        next Codex session or Desktop relaunch; requests to a dropped model fail fast meanwhile.
        """
        while True:
            await asyncio.sleep(self.refresh_interval())
            try:
                d, out = await asyncio.to_thread(_quiet_discover, self.cfg)
            except Exception as e:  # never let the monitor kill the router
                _log(f"health check failed: {e!r}")
                continue
            now = time.time()
            transient = d.transient_failures
            live_providers = {r.provider for r in d.routes}
            for name in live_providers:
                self._last_ok[name] = now
            for name in sorted(set(self._failed_reasons) - set(transient)):
                self._failed_reasons.pop(name, None)
                if name in live_providers:
                    _log(f"✓ {name}: /models reachable again")
            existing_providers = {r.provider for r in self.routes.values()}
            grace = refresh_grace_seconds(self.cfg)
            eligible = {name for name in transient if now - self._last_ok.get(name, -1e9) <= grace}
            expired = (set(transient) - eligible) & existing_providers
            kept_providers = reconcile_transient_routes(
                self.cfg, d, list(self.routes.values()), eligible, now=now, grace_seconds=grace)
            logged_warnings = False
            for name in sorted(kept_providers):
                reason = transient[name]
                if self._failed_reasons.get(name) != reason:
                    if not logged_warnings:
                        for line in out.splitlines():
                            if "⚠" in line or "✗" in line:
                                _log(line.strip())
                        logged_warnings = True
                    _log(f"⚠ {name}: /models check failed ({reason}); keeping existing routes")
                    self._failed_reasons[name] = reason
            for name in sorted(expired):
                self._failed_reasons.pop(name, None)
                _log(f"⚠ {name}: /models failed for >{int(grace)}s ({transient[name]}); dropping cached routes")
            new = {r.slug: r for r in d.routes}
            from .codex_setup import CATALOG, build_catalog, write_catalog
            catalog = build_catalog(d)
            try:
                previous = json.loads(CATALOG.read_text())
            except (OSError, ValueError):
                previous = {}
            if new == self.routes and catalog == previous:
                # Refresh in-memory discovered_at on healthy ticks; periodically persist freshness for cmd_start.
                self.routes = new
                if live_providers and now - self._last_saved >= ROUTE_GRACE_SECONDS / 2:
                    from .discovery import save_routes
                    try:
                        save_routes(d.routes)
                        self._last_saved = now
                    except Exception as e:
                        _log(f"route freshness sync failed: {e!r}")
                continue
            old_gpt = {m["slug"] for m in previous.get("models", []) if "/" not in m["slug"]}
            new_gpt = {m["slug"] for m in d.openai_models}
            for slug in sorted(new_gpt - old_gpt):
                _log(f"✓ {slug} added to the Codex model list")
            for slug in sorted(old_gpt - new_gpt):
                _log(f"⚠ {slug} removed from the Codex model list")
            for slug in sorted(set(self.routes) - set(new)):
                _log(f"⚠ {slug} is no longer reachable; removed from the model list")
            for slug in sorted(set(new) - set(self.routes)):
                _log(f"✓ {slug} added to the model list")
            if not logged_warnings:
                for line in out.splitlines():
                    if "⚠" in line or "✗" in line:
                        _log(line.strip())
            from .claude_setup import apply_claude_config
            from .discovery import save_routes
            from .pi_setup import apply_pi_config
            try:
                save_routes(d.routes)
                self._last_saved = now
                write_catalog(catalog)
            except Exception as e:
                _log(f"route/catalog publication failed: {e!r}")
                continue
            self.routes = new
            for label, fn in (("Claude", apply_claude_config), ("Pi", apply_pi_config)):
                try:
                    await asyncio.to_thread(fn, self.cfg, d)
                except Exception as e:
                    _log(f"{label} model sync failed: {e!r}")

    def session(self, url: str) -> aiohttp.ClientSession:
        assert self.direct and self.proxied
        return self.direct if _is_loopback(url) else self.proxied

    # ---------------------------------------------------------------- endpoints
    async def healthz(self, _req: web.Request) -> web.Response:
        if "cf-connecting-ip" in _req.headers:
            return web.Response(status=403)
        auth = read_openai_auth(self.cfg.codex_home)
        return web.json_response({"status": "ok", "service": DEFAULT_PROVIDER_ID, "version": __version__,
                                  "pid": os.getpid(), "openai": auth.mode, "routes": sorted(self.routes)})

    def _groups(self) -> list[dict[str, Any]]:
        from .codex_setup import CATALOG
        try:
            catalog = json.loads(CATALOG.read_text()).get("models", [])
        except (OSError, ValueError):
            catalog = []
        catalog_by_slug = {str(m.get("slug")): m for m in catalog if isinstance(m, dict)}
        openai = []
        for slug in sorted(set(self.gpt_models())):
            metadata = catalog_by_slug.get(slug, {})
            modalities = metadata.get("input_modalities") or []
            openai.append({"slug": slug, "context": metadata.get("context_window", 0),
                           "images": "image" in modalities,
                           "reasoning": bool(metadata.get("supported_reasoning_levels"))})
        providers: dict[str, list[dict[str, Any]]] = {}
        for route in self.routes.values():
            providers.setdefault(route.provider, []).append({
                "slug": route.slug, "context": route.context_window,
                "images": "image" in route.input_modalities,
                "reasoning": any(effort not in ("none", "off") for effort in route.efforts),
            })
        groups = ([] if not openai else [{"provider": "OpenAI / ChatGPT", "models": openai}])
        for provider, models in sorted(providers.items()):
            group = {"provider": provider, "models": sorted(models, key=lambda model: model["slug"])}
            config = self.providers.get(provider)
            if config and _is_loopback(config.base_url):
                group["endpoint"] = config.base_url
                group["note"] = "local endpoint — usually an SSH/tunnel forward to a remote server"
            groups.append(group)
        return groups

    async def landing(self, req: web.Request) -> web.Response:
        """Serve public model metadata without exposing router credentials."""
        # The public tunnel intentionally permits only token-authenticated Claude requests.
        if "cf-connecting-ip" in req.headers:
            return web.Response(status=403)
        usage = await asyncio.to_thread(fetch_codex_usage, read_openai_auth(self.cfg.codex_home))
        html_page = render_landing(__version__, self.cfg.base_url, self._groups(), usage, list(self.message_usage),
                                   update_available=self.update_available)
        return web.Response(text=html_page, content_type="text/html", charset="utf-8")

    async def overview_api(self, req: web.Request) -> web.Response:
        """Public read-only JSON for the dashboard's live refresh (no secrets)."""
        if "cf-connecting-ip" in req.headers:
            return web.Response(status=403)
        usage = await asyncio.to_thread(fetch_codex_usage, read_openai_auth(self.cfg.codex_home))
        return web.json_response({"version": __version__, "base_url": self.cfg.base_url,
                                  "groups": self._groups(), "usage": usage,
                                  "messages": list(self.message_usage), "ts": time.time(),
                                  "update_available": self.update_available})

    def record_usage(self, capture: TokenUsage, status: int) -> None:
        self.message_count += 1
        self.message_usage.appendleft({"sequence": self.message_count, **capture.result(status)})

    def _uses_router_token(self, req: web.Request) -> bool:
        h = req.headers
        return (any(_same(h.get(k), self.token) for k in (*TOKEN_HEADERS, "x-api-key"))
                or _same(h.get("authorization"), f"Bearer {self.token}"))

    def authorized(self, req: web.Request, claude: bool) -> bool:
        if self._uses_router_token(req):
            return True
        if claude:
            return False
        auth = read_openai_auth(self.cfg.codex_home)  # Codex sends its own login; only this user can read it
        cred = auth.access_token or auth.api_key
        return _same(req.headers.get("authorization"), f"Bearer {cred}" if cred else None)

    async def handle(self, req: web.Request) -> web.StreamResponse:
        tail = req.match_info["tail"]
        raw = await req.read()
        claude = tail.startswith("v1/messages") or "anthropic-version" in req.headers
        if req.method == "HEAD":  # connectivity probes (Claude Code's HEAD /api/hello) carry no token
            return web.Response(status=200)
        if "cf-connecting-ip" in req.headers and not (claude and self._uses_router_token(req)):
            # through the public tunnel (Claude app SSH sessions): only the Claude endpoints, only with the token
            _log(f"{req.method} /{tail} -> 403 (tunnel)")
            return web.Response(status=403)
        if not self.authorized(req, claude):
            msg = ("ocx: missing or wrong router token. Claude clients: re-run "
                   "`ocx start` (it writes the token into Claude's settings) and restart them.")
            _log(f"{req.method} /{tail} -> 401 (no router token)")
            return _aerror(401, msg, "authentication_error") if claude else _error(401, msg)
        if claude and req.method == "POST" and tail.startswith("v1/messages"):
            return await self.claude_messages(req, tail, raw)
        if claude and req.method == "GET" and tail == "v1/models":
            return web.json_response(self.claude_model_list())
        if req.method == "POST" and tail in ("v1/responses", "v1/responses/compact"):
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if isinstance(body, dict) and "/" in str(body.get("model", "")) and body["model"] not in self.routes:
                alias = self.resolve_alias(body["model"])
                if alias:
                    _log(f"{body['model']} => {alias} (matched by model name)")
                    body["model"] = alias
                else:
                    return _error(404, f"ocx: unknown or currently unreachable model {body['model']}. "
                                       f"Available: {', '.join(sorted(self.routes)) or '(none)'}. "
                                       "`ocx status` shows what is up.", "model_not_found")
            if isinstance(body, dict) and body.get("model") in self.routes:
                return await self.routed(req, tail, body)
        return await self.forward_openai(req, tail, raw)

    def resolve_alias(self, slug: str) -> str | None:
        """`old-provider/qwen4-max-preview` -> `alibaba/qwen4-max-preview` when exactly one route serves that model
        (keeps old threads and `-m` habits working after a provider is renamed)."""
        name = slug.split("/", 1)[1]
        hits = [r.slug for r in self.routes.values() if r.upstream_model == name]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return None
        # An undated name (`deepseek-v4.1-flash`) follows the provider's one dated snapshot
        # (`deepseek-v4.1-flash-1214`) so threads saved before a pin keep working.
        snapshots = [r.slug for r in self.routes.values()
                     if (base := SNAPSHOT_ID.match(r.upstream_model)) and base.group("base") == name]
        return snapshots[0] if len(snapshots) == 1 else None

    # ---------------------------------------------------------------- Claude clients (Anthropic Messages)
    def gpt_models(self) -> list[str]:
        from .codex_setup import CATALOG
        try:
            models = json.loads(CATALOG.read_text()).get("models", [])
        except (OSError, ValueError):
            return []
        return [m["slug"] for m in models if "/" not in m.get("slug", "/")]

    def claude_model_list(self) -> dict[str, Any]:
        rows = [(m, label) for m, label in CLAUDE_MODELS]
        rows += [(s, s) for s in self.gpt_models()]
        data = [{"type": "model", "id": m, "display_name": label, "created_at": "2026-01-01T00:00:00Z"}
                for m, label in rows]
        data += [{"type": "model", "id": r.slug, "display_name": r.display_name or r.slug,
                  "created_at": "2026-01-01T00:00:00Z", "max_input_tokens": r.context_window}
                 for r in self.routes.values()
                 if (p := self.providers.get(r.provider)) is not None and p.anthropic_url]
        return {"data": data, "has_more": False, "first_id": data[0]["id"] if data else None,
                "last_id": data[-1]["id"] if data else None}

    async def claude_messages(self, req: web.Request, tail: str, raw: bytes) -> web.StreamResponse:
        try:
            body = json.loads(raw)
        except ValueError:
            return _aerror(400, "invalid JSON body", "invalid_request_error")
        model = str(body.get("model", "")).removesuffix("[1m]")
        if model.startswith("anthropic/"):
            model = model.split("/", 1)[1]
        count = tail.endswith("/count_tokens")
        if "/" in model:
            if model not in self.routes:
                alias = self.resolve_alias(model)
                if not alias:
                    return _aerror(404, f"ocx: unknown or currently unreachable model {model}. "
                                        f"Available: {', '.join(sorted(self.routes)) or '(none)'}", "not_found_error")
                model = alias
            route = self.routes[model]
            if count:
                return web.json_response({"input_tokens": len(json.dumps(body)) // 4})
            # Claude clients send effort levels the upstream may not accept; snap the same way as Responses.
            for holder in (body, body.get("output_config")):
                want = holder.get("effort") if isinstance(holder, dict) else None
                if want and want not in route.efforts:
                    holder["effort"] = route.default_effort
            return await self.claude_routed(req, body, route)
        if model.startswith("claude"):
            body["model"] = model
            return await self.claude_native(req, tail, body)
        if count:
            return web.json_response({"input_tokens": len(json.dumps(body)) // 4})
        return await self.claude_gpt(req, body, model)

    async def claude_native(self, req: web.Request, tail: str, body: dict[str, Any]) -> web.StreamResponse:
        headers = {k: v for k, v in req.headers.items() if k.lower() not in HOP and k.lower() not in TOKEN_HEADERS}
        lower = {k.lower(): k for k in headers}
        auth_hdr = headers.get(lower.get("authorization", ""), "")
        api_hdr = headers.get(lower.get("x-api-key", ""), "")
        base = ANTHROPIC_BASE  # a client's own login only ever goes to api.anthropic.com
        if _same(auth_hdr, f"Bearer {self.token}") or _same(api_hdr, self.token) or not (auth_hdr or api_hdr):
            # Claude desktop app (gateway mode) authenticates with the router token. A Claude
            # subscription login is only for Claude Code itself, so this needs an Anthropic API key.
            anth = self.providers.get("anthropic")
            if not (anth and anth.api_key):
                return _aerror(401, "ocx: claude-* through the gateway needs an Anthropic API key "
                                    "(set ANTHROPIC_API_KEY or `anthropic: {api_key_file: ...}`, then start again)",
                               "authentication_error")
            for k in ("authorization", "x-api-key"):
                headers.pop(lower.get(k, k), None)
            headers["x-api-key"] = anth.api_key
            if "anthropic-version" not in lower:
                headers["anthropic-version"] = "2023-06-01"
            base = anth.base_url
        url = f"{base.rsplit('/v1', 1)[0]}/{tail}" + (f"?{req.query_string}" if req.query_string else "")
        return await self.stream(req, "POST", url, headers, json.dumps(body).encode(), label=f"claude {body['model']}")

    async def claude_routed(self, req: web.Request, body: dict[str, Any], route: Any) -> web.StreamResponse:
        provider = self.providers.get(route.provider)
        if provider is None or not provider.anthropic_url:
            return _aerror(400, f"ocx: provider {route.provider} has no Anthropic Messages endpoint; "
                                "set `anthropic_url:` for it in the config", "invalid_request_error")
        headers = {"content-type": "application/json",
                   "anthropic-version": req.headers.get("anthropic-version", "2023-06-01")}
        if provider.api_key:
            headers["x-api-key"] = provider.api_key
            headers["authorization"] = f"Bearer {provider.api_key}"
        headers.update(provider.headers)
        body = {**body, "model": route.upstream_model, "messages": fold_system_messages(body.get("messages") or [])}
        for k in ("context_management", "container", "mcp_servers"):
            body.pop(k, None)
        if dump_dir := os.environ.get("OCX_DUMP_DIR") or os.environ.get("OPENCODEX_DESKTOP_DUMP_DIR"):
            # Debugging only: bodies contain prompts.
            with open(os.path.join(dump_dir, f"{time.time():.3f}.json"), "w") as f:
                json.dump(body, f)
        return await self.stream(req, "POST", f"{provider.anthropic_url}/messages", headers,
                                 json.dumps(body).encode(), label=f"{route.slug} (claude)", model=route.slug)

    async def claude_gpt(self, req: web.Request, body: dict[str, Any], model: str) -> web.StreamResponse:
        auth = read_openai_auth(self.cfg.codex_home)
        if auth.mode == "none" or not auth.upstream:
            return _aerror(401, "ocx: not logged in to Codex; run `codex login`", "authentication_error")
        headers = {"content-type": "application/json", "accept": "text/event-stream",
                   "Authorization": f"Bearer {auth.access_token or auth.api_key}"}
        if auth.mode == "chatgpt" and auth.account_id:
            headers["ChatGPT-Account-ID"] = auth.account_id
        payload = to_responses(body, model, self.routes.get(model))
        url = f"{auth.upstream}/responses"
        start = time.monotonic()
        tr = Translator(model)
        streaming = bool(body.get("stream"))
        resp: web.StreamResponse | None = None
        capture = TokenUsage(model, streaming=True)
        status = 502
        try:
            async with self.session(url).post(url, headers=headers, json=payload) as up:
                status = up.status
                if up.status >= 400:
                    text = (await up.text())[:1000]
                    _log(f"{model} (claude) -> {up.status} {text[:300]}")
                    return _aerror(up.status, f"ChatGPT: {text}")
                if streaming:
                    resp = web.StreamResponse(status=200, headers={"content-type": "text/event-stream",
                                                                   "cache-control": "no-cache"})
                    await resp.prepare(req)
                    await resp.write(tr.start())
                buf = b""
                async for chunk in up.content.iter_any():
                    buf = (buf + chunk).replace(b"\r\n", b"\n")
                    while b"\n\n" in buf:
                        frame, buf = buf.split(b"\n\n", 1)
                        data = b"".join(line[5:].strip() for line in frame.split(b"\n") if line.startswith(b"data:"))
                        if not data or data == b"[DONE]":
                            continue
                        try:
                            event = json.loads(data)
                            capture.event(event)
                            out = tr.feed(event)
                        except ValueError:
                            continue
                        if out and resp is not None:
                            await resp.write(out)
        except (aiohttp.ClientError, TimeoutError, ConnectionResetError) as e:
            if resp is not None and resp.prepared:
                _log(f"{model} (claude) -> 200 ({time.monotonic() - start:.1f}s, client closed early)")
                return resp
            _log(f"{model} (claude) -> unreachable: {e!r}")
            return _aerror(502, f"ocx: cannot reach ChatGPT: {e}")
        finally:
            self.record_usage(capture, status)
        _log(f"{model} (claude) -> {'200' if not tr.error else '502 ' + tr.error} ({time.monotonic() - start:.1f}s)")
        if resp is not None:
            await resp.write(tr.finish())
            await resp.write_eof()
            return resp
        if tr.error:
            return _aerror(502, f"ChatGPT: {tr.error}")
        return web.json_response(tr.message())

    # ---------------------------------------------------------------- ChatGPT / OpenAI
    async def forward_openai(self, req: web.Request, tail: str, raw: bytes) -> web.StreamResponse:
        auth = read_openai_auth(self.cfg.codex_home)
        if auth.mode == "none" or not auth.upstream:
            return _error(401, "ocx: not logged in to Codex; run `codex login` (or sign in in the Codex app)")
        sub = tail[3:] if tail.startswith("v1/") else tail
        if req.method == "POST" and sub in ("responses", "responses/compact") and raw:
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if isinstance(body, dict) and isinstance(body.get("input"), list):
                # Foreign reasoning IDs survive model switches; OpenAI requires rs_ IDs.
                items = [item for item in body["input"] if not (
                    isinstance(item, dict) and item.get("type") == "reasoning"
                    and "id" in item and not str(item["id"]).startswith("rs_"))]
                if len(items) != len(body["input"]):
                    body["input"] = items
                    raw = json.dumps(body).encode()
        url = f"{auth.upstream}/{sub}" + (f"?{req.query_string}" if req.query_string else "")
        headers = {k: v for k, v in req.headers.items() if k.lower() not in HOP and k.lower() not in TOKEN_HEADERS}
        # Gateway clients present the local token, not an OpenAI credential.
        gateway = self._uses_router_token(req)
        if gateway:
            headers = {k: v for k, v in headers.items()
                       if k.lower() not in ("authorization", "x-api-key", "chatgpt-account-id")}
            if sub == "responses" and auth.mode == "chatgpt" and raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    return _error(400, "invalid JSON")
                if not isinstance(body, dict):
                    return _error(400, "expected a JSON object")
                body.setdefault("instructions", "")
                body["store"] = False
                body["stream"] = True
                body.pop("max_output_tokens", None)
                raw = json.dumps(body).encode()
        lower = {k.lower() for k in headers}
        if "authorization" not in lower:
            headers["Authorization"] = f"Bearer {auth.access_token or auth.api_key}"
        if auth.mode == "chatgpt" and "chatgpt-account-id" not in lower and auth.account_id:
            headers["ChatGPT-Account-ID"] = auth.account_id
        label = f"openai {sub}"
        if sub == "responses" and raw:
            try:
                b = json.loads(raw)
                label += f" {b.get('model')}" + (f" tier={b['service_tier']}" if b.get("service_tier") else "")
            except ValueError:
                pass
        return await self.stream(req, req.method, url, headers, raw, label=label)

    async def stream(self, req: web.Request, method: str, url: str, headers: dict[str, str],
                     data: bytes, label: str, model: str | None = None) -> web.StreamResponse:
        start = time.monotonic()
        resp: web.StreamResponse | None = None
        capture = None
        if method == "POST" and req.path in ("/v1/responses", "/v1/responses/compact", "/v1/messages"):
            try:
                body = json.loads(data)
            except ValueError:
                body = None
            if isinstance(body, dict) and isinstance(body.get("model"), str):
                capture = TokenUsage(model or body["model"], streaming=bool(body.get("stream")))
        status = 502
        try:
            async with self.session(url).request(method, url, headers=headers, data=data) as up:
                status = up.status
                if capture:
                    # ChatGPT can label SSE as application/octet-stream.
                    capture.streaming = up.content_type == "text/event-stream" or (
                        up.status < 400 and up.content_type == "application/octet-stream" and capture.streaming)
                resp = web.StreamResponse(status=up.status, headers={
                    k: v for k, v in up.headers.items() if k.lower() not in HOP})
                await resp.prepare(req)
                head = b""
                async for chunk in up.content.iter_any():
                    if capture:
                        capture.feed(chunk)
                    if up.status >= 400 and len(head) < 2000:
                        head += chunk
                    await resp.write(chunk)
                await resp.write_eof()
                _log(f"{label} -> {up.status} ({time.monotonic() - start:.1f}s)"
                     + (f" {head[:500].decode(errors='replace')}" if up.status >= 400 else ""))
                return resp
        except (aiohttp.ClientError, TimeoutError, ConnectionResetError) as e:
            if resp is not None and resp.prepared:
                # Codex hangs up as soon as it has response.completed; not an upstream problem.
                _log(f"{label} -> {resp.status} ({time.monotonic() - start:.1f}s, client closed early)")
                return resp
            _log(f"{label} -> unreachable: {e!r}")
            return _error(502, f"ocx: cannot reach {url.split('?')[0]}: {e}", "upstream_unreachable")
        finally:
            if capture:
                self.record_usage(capture, status)

    # ---------------------------------------------------------------- routed providers
    async def routed(self, req: web.Request, tail: str, body: dict[str, Any]) -> web.StreamResponse:
        route = self.routes[body["model"]]
        provider = self.providers.get(route.provider)
        if provider is None or not provider.enabled or route.base_url != provider.base_url:
            return _error(500, f"ocx: provider {route.provider} missing or changed in config; re-run start")
        base_url = provider.base_url
        headers = {**provider_headers(provider), "content-type": "application/json"}

        if tail.endswith("/compact") or is_compaction_request(body):
            try:
                summary = await self.summarize(body, route, headers, base_url)
            except UpstreamError as e:
                return _error(e.status, f"{route.slug} compaction failed: {e.message}")
            _log(f"{route.slug} compaction -> {len(summary)} chars")
            if tail.endswith("/compact"):
                kept = user_texts(sanitize_request(body, route).get("input") or [])
                return web.json_response({"output": compact_v1_output(kept, summary)})
            item = {"type": "compaction", "id": f"cmp_{uuid.uuid4().hex[:24]}", "encrypted_content": encode_summary(summary)}
            return await self.replay(req, body, route, [item], None)

        b = sanitize_request(body, route)
        if route.wire in ("chat", "anthropic"):
            try:
                items, usage = await (self.anthropic_call(b, route, headers, base_url) if route.wire == "anthropic"
                                      else self.chat_call(b, route, headers, base_url))
            except UpstreamError as e:
                return _error(e.status, e.message)
            return await self.replay(req, body, route, items, usage)
        data = json.dumps(b).encode()
        return await self.stream(req, "POST", f"{base_url}/responses", headers, data, label=route.slug, model=route.slug)

    async def replay(self, req: web.Request, body: dict[str, Any], route: Any,
                     items: list[dict[str, Any]], usage: dict[str, Any] | None) -> web.StreamResponse:
        events = sse_events(route.slug, items, usage)
        if not body.get("stream"):
            final = json.loads(events[-1].decode().split("data: ", 1)[1])
            return web.json_response(final["response"])
        resp = web.StreamResponse(status=200, headers={"content-type": "text/event-stream", "cache-control": "no-cache"})
        await resp.prepare(req)
        for e in events:
            await resp.write(e)
        await resp.write_eof()
        _log(f"{route.slug} -> 200 (replayed {len(items)} items)")
        return resp

    async def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                        model: str) -> dict[str, Any]:
        capture = TokenUsage(model)
        status = 502
        try:
            async with self.session(url).post(url, headers=headers, json=payload) as up:
                status = up.status
                text = await up.text()
                if up.status >= 400:
                    raise UpstreamError(up.status, text[:1000])
                result = json.loads(text)
                capture.event(result)
                return result
        except (aiohttp.ClientError, TimeoutError) as e:
            raise UpstreamError(502, f"cannot reach {url}: {e}") from e
        finally:
            self.record_usage(capture, status)

    async def chat_call(self, b: dict[str, Any], route: Any, headers: dict[str, str], base_url: str | None = None):
        chat, custom = to_chat(b)
        resp = await self.post_json(f"{base_url or route.base_url}/chat/completions", headers, chat, route.slug)
        return from_chat(resp, custom)

    async def anthropic_call(self, b: dict[str, Any], route: Any, headers: dict[str, str], base_url: str | None = None):
        payload, custom = to_messages(b, route)
        resp = await self.post_json(f"{base_url or route.base_url}/messages", headers, payload, route.slug)
        return from_messages(resp, custom)

    async def summarize(self, body: dict[str, Any], route: Any, headers: dict[str, str], base_url: str | None = None) -> str:
        cb = compaction_body(body, route)
        if route.wire in ("chat", "anthropic"):
            items, _ = await (self.anthropic_call(cb, route, headers, base_url) if route.wire == "anthropic"
                              else self.chat_call(cb, route, headers, base_url))
            return "\n".join(c.get("text", "") for i in items if i["type"] == "message" for c in i["content"])
        return response_text(await self.post_json(f"{base_url or route.base_url}/responses", headers, cb, route.slug))


_ENV_HEALTH_INTERVAL = os.environ.get("OCX_HEALTH_INTERVAL") or os.environ.get("OPENCODEX_DESKTOP_HEALTH_INTERVAL")
HEALTH_INTERVAL: float | None = float(_ENV_HEALTH_INTERVAL) if _ENV_HEALTH_INTERVAL is not None else None
ROUTE_GRACE_SECONDS = int(os.environ.get("OCX_ROUTE_GRACE_SECONDS", str(15 * 60)))


def refresh_grace_seconds(cfg: Config) -> float:
    """Transient route grace window: ROUTE_GRACE_SECONDS plus one refresh interval."""
    interval = float(HEALTH_INTERVAL) if HEALTH_INTERVAL is not None else getattr(cfg, "refresh_interval_hours", 0.0) * 3600
    return ROUTE_GRACE_SECONDS + max(0.0, interval)


def _quiet_discover(cfg: Config):
    from .discovery import discover
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        d = discover(cfg)
    return d, buf.getvalue()


class UpstreamError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def build_app(cfg: Config, router: Router | None = None) -> web.Application:
    router = router or Router(cfg)
    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.on_startup.append(router.on_startup)
    app.on_cleanup.append(router.on_cleanup)
    app.router.add_get("/healthz", router.healthz)
    app.router.add_get("/", router.landing)
    app.router.add_get("/api/overview", router.overview_api)
    app.router.add_get("/favicon.ico", lambda _req: web.Response(status=204))
    app.router.add_route("*", "/{tail:.*}", router.handle)
    return app


def serve(cfg: Config) -> None:
    router = Router(cfg)
    app = build_app(cfg, router)
    interval = cfg.refresh_interval_hours if HEALTH_INTERVAL is None else HEALTH_INTERVAL / 3600
    refresh = f"; refresh every {interval:g}h" if interval > 0 else "; auto-refresh disabled"
    _log(f"ocx {__version__} listening on {cfg.listen_host}:{cfg.listen_port}; "
         f"{len(router.routes)} routed models; codex home {cfg.codex_home}{refresh}")
    web.run_app(app, host=cfg.listen_host, port=cfg.listen_port, print=None, access_log=None)
