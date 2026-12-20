"""Whole-macOS helpers: installed app discovery, safe volume/media controls,
unique Accessibility-label selection, and voice confirmation parsing.

Zero network calls, zero `shell=True`, strict allowlists everywhere.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .act.keys import parse_combo

APP_DIRS: tuple[Path, ...] = (
    Path("/Applications"),
    Path("/System/Applications"),
    Path("/System/Applications/Utilities"),
    Path.home() / "Applications",
)

MAC_APP_ALIASES: dict[str, str] = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "chrome canary": "Google Chrome Canary",
    "edge": "Microsoft Edge",
    "brave": "Brave Browser",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "code": "Visual Studio Code",
    "iterm": "iTerm",
    "iterm2": "iTerm",
    "sublime": "Sublime Text",
    "chatgpt": "ChatGPT",
    "settings": "System Settings",
    "system preferences": "System Settings",
}

_APP_CACHE_TTL_S = 30.0
_app_cache: tuple[float, tuple[int, ...], dict[str, str]] | None = None


def _dir_mtimes(dirs: tuple[Path, ...]) -> tuple[int, ...]:
    out: list[int] = []
    for d in dirs:
        try:
            out.append(d.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def discover_mac_apps(
    dirs: tuple[Path, ...] | None = None,
    *,
    ttl_s: float = _APP_CACHE_TTL_S,
    now: float | None = None,
) -> dict[str, str]:
    """Return lowercased app name/alias -> canonical installed `.app` name.

    Uses a lightweight TTL + directory-mtime cache for the default dirs.
    """
    global _app_cache
    scan_dirs = dirs if dirs is not None else APP_DIRS
    use_cache = dirs is None
    ts = time.monotonic() if now is None else now
    mtimes = _dir_mtimes(scan_dirs)
    if use_cache and _app_cache is not None:
        cached_at, cached_mtimes, cached_map = _app_cache
        if mtimes == cached_mtimes and 0 <= ts - cached_at <= ttl_s:
            return dict(cached_map)

    found: dict[str, str] = {}
    canonical_low: dict[str, str] = {}
    for d in scan_dirs:
        try:
            entries = os.scandir(d)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if not entry.name.endswith(".app"):
                    continue
                stem = entry.name[:-4].strip()
                if not stem:
                    continue
                low = " ".join(stem.lower().split())
                canonical_low.setdefault(low, stem)
                found.setdefault(low, stem)
    for alias, target in MAC_APP_ALIASES.items():
        t_low = " ".join(target.lower().split())
        if t_low in canonical_low:
            found.setdefault(alias, canonical_low[t_low])
    if use_cache:
        _app_cache = (ts, mtimes, dict(found))
    return found


def resolve_installed_app(name: str, apps: dict[str, str] | None = None) -> str | None:
    """Resolve `name` strictly against discovered installed macOS `.app` names."""
    if not isinstance(name, str):
        return None
    key = " ".join(name.strip().lower().removesuffix(".app").split())
    if not key:
        return None
    table = apps if apps is not None else discover_mac_apps()
    return table.get(key)


# ------------------------------------------------------- system/media controls
_VOL_UP = re.compile(
    r"^(?:(?:turn|put)\s+(?:the\s+)?volume\s+up|volume\s+up|increase\s+(?:the\s+)?volume|louder)$", re.I
)
_VOL_DOWN = re.compile(
    r"^(?:(?:turn|put)\s+(?:the\s+)?volume\s+down|volume\s+down|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume|quieter|softer)$",
    re.I,
)
_VOL_SET = re.compile(
    r"^(?:set\s+(?:the\s+)?volume(?:\s+to)?|volume(?:\s+to)?)\s+(\d{1,3})(?:\s*(?:%|percent))?$",
    re.I,
)
_MUTE = re.compile(r"^(?:mute)(?:\s+(?:the\s+)?(?:volume|audio|sound))?$", re.I)
_UNMUTE = re.compile(r"^(?:unmute)(?:\s+(?:the\s+)?(?:volume|audio|sound))?$", re.I)
_MEDIA_PLAY_PAUSE = re.compile(
    r"^(?:play|pause|resume|play[\s/]+pause|(?:play|pause|resume)\s+(?:the\s+)?(?:music|track|song))$", re.I
)
_MEDIA_NEXT = re.compile(r"^(?:next|skip)\s+(?:the\s+)?(?:track|song)$", re.I)
_MEDIA_PREV = re.compile(r"^(?:previous|prev|last)\s+(?:the\s+)?(?:track|song)$", re.I)


def parse_system_control(text: str) -> tuple[str, int | None] | None:
    """Parse allowlisted volume/media controls. Never matches arbitrary scripts."""
    if not isinstance(text, str):
        return None
    s = " ".join(text.strip().rstrip(".!").split())
    if not s or len(s) > 48:
        return None
    if _VOL_UP.fullmatch(s):
        return ("volume_up", None)
    if _VOL_DOWN.fullmatch(s):
        return ("volume_down", None)
    if m := _VOL_SET.fullmatch(s):
        val = int(m.group(1))
        if not 0 <= val <= 100:
            return None
        return ("volume_set", val)
    if _MUTE.fullmatch(s):
        return ("mute", None)
    if _UNMUTE.fullmatch(s):
        return ("unmute", None)
    if _MEDIA_PLAY_PAUSE.fullmatch(s):
        return ("media_play_pause", None)
    if _MEDIA_NEXT.fullmatch(s):
        return ("media_next", None)
    if _MEDIA_PREV.fullmatch(s):
        return ("media_prev", None)
    return None


def _media_script(verb: str) -> str:
    return (
        'if application "Spotify" is running then\n'
        f'  tell application "Spotify" to {verb}\n'
        '  return "spotify"\n'
        'else if application "Music" is running then\n'
        f'  tell application "Music" to {verb}\n'
        '  return "music"\n'
        "else\n"
        '  return "none"\n'
        "end if"
    )


_CONSTANT_SCRIPTS: dict[str, str] = {
    "volume_up": (
        "set v to output volume of (get volume settings)\n"
        "set nv to v + 10\n"
        "if nv > 100 then set nv to 100\n"
        "set volume output volume nv without output muted"
    ),
    "volume_down": (
        "set v to output volume of (get volume settings)\n"
        "set nv to v - 10\n"
        "if nv < 0 then set nv to 0\n"
        "set volume output volume nv"
    ),
    "mute": "set volume with output muted",
    "unmute": "set volume without output muted",
    "media_play_pause": _media_script("playpause"),
    "media_next": _media_script("next track"),
    "media_prev": _media_script("previous track"),
}


def run_system_control(action: str, value: int | None = None) -> tuple[bool, str | None]:
    """Execute one allowlisted macOS volume/media action via argv array (`shell=False`)."""
    if action == "volume_set":
        if type(value) is not int or not 0 <= value <= 100:
            return False, "volume_out_of_range"
        script = f"set volume output volume {value}"
    elif action in _CONSTANT_SCRIPTS:
        script = _CONSTANT_SCRIPTS[action]
    else:
        return False, "unsupported_system_control"
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            shell=False,
            check=False,
            timeout=4,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return False, "system_timeout"
    except OSError:
        return False, "system_failed"
    if proc.returncode != 0:
        return False, "system_failed"
    if action.startswith("media_") and proc.stdout.strip() == "none":
        return False, "no_media_app"
    return True, None


# ----------------------------------------------------------- fast AX click
_AX_CLICK_RX = re.compile(
    r"^(?:click|tap|press|focus)\s+(?:on\s+)?(?:the\s+)?(.+)$",
    re.I,
)
_AX_BAD_CHARS = re.compile(r"[`$;|<>]|\$\(|&&")
_AX_PRONOUNS = frozenset({"it", "this", "that", "here", "there"})
_AX_SENSITIVE_RX = re.compile(
    r"\b(?:password|passcode|pin|secret|token|delete|erase|remove|trash|empty\s+trash|"
    r"pay|buy|purchase|checkout|transfer|send\s+money|place\s+order|sign\s+out|log\s+out|"
    r"shut\s*down|restart|quit\s+app)\b",
    re.I,
)
_AX_KEY_NAMES = frozenset(
    {
        "enter",
        "return",
        "tab",
        "escape",
        "esc",
        "space",
        "delete",
        "backspace",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
    }
)


def parse_ax_click(text: str) -> str | None:
    """Extract an unambiguous UI label from `click/tap/press/focus <label>`."""
    from .live.resolve import ORDINALS, words

    if not isinstance(text, str):
        return None
    s = " ".join(text.strip().rstrip(".!").split())
    if not s or len(s) > 72 or _AX_BAD_CHARS.search(s):
        return None
    m = _AX_CLICK_RX.fullmatch(s)
    if not m:
        return None
    verb = s.split()[0].lower()
    raw_label = m.group(1).strip().strip("\"'")
    if not raw_label or len(raw_label) > 60:
        return None
    low = raw_label.lower()
    if low in _AX_PRONOUNS:
        return None
    if re.search(r"\b(?:and|then)\b", low):
        return None
    toks = words(low)
    if not toks or any(t in ORDINALS for t in toks):
        return None
    # Key combos (`press enter`, `press cmd+t`, `press space key`) are never AX clicks.
    if verb == "press":
        chord = re.sub(r"\s+(?:key|keys)$", "", low).replace("+", " ").split()
        if chord and (chord[0] in _AX_KEY_NAMES or parse_combo("+".join(chord)) is not None):
            return None
    return raw_label


def is_sensitive_ax(candidate: dict[str, Any]) -> bool:
    """True when an AX element looks sensitive/destructive (keep gated on planner)."""
    role = str(candidate.get("role") or "").lower()
    if "secure" in role or "password" in role:
        return True
    if candidate.get("secure") is True or candidate.get("password") is True:
        return True
    blob = " ".join(
        str(candidate.get(k) or "") for k in ("label", "title", "placeholder", "description", "id", "value")
    )
    return bool(_AX_SENSITIVE_RX.search(blob))


def select_unique_ax(
    label: str,
    candidates: list[dict[str, Any]],
    *,
    min_score: float = 0.7,
    min_gap: float = 0.15,
) -> tuple[int, int, str] | None:
    """Return `(cx, cy, label)` only for a unique, high-confidence, non-sensitive AX hit."""
    from .live.resolve import ORDINALS, ROLE_WORDS, STOP, score_candidate, words

    if not label or not candidates:
        return None
    toks = words(label)
    roles: set[str] | None = None
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t]
    content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
    if not content:
        return None
    scored: list[tuple[float, dict[str, Any]]] = []
    for c in candidates:
        if not isinstance(c, dict):
            continue
        if c.get("w", 0) <= 0 or c.get("h", 0) <= 0:
            continue
        sc = score_candidate(content, roles, c)
        if sc > 0:
            scored.append((sc, c))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_c = scored[0]
    if best_score < min_score:
        return None
    if len(scored) > 1 and (best_score - scored[1][0]) < min_gap:
        return None
    if is_sensitive_ax(best_c):
        return None
    cx = int(best_c["x"] + best_c["w"] / 2)
    cy = int(best_c["y"] + best_c["h"] / 2)
    desc = str(best_c.get("label") or best_c.get("title") or best_c.get("placeholder") or label)[:60]
    return cx, cy, desc


# ------------------------------------------------------ voice confirmation
_CONFIRM_YES = frozenset({"yes", "yeah", "yep", "allow", "go ahead", "confirm", "do it", "approve", "sure"})
_CONFIRM_NO = frozenset({"no", "nope", "cancel", "stop", "deny", "don't", "dont", "abort", "decline"})


def parse_voice_confirm(text: str) -> bool | None:
    """Answer an active `confirm.request` only on an exact yes/no utterance."""
    if not isinstance(text, str):
        return None
    s = " ".join(text.strip().lower().rstrip(".!?").split())
    if s in _CONFIRM_YES:
        return True
    if s in _CONFIRM_NO:
        return False
    return None
