"""Comment- and symlink-preserving helpers for editing ocx YAML configuration."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

from .config import ANTHROPIC_BASE, DEFAULT_CONFIG, LEGACY_CONFIG, ConfigError


def resolve_config_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Return the active config path, matching config.load() precedence."""
    override = explicit or os.environ.get("OCX_CONFIG") or os.environ.get("OPENCODEX_DESKTOP_CONFIG")
    if override:
        return Path(os.path.expandvars(str(override))).expanduser()
    return LEGACY_CONFIG if not DEFAULT_CONFIG.exists() and LEGACY_CONFIG.exists() else DEFAULT_CONFIG


def ensure_config_file(path: Path, example: Path) -> bool:
    """Create config.yaml from the bundled example if it does not exist yet."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    return True


def read_raw_config(path: Path) -> dict[str, Any]:
    """Read raw YAML without failing on missing API key files."""
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return raw


def list_raw_providers(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Summarize configured providers directly from raw YAML."""
    rows: list[dict[str, Any]] = []
    providers = raw.get("providers")
    if isinstance(providers, dict):
        for name, item in providers.items():
            spec = dict(item or {}) if isinstance(item, dict) else {}
            rows.append({
                "name": str(name),
                "section": "providers",
                "enabled": spec.get("enabled", True) is not False,
                "base_url": str(spec.get("base_url") or ""),
                "anthropic_url": str(spec.get("anthropic_url") or ""),
                "api_key_file": str(spec.get("api_key_file") or ""),
                "api_key_env": str(spec.get("api_key_env") or ""),
                "has_inline_key": bool(spec.get("api_key")),
                "models": spec.get("models", "auto"),
                "include": list(spec.get("include") or []),
                "raw": spec,
            })
    anth = raw.get("anthropic")
    if isinstance(anth, dict) and not any(r["name"] == "anthropic" for r in rows):
        rows.append({
            "name": "anthropic",
            "section": "anthropic",
            "enabled": anth.get("enabled", True) is not False,
            "base_url": str(anth.get("base_url") or ANTHROPIC_BASE),
            "anthropic_url": str(anth.get("base_url") or ANTHROPIC_BASE),
            "api_key_file": str(anth.get("api_key_file") or ""),
            "api_key_env": str(anth.get("api_key_env") or ("ANTHROPIC_API_KEY" if not anth.get("api_key") and not anth.get("api_key_file") else "")),
            "has_inline_key": bool(anth.get("api_key")),
            "models": anth.get("models", "auto"),
            "include": list(anth.get("include") or []),
            "raw": dict(anth),
        })
    return rows


def validate_provider_name(name: str) -> str:
    clean = name.strip()
    if not clean:
        raise ValueError("Provider name cannot be empty.")
    if "/" in clean:
        raise ValueError("Provider name must not contain '/'.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", clean):
        raise ValueError("Use letters, digits, '.', '_' or '-' (starting with a letter or digit).")
    if clean in ("openai", "ocx", "opencodex-desktop"):
        raise ValueError(f"'{clean}' is reserved.")
    return clean


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _key_pattern(key: str, indent: int) -> re.Pattern[str]:
    escaped = re.escape(key)
    return re.compile(rf"^{' ' * indent}(?:{escaped}|'{escaped}'|\"{escaped}\")\s*:(.*)$")


def _find_block(lines: list[str], key: str, indent: int, start: int = 0, end: int | None = None) -> tuple[int, int] | None:
    """Locate [start_idx, end_idx_exclusive) for a YAML mapping entry at exact indent."""
    limit = len(lines) if end is None else end
    pat = _key_pattern(key, indent)
    for i in range(start, limit):
        line = lines[i]
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        if pat.match(line):
            j = i + 1
            while j < limit:
                nxt = lines[j]
                nxt_stripped = nxt.lstrip(" ")
                if not nxt_stripped:
                    j += 1
                    continue
                if _indent_of(nxt) > indent:
                    j += 1
                    continue
                break
            while j > i + 1 and not lines[j - 1].strip():
                j -= 1
            return i, j
    return None


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if re.fullmatch(r"[A-Za-z0-9_./:@~${}+=-]+", text) and text.lower() not in (
        "true", "false", "null", "yes", "no", "on", "off",
    ):
        return text
    return yaml.safe_dump(text, default_flow_style=True).strip().removesuffix("...").strip()


