"""Optional user-editable local shortcuts (`~/.config/freefall/shortcuts.toml`).

Uses Python 3.12 stdlib `tomllib` (zero new dependencies), caches by
`(mtime_ns, size)` so edits take effect live without restarting Freefall,
validates every entry against a strict typed allowlist (no shell execution,
no `javascript:`/`file://`, no metacharacters), and matches exact normalized
full phrases only so shortcuts never hijack longer natural sentences.
"""

from __future__ import annotations

import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .act.keys import parse_combo
from .commands import quote
from .mac_control import discover_mac_apps, resolve_installed_app
from .mac_general import strip_fillers
from .open_links import link_error
from .platforms import resolve_platform
from .redact import redact

DEFAULT_SHORTCUTS_PATH = Path.home() / ".config" / "freefall" / "shortcuts.toml"
_ALLOWED_TYPES = frozenset({"open_app", "open_url", "hotkey", "volume", "mute", "macro"})
_ALLOWED_MACROS = frozenset(
    {"select_all", "copy", "paste", "undo", "redo", "new_tab", "close_tab", "next_tab", "prev_tab"}
)
_BAD_CHARS = re.compile(r"[`$;|<>]|\$\(|&&")


@dataclass(frozen=True)
class ShortcutStep:
    kind: str  # open_app | open_url | hotkey | volume | mute | macro
    value: str | int | bool
    browser: str = ""


@dataclass(frozen=True)
class UserShortcut:
    name: str
    phrases: tuple[str, ...]
    steps: tuple[ShortcutStep, ...]


def _warn(msg: str) -> None:
    print(f"shortcuts: {redact(msg)[:200]}", file=sys.stderr, flush=True)


def normalize_phrase(text: str) -> str:
    if not isinstance(text, str):
        return ""
    s = strip_fillers(text)
    return " ".join(s.lower().strip().rstrip(".!?").split())


def _validate_step(
    raw: dict[str, Any],
    *,
    apps: dict[str, str],
) -> ShortcutStep | None:
    kind = str(raw.get("type") or "").strip().lower()
    if kind not in _ALLOWED_TYPES:
        return None
    if kind == "open_app":
        target = raw.get("target")
        if not isinstance(target, str) or not target.strip() or _BAD_CHARS.search(target):
            return None
        resolved = resolve_installed_app(target, apps=apps)
        if not resolved:
            return None
        return ShortcutStep(kind="open_app", value=resolved)
    if kind == "open_url":
        target = raw.get("target")
        if not isinstance(target, str) or not target.strip() or _BAD_CHARS.search(target):
            return None
        url = target.strip()
        low = url.lower()
        if not (low.startswith("https://") or low.startswith("http://")):
            return None
        if link_error(url):
            return None
        browser_raw = raw.get("browser") or ""
        browser = ""
        if browser_raw:
            if not isinstance(browser_raw, str) or _BAD_CHARS.search(browser_raw):
                return None
            browser = resolve_installed_app(browser_raw, apps=apps) or ""
            if not browser:
                return None
        return ShortcutStep(kind="open_url", value=url, browser=browser)
    if kind == "hotkey":
        target = raw.get("target")
        if not isinstance(target, str) or not target.strip() or _BAD_CHARS.search(target):
            return None
        keys = parse_combo(target.strip())
        if not keys:
            return None
        return ShortcutStep(kind="hotkey", value="+".join(keys))
    if kind == "volume":
        val = raw.get("value")
        if type(val) is not int or not 0 <= val <= 100:
            return None
        return ShortcutStep(kind="volume", value=val)
    if kind == "mute":
        val = raw.get("value")
        if type(val) is not bool:
            return None
        return ShortcutStep(kind="mute", value=val)
    if kind == "macro":
        target = str(raw.get("target") or "").strip().lower()
        if target not in _ALLOWED_MACROS:
            return None
        return ShortcutStep(kind="macro", value=target)
    return None


