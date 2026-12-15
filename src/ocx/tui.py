"""Interactive terminal UI for ocx (stdlib only, zero extra dependencies)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import termios
import textwrap
import tty
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import tomlkit

from . import __version__, config_edit, ui
from .config import ANTHROPIC_BASE, SERVICE_IDS, Config, ConfigError, load

KeyReader = Callable[[], str]

# Color helpers honoring NO_COLOR / FORCE_COLOR just like ui.py.
CYAN, DIM, BOLD = "36", "2", "1"


def _color_enabled() -> bool:
    return os.environ.get("NO_COLOR") is None and (sys.stdout.isatty() or bool(os.environ.get("FORCE_COLOR")))


def _s(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _color_enabled() else text


def _term_width() -> int:
    return max(50, shutil.get_terminal_size((88, 24)).columns)


def _clip(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def _clear_screen() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()


def read_key() -> str:
    """Read a single logical keypress from stdin in raw mode."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1)
        if not ch:
            return "EOF"
        if ch == b"\x03":
            return "CTRL_C"
        if ch == b"\x04":
            return "CTRL_D"
        if ch in (b"\r", b"\n"):
            return "ENTER"
        if ch == b" ":
            return "SPACE"
        if ch in (b"\x7f", b"\x08"):
            return "BACKSPACE"
        if ch == b"\x1b":
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                return "ESC"
            seq = os.read(fd, 2)
            if seq in (b"[A", b"OA"):
                return "UP"
            if seq in (b"[B", b"OB"):
                return "DOWN"
            if seq in (b"[C", b"OC"):
                return "RIGHT"
            if seq in (b"[D", b"OD"):
                return "LEFT"
            if seq == b"[H":
                return "HOME"
            if seq == b"[F":
                return "END"
            # Consume any remaining CSI bytes (e.g. PageUp/PageDown).
            while select.select([fd], [], [], 0.01)[0]:
                if not os.read(fd, 1):
                    break
            return "ESC"
        return ch.decode("utf-8", errors="ignore")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


@dataclass
class MenuItem:
    key: str
    label: str
    hint: str = ""
    hotkey: str | None = None
    badge: str = ""
    badge_color: str = ""


@dataclass
class Snapshot:
    config_path: Path
    config_exists: bool
    config_error: str | None
    cfg: Config | None
    raw: dict[str, Any]
    codex_home: Path
    codex_provider: str
    codex_model: str
    auth_mode: str
    auth_email: str | None
    router_up: bool
    router_pid: int | None
    router_conflict: bool
    router_url: str
    providers: list[dict[str, Any]] = field(default_factory=list)
    route_counts: dict[str, int] = field(default_factory=dict)
    gpt_count: int = 0
    openai_enabled: bool = True


def _compact_path(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home) else text


def collect_snapshot(config_arg: str | None) -> Snapshot:
    """Gather fast local status for the TUI header (never blocks on remote APIs)."""
    from . import cli
    from .config import DEFAULT_LISTEN, DEFAULT_PROVIDER_ID, resolve_codex_home
    from .discovery import load_routes, read_openai_auth

    cfg_path = config_edit.resolve_config_path(config_arg)
    cfg_exists = cfg_path.exists()
    raw: dict[str, Any] = {}
    cfg: Config | None = None
    cfg_error: str | None = None

    try:
        raw = config_edit.read_raw_config(cfg_path)
    except Exception as exc:
        cfg_error = str(exc)

    if cfg_error is None:
        try:
            cfg = load(config_arg)
        except ConfigError as exc:
            cfg_error = str(exc)

    codex_home = cfg.codex_home if cfg else resolve_codex_home(raw.get("codex_home"))
    listen = str(raw.get("listen", DEFAULT_LISTEN))
    router_url = cfg.base_url if cfg else f"http://{listen}/v1"

    auth = read_openai_auth(codex_home)
    toml_path = codex_home / "config.toml"
    doc: dict[str, Any] = {}
    if toml_path.exists():
        try:
            doc = dict(tomlkit.parse(toml_path.read_text(encoding="utf-8")))
        except Exception:
            doc = {}

    provider_id = cfg.provider_id if cfg else str(raw.get("provider_id", DEFAULT_PROVIDER_ID))
    raw_provider = str(doc.get("model_provider") or "openai")
    codex_provider = "ocx" if raw_provider in (provider_id, *SERVICE_IDS) else raw_provider
    codex_model = str(doc.get("model") or "-")

    router_up = False
    router_pid: int | None = None
    router_conflict = False
    probe_cfg = cfg
    if probe_cfg is None:
        host, _, port = listen.rpartition(":")
        if host and port.isdigit():
            probe_cfg = Config(
                path=cfg_path if cfg_exists else None,
                codex_home=codex_home,
                listen_host=host,
                listen_port=int(port),
                provider_id=provider_id,
                openai_enabled=True,
                openai_include=[],
                providers=[],
            )
    if probe_cfg is not None:
        h = cli._health(probe_cfg, timeout=0.4)
        if h and h.get("service") in SERVICE_IDS:
            router_up = True
            pid_val = h.get("pid")
            router_pid = pid_val if isinstance(pid_val, int) else None
        elif h:
            router_conflict = True

    routes = load_routes()
    route_counts: dict[str, int] = {}
    for r in routes:
        route_counts[r.provider] = route_counts.get(r.provider, 0) + 1

    gpt_count = 0
    catalog_ref = doc.get("model_catalog_json")
    if catalog_ref:
        try:
            catalog_data = json.loads(Path(str(catalog_ref)).read_text(encoding="utf-8"))
            gpt_count = sum(1 for m in catalog_data.get("models", []) if "/" not in str(m.get("slug", "")))
        except (OSError, ValueError, TypeError):
            pass

    openai_block = raw.get("openai") if isinstance(raw.get("openai"), dict) else {}
    openai_enabled = openai_block.get("enabled", True) is not False

    return Snapshot(
        config_path=cfg_path,
        config_exists=cfg_exists,
        config_error=cfg_error,
        cfg=cfg,
        raw=raw,
        codex_home=codex_home,
        codex_provider=codex_provider,
        codex_model=codex_model,
        auth_mode=auth.mode,
        auth_email=auth.email,
        router_up=router_up,
        router_pid=router_pid,
        router_conflict=router_conflict,
        router_url=router_url,
        providers=config_edit.list_raw_providers(raw),
        route_counts=route_counts,
        gpt_count=gpt_count,
        openai_enabled=openai_enabled,
    )


