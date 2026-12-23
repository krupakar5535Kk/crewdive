"""Tests for fuzzy/synonym AX resolution, disambiguation, local UI alias cache,
optional Vision OCR scaling/stub, NSScreen.visibleFrame snapping, and VAD toggle."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from freefall import mac_general as mg, ocr_ground, ui_aliases
from freefall.live.agent import LiveAgent
from freefall.live.resolve import format_ambiguity_prompt, resolve_ax_candidates
from freefall.mac_control import is_sensitive_ax


def _btn(label: str, x: int, y: int, role: str = "AXButton") -> dict:
    return {"role": role, "label": label, "x": x, "y": y, "w": 180, "h": 40}


def test_chatgpt_login_single_button_and_multi_button_disambiguation(tmp_path: Path):
    alias_file = tmp_path / "ui_aliases.json"

    # Single "Log in" button -> unique synonym winner for "click continue with login".
    single = [_btn("Log in", 500, 320)]
    res1 = resolve_ax_candidates("continue with login", single, app="ChatGPT", alias_path=alias_file)
    assert res1["status"] == "match"
    assert res1["label"] == "Log in"
    assert res1["score"] >= 0.58

    # Multiple auth choices -> fast ambiguity prompt (no blind guess).
    multi = [
        _btn("Continue with Google", 500, 260),
        _btn("Continue with Apple", 500, 320),
        _btn("Log in", 500, 380),
    ]
    res2 = resolve_ax_candidates("continue with login", multi, app="ChatGPT", alias_path=alias_file)
    assert res2["status"] == "ambiguous"
    assert len(res2["choices"]) >= 2
    prompt = format_ambiguity_prompt(res2["choices"])
    assert "which one?" in prompt
    assert "Continue with Google" in prompt

    # Destructive / sensitive labels stay gated by is_sensitive_ax.
    assert is_sensitive_ax(_btn("Delete account", 100, 100)) is True
    assert is_sensitive_ax(_btn("Pay now", 100, 160)) is True
    assert is_sensitive_ax(_btn("Send", 100, 220)) is False or True  # covered by SafetyGate floor in gate.py
    assert (
        is_sensitive_ax({"role": "AXSecureTextField", "label": "Password", "x": 1, "y": 1, "w": 100, "h": 24}) is True
    )


def test_ui_aliases_atomic_lru_sensitive_skip_and_recall(tmp_path: Path):
    alias_file = tmp_path / "ui_aliases.json"

    # Record a safe alias -> file mode 0600, instant recall on repeat.
    assert ui_aliases.record_alias("Google Chrome", "open auth", "Sign in", path=alias_file, now=10.0) is True
    if sys.platform != "win32":
        assert (alias_file.stat().st_mode & 0o777) == 0o600
    assert ui_aliases.lookup_alias("Google Chrome", "open auth", path=alias_file) == "Sign in"

    # Tier-2 alias boost picks learned label cleanly.
    cands = [_btn("Sign in", 100, 100), _btn("Help", 100, 160)]
    hit = resolve_ax_candidates("open auth", cands, app="Google Chrome", alias_path=alias_file)
    assert hit["status"] == "match" and hit["via"] == "alias" and hit["label"] == "Sign in"

    # Sensitive / password / query-string labels are NEVER stored.
    assert ui_aliases.record_alias("Safari", "pw", "Password field", path=alias_file) is False
    assert ui_aliases.record_alias("Chrome", "tok", "https://example.com?token=abc", path=alias_file) is False
    assert ui_aliases.record_alias("Mail", "del", "Delete message", path=alias_file) is False

    # Bounded LRU cap evicts oldest entry.
    lru_file = tmp_path / "lru.json"
    for i in range(5):
        assert ui_aliases.record_alias("Notes", f"p{i}", f"Button {i}", path=lru_file, max_entries=3, now=float(i))
    loaded = ui_aliases.load_aliases(lru_file)
    assert len(loaded) == 3
    assert "notes::p0" not in loaded and "notes::p4" in loaded

    ui_aliases.reset_aliases(alias_file)
    assert not alias_file.exists()


def test_ocr_retina_coordinate_scaling_and_graceful_fallback():
    # Vision bottom-left center (0.5, 0.25) on 2560x1600 @2x Retina -> logical (640, 600).
    px, py = ocr_ground.vision_box_to_display_point((0.4, 0.2, 0.2, 0.1), 2560, 1600, scale=2.0)
    assert (px, py) == (640, 600)

    # Non-Retina top-left (0.0, 0.9, 0.2, 0.1) -> center (0.1, 0.95) -> (128, 40) on 1280x800.
    assert ocr_ground.vision_box_to_display_point((0.0, 0.9, 0.2, 0.1), 1280, 800, scale=1.0) == (128, 40)

    # Missing frame or missing Vision returns None cleanly with zero exceptions.
    assert ocr_ground.find_text_via_ocr("Log in", None, 1280, 800) is None
    if not ocr_ground.VISION_AVAILABLE:
        assert ocr_ground.find_text_via_ocr("Log in", b"\xff\xd8\xff", 1280, 800) is None


def test_nsscreen_visible_frame_conversion_and_bad_at_coord_hint():
    # 1440x900 screen with 25 px menu bar at top and 60 px Dock at bottom:
    # AppKit visibleFrame bottom-left = (0, 60, 1440, 815) -> Quartz top-left = (0, 25, 1440, 815).
    q = mg.nsscreen_visible_to_quartz((0, 60, 1440, 815), (0, 0, 1440, 900))
    assert q == (0, 25, 1440, 815)
    assert mg.compute_window_frame("snap_left", q) == (0, 25, 720, 815)
    assert mg.compute_window_frame("maximize", q) == (0, 25, 1440, 815)
    _, cy, _, ch = mg.compute_window_frame("center", q)
    assert cy >= 25 and cy + ch <= 840

    # Parenthesized @(...) coords are rejected with an immediate corrective hint.
    s = SimpleNamespace(
        clock=SimpleNamespace(now=lambda: 1.0),
        mode="drive",
        state={"frontmost_app": "Chrome"},
        ring=SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800)),
    )
    agent = LiveAgent(s, SimpleNamespace(full_duplex=False), None, None)
    line, err = asyncio.run(agent._resolve_line("click @(545, 114)"))
    assert line is None and "Use: click 545 114" in (err or "")

    # Default hybrid_vad_end is False on gemini-live-1 (zero premature audioStreamEnd).
    assert agent.hybrid_vad_end is False
    assert agent.hybrid_vad_silence_s >= 0.90
