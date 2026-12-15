"""Minimal single-screen interactive chooser for bare `ocx` (stdlib only)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import select
import sys
import termios
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import tomlkit

from . import __version__, ui
from .config import DEFAULT_LISTEN, DEFAULT_PROVIDER_ID, SERVICE_IDS, Config, ConfigError, load

KeyReader = Callable[[], str]
CYAN, DIM, BOLD = "36", "2", "1"


def _color() -> bool:
    return os.environ.get("NO_COLOR") is None and (sys.stdout.isatty() or bool(os.environ.get("FORCE_COLOR")))


def _s(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _color() else text


@dataclass(frozen=True)
class Choice:
    key: str
    icon: str
    label: str
    desc: str = ""
    badge: str = ""
    hotkey: str | None = None
    divider_before: bool = False


def read_key() -> str:
    """Read one logical keypress from stdin in raw mode."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1)
        if not ch:
            return "EOF"
        if ch in (b"\x03", b"\x04"):
            return "QUIT"
        if ch in (b"\r", b"\n"):
            return "ENTER"
        if ch == b"\x1b":
            if not select.select([fd], [], [], 0.05)[0]:
                return "ESC"
            seq = os.read(fd, 2)
            if seq in (b"[A", b"OA"):
                return "UP"
            if seq in (b"[B", b"OB"):
                return "DOWN"
            while select.select([fd], [], [], 0.01)[0]:
                if not os.read(fd, 1):
                    break
            return "ESC"
        return ch.decode("utf-8", errors="ignore")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _cached_models(doc: dict) -> list[tuple[str, str, str]]:
    """Return available (slug, icon, desc) entries from local catalog + routes."""
    from . import codex_setup
    from .discovery import load_routes

    gpt: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    catalog_path = Path(str(doc["model_catalog_json"])) if doc.get("model_catalog_json") else codex_setup.CATALOG
    if catalog_path.exists():
        try:
            data = json.loads(catalog_path.read_text(encoding="utf-8"))
            for m in data.get("models", []):
                slug = str(m.get("slug") or "")
                if slug and "/" not in slug and slug not in seen:
                    seen.add(slug)
                    gpt.append((slug, "💬", "ChatGPT via OCX"))
        except (OSError, ValueError, TypeError):
            pass

    custom: list[tuple[str, str, str]] = []
    for r in load_routes():
        if r.slug not in seen:
            seen.add(r.slug)
            custom.append((r.slug, "⚡", ui.fmt_tokens(r.context_window)))
    return gpt + custom


def _status_summary(config_arg: str | None) -> dict:
    """Fast local snapshot: never blocks on remote provider APIs."""
    from . import cli

    cfg: Config | None = None
    cfg_error: str | None = None
    try:
        cfg = load(config_arg)
    except ConfigError as exc:
        cfg_error = str(exc)

    codex_home = cfg.codex_home if cfg else Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    provider_id = cfg.provider_id if cfg else DEFAULT_PROVIDER_ID

    toml_path = codex_home / "config.toml"
    doc: dict = {}
    if toml_path.exists():
        try:
            doc = dict(tomlkit.parse(toml_path.read_text(encoding="utf-8")))
        except Exception:
            doc = {}
    raw_provider = str(doc.get("model_provider") or "openai")
    codex_mode = "ocx" if raw_provider in (provider_id, *SERVICE_IDS) else raw_provider
    codex_model = str(doc.get("model") or "")

    probe = cfg or Config(
        path=None,
        codex_home=codex_home,
        listen_host=DEFAULT_LISTEN.split(":")[0],
        listen_port=int(DEFAULT_LISTEN.split(":")[1]),
        provider_id=provider_id,
        openai_enabled=True,
        openai_include=[],
        providers=[],
    )
    health = cli._health(probe, timeout=0.4)
    router_up = bool(health and health.get("service") in SERVICE_IDS)

    return {
        "cfg": cfg,
        "cfg_error": cfg_error,
        "codex_mode": codex_mode,
        "codex_model": codex_model,
        "router_up": router_up,
        "router_url": probe.base_url,
        "models": _cached_models(doc),
    }