def render_status_box(snap: Snapshot, width: int | None = None) -> list[str]:
    w = min(width or _term_width(), 96)
    inner = max(44, w - 4)
    title = f" ocx {__version__} "
    top = "╭─" + title + "─" * max(1, inner - len(title) + 1) + "╮"
    bot = "╰" + "─" * (inner + 2) + "╯"

    def row(label: str, value: str, color: str = "") -> str:
        prefix = f"  {label:<8} "
        plain = _clip(value, max(10, inner - len(prefix)))
        styled = _s(color, plain) if color else plain
        pad = " " * max(0, inner - len(prefix) - len(plain))
        return f"│ {_s(DIM, prefix)}{styled}{pad} │"

    cfg_str = _compact_path(snap.config_path) + ("" if snap.config_exists else " (not created yet)")

    if snap.router_up:
        pid_part = f" (pid {snap.router_pid})" if snap.router_pid else ""
        router_str, router_col = f"● running on {snap.router_url}{pid_part}", ui.GREEN
    elif snap.router_conflict:
        router_str, router_col = f"✗ port conflict on {snap.router_url}", ui.RED
    else:
        router_str, router_col = "○ stopped", ui.YELLOW

    if snap.codex_provider == "ocx":
        codex_str, codex_col = f"● OCX router (model: {snap.codex_model})", ui.GREEN
    elif snap.codex_provider == "openai":
        codex_str, codex_col = "○ OpenAI native", CYAN
    else:
        codex_str, codex_col = f"⚠ custom provider ({snap.codex_provider})", ui.YELLOW

    if snap.auth_mode != "none":
        email = f" ({snap.auth_email})" if snap.auth_email else ""
        login_str, login_col = f"✓ {snap.auth_mode}{email}", ui.GREEN
    else:
        login_str, login_col = "⚠ not logged in (run `codex login`)", ui.YELLOW

    parts: list[str] = []
    if snap.openai_enabled:
        parts.append(f"openai ({snap.gpt_count} GPT)" if snap.gpt_count else "openai")
    else:
        parts.append("openai (off)")
    for p in snap.providers:
        cnt = snap.route_counts.get(p["name"], 0)
        if not p["enabled"]:
            parts.append(f"{p['name']} (off)")
        elif cnt:
            parts.append(f"{p['name']} ({cnt})")
        else:
            parts.append(f"{p['name']} (0)")
    prov_str = " · ".join(parts)

    lines = [
        _s(BOLD, top),
        row("Config", cfg_str),
        row("Router", router_str, router_col),
        row("Codex", codex_str, codex_col),
        row("Login", login_str, login_col),
        row("Models", prov_str),
    ]
    if snap.config_error:
        max_warn = max(20, inner - 11)
        wrapped = textwrap.wrap(f"⚠ {snap.config_error}", width=max_warn, break_long_words=True) or [f"⚠ {snap.config_error}"]
        lines.append(row("Warning", wrapped[0], ui.YELLOW))
        for cont in wrapped[1:3]:
            lines.append(row("", cont, ui.YELLOW))
    lines.append(_s(BOLD, bot))
    return lines