def _format_provider_lines(name: str, spec: dict[str, Any], indent: int) -> list[str]:
    pad = " " * indent
    sub = " " * (indent + 2)
    out = [f"{pad}{name}:"]
    key_order = (
        "enabled",
        "base_url",
        "api_key_file",
        "api_key_env",
        "api_key",
        "wire_api",
        "anthropic_url",
        "models",
        "include",
        "exclude_regex",
    )
    keys = [k for k in key_order if k in spec and spec[k] is not None]
    keys += [k for k in spec if k not in key_order and spec[k] is not None]
    for key in keys:
        val = spec[key]
        if key == "models" and isinstance(val, list):
            out.append(f"{sub}models:")
            for item in val:
                out.append(f"{sub}  - {_yaml_scalar(item)}")
        elif isinstance(val, list):
            rendered = ", ".join(_yaml_scalar(v) for v in val)
            out.append(f"{sub}{key}: [{rendered}]")
        elif isinstance(val, dict):
            out.append(f"{sub}{key}:")
            for dk, dv in val.items():
                out.append(f"{sub}  {dk}: {_yaml_scalar(dv)}")
        else:
            out.append(f"{sub}{key}: {_yaml_scalar(val)}")
    return out


def _write_validated(path: Path, text: str) -> None:
    parsed = yaml.safe_load(text)
    if parsed is not None and not isinstance(parsed, dict):
        raise ConfigError(f"{path}: generated YAML is not a mapping")
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if text and not text.endswith("\n"):
        text += "\n"
    target.write_text(text, encoding="utf-8")


def _detect_child_indent(lines: list[str], start: int, end: int, parent_indent: int) -> int:
    for line in lines[start + 1:end]:
        stripped = line.lstrip(" ")
        if stripped and not stripped.startswith("#"):
            ind = _indent_of(line)
            if ind > parent_indent:
                return ind
    return parent_indent + 2


def upsert_provider(path: Path, name: str, spec: dict[str, Any], *, top_level_anthropic: bool = False) -> None:
    """Add or update a provider block while preserving unrelated comments and formatting."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()

    if top_level_anthropic and name == "anthropic":
        new_block = _format_provider_lines("anthropic", spec, 0)
        found = _find_block(lines, "anthropic", 0)
        if found:
            s, e = found
            lines[s:e] = new_block
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend(new_block)
        _write_validated(path, "\n".join(lines))
        return

    prov_block = _find_block(lines, "providers", 0)
    if prov_block is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("providers:")
        lines.extend(_format_provider_lines(name, spec, 2))
        _write_validated(path, "\n".join(lines))
        return

    ps, pe = prov_block
    header_rest = lines[ps].split(":", 1)[1].strip()
    if header_rest.startswith("{") or header_rest.startswith("null") or header_rest == "~":
        lines[ps] = "providers:"
        child_indent = 2
        lines[ps + 1:pe] = _format_provider_lines(name, spec, child_indent)
        _write_validated(path, "\n".join(lines))
        return

    child_indent = _detect_child_indent(lines, ps, pe, 0)
    existing = _find_block(lines, name, child_indent, start=ps + 1, end=pe)
    new_block = _format_provider_lines(name, spec, child_indent)
    if existing:
        s, e = existing
        lines[s:e] = new_block
    else:
        insert = [""] + new_block if pe > ps + 1 and lines[pe - 1].strip() else new_block
        lines[pe:pe] = insert
    _write_validated(path, "\n".join(lines))


def set_provider_enabled(path: Path, name: str, enabled: bool) -> None:
    """Toggle enabled: true/false on openai, anthropic, or a providers.<name> block."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    val = "true" if enabled else "false"

    if name == "openai":
        found = _find_block(lines, "openai", 0)
        if found is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend(["openai:", f"  enabled: {val}"])
            _write_validated(path, "\n".join(lines))
            return
        bs, be = found
        child_indent = _detect_child_indent(lines, bs, be, 0)
    elif name == "anthropic" and _find_block(lines, "anthropic", 0) is not None:
        bs, be = _find_block(lines, "anthropic", 0)  # type: ignore[misc]
        child_indent = _detect_child_indent(lines, bs, be, 0)
    else:
        prov_block = _find_block(lines, "providers", 0)
        if prov_block is None:
            raise ConfigError(f"provider '{name}' not found in {path}")
        ps, pe = prov_block
        p_indent = _detect_child_indent(lines, ps, pe, 0)
        found = _find_block(lines, name, p_indent, start=ps + 1, end=pe)
        if found is None:
            raise ConfigError(f"provider '{name}' not found in {path}")
        bs, be = found
        child_indent = _detect_child_indent(lines, bs, be, p_indent)

    en_pat = _key_pattern("enabled", child_indent)
    for idx in range(bs + 1, be):
        m = en_pat.match(lines[idx])
        if m:
            rest = m.group(1)
            comment = ""
            if "#" in rest:
                comment = "  #" + rest.split("#", 1)[1]
            lines[idx] = f"{' ' * child_indent}enabled: {val}{comment}"
            _write_validated(path, "\n".join(lines))
            return

    lines.insert(bs + 1, f"{' ' * child_indent}enabled: {val}")
    _write_validated(path, "\n".join(lines))


