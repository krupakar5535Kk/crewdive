"""Canonical installed-macOS app index and STT normalizer.

Scans top-level `.app` bundles only (never nested helpers inside `Contents/`,
`.Trash`, hidden entries, or `*.bak*` backups), normalizes punctuation/hyphens/
whitespace (`"anti-gravity"`, `"anti gravity"` -> `"antigravity"` -> `Antigravity`),
and resolves duplicate-bundle collisions deterministically.

Zero network calls, zero `shell=True`.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

APP_DIRS: tuple[Path, ...] = (
    Path("/Applications"),
    Path("/System/Applications"),
    Path("/System/Applications/Utilities"),
    Path.home() / "Applications",
)

# Spoken aliases mapped strictly to canonical installed app names.
CANONICAL_ALIASES: dict[str, str] = {
    "chrome": "Google Chrome",
    "googlechrome": "Google Chrome",
    "chromecanary": "Google Chrome Canary",
    "edge": "Microsoft Edge",
    "brave": "Brave Browser",
    "vscode": "Visual Studio Code",
    "code": "Visual Studio Code",
    "iterm": "iTerm",
    "iterm2": "iTerm",
    "sublime": "Sublime Text",
    "settings": "System Settings",
    "systempreferences": "System Settings",
}

_COPY_SUFFIX_RX = re.compile(r"(?:\s+\d+|\s+copy(?:\s+\d+)?)$", re.I)
_PRERELEASE_SUFFIX_RX = re.compile(r"(?:\s*[-–]\s*)?(?:insiders|beta|canary|nightly|preview)$", re.I)
_EXPLICIT_VARIANT_RX = re.compile(r"\b(?:2|3|copy|insiders|beta|canary|nightly|preview)\b", re.I)
_BAD_KEY_CHARS_RX = re.compile(r"[^a-z0-9]+")
_CACHE_TTL_S = 30.0

_index_cache: tuple[float, tuple[int, ...], dict[str, str], dict[str, str], list[str]] | None = None
_warned_tiebreaks: set[str] = set()


def normalize_app_key(text: str | None) -> str:
    """Normalize spoken or bundle app name (`"Anti-Gravity"` -> `"antigravity"`)."""
    if not isinstance(text, str):
        return ""
    cleaned = text.strip().removesuffix(".app").removesuffix(".APP").strip().lower()
    if not cleaned:
        return ""
    return _BAD_KEY_CHARS_RX.sub("", cleaned)


def _dir_mtimes(dirs: tuple[Path, ...]) -> tuple[int, ...]:
    out: list[int] = []
    for d in dirs:
        try:
            out.append(d.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def _bundle_rank(stem: str, dir_priority: int) -> tuple[int, int, int, int, str]:
    """Lower tuple wins: clean canonical bundle > copy/prerelease > higher-priority dir."""
    has_copy = 1 if _COPY_SUFFIX_RX.search(stem) else 0
    has_pre = 1 if _PRERELEASE_SUFFIX_RX.search(stem) else 0
    return (has_copy, has_pre, dir_priority, len(stem), stem.lower())


def _base_canonical_key(stem: str) -> str:
    base = _COPY_SUFFIX_RX.sub("", stem).strip()
    base = _PRERELEASE_SUFFIX_RX.sub("", base).strip()
    return normalize_app_key(base)


def _scan(dirs: tuple[Path, ...]) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Return `(exact_norm_map, base_canonical_map, tiebreak_notes)`."""
    exact_best: dict[str, tuple[tuple[int, int, int, int, str], str]] = {}
    base_best: dict[str, tuple[tuple[int, int, int, int, str], str]] = {}
    collisions: dict[str, list[str]] = {}
    tiebreak_notes: list[str] = []

    for priority, root in enumerate(dirs):
        if ".Trash" in root.parts:
            continue
        try:
            entries = os.scandir(root)
        except OSError:
            continue
        with entries:
            for entry in entries:
                name = entry.name
                if name.startswith("."):
                    continue
                low_name = name.lower()
                if ".bak" in low_name or low_name.endswith("~"):
                    continue
                if not low_name.endswith(".app"):
                    continue
                stem = name[:-4].strip()
                if not stem:
                    continue
                # Never descend into Contents/ or nested helper bundles.
                rank = _bundle_rank(stem, priority)
                ekey = normalize_app_key(stem)
                if ekey:
                    prev = exact_best.get(ekey)
                    if prev is None:
                        exact_best[ekey] = (rank, stem)
                    else:
                        if prev[0][:3] == rank[:3] and prev[1] != stem:
                            msg = f"duplicate bundle tie: {prev[1]!r} vs {stem!r}"
                            if msg not in _warned_tiebreaks:
                                _warned_tiebreaks.add(msg)
                                print(f"app_index: {msg}", file=sys.stderr, flush=True)
                        if rank < prev[0]:
                            exact_best[ekey] = (rank, stem)

                bkey = _base_canonical_key(stem)
                if bkey:
                    collisions.setdefault(bkey, [])
                    if stem not in collisions[bkey]:
                        collisions[bkey].append(stem)
                    prev_b = base_best.get(bkey)
                    if prev_b is None or rank < prev_b[0]:
                        base_best[bkey] = (rank, stem)

    exact_map = {k: v[1] for k, v in exact_best.items()}
    base_map = {k: v[1] for k, v in base_best.items()}
    for bkey, names in sorted(collisions.items()):
        if len(names) > 1:
            winner = base_map[bkey]
            tiebreak_notes.append(f"{winner} (over {', '.join(n for n in sorted(names) if n != winner)})")

    for alias_key, target_name in CANONICAL_ALIASES.items():
        tkey = normalize_app_key(target_name)
        if tkey in exact_map:
            exact_map.setdefault(alias_key, exact_map[tkey])
            base_map.setdefault(alias_key, exact_map[tkey])
    return exact_map, base_map, tiebreak_notes