def choose(
    title: str,
    items: list[MenuItem],
    *,
    header_lines: list[str] | None = None,
    subtitle: str = "↑/↓ move · Enter select · q back",
    initial: int = 0,
    allow_space: bool = False,
    clear: bool = True,
    key_reader: KeyReader = read_key,
) -> tuple[str | None, str]:
    """Arrow-key menu selector. Returns (selected_key_or_None, trigger_action)."""
    if not items:
        return None, "ESC"
    idx = max(0, min(initial, len(items) - 1))
    hotkeys = {it.hotkey.lower(): i for i, it in enumerate(items) if it.hotkey}
    is_tty = sys.stdout.isatty()
    prev_lines = 0

    if is_tty:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
    try:
        while True:
            if clear:
                _clear_screen()
            elif prev_lines and is_tty:
                sys.stdout.write(f"\033[{prev_lines}A\r\033[J")

            out_lines: list[str] = []
            if header_lines:
                out_lines.extend(header_lines)
                out_lines.append("")
            out_lines.append(f"{_s(BOLD, title)}   {_s(DIM, subtitle)}")
            out_lines.append("")

            label_w = min(48, max(len(it.label) for it in items) + 2)
            badge_w = max((len(it.badge) for it in items), default=0)
            for i, it in enumerate(items):
                selected = i == idx
                cursor = _s(f"{BOLD};{CYAN}", "▸") if selected else " "
                hk = f"[{it.hotkey}] " if it.hotkey else "    "
                label_pad = f"{it.label:<{label_w}}"
                if badge_w:
                    btxt = f"{it.badge:<{badge_w}}"
                    badge = f" {_s(it.badge_color or DIM, btxt)}" if it.badge else f" {' ' * badge_w}"
                else:
                    badge = ""
                hint = f"  {_s(DIM, it.hint)}" if it.hint else ""
                if selected:
                    line = f" {cursor} {_s(f'{BOLD};{CYAN}', hk + label_pad)}{badge}{hint}"
                else:
                    line = f" {cursor} {_s(DIM, hk)}{label_pad}{badge}{hint}"
                out_lines.append(line)

            sys.stdout.write("\n".join(out_lines) + "\n")
            sys.stdout.flush()
            prev_lines = len(out_lines)

            key = key_reader()
            if key in ("CTRL_C", "CTRL_D", "EOF"):
                return None, "QUIT"
            if key == "ESC":
                return None, "ESC"
            if key in ("UP", "k"):
                idx = (idx - 1) % len(items)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(items)
            elif key == "HOME":
                idx = 0
            elif key == "END":
                idx = len(items) - 1
            elif key == "ENTER":
                return items[idx].key, "ENTER"
            elif key == "SPACE" and allow_space:
                return items[idx].key, "SPACE"
            elif key.lower() == "q" and "q" not in hotkeys:
                return None, "ESC"
            elif key.lower() in hotkeys:
                chosen = items[hotkeys[key.lower()]]
                return chosen.key, "HOTKEY"
            elif key.isdigit() and 1 <= int(key) <= len(items):
                return items[int(key) - 1].key, "NUMBER"
    finally:
        if is_tty:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()


def _pause(key_reader: KeyReader = read_key) -> bool:
    """Wait for a keypress after a command finishes. Returns False if user wants to quit."""
    print()
    sys.stdout.write(_s(DIM, "  Press any key to return to menu (q to quit)... "))
    sys.stdout.flush()
    key = key_reader()
    print()
    return key not in ("q", "Q", "CTRL_C", "CTRL_D", "EOF")


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"    {label}{suffix}: ").strip()
    return val if val else default


def _confirm(label: str, default: bool = True) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    ans = input(f"    {label} {hint} ").strip().lower()
    if not ans:
        return default
    return ans in ("y", "yes")


def _save_secret_file(path: Path, prompt: str) -> bool:
    """Prompt for a hidden API key and save it with 0600 permissions."""
    expanded = Path(os.path.expandvars(str(path))).expanduser()
    if expanded.exists():
        ui.ok(f"existing key file: {expanded} (press Enter to keep it)")
    key = getpass.getpass(f"    {prompt}").strip()
    if not key:
        return expanded.exists()
    expanded.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(expanded, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    os.chmod(expanded, 0o600)
    ui.ok(f"saved {expanded} (…{key[-4:]})")
    return True


def _probe_provider_models(
    name: str,
    base_url: str,
    *,
    api_key_file: str = "",
    api_key_env: str = "",
    api_key_inline: str = "",
    is_anthropic: bool = False,
) -> tuple[bool, str, list[str]]:
    """Test GET {base_url}/models and return (ok, summary, model_ids)."""
    from .discovery import http_json

    key: str | None = None
    if api_key_inline:
        key = api_key_inline
    elif api_key_file:
        kp = Path(os.path.expandvars(api_key_file)).expanduser()
        if kp.exists():
            key = kp.read_text(encoding="utf-8").strip()
    elif api_key_env:
        key = os.environ.get(api_key_env)

    headers: dict[str, str] = {}
    if key:
        if is_anthropic or "anthropic.com" in base_url:
            headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["authorization"] = f"Bearer {key}"

    try:
        code, data = http_json("GET", f"{base_url.rstrip('/')}/models", headers=headers, timeout=8)
    except OSError as exc:
        return False, str(getattr(exc, "reason", exc)), []

    if code != 200:
        hint = " (check API key or plan)" if code in (401, 403) else ""
        return False, f"HTTP {code}{hint}", []

    models: list[str] = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        for item in data["data"]:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
    return True, f"reachable, {len(models)} model(s) served", models


# --- Presets for `ocx add` ---

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "key": "local-vllm",
        "label": "Local vLLM / OpenAI-compatible server",
        "hint": "http://127.0.0.1:7788/v1 · no key needed · auto models",
        "name": "local-vllm",
        "base_url": "http://127.0.0.1:7788/v1",
        "auth": "none",
        "key_file": "",
        "key_env": "",
        "anthropic_url": "",
        "exclude_regex": "",
        "top_level_anthropic": False,
    },
    {
        "key": "alibaba",
        "label": "Alibaba Token Plan (Qwen / GLM / DeepSeek)",
        "hint": "DashScope Token Plan + Claude Messages endpoint",
        "name": "alibaba",
        "base_url": "https://token-plan.maas.qwencloudapi.com/compatible-mode/v1",
        "auth": "file",
        "key_file": "~/.config/claude-alibaba/token",
        "key_env": "DASHSCOPE_API_KEY",
        "anthropic_url": "https://token-plan.maas.qwencloudapi.com/apps/anthropic/v1",
        "exclude_regex": "(?i)(embedding|rerank|tts|asr)",
        "top_level_anthropic": False,
    },
    {
        "key": "anthropic",
        "label": "Anthropic API (Claude models)",
        "hint": "api.anthropic.com · uses API key (not Claude subscription)",
        "name": "anthropic",
        "base_url": ANTHROPIC_BASE,
        "auth": "file",
        "key_file": "~/.config/anthropic/api_key",
        "key_env": "ANTHROPIC_API_KEY",
        "anthropic_url": "",
        "exclude_regex": "",
        "top_level_anthropic": True,
    },
    {
        "key": "openrouter",
        "label": "OpenRouter",
        "hint": "openrouter.ai/api/v1 · multi-vendor gateway",
        "name": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "auth": "file",
        "key_file": "~/.config/openrouter/api_key",
        "key_env": "OPENROUTER_API_KEY",
        "anthropic_url": "",
        "exclude_regex": "",
        "top_level_anthropic": False,
    },
    {
        "key": "custom",
        "label": "Custom OpenAI-compatible provider",
        "hint": "Any /v1 endpoint (LiteLLM, Ollama, vLLM remote, etc.)",
        "name": "",
        "base_url": "",
        "auth": "file",
        "key_file": "",
        "key_env": "",
        "anthropic_url": "",
        "exclude_regex": "",
        "top_level_anthropic": False,
    },
]


