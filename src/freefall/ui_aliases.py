"""Local self-learning UI alias cache (`~/.freefall/ui_aliases.json`).

Stores normalized `(app, spoken_phrase) -> resolved_ax_label` entries strictly
on-disk (`chmod 600`, atomic write, bounded LRU). Never stores typed text,
URLs with query strings, password labels, sensitive/destructive targets, or
low-precision partial matches. Supports immediate user negative correction
(`"not that"`, `"wrong one"`, `"no, open the app"`) with eviction.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_ALIASES_PATH = Path.home() / ".freefall" / "ui_aliases.json"
MAX_ALIASES = 200
MIN_ALIAS_PRECISION = 0.55
CORRECTION_WINDOW_S = 15.0

_SENSITIVE_ALIAS_RX = re.compile(
    r"\b(?:password|passcode|pin|secret|token|otp|one[- ]time|cvv|card|ssn|keychain|"
    r"delete|erase|remove|trash|pay|buy|purchase|checkout|transfer|send|sign\s+out|log\s+out)\b",
    re.I,
)
_CTRL_RX = re.compile(r"[\x00-\x1f\x7f]")
_NEG_OPEN_APP_RX = re.compile(
    r"^(?:no[,:\s]+)?(?:not\s+that[,:\s]+)?(?:open|launch)\s+(?:the\s+)?app(?:\s+instead)?$",
    re.I,
)
_NEG_WRONG_RX = re.compile(r"^(?:no[,:\s]+)?(?:not\s+that|wrong\s+one|wrong\s+button|nope[,:\s]+wrong)$", re.I)

_cache: dict[Path, tuple[tuple[int, int], dict[str, dict[str, Any]]]] = {}
_last_ui_resolution: dict[str, Any] | None = None
_evicted_blocklist: set[str] = set()


def _norm_key_part(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_CTRL_RX.sub("", value).strip().lower().split())[:80]


def _is_safe_label(label: str | None) -> bool:
    if not isinstance(label, str):
        return False
    cleaned = _CTRL_RX.sub("", label).strip()
    if not cleaned or len(cleaned) > 80:
        return False
    low = cleaned.lower()
    if "?" in cleaned or "http://" in low or "https://" in low or "javascript:" in low or "file://" in low:
        return False
    if _SENSITIVE_ALIAS_RX.search(cleaned):
        return False
    return True


def _make_key(app: str | None, phrase: str | None) -> str | None:
    a = _norm_key_part(app) or "*"
    p = _norm_key_part(phrase)
    if not p or _SENSITIVE_ALIAS_RX.search(p) or "?" in p:
        return None
    return f"{a}::{p}"


def note_last_ui_resolution(
    app: str | None,
    phrase: str | None,
    label: str | None,
    source: str,
    *,
    ts: float | None = None,
) -> None:
    global _last_ui_resolution
    _last_ui_resolution = {
        "app": app or "",
        "phrase": phrase or "",
        "label": label or "",
        "source": source,
        "ts": time.time() if ts is None else float(ts),
    }


def get_last_ui_resolution() -> dict[str, Any] | None:
    return dict(_last_ui_resolution) if _last_ui_resolution is not None else None


def clear_turn_blocklist() -> None:
    _evicted_blocklist.clear()


def parse_negative_correction(text: str | None) -> str | None:
    """Return `'open_app'` or `'wrong_ui'` for explicit negative feedback phrases."""
    if not isinstance(text, str):
        return None
    s = " ".join(text.strip().rstrip(".!?").split())
    if not s or len(s) > 48:
        return None
    if _NEG_OPEN_APP_RX.fullmatch(s):
        return "open_app"
    if _NEG_WRONG_RX.fullmatch(s):
        return "wrong_ui"
    return None


def load_aliases(path: Path | None = None) -> dict[str, dict[str, Any]]:
    p = path if path is not None else DEFAULT_ALIASES_PATH
    try:
        st = p.stat()
    except OSError:
        _cache.pop(p, None)
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    if p in _cache and _cache[p][0] == sig:
        return dict(_cache[p][1])
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or "::" not in k or not isinstance(v, dict):
            continue
        lbl = v.get("label")
        if not _is_safe_label(lbl):
            continue
        clean[k] = {
            "label": str(lbl).strip(),
            "ts": float(v.get("ts") or 0.0),
            "hits": max(1, int(v.get("hits") or 1)),
        }
    _cache[p] = (sig, clean)
    return dict(clean)


def lookup_alias(app: str | None, phrase: str | None, *, path: Path | None = None) -> str | None:
    key = _make_key(app, phrase)
    if not key or key in _evicted_blocklist:
        return None
    table = load_aliases(path=path)
    hit = table.get(key)
    return hit["label"] if hit else None


def _atomic_write(path: Path, data: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ui_aliases.", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    st = path.stat()
    _cache[path] = ((st.st_mtime_ns, st.st_size), dict(data))


def record_alias(
    app: str | None,
    phrase: str | None,
    label: str | None,
    *,
    path: Path | None = None,
    max_entries: int = MAX_ALIASES,
    now: float | None = None,
    precision_ratio: float | None = None,
    verified: bool = True,
) -> bool:
    """Persist a safe `(app, spoken_phrase) -> resolved_ax_label` mapping with LRU cap.

    Anti-poisoning guards refuse unverified clicks, low-precision partial matches
    (`< 0.55`), and keys evicted by negative feedback in the current turn.
    """
    if not verified:
        return False
    if precision_ratio is not None and precision_ratio < MIN_ALIAS_PRECISION:
        return False
    key = _make_key(app, phrase)
    if not key or key in _evicted_blocklist or not _is_safe_label(label):
        return False
    p = path if path is not None else DEFAULT_ALIASES_PATH
    table = load_aliases(path=p)
    prev = table.get(key)
    ts = time.time() if now is None else float(now)
    table[key] = {
        "label": str(label).strip(),
        "ts": ts,
        "hits": (prev["hits"] + 1) if prev else 1,
    }
    cap = max(1, int(max_entries))
    if len(table) > cap:
        ranked = sorted(table.items(), key=lambda item: (item[1].get("ts", 0.0), item[1].get("hits", 1)))
        for old_key, _ in ranked[: len(table) - cap]:
            table.pop(old_key, None)
    try:
        _atomic_write(p, table)
    except OSError:
        return False
    note_last_ui_resolution(app, phrase, str(label).strip(), "alias", ts=ts)
    return True


def evict_last_alias(
    *,
    path: Path | None = None,
    max_age_s: float = CORRECTION_WINDOW_S,
    now: float | None = None,
) -> tuple[bool, str | None, str | None]:
    """Evict the most recent UI alias if still inside `max_age_s`."""
    last = _last_ui_resolution
    if not last:
        return False, None, None
    ts = time.time() if now is None else float(now)
    if ts - float(last.get("ts") or 0.0) > max_age_s:
        return False, None, None
    app = str(last.get("app") or "")
    phrase = str(last.get("phrase") or "")
    key = _make_key(app, phrase)
    if not key:
        return False, app or None, phrase or None
    _evicted_blocklist.add(key)
    p = path if path is not None else DEFAULT_ALIASES_PATH
    table = load_aliases(path=p)
    removed = table.pop(key, None) is not None
    if removed:
        try:
            _atomic_write(p, table)
        except OSError:
            return False, app or None, phrase or None
    return removed, app or None, phrase or None


def reset_aliases(path: Path | None = None) -> None:
    global _last_ui_resolution
    p = path if path is not None else DEFAULT_ALIASES_PATH
    _cache.pop(p, None)
    _evicted_blocklist.clear()
    _last_ui_resolution = None
    try:
        p.unlink()
    except OSError:
        pass
