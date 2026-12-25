"""Read-only diagnostics entrypoint: `python -m freefall.diag`.

No network calls, no API keys, no personal URLs, handles, or OCR text printed.
"""

from __future__ import annotations

import io
import os
import sys
import time
import tomllib

from PIL import Image, ImageDraw

from . import app_index, episodes, mac_general, ocr_ground, ui_aliases, user_shortcuts


def _shortcuts_health() -> dict[str, object]:
    p = user_shortcuts.DEFAULT_SHORTCUTS_PATH
    try:
        exists = p.exists()
    except OSError as exc:
        return {"present": False, "error": type(exc).__name__}
    if not exists:
        return {"present": False, "entries": 0, "valid_phrases": 0}
    try:
        data = tomllib.loads(p.read_bytes().decode("utf-8"))
        raw_count = len(data.get("shortcut") or []) if isinstance(data.get("shortcut"), list) else 0
        loaded = user_shortcuts.load_shortcuts(p)
        mode = oct(p.stat().st_mode & 0o777)
        return {"present": True, "mode": mode, "entries": raw_count, "valid_phrases": len(loaded)}
    except Exception as exc:
        return {"present": True, "error": type(exc).__name__}


def _ocr_health() -> dict[str, object]:
    if not ocr_ground.VISION_AVAILABLE:
        return {"available": False, "warm_ms": None}
    img = Image.new("RGB", (256, 64), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((20, 20), "OK", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    raw = buf.getvalue()
    # Warm once then measure warm pass.
    _ = ocr_ground._ocr_lines(raw, timeout_s=2.0, level="fast")
    t0 = time.perf_counter()
    _ = ocr_ground._ocr_lines(raw, timeout_s=2.0, level="fast")
    warm_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {"available": True, "warm_ms": warm_ms}


def run_diag() -> int:
    exact_m, _base_m, ties = app_index.discover_canonical_apps()
    sc = _shortcuts_health()
    aliases = ui_aliases.load_aliases()
    alias_path = ui_aliases.DEFAULT_ALIASES_PATH
    try:
        alias_mode = oct(alias_path.stat().st_mode & 0o777) if alias_path.exists() else "absent"
    except OSError as exc:
        alias_mode = f"unreadable:{type(exc).__name__}"
    ocr = _ocr_health()
    breaker = mac_general.system_events_breaker_state()
    ep = episodes.summarize_episodes()

    print(f"apps_indexed={len(exact_m)} duplicate_tiebreaks={len(ties)}")
    for note in ties[:8]:
        print(f"  tiebreak: {note}")
    print(
        f"shortcuts_toml present={sc.get('present')} entries={sc.get('entries', 0)} "
        f"valid_phrases={sc.get('valid_phrases', 0)} mode={sc.get('mode', 'absent')}"
    )
    print(f"ui_aliases count={len(aliases)} mode={alias_mode}")
    print(f"vision_ocr available={ocr['available']} warm_ms={ocr['warm_ms']}")
    print(
        f"system_events_breaker open={breaker['open']} "
        f"consecutive_failures={breaker['consecutive_failures']} "
        f"cooldown_remaining_s={breaker['cooldown_remaining_s']}"
    )
    print(
        f"episodes_total={ep['episodes_total']} ok_rate={ep['ok_rate']} "
        f"p50_ms={ep['p50_ms']} p95_ms={ep['p95_ms']} tier1_share={ep['tier1_share']}"
    )
    return 0


def main() -> None:
    os.environ.setdefault("FREEFALL_DIAG", "1")
    sys.exit(run_diag())


if __name__ == "__main__":
    main()