def _is_loopback_url(url: str) -> bool:
    host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    return host in ("localhost", "127.0.0.1", "[::1]") or host.startswith("127.")


def _select_impl(
    config_arg: str | None,
    target: str | None = None,
    *,
    key_reader: KeyReader = read_key,
    in_tui: bool = False,
) -> tuple[int, bool]:
    """Switch Codex to OpenAI or OCX. Returns (exit_code, performed_action)."""
    from . import cli
    from .codex_setup import _load_toml, select_openai

    snap = collect_snapshot(config_arg)

    if target is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()) and key_reader is read_key:
            ui.err("specify a provider (`ocx select openai` or `ocx select ocx`) or run in a terminal")
            return 2, True

        ocx_badge = "active" if snap.codex_provider == "ocx" else ""
        oai_badge = "active" if snap.codex_provider == "openai" else ""
        enabled_names = [p["name"] for p in snap.providers if p["enabled"]]
        ocx_hint = "ChatGPT + " + (", ".join(enabled_names) if enabled_names else "custom providers")
        items = [
            MenuItem("ocx", "OCX router", hint=ocx_hint, hotkey="1", badge=ocx_badge, badge_color=ui.GREEN),
            MenuItem("openai", "OpenAI (native)", hint="built-in ChatGPT direct, no custom catalog", hotkey="2",
                     badge=oai_badge, badge_color=CYAN),
        ]
        initial = 1 if snap.codex_provider == "ocx" else 0
        chosen, _ = choose(
            "Select Codex provider",
            items,
            header_lines=render_status_box(snap) if in_tui else None,
            subtitle="↑/↓ move · Enter confirm · Esc cancel",
            initial=initial,
            clear=in_tui,
            key_reader=key_reader,
        )
        if chosen is None:
            return 0, False
        target = chosen
        if in_tui:
            _clear_screen()

    target = target.lower()
    if target not in ("openai", "ocx"):
        ui.err(f"unknown Codex provider '{target}' (choose 'openai' or 'ocx')")
        return 2, True

    try:
        cfg = load(config_arg)
    except ConfigError as exc:
        ui.err(f"config error: {exc}")
        return 2, True

    path = cfg.codex_home / "config.toml"
    current = _load_toml(path).get("model_provider", "openai")
    is_ocx = current in (cfg.provider_id, *SERVICE_IDS)
    is_openai = current == "openai"

    if target == "openai":
        if is_openai:
            ui.ok("Codex already uses OpenAI (native)")
            return 0, True
        if not is_ocx:
            ui.err(f"Codex uses another provider ({current}); leaving it unchanged")
            return 1, True
        select_openai(cfg)
        cli._restart_stale_codex(cfg, path)
        ui.info("Restart Codex Desktop and open a new thread to use OpenAI.")
        return 0, True

    # target == "ocx"
    if not is_ocx and not is_openai:
        ui.err(f"Codex uses another provider ({current}); leaving it unchanged")
        return 1, True
    if is_ocx and snap.router_up:
        ui.ok(f"Codex already uses {cfg.provider_id} (router running)")
        return 0, True
    args = argparse.Namespace(cmd="swap", config=config_arg)
    rc = cli.cmd_start(cfg, args)
    if rc == 0:
        cli._restart_stale_codex(cfg, path)
        ui.info("Restart Codex Desktop and open a new thread to use OCX.")
    return rc, True


