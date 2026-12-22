"""Local self-learning UI alias cache (`~/.freefall/ui_aliases.json`).

Stores normalized `(app, spoken_phrase) -> resolved_ax_label` entries strictly
on-disk (`chmod 600`, atomic write, bounded LRU). Never stores typed text,
URLs with query strings, password labels, or sensitive/destructive targets.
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
_SENSITIVE_ALIAS_RX = re.compile(
    r"\b(?:password|passcode|pin|secret|token|otp|one[- ]time|cvv|card|ssn|keychain|"
    r"delete|erase|remove|trash|pay|buy|purchase|checkout|transfer|send|sign\s+out|log\s+out)\b",
    re.I,
)
_CTRL_RX = re.compile(r"[\x00-\x1f\x7f]")

_cache: dict[Path, tuple[tuple[int, int], dict[str, dict[str, Any]]]] = {}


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
    if not key:
        return None
    table = load_aliases(path=path)
    hit = table.get(key)
    if hit:
        return hit["label"]
    return None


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
) -> bool:
    """Persist a safe `(app, spoken_phrase) -> resolved_ax_label` mapping with LRU cap."""
    key = _make_key(app, phrase)
    if not key or not _is_safe_label(label):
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
    return True


def reset_aliases(path: Path | None = None) -> None:
    p = path if path is not None else DEFAULT_ALIASES_PATH
    _cache.pop(p, None)
    try:
        p.unlink()
    except OSError:
        pass