def _pick(header: list[str], choices: list[Choice], initial: int, key_reader: KeyReader) -> str | None:
    """Render an inline arrow-key picker, erase it on exit, and return the chosen key."""
    idx = max(0, min(initial, len(choices) - 1))
    hotkeys = {c.hotkey.lower(): c.key for c in choices if c.hotkey}
    is_tty = sys.stdout.isatty()
    prev = 0

    if is_tty:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
    try:
        while True:
            if prev and is_tty:
                sys.stdout.write(f"\033[{prev}A\r\033[J")
            lines = [*header, "", f"{_s(BOLD, 'Choose what to use')}  {_s(DIM, '↑/↓ · Enter · q quit')}", ""]
            label_w = max(len(c.label) for c in choices) + 2
            badge_w = max((len(c.badge) for c in choices), default=0)
            for i, c in enumerate(choices):
                if c.divider_before:
                    lines.append(_s(DIM, "   " + "─" * min(54, label_w + badge_w + 18)))
                cur = _s(f"{BOLD};{CYAN}", "❯") if i == idx else " "
                tag = f"{c.hotkey}." if c.hotkey else "  "
                lbl = f"{c.label:<{label_w}}"
                bdg = f" {_s(ui.GREEN, f'{c.badge:<{badge_w}}')}" if c.badge else (f" {' ' * badge_w}" if badge_w else "")
                hint = f"  {_s(DIM, c.desc)}" if c.desc else ""
                if i == idx:
                    lines.append(f" {cur} {_s(f'{BOLD};{CYAN}', tag)} {c.icon} {_s(f'{BOLD};{CYAN}', lbl)}{bdg}{hint}")
                else:
                    lines.append(f" {cur} {_s(DIM, tag)} {c.icon} {lbl}{bdg}{hint}")
            sys.stdout.write("\n".join(lines) + "\n")
            sys.stdout.flush()
            prev = len(lines)

            key = key_reader()
            if key in ("QUIT", "EOF", "ESC") or (key.lower() == "q" and "q" not in hotkeys):
                return None
            if key in ("UP", "k"):
                idx = (idx - 1) % len(choices)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(choices)
            elif key == "ENTER":
                return choices[idx].key
            elif key.lower() in hotkeys:
                return hotkeys[key.lower()]
    finally:
        if is_tty:
            if prev:
                sys.stdout.write(f"\033[{prev}A\r\033[J")
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()