def run_select(
    config_arg: str | None,
    target: str | None = None,
    *,
    key_reader: KeyReader = read_key,
    in_tui: bool = False,
) -> int:
    """Switch Codex to OpenAI or OCX directly or via an interactive picker."""
    rc, _ = _select_impl(config_arg, target, key_reader=key_reader, in_tui=in_tui)
    return rc


def _add_impl(
    config_arg: str | None,
    args: argparse.Namespace | None = None,
    *,
    key_reader: KeyReader = read_key,
    in_tui: bool = False,
) -> tuple[int, bool]:
    """Add or update a provider in config.yaml. Returns (exit_code, performed_action)."""
    from . import cli

    cfg_path = config_edit.resolve_config_path(config_arg)
    created = config_edit.ensure_config_file(cfg_path, cli.EXAMPLE)
    if created:
        ui.ok(f"created {cfg_path} from the example config")

    # Non-interactive flag mode when --url is provided.
    cli_url = getattr(args, "url", None) if args else None
    cli_name = getattr(args, "name", None) if args else None
    if cli_url:
        if not cli_name:
            ui.err("provider name is required when using --url (e.g. `ocx add my-vllm --url http://127.0.0.1:8000/v1`)")
            return 2, True
        try:
            name = config_edit.validate_provider_name(cli_name)
        except ValueError as exc:
            ui.err(str(exc))
            return 2, True
        spec: dict[str, Any] = {"enabled": True, "base_url": cli_url.rstrip("/")}
        if getattr(args, "api_key_file", None):
            spec["api_key_file"] = args.api_key_file
        elif getattr(args, "api_key_env", None):
            spec["api_key_env"] = args.api_key_env
        if getattr(args, "anthropic_url", None):
            spec["anthropic_url"] = args.anthropic_url.rstrip("/")
        models_arg = getattr(args, "models", None) or "auto"
        if models_arg == "auto":
            spec["models"] = "auto"
        else:
            spec["models"] = [m.strip() for m in models_arg.split(",") if m.strip()]
        if getattr(args, "include", None):
            spec["include"] = [x.strip() for x in args.include.split(",") if x.strip()]
        if getattr(args, "wire_api", None):
            spec["wire_api"] = args.wire_api
        top_anth = name == "anthropic" and not any(
            p["name"] == "anthropic" and p["section"] == "providers"
            for p in config_edit.list_raw_providers(config_edit.read_raw_config(cfg_path))
        )
        config_edit.upsert_provider(cfg_path, name, spec, top_level_anthropic=top_anth)
        ui.ok(f"saved provider '{name}' in {cfg_path}")
        if not getattr(args, "no_start", False):
            try:
                cfg = load(str(cfg_path))
                return cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=str(cfg_path))), True
            except ConfigError as exc:
                ui.warn(f"saved config, but could not start yet: {exc}")
                return 0, True
        return 0, True

    # Interactive mode
    if not (sys.stdin.isatty() and sys.stdout.isatty()) and key_reader is read_key:
        ui.err("interactive add requires a terminal (or pass `ocx add NAME --url URL`)")
        return 1, True

    preset_items = [
        MenuItem(p["key"], p["label"], hint=p["hint"], hotkey=str(i + 1))
        for i, p in enumerate(PROVIDER_PRESETS)
    ]
    chosen, _ = choose(
        "Add provider",
        preset_items,
        subtitle="↑/↓ choose preset · Enter select · Esc cancel",
        clear=in_tui,
        key_reader=key_reader,
    )
    if chosen is None:
        return 0, False
    preset = next(p for p in PROVIDER_PRESETS if p["key"] == chosen)

    if in_tui:
        _clear_screen()
    ui.head(f"Add provider: {preset['label']}")
    ui.info(f"config: {cfg_path}")
    print()

    existing_raw = config_edit.read_raw_config(cfg_path)
    existing_names = {p["name"] for p in config_edit.list_raw_providers(existing_raw)}

    # 1. Name
    default_name = cli_name or preset["name"]
    while True:
        raw_name = _prompt("Provider name", default_name)
        try:
            name = config_edit.validate_provider_name(raw_name)
        except ValueError as exc:
            ui.warn(str(exc))
            continue
        if name in existing_names:
            if not _confirm(f"Provider '{name}' already exists. Overwrite it?", default=False):
                default_name = ""
                continue
        break

    # 2. Base URL
    while True:
        base_url = _prompt("Base URL (OpenAI /v1 endpoint)", preset["base_url"]).rstrip("/")
        if base_url.startswith(("http://", "https://")):
            break
        ui.warn("Enter a full URL starting with http:// or https://")

    # 3. Auth
    default_key_file = preset["key_file"] or f"~/.config/ocx/keys/{name}"
    default_key_env = preset["key_env"] or f"{name.upper().replace('-', '_')}_API_KEY"
    auth_choice = "none" if _is_loopback_url(base_url) and preset["auth"] == "none" else preset["auth"]
    auth_items = [
        MenuItem("none", "No API key", hint="for local vLLM / Ollama / loopback servers", hotkey="1"),
        MenuItem("file", "API key file (chmod 0600)", hint=f"stored safely at {default_key_file}", hotkey="2"),
        MenuItem("env", "Environment variable", hint=f"reads ${default_key_env} at runtime", hotkey="3"),
    ]
    auth_idx = {"none": 0, "file": 1, "env": 2}.get(auth_choice, 1)
    selected_auth, _ = choose(
        f"Authentication for {name}",
        auth_items,
        subtitle="↑/↓ choose · Enter select · Esc cancel",
        initial=auth_idx,
        clear=False,
        key_reader=key_reader,
    )
    if selected_auth is None:
        return 0, False

    api_key_file = ""
    api_key_env = ""
    if selected_auth == "file":
        api_key_file = _prompt("Key file path", default_key_file)
        _save_secret_file(Path(api_key_file), f"{name} API key (hidden, Enter to keep/skip): ")
    elif selected_auth == "env":
        api_key_env = _prompt("Environment variable name", default_key_env)
        if not os.environ.get(api_key_env):
            ui.warn(f"${api_key_env} is not set in this shell yet; export it before running `ocx start`")

    # 4. Anthropic URL (optional for Claude clients)
    anthropic_url = ""
    is_anth = preset["top_level_anthropic"] and name == "anthropic"
    if not is_anth and not _is_loopback_url(base_url):
        anthropic_url = _prompt(
            "Anthropic Messages URL for Claude clients (optional, Enter to skip)",
            preset["anthropic_url"],
        ).rstrip("/")

    # 5. Models & optional filter
    models_raw = _prompt("Models ('auto' for all served, or comma-separated IDs)", "auto")
    models_val: Any = "auto" if models_raw.lower() == "auto" else [m.strip() for m in models_raw.split(",") if m.strip()]
    include_list: list[str] = []
    if models_val == "auto":
        inc_raw = _prompt("Optional substring filter for auto models (comma-separated, Enter for all)", "")
        if inc_raw:
            include_list = [x.strip() for x in inc_raw.split(",") if x.strip()]

    # 6. Test connection
    print()
    ui.info(f"Testing {base_url}/models ...")
    ok, summary, found_models = _probe_provider_models(
        name,
        base_url,
        api_key_file=api_key_file,
        api_key_env=api_key_env,
        is_anthropic=is_anth,
    )
    if ok:
        ui.ok(f"{name}: {summary}")
        if found_models:
            preview = ", ".join(found_models[:6]) + (f" (+{len(found_models) - 6} more)" if len(found_models) > 6 else "")
            ui.info(f"sample models: {preview}")
    else:
        ui.warn(f"{name}: could not verify /models ({summary})")
        if not _confirm("Save this provider anyway?", default=True):
            ui.info("Cancelled.")
            return 0, True

    spec = {"enabled": True, "base_url": base_url}
    if api_key_file:
        spec["api_key_file"] = api_key_file
    elif api_key_env:
        spec["api_key_env"] = api_key_env
    if anthropic_url:
        spec["anthropic_url"] = anthropic_url
    spec["models"] = models_val
    if include_list:
        spec["include"] = include_list
    if preset["exclude_regex"] and models_val == "auto":
        spec["exclude_regex"] = preset["exclude_regex"]

    config_edit.upsert_provider(cfg_path, name, spec, top_level_anthropic=is_anth)
    ui.ok(f"saved provider '{name}' to {cfg_path}")

    if _confirm("Run `ocx start` now to apply changes?", default=True):
        try:
            cfg = load(str(cfg_path))
            return cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=str(cfg_path))), True
        except ConfigError as exc:
            ui.err(f"config error: {exc}")
            return 2, True
    ui.info("Saved. Run `ocx start` whenever you're ready.")
    return 0, True