def discover_canonical_apps(
    dirs: tuple[Path, ...] | None = None,
    *,
    ttl_s: float = _CACHE_TTL_S,
    now: float | None = None,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    global _index_cache
    scan_dirs = dirs if dirs is not None else APP_DIRS
    use_cache = dirs is None
    ts = time.monotonic() if now is None else now
    mtimes = _dir_mtimes(scan_dirs)
    if use_cache and _index_cache is not None:
        cached_at, cached_mtimes, exact_m, base_m, notes = _index_cache
        if mtimes == cached_mtimes and 0 <= ts - cached_at <= ttl_s:
            return dict(exact_m), dict(base_m), list(notes)
    exact_m, base_m, notes = _scan(scan_dirs)
    if use_cache:
        _index_cache = (ts, mtimes, dict(exact_m), dict(base_m), list(notes))
    return exact_m, base_m, notes


def resolve_app(
    name: str | None,
    *,
    dirs: tuple[Path, ...] | None = None,
    index: tuple[dict[str, str], dict[str, str], list[str]] | None = None,
) -> str | None:
    """Resolve a spoken/hyphenated app name strictly to an installed canonical `.app`."""
    if not isinstance(name, str):
        return None
    raw = name.strip().removesuffix(".app").removesuffix(".APP").strip()
    key = normalize_app_key(raw)
    if not key:
        return None
    exact_m, base_m, _ = index if index is not None else discover_canonical_apps(dirs=dirs)
    # If the user explicitly asked for "2", "copy", "insiders", etc., match exact variant first.
    if _EXPLICIT_VARIANT_RX.search(raw):
        return exact_m.get(key) or base_m.get(key)
    return base_m.get(key) or exact_m.get(key)


def duplicate_tiebreaks(dirs: tuple[Path, ...] | None = None) -> list[str]:
    _, _, notes = discover_canonical_apps(dirs=dirs)
    return notes