def _parse_toml_data(data: dict[str, Any], *, apps: dict[str, str]) -> tuple[dict[str, UserShortcut], int]:
    entries = data.get("shortcut")
    if entries is None:
        return {}, 0
    if not isinstance(entries, list):
        _warn("expected [[shortcut]] array; ignoring file")
        return {}, 1
    table: dict[str, UserShortcut] = {}
    skipped = 0
    for idx, item in enumerate(entries, 1):
        if not isinstance(item, dict):
            skipped += 1
            continue
        name = str(item.get("name") or f"shortcut_{idx}").strip()[:48]
        raw_phrases = item.get("phrases")
        if not isinstance(raw_phrases, list) or not raw_phrases:
            skipped += 1
            continue
        phrases = tuple(p for p in (normalize_phrase(x) for x in raw_phrases) if p and not _BAD_CHARS.search(p))
        if not phrases:
            skipped += 1
            continue
        raw_steps = item.get("steps")
        if raw_steps is not None:
            if not isinstance(raw_steps, list) or not raw_steps:
                skipped += 1
                continue
            steps_list = []
            valid = True
            for st in raw_steps:
                if not isinstance(st, dict):
                    valid = False
                    break
                parsed = _validate_step(st, apps=apps)
                if parsed is None:
                    valid = False
                    break
                steps_list.append(parsed)
            if not valid or not steps_list:
                skipped += 1
                continue
            steps = tuple(steps_list)
        else:
            parsed = _validate_step(item, apps=apps)
            if parsed is None:
                skipped += 1
                continue
            steps = (parsed,)
        sc = UserShortcut(name=name, phrases=phrases, steps=steps)
        for p in phrases:
            table[p] = sc
    if skipped:
        _warn(f"skipped {skipped} invalid shortcut entr{'y' if skipped == 1 else 'ies'}")
    return table, skipped


_cache: dict[Path, tuple[tuple[int, int], dict[str, UserShortcut]]] = {}
_warned_bad: dict[Path, tuple[int, int]] = {}


def load_shortcuts(
    path: Path | None = None,
    *,
    apps: dict[str, str] | None = None,
) -> dict[str, UserShortcut]:
    """Load and cache shortcuts by `(mtime_ns, size)`; edits apply live."""
    p = path if path is not None else DEFAULT_SHORTCUTS_PATH
    try:
        st = p.stat()
    except OSError:
        _cache.pop(p, None)
        _warned_bad.pop(p, None)
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    if apps is None and p in _cache and _cache[p][0] == sig:
        return _cache[p][1]
    try:
        raw_bytes = p.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        if _warned_bad.get(p) != sig:
            _warned_bad[p] = sig
            _warn(f"failed to parse {p.name}; ignoring shortcuts")
        return {}
    app_map = apps if apps is not None else discover_mac_apps()
    table, _ = _parse_toml_data(data, apps=app_map)
    if apps is None:
        _cache[p] = (sig, table)
    return table


def match_shortcut(
    text: str,
    *,
    path: Path | None = None,
    apps: dict[str, str] | None = None,
) -> UserShortcut | None:
    """Match an exact full normalized phrase only (never hijacks longer sentences)."""
    key = normalize_phrase(text)
    if not key or _BAD_CHARS.search(key):
        return None
    table = load_shortcuts(path=path, apps=apps)
    return table.get(key)


def _macro_press(name: str, platform: str | None) -> str:
    mac = resolve_platform(platform) == "macos"
    mod = "cmd" if mac else "control"
    return {
        "select_all": f"press {mod}+a",
        "copy": f"press {mod}+c",
        "paste": f"press {mod}+v",
        "undo": f"press {mod}+z",
        "redo": f"press {mod}+shift+z",
        "new_tab": f"press {mod}+t",
        "close_tab": f"press {mod}+w",
        "next_tab": "press control+tab",
        "prev_tab": "press control+shift+tab",
    }[name]


def plan_shortcut(sc: UserShortcut, *, platform: str | None = None) -> tuple[list[str], list[tuple[str, int | None]]]:
    """Return `(command_lines, system_controls)` for a validated shortcut."""
    lines: list[str] = []
    sys_ops: list[tuple[str, int | None]] = []
    for st in sc.steps:
        if st.kind == "open_app":
            line = f"open {quote(str(st.value))}"
            if line not in lines:
                lines.append(line)
        elif st.kind == "open_url":
            if st.browser:
                bline = f"open {quote(st.browser)}"
                if bline not in lines:
                    lines.append(bline)
            lines.append(f"open {quote(str(st.value))}")
        elif st.kind == "hotkey":
            lines.append(f"press {st.value}")
        elif st.kind == "macro":
            lines.append(_macro_press(str(st.value), platform))
        elif st.kind == "volume":
            sys_ops.append(("volume_set", int(st.value)))
        elif st.kind == "mute":
            sys_ops.append(("mute" if st.value else "unmute", None))
    return lines, sys_ops