def run_add(
    config_arg: str | None,
    args: argparse.Namespace | None = None,
    *,
    key_reader: KeyReader = read_key,
    in_tui: bool = False,
) -> int:
    """Add or update a provider in config.yaml (guided interactive or CLI flags)."""
    rc, _ = _add_impl(config_arg, args, key_reader=key_reader, in_tui=in_tui)
    return rc


def _edit_config_file(cfg_path: Path) -> bool:
    """Open config.yaml in $VISUAL / $EDITOR. Returns True if file mtime changed."""
    from . import cli

    config_edit.ensure_config_file(cfg_path, cli.EXAMPLE)
    target = cfg_path.resolve() if cfg_path.is_symlink() else cfg_path
    before = target.stat().st_mtime_ns if target.exists() else 0
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    cmd = [*shlex.split(editor), str(target)]
    subprocess.run(cmd)
    after = target.stat().st_mtime_ns if target.exists() else 0
    return after != before


def _provider_detail_menu(
    config_arg: str | None,
    prov: dict[str, Any],
    *,
    key_reader: KeyReader = read_key,
) -> bool:
    """Submenu for a single provider. Returns True if config.yaml changed."""
    cfg_path = config_edit.resolve_config_path(config_arg)
    name = prov["name"]
    changed = False

    while True:
        raw = config_edit.read_raw_config(cfg_path)
        current = next((p for p in config_edit.list_raw_providers(raw) if p["name"] == name), None)
        if current is None:
            return changed

        state = "enabled" if current["enabled"] else "disabled"
        state_col = ui.GREEN if current["enabled"] else ui.YELLOW
        auth_desc = (
            f"key file: {current['api_key_file']}" if current["api_key_file"]
            else f"env: ${current['api_key_env']}" if current["api_key_env"]
            else "inline api_key" if current["has_inline_key"]
            else "none"
        )
        header = [
            _s(BOLD, f"Provider: {name}") + f"   {_s(state_col, state)}",
            _s(DIM, f"  base_url: {current['base_url'] or '(missing)'}   auth: {auth_desc}"),
        ]
        toggle_label = "Disable provider" if current["enabled"] else "Enable provider"
        items = [
            MenuItem("toggle", toggle_label, hotkey="t"),
            MenuItem("test", "Test connection (/models)", hotkey="c"),
            MenuItem("key", "Set / update API key file", hotkey="k"),
            MenuItem("remove", "Remove provider", hint="deletes block from config.yaml", hotkey="d"),
            MenuItem("back", "Back", hotkey="b"),
        ]
        action, _ = choose(
            "Provider actions",
            items,
            header_lines=header,
            subtitle="↑/↓ move · Enter select · Esc back",
            key_reader=key_reader,
        )
        if action in (None, "back"):
            return changed

        if action == "toggle":
            config_edit.set_provider_enabled(cfg_path, name, not current["enabled"])
            changed = True
        elif action == "test":
            _clear_screen()
            ui.head(f"Testing {name}")
            ok, summary, models = _probe_provider_models(
                name,
                current["base_url"],
                api_key_file=current["api_key_file"],
                api_key_env=current["api_key_env"],
                api_key_inline=str(current["raw"].get("api_key") or ""),
                is_anthropic=(current["section"] == "anthropic"),
            )
            (ui.ok if ok else ui.warn)(f"{name}: {summary}")
            for m in models[:25]:
                ui.info(m)
            if len(models) > 25:
                ui.info(f"... and {len(models) - 25} more")
            _pause(key_reader)
        elif action == "key":
            _clear_screen()
            ui.head(f"API key for {name}")
            default_path = current["api_key_file"] or f"~/.config/ocx/keys/{name}"
            key_file = _prompt("Key file path", default_path)
            if _save_secret_file(Path(key_file), f"{name} API key (hidden, Enter to keep/skip): "):
                config_edit.set_provider_key_file(cfg_path, name, key_file)
                changed = True
            _pause(key_reader)
        elif action == "remove":
            _clear_screen()
            ui.head(f"Remove provider '{name}'")
            if _confirm(f"Remove '{name}' from {cfg_path}?", default=False):
                config_edit.remove_provider(cfg_path, name)
                ui.ok(f"removed '{name}' from {cfg_path}")
                changed = True
                _pause(key_reader)
                return True