def _run_quiet(fn: Callable[[], int]) -> tuple[int, list[str]]:
    """Run a CLI command while capturing stdout, returning (rc, warning_or_error_lines)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn()
    alerts = [
        line.strip()
        for line in buf.getvalue().splitlines()
        if "⚠" in line or "✗" in line
    ]
    return rc, alerts


def _print_alerts(alerts: list[str]) -> None:
    for line in alerts:
        print(f"  {ui.paint(line)}")


def run_chooser(config_arg: str | None = None, *, key_reader: KeyReader = read_key) -> int:
    """Let the user choose a model/mode or action, apply quietly, and print a compact result."""
    from . import cli
    from .codex_setup import select_model, select_openai

    info = _status_summary(config_arg)
    router_txt = f"🟢 {_s(ui.GREEN, 'running')}" if info["router_up"] else f"🟡 {_s(ui.YELLOW, 'stopped')}"
    if info["codex_mode"] == "ocx":
        active_label = info["codex_model"] or "OCX"
        codex_txt = f"⚡ {_s(ui.GREEN, active_label)}"
    elif info["codex_mode"] == "openai":
        codex_txt = f"🤖 {_s(CYAN, 'OpenAI (native)')}"
    else:
        codex_txt = f"⚠ {_s(ui.YELLOW, info['codex_mode'])}"

    header = [f"🔀 {_s(BOLD, f'ocx {__version__}')}  {_s(DIM, '·')}  {router_txt}  {_s(DIM, '·')}  Codex: {codex_txt}"]
    if info["cfg_error"]:
        header.append(_s(ui.YELLOW, f"⚠ {info['cfg_error']}"))

    choices: list[Choice] = [
        Choice(
            "openai",
            "🤖",
            "OpenAI (native)",
            "built-in ChatGPT direct",
            badge="✓ active" if info["codex_mode"] == "openai" else "",
            hotkey="1",
        ),
    ]
    models = info["models"]
    if models:
        for i, (slug, icon, desc) in enumerate(models, start=2):
            active = info["codex_mode"] == "ocx" and info["router_up"] and info["codex_model"] == slug
            choices.append(Choice(
                f"model:{slug}",
                icon,
                slug,
                desc,
                badge="✓ active" if active else "",
                hotkey=str(i) if i <= 9 else None,
            ))
    else:
        choices.append(Choice(
            "refresh",
            "⚡",
            "OCX",
            "start router & discover models",
            badge="✓ active" if info["codex_mode"] == "ocx" and info["router_up"] else "",
            hotkey="2",
        ))

    choices.extend([
        Choice("refresh", "🔄", "Refresh", "re-discover models & restart router", hotkey="r", divider_before=True),
        Choice("off", "🛑", "Off", "stop router & restore all clients", hotkey="o"),
        Choice("status", "📊", "Status", "check live providers & models", hotkey="s"),
    ])

    initial = next((i for i, c in enumerate(choices) if c.badge), 0)
    picked = _pick(header, choices, initial, key_reader)
    if picked is None:
        return 0

    cfg: Config | None = info["cfg"]
    if cfg is None:
        ui.err(f"config error: {info['cfg_error']}")
        return 2

    args = argparse.Namespace(cmd=picked, config=config_arg)

    if picked == "status":
        return cli.cmd_status(cfg, args)

    if picked == "off":
        rc, alerts = _run_quiet(lambda: cli.cmd_off(cfg, args))
        if rc == 0:
            ui.ok("OCX stopped and clients restored to defaults")
        _print_alerts(alerts)
        return rc

    if picked == "refresh":
        rc, alerts = _run_quiet(lambda: cli.cmd_start(cfg, argparse.Namespace(cmd="start", config=config_arg)))
        if rc == 0:
            after = _status_summary(config_arg)
            ui.ok(f"OCX refreshed ({len(after['models'])} models · {after['router_url']})")
        _print_alerts(alerts)
        return rc

    if picked == "openai":
        if info["codex_mode"] == "openai":
            ui.ok("Already using OpenAI (native)")
            return 0
        if info["codex_mode"] != "ocx":
            ui.err(f"Codex uses another provider ({info['codex_mode']}); leaving it unchanged")
            return 1

        def _to_openai() -> int:
            select_openai(cfg)
            cli._restart_stale_codex(cfg, cfg.codex_home / "config.toml")
            return 0

        rc, alerts = _run_quiet(_to_openai)
        ui.ok("Codex → OpenAI (native)")
        ui.info("Restart Codex Desktop or open a new thread to apply.")
        _print_alerts(alerts)
        return rc

    # picked == "model:<slug>"
    slug = picked.removeprefix("model:")

    def _set_model() -> int:
        select_model(cfg, slug)
        cli._restart_stale_codex(cfg, cfg.codex_home / "config.toml")
        return 0

    if info["codex_mode"] == "ocx" and info["router_up"]:
        if info["codex_model"] == slug:
            ui.ok(f"Already using {slug} (via OCX)")
            return 0
        _, alerts = _run_quiet(_set_model)
        ui.ok(f"Codex → {slug} (via OCX)")
        ui.info("Open a new thread or restart Codex Desktop to use it.")
        _print_alerts(alerts)
        return 0

    if info["codex_mode"] not in ("ocx", "openai"):
        ui.err(f"Codex uses another provider ({info['codex_mode']}); leaving it unchanged")
        return 1

    # Switch Codex from OpenAI (or stopped router) to OCX and select the chosen model.
    rc, alerts = _run_quiet(lambda: cli.cmd_start(cfg, argparse.Namespace(cmd="swap", config=config_arg)))
    if rc == 0:
        _, m_alerts = _run_quiet(_set_model)
        alerts.extend(m_alerts)
        ui.ok(f"Codex → {slug} (via OCX)")
        ui.info("Restart Codex Desktop and open a new thread to apply.")
    _print_alerts(alerts)
    return rc
