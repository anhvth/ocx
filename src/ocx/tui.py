"""Minimal interactive chooser for bare `ocx` (stdlib only, single screen)."""

from __future__ import annotations

import argparse
import os
import select
import sys
import termios
import tty
from pathlib import Path
from typing import Callable

import tomlkit

from . import __version__, ui
from .config import DEFAULT_CONFIG, DEFAULT_LISTEN, DEFAULT_PROVIDER_ID, LEGACY_CONFIG, SERVICE_IDS, Config, ConfigError, load

KeyReader = Callable[[], str]
CYAN, DIM, BOLD = "36", "2", "1"


def _color() -> bool:
    return os.environ.get("NO_COLOR") is None and (sys.stdout.isatty() or bool(os.environ.get("FORCE_COLOR")))


def _s(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _color() else text


def _short_path(path: Path) -> str:
    home = str(Path.home())
    s = str(path)
    return "~" + s[len(home):] if s.startswith(home) else s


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


def _status_summary(config_arg: str | None) -> dict:
    """Fast local snapshot: never blocks on remote provider APIs."""
    from . import cli
    from .discovery import load_routes

    cfg: Config | None = None
    cfg_error: str | None = None
    try:
        cfg = load(config_arg)
    except ConfigError as exc:
        cfg_error = str(exc)

    override = config_arg or os.environ.get("OCX_CONFIG") or os.environ.get("OPENCODEX_DESKTOP_CONFIG")
    cfg_path = Path(os.path.expandvars(str(override))).expanduser() if override else (
        LEGACY_CONFIG if not DEFAULT_CONFIG.exists() and LEGACY_CONFIG.exists() else DEFAULT_CONFIG
    )
    codex_home = cfg.codex_home if cfg else Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    provider_id = cfg.provider_id if cfg else DEFAULT_PROVIDER_ID

    toml_path = codex_home / "config.toml"
    doc = {}
    if toml_path.exists():
        try:
            doc = dict(tomlkit.parse(toml_path.read_text(encoding="utf-8")))
        except Exception:
            doc = {}
    raw_provider = str(doc.get("model_provider") or "openai")
    codex_mode = "ocx" if raw_provider in (provider_id, *SERVICE_IDS) else raw_provider

    probe = cfg or Config(
        path=cfg_path if cfg_path.exists() else None,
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

    counts: dict[str, int] = {}
    for r in load_routes():
        counts[r.provider] = counts.get(r.provider, 0) + 1
    providers = [p.name for p in (cfg.providers if cfg else []) if p.enabled]

    return {
        "cfg": cfg,
        "cfg_path": cfg_path,
        "cfg_error": cfg_error,
        "codex_mode": codex_mode,
        "router_up": router_up,
        "router_url": probe.base_url,
        "providers": providers,
        "counts": counts,
    }


def _pick(header: list[str], options: list[tuple[str, str, str, str, str]], initial: int, key_reader: KeyReader) -> str | None:
    """Render an inline arrow-key picker and return the chosen key (or None on cancel)."""
    idx = max(0, min(initial, len(options) - 1))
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
            label_w = max(len(label) for _, _, label, _, _ in options) + 2
            badge_w = max(len(badge) for _, _, _, _, badge in options)
            for i, (_, icon, label, desc, badge) in enumerate(options):
                cur = _s(f"{BOLD};{CYAN}", "❯") if i == idx else " "
                num = f"{i + 1}."
                lbl = f"{label:<{label_w}}"
                bdg = f" {_s(ui.GREEN, f'{badge:<{badge_w}}')}" if badge else (f" {' ' * badge_w}" if badge_w else "")
                hint = f"  {_s(DIM, desc)}" if desc else ""
                if i == idx:
                    lines.append(f" {cur} {_s(f'{BOLD};{CYAN}', num)} {icon} {_s(f'{BOLD};{CYAN}', lbl)}{bdg}{hint}")
                else:
                    lines.append(f" {cur} {_s(DIM, num)} {icon} {lbl}{bdg}{hint}")
            sys.stdout.write("\n".join(lines) + "\n")
            sys.stdout.flush()
            prev = len(lines)

            key = key_reader()
            if key in ("QUIT", "EOF", "ESC", "q", "Q"):
                return None
            if key in ("UP", "k"):
                idx = (idx - 1) % len(options)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(options)
            elif key == "ENTER":
                return options[idx][0]
            elif key.isdigit() and 1 <= int(key) <= len(options):
                return options[int(key) - 1][0]
    finally:
        if is_tty:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()


def run_chooser(config_arg: str | None = None, *, key_reader: KeyReader = read_key) -> int:
    """Show current state, let the user pick a mode, run it once, and exit."""
    from . import cli
    from .codex_setup import select_openai

    info = _status_summary(config_arg)
    router_url = info["router_url"]
    router_txt = (
        f"🟢 {_s(ui.GREEN, f'running ({router_url})')}" if info["router_up"]
        else f"🟡 {_s(ui.YELLOW, 'stopped')}"
    )
    codex_txt = (
        f"⚡ {_s(ui.GREEN, 'OCX')}" if info["codex_mode"] == "ocx"
        else f"🤖 {_s(CYAN, 'OpenAI')}" if info["codex_mode"] == "openai"
        else f"⚠ {_s(ui.YELLOW, info['codex_mode'])}"
    )
    header = [
        f"🔀 {_s(BOLD, f'ocx {__version__}')}  {_s(DIM, '·')}  {router_txt}  {_s(DIM, '·')}  Codex: {codex_txt}",
        f"📁 {_s(DIM, _short_path(info['cfg_path']))}",
    ]
    if info["cfg_error"]:
        header.append(_s(ui.YELLOW, f"⚠ {info['cfg_error']}"))

    prov_desc = ", ".join(
        f"{p} ({info['counts'].get(p, 0)})" if info["counts"].get(p) else p for p in info["providers"]
    )
    ocx_desc = f"ChatGPT + {prov_desc}" if prov_desc else "ChatGPT + custom providers"
    ocx_badge = "✓ active" if info["codex_mode"] == "ocx" and info["router_up"] else ""
    oai_badge = "✓ active" if info["codex_mode"] == "openai" else ""

    options = [
        ("ocx", "⚡", "OCX", ocx_desc, ocx_badge),
        ("openai", "🤖", "OpenAI", "built-in OpenAI for Codex (no custom catalog)", oai_badge),
        ("off", "🛑", "Off", "stop router and restore all clients", ""),
        ("status", "📊", "Status", "check live providers and models", ""),
    ]
    initial = 1 if info["codex_mode"] == "ocx" and info["router_up"] else 0

    choice = _pick(header, options, initial, key_reader)
    if choice is None:
        return 0
    print()

    cfg: Config | None = info["cfg"]
    if cfg is None:
        ui.err(f"config error: {info['cfg_error']}")
        return 2

    args = argparse.Namespace(cmd=choice, config=config_arg)
    if choice == "ocx":
        return cli.cmd_start(cfg, args)
    if choice == "openai":
        if info["codex_mode"] == "openai":
            ui.ok("Codex already uses OpenAI")
            return 0
        if info["codex_mode"] != "ocx":
            ui.err(f"Codex uses another provider ({info['codex_mode']}); leaving it unchanged")
            return 1
        select_openai(cfg)
        cli._restart_stale_codex(cfg, cfg.codex_home / "config.toml")
        ui.info("Restart Codex Desktop and open a new thread to use OpenAI.")
        return 0
    if choice == "off":
        return cli.cmd_off(cfg, args)
    return cli.cmd_status(cfg, args)