def run_providers_menu(config_arg: str | None, *, key_reader: KeyReader = read_key) -> int:
    """Interactive provider list with Space-to-toggle, Enter-to-manage, and 'a' to add."""
    from . import cli

    cfg_path = config_edit.resolve_config_path(config_arg)
    pending_apply = False
    cursor = 0

    while True:
        snap = collect_snapshot(config_arg)
        items: list[MenuItem] = [
            MenuItem(
                "__openai__",
                "openai (ChatGPT login)",
                hint=f"{snap.gpt_count} GPT in catalog" if snap.gpt_count else "from Codex login",
                badge="● on " if snap.openai_enabled else "○ off",
                badge_color=ui.GREEN if snap.openai_enabled else ui.YELLOW,
            )
        ]
        for p in snap.providers:
            cnt = snap.route_counts.get(p["name"], 0)
            url_hint = p["base_url"] or "(no base_url)"
            models_hint = f"{cnt} active · " if cnt else ""
            items.append(MenuItem(
                p["name"],
                p["name"],
                hint=f"{models_hint}{url_hint}",
                badge="● on " if p["enabled"] else "○ off",
                badge_color=ui.GREEN if p["enabled"] else ui.YELLOW,
            ))
        items.append(MenuItem("__add__", "Add new provider", hint="guided preset or custom endpoint", hotkey="a"))
        if pending_apply:
            items.append(MenuItem("__apply__", "Apply changes now (ocx start)", hint="sync clients & restart router", hotkey="s"))
        items.append(MenuItem("__back__", "Back to main menu", hotkey="b"))

        header = [
            _s(BOLD, "Providers") + _s(DIM, f"  ({_compact_path(cfg_path)})"),
        ]
        if pending_apply:
            header.append(_s(ui.YELLOW, "  ⚠ Unapplied config changes — press [s] to run `ocx start`"))

        chosen, trigger = choose(
            "Manage providers",
            items,
            header_lines=header,
            subtitle="↑/↓ move · Space toggle on/off · Enter details · a add · Esc back",
            initial=min(cursor, len(items) - 1),
            allow_space=True,
            key_reader=key_reader,
        )
        if chosen in (None, "__back__"):
            if pending_apply and trigger != "QUIT":
                _clear_screen()
                if _confirm("Apply your provider changes with `ocx start` now?", default=True):
                    try:
                        cfg = load(config_arg)
                        cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=config_arg))
                    except ConfigError as exc:
                        ui.err(f"config error: {exc}")
                    _pause(key_reader)
            return 0

        cursor = next((i for i, it in enumerate(items) if it.key == chosen), 0)

        if chosen == "__add__":
            _, acted = _add_impl(config_arg, None, key_reader=key_reader, in_tui=True)
            if acted:
                _pause(key_reader)
            continue

        if chosen == "__apply__":
            _clear_screen()
            try:
                cfg = load(config_arg)
                cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=config_arg))
                pending_apply = False
            except ConfigError as exc:
                ui.err(f"config error: {exc}")
            _pause(key_reader)
            continue

        if chosen == "__openai__":
            config_edit.ensure_config_file(cfg_path, cli.EXAMPLE)
            config_edit.set_provider_enabled(cfg_path, "openai", not snap.openai_enabled)
            pending_apply = True
            continue

        prov = next((p for p in snap.providers if p["name"] == chosen), None)
        if prov is None:
            continue
        if trigger == "SPACE":
            config_edit.set_provider_enabled(cfg_path, prov["name"], not prov["enabled"])
            pending_apply = True
        else:
            if _provider_detail_menu(config_arg, prov, key_reader=key_reader):
                pending_apply = True