def set_provider_key_file(path: Path, name: str, key_file: str) -> None:
    """Set api_key_file on an existing provider block (removing inline api_key/api_key_env)."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()

    if name == "anthropic" and _find_block(lines, "anthropic", 0) is not None:
        bs, be = _find_block(lines, "anthropic", 0)  # type: ignore[misc]
        child_indent = _detect_child_indent(lines, bs, be, 0)
    else:
        prov_block = _find_block(lines, "providers", 0)
        if prov_block is None:
            raise ConfigError(f"provider '{name}' not found in {path}")
        ps, pe = prov_block
        p_indent = _detect_child_indent(lines, ps, pe, 0)
        found = _find_block(lines, name, p_indent, start=ps + 1, end=pe)
        if found is None:
            raise ConfigError(f"provider '{name}' not found in {path}")
        bs, be = found
        child_indent = _detect_child_indent(lines, bs, be, p_indent)

    file_pat = _key_pattern("api_key_file", child_indent)
    drop_pats = (_key_pattern("api_key", child_indent), _key_pattern("api_key_env", child_indent))
    new_block_lines: list[str] = [lines[bs]]
    replaced = False
    for line in lines[bs + 1:be]:
        if file_pat.match(line):
            new_block_lines.append(f"{' ' * child_indent}api_key_file: {_yaml_scalar(key_file)}")
            replaced = True
        elif any(p.match(line) for p in drop_pats):
            continue
        else:
            new_block_lines.append(line)
    if not replaced:
        new_block_lines.insert(1, f"{' ' * child_indent}api_key_file: {_yaml_scalar(key_file)}")
    lines[bs:be] = new_block_lines
    _write_validated(path, "\n".join(lines))


def remove_provider(path: Path, name: str) -> bool:
    """Remove a provider block from config.yaml. Returns True if removed."""
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()

    if name == "anthropic" and _find_block(lines, "anthropic", 0) is not None:
        s, e = _find_block(lines, "anthropic", 0)  # type: ignore[misc]
        while e < len(lines) and not lines[e].strip():
            e += 1
        del lines[s:e]
        _write_validated(path, "\n".join(lines))
        return True

    prov_block = _find_block(lines, "providers", 0)
    if prov_block is None:
        return False
    ps, pe = prov_block
    p_indent = _detect_child_indent(lines, ps, pe, 0)
    found = _find_block(lines, name, p_indent, start=ps + 1, end=pe)
    if found is None:
        return False
    s, e = found
    while e < pe and not lines[e].strip():
        e += 1
    del lines[s:e]
    # If providers: now has no children, keep it valid as `providers: {}`.
    remaining = _find_block(lines, "providers", 0)
    if remaining:
        rps, rpe = remaining
        has_child = any(
            line.lstrip(" ") and not line.lstrip(" ").startswith("#") and _indent_of(line) > 0
            for line in lines[rps + 1:rpe]
        )
        if not has_child:
            lines[rps] = "providers: {}"
    _write_validated(path, "\n".join(lines))
    return True