def run_tui(config_arg: str | None = None, *, key_reader: KeyReader = read_key) -> int:
    """Main interactive OCX terminal dashboard."""
    from . import cli

    cursor = 0
    while True:
        snap = collect_snapshot(config_arg)
        if snap.codex_provider == "ocx":
            switch_label = "Switch Codex to OpenAI"
            switch_hint = f"currently OCX (model: {snap.codex_model})"
        elif snap.codex_provider == "openai":
            switch_label = "Switch Codex to OCX"
            switch_hint = "currently OpenAI native"
        else:
            switch_label = "Switch Codex provider"
            switch_hint = f"currently {snap.codex_provider}"

        items = [
            MenuItem("select", switch_label, hint=switch_hint, hotkey="s"),
            MenuItem("start", "Start / restart OCX", hint="discover models, sync Codex/Claude/Pi, restart router", hotkey="r"),
            MenuItem("off", "Turn OCX off", hint="stop router and restore client defaults", hotkey="o"),
            MenuItem("providers", "Manage providers", hint=f"{len(snap.providers)} configured · toggle, test, keys, remove", hotkey="p"),
            MenuItem("add", "Add provider", hint="vLLM, Alibaba, Anthropic, OpenRouter, or custom", hotkey="a"),
            MenuItem("status", "Status & models", hint="live reachability check and full model list", hotkey="i"),
            MenuItem("setup", "Setup wizard", hint="guided first-time setup and missing API keys", hotkey="w"),
            MenuItem("edit", "Edit config", hint=_compact_path(snap.config_path), hotkey="e"),
            MenuItem("update", "Update ocx", hint="install latest release and restart", hotkey="u"),
            MenuItem("quit", "Quit", hotkey="q"),
        ]

        chosen, trigger = choose(
            "Actions",
            items,
            header_lines=render_status_box(snap),
            subtitle="↑/↓ move · Enter select · hotkey · q quit",
            initial=cursor,
            key_reader=key_reader,
        )
        if chosen in (None, "quit") or trigger == "QUIT":
            _clear_screen()
            return 0

        cursor = next((i for i, it in enumerate(items) if it.key == chosen), 0)

        if chosen == "providers":
            run_providers_menu(config_arg, key_reader=key_reader)
            continue

        if chosen == "add":
            _, acted = _add_impl(config_arg, None, key_reader=key_reader, in_tui=True)
            if acted and not _pause(key_reader):
                return 0
            continue

        if chosen == "select":
            _, acted = _select_impl(config_arg, None, key_reader=key_reader, in_tui=True)
            if acted and not _pause(key_reader):
                return 0
            continue

        if chosen == "edit":
            _clear_screen()
            changed = _edit_config_file(snap.config_path)
            if changed:
                ui.ok(f"updated {snap.config_path}")
                if _confirm("Run `ocx start` now to apply changes?", default=True):
                    try:
                        cfg = load(config_arg)
                        cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=config_arg))
                    except ConfigError as exc:
                        ui.err(f"config error: {exc}")
                    if not _pause(key_reader):
                        return 0
            continue

        # Run standard CLI subcommands cleanly with full output.
        _clear_screen()
        try:
            if chosen == "update":
                cli.cmd_update(config_arg)
            elif chosen == "setup":
                cfg_for_setup = snap.cfg
                if cfg_for_setup is None:
                    # Setup can repair missing key files; pass a minimal Config when load() fails.
                    from .config import DEFAULT_PROVIDER_ID
                    cfg_for_setup = Config(
                        path=snap.config_path if snap.config_exists else None,
                        codex_home=snap.codex_home,
                        listen_host="127.0.0.1",
                        listen_port=11111,
                        provider_id=DEFAULT_PROVIDER_ID,
                        openai_enabled=snap.openai_enabled,
                        openai_include=[],
                        providers=[],
                    )
                cli.cmd_setup(cfg_for_setup, argparse.Namespace(cmd="setup", config=config_arg))
            else:
                cfg = load(config_arg)
                fn = {"start": cli.cmd_start, "off": cli.cmd_off, "status": cli.cmd_status}[chosen]
                fn(cfg, argparse.Namespace(cmd=chosen, config=config_arg))
        except ConfigError as exc:
            ui.err(f"config error: {exc}")
        except KeyboardInterrupt:
            print()
            ui.info("Cancelled.")

        if not _pause(key_reader):
            return 0
