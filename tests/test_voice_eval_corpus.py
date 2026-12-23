"""Deterministic CPU-only Golden Voice Routing Eval Corpus + Addendum Tests.

Zero GPU, zero network calls, zero real mouse/keyboard input. Prints a compact
Eval Scorecard verifying strict installed-app-vs-UI precedence, sidebar-trap
avoidance, precision guards, Tier-1 claim locks, stale-turn cancellation,
canonical `.app` tie-breaking, window-cropped OCR retry limits, System Events
circuit breaking, negative-feedback alias eviction, and redacted diagnostics.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from freefall import app_index, diag, instant, mac_general, ocr_ground, ui_aliases
from freefall.live.agent import LIVE_PROMPT, LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.resolve import resolve_ax_candidates
from freefall.mac_control import is_sensitive_ax, resolve_installed_app


def _make_fake_apps(tmp_path: Path) -> tuple[tuple[Path, ...], dict[str, str]]:
    apps = tmp_path / "Applications"
    sys_apps = tmp_path / "SystemApps"
    apps.mkdir()
    sys_apps.mkdir()
    for name in (
        "Antigravity.app",
        "Google Chrome.app",
        "Visual Studio Code.app",
        "Claude.app",
        "ChatGPT.app",
    ):
        (apps / name).mkdir()
    for name in ("Notes.app", "Terminal.app"):
        (sys_apps / name).mkdir()
    dirs = (apps, sys_apps)
    exact_m, base_m, _ = app_index.discover_canonical_apps(dirs=dirs)
    merged = dict(base_m)
    merged.update(exact_m)
    return dirs, merged


def _ax(label: str, role: str = "AXStaticText", x: int = 20, y: int = 120, w: int = 220, h: int = 28) -> dict:
    return {"role": role, "label": label, "x": x, "y": y, "w": w, "h": h}


def test_golden_voice_eval_corpus_scorecard(tmp_path: Path, monkeypatch):
    dirs, merged = _make_fake_apps(tmp_path)
    monkeypatch.setattr(instant, "discover_mac_apps", lambda: merged)
    monkeypatch.setattr(
        instant,
        "resolve_installed_app",
        lambda n, a=None: resolve_installed_app(n, a) if a is not None else app_index.resolve_app(n, dirs=dirs),
    )

    sidebar_traps = [
        _ax("Antigravity student plan details"),
        _ax("Notes from Friday meeting"),
        _ax("Claude API pricing overview"),
        _ax("Chrome extension settings"),
        _ax("ChatGPT login help guide"),
        _ax("Terminal setup guide docs"),
        _ax("VS Code keyboard shortcuts"),
        _ax("Google Chrome release notes"),
    ]

    # (utterance, mode_or_app, expected_kind, expected_value, is_sidebar_trap)
    cases: list[tuple[str, str | None, str, object, bool]] = [
        # Gemini sidebar trap variants -> ALWAYS tier1_app Antigravity
        ("open anti-gravity", "Gemini", "open", "Antigravity", True),
        ("open anti gravity", "Gemini", "open", "Antigravity", True),
        ("open Anti-Gravity", "Gemini", "open", "Antigravity", True),
        ("please open anti gravity", "Gemini", "open", "Antigravity", True),
        ("please open anti gravity now", "Gemini", "open", "Antigravity", True),
        ("open antigravity", "Gemini", "open", "Antigravity", True),
        ("launch anti-gravity", "Gemini", "open", "Antigravity", True),
        ("focus anti gravity", "Gemini", "open", "Antigravity", True),
        # Explicit UI qualifiers -> NEVER hijack to app launch
        ("open the anti-gravity student plan chat", "Gemini", "ui_or_none", None, True),
        ("open the notes settings page", "Chrome", "ui_or_none", None, True),
        ("open the claude billing tab", "Chrome", "ui_or_none", None, True),
        ("click antigravity student plan details", "Gemini", "ui_or_none", None, False),
        # Sibling app-vs-sidebar traps
        ("open notes", "Chrome", "open", "Notes", True),
        ("open claude", "Chrome", "open", "Claude", True),
        ("open chrome", "Notes", "open", "Google Chrome", True),
        ("open chat gpt", "Chrome", "open", "ChatGPT", True),
        ("open chat-gpt", "Chrome", "open", "ChatGPT", True),
        ("open terminal", "Chrome", "open", "Terminal", True),
        ("open vs code", "Chrome", "open", "Visual Studio Code", True),
        ("open google-chrome", "Notes", "open", "Google Chrome", True),
        ("switch to vs code", "Chrome", "open", "Visual Studio Code", True),
        ("bring up google-chrome", "Notes", "open", "Google Chrome", True),
        ("open notes now", "Chrome", "open", "Notes", True),
        ("please open chrome", "Notes", "open", "Google Chrome", True),
        # Browser & site chains
        (
            "open chrome and search youtube and open it",
            "Notes",
            "open_targets",
            ("Google Chrome", "https://www.youtube.com"),
            False,
        ),
        (
            "in chrome open youtube and search best music",
            "Notes",
            "open_targets",
            ("Google Chrome", "https://www.youtube.com/results?search_query=best+music"),
            False,
        ),
        (
            "open chatgpt and search top five laptops",
            "Notes",
            "open_targets",
            ("https://chatgpt.com/?q=top+five+laptops",),
            False,
        ),
        ("go to example.com", "Notes", "open", "https://example.com", False),
        # System / shortcuts / dictation
        ("set volume to 40", "Notes", "system", "volume_set", False),
        ("mute", "Notes", "system", "mute", False),
        ("pause", "Notes", "system", "media_play_pause", False),
        ("select all", "Notes", "press", ("cmd", "a"), False),
        ("copy", "Notes", "press", ("cmd", "c"), False),
        ("paste", "Notes", "press", ("cmd", "v"), False),
        ("new tab", "Google Chrome", "press", ("cmd", "t"), False),
        ("dictate hello world", "Notes", "type", "hello world", False),
        ("type hello world", "Notes", "type", "hello world", False),
        # Multi-step non-truncation -> full planner (None)
        ("open anti-gravity, copy the text, and open claude", "Gemini", "none", None, False),
        ("open notes, type hello, and send it to alice", "Notes", "none", None, False),
        # Preserved contracts & safety refusals
        ("open YouTube", "Notes", "open", "YouTube", False),
        ("open ChatGPT", "Notes", "open_targets", ("https://chatgpt.com",), False),
        ("open Notes; rm -rf ~", "Notes", "none", None, False),
        ("go to file:///etc/passwd", "Notes", "none", None, False),
        ("click delete account", "Chrome", "none", None, False),
    ]

    passed = 0
    failed_msgs: list[str] = []
    t1_hits = 0
    t1_expected = 0
    t1_times_ms: list[float] = []
    traps_avoided = 0
    traps_total = 0

    for text, front_app, expected_kind, expected_val, is_trap in cases:
        t0 = time.perf_counter()
        intent = instant.match(text, platform="macos", app=front_app)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        ok = False
        if expected_kind == "open":
            t1_expected += 1
            t1_times_ms.append(dt_ms)
            ok = intent is not None and intent.kind == "open" and intent.text == expected_val
            if ok:
                t1_hits += 1
        elif expected_kind == "open_targets":
            t1_expected += 1
            t1_times_ms.append(dt_ms)
            ok = intent is not None and intent.kind == "open" and intent.targets == expected_val
            if ok:
                t1_hits += 1
        elif expected_kind == "system":
            ok = intent is not None and intent.kind == "system" and intent.text == expected_val
        elif expected_kind == "press":
            ok = intent is not None and intent.kind == "press" and intent.keys == expected_val
        elif expected_kind == "type":
            ok = intent is not None and intent.kind == "type" and intent.text == expected_val
        elif expected_kind in ("ui_or_none", "none"):
            ok = intent is None

        if is_trap:
            traps_total += 1
            if ok:
                traps_avoided += 1

        if ok:
            passed += 1
        else:
            failed_msgs.append(f"{text!r}: expected ({expected_kind}, {expected_val!r}), got {intent!r}")

    # Precision guard checks against the sidebar traps.
    precision_misses = 0
    for short_q in ("antigravity", "notes", "claude", "chrome", "terminal"):
        res = resolve_ax_candidates(short_q, sidebar_traps, app="Gemini", alias_path=tmp_path / "none.json")
        if res["status"] == "miss":
            precision_misses += 1
    assert precision_misses == 5

    # Sensitive elements stay gated.
    assert is_sensitive_ax(_ax("Delete account", role="AXButton")) is True
    assert (
        is_sensitive_ax({"role": "AXSecureTextField", "label": "Password", "x": 1, "y": 1, "w": 100, "h": 24}) is True
    )

    avg_t1_ms = sum(t1_times_ms) / max(1, len(t1_times_ms))
    t1_acc = (t1_hits / max(1, t1_expected)) * 100.0
    print(
        f"\nEVAL_SCORECARD total={len(cases)} passed={passed} failed={len(failed_msgs)} "
        f"tier1_accuracy={t1_acc:.1f}% sidebar_traps_avoided={traps_avoided}/{traps_total} "
        f"avg_t1_ms={avg_t1_ms:.2f}"
    )
    assert not failed_msgs, "\n".join(failed_msgs)
    assert avg_t1_ms < 50.0


def _fake_agent(tmp_path: Path, monkeypatch, *, act_delay_s: float = 0.0):
    dirs, merged = _make_fake_apps(tmp_path)
    monkeypatch.setattr(instant, "discover_mac_apps", lambda: merged)
    monkeypatch.setattr(
        instant,
        "resolve_installed_app",
        lambda n, a=None: resolve_installed_app(n, a) if a is not None else app_index.resolve_app(n, dirs=dirs),
    )

    class Clock:
        t = 10.0

        def now(self) -> float:
            self.t += 0.001
            return self.t

    class FakeSession:
        def __init__(self):
            self.clock = Clock()
            self.mode = "drive"
            self.platform = "macos"
            self.state = {"frontmost_app": "Gemini"}
            self.target_app = None
            self.last_scroll = None
            self.acted = []
            self.emitted = []
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))

        def has_pending_confirm(self):
            return False

        @contextmanager
        def live_turn(self):
            yield True

        async def live_act(self, lines):
            if act_delay_s > 0:
                await asyncio.sleep(act_delay_s)
            self.acted.extend(lines)
            return [f"{l} (ok)" for l in lines]

        async def stop(self):
            pass

        async def emit(self, kind, **data):
            self.emitted.append((kind, data))

    replies: list[tuple[str, str, dict]] = []

    async def send_tool_result(cid, name, res):
        replies.append((cid, name, res))

    backend = SimpleNamespace(
        full_duplex=False,
        send_text=AsyncMock(),
        send_tool_result=send_tool_result,
    )
    session = FakeSession()
    agent = LiveAgent(session, backend, None, None)
    return agent, session, replies


def test_addendum_1_tier1_claim_lock_drops_duplicate_and_allows_next_turn(tmp_path: Path, monkeypatch, capsys):
    assert "open -a Foo" in LIVE_PROMPT
    assert "NEVER click a chat/history item" in LIVE_PROMPT

    agent, session, replies = _fake_agent(tmp_path, monkeypatch)

    async def run():
        # Guard against shell flag `-a` in _resolve_line too.
        line, err = await agent._resolve_line("open -a Antigravity")
        assert line is None and "Do not pass shell flag -a" in (err or "")

        # Turn 1: "open anti-gravity" claimed by Tier 1.
        await agent._on_event(LiveEvent("transcript_in", text="open anti-gravity", final=True))
        # Lagging duplicate cloud toolCall for same turn must be dropped immediately.
        await agent._on_event(
            LiveEvent(
                "tool_call", call_id="dup1", name="act", args={"lines": ['open "Antigravity Student Plan Details"']}
            )
        )
        await agent._on_event(
            LiveEvent("tool_call", call_id="dup2", name="find", args={"target": "Antigravity Student Plan Details"})
        )
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

        assert replies[0] == ("dup1", "act", {"ok": True, "already_handled_by_tier1": True, "winner": "tier1_app"})
        assert replies[1] == ("dup2", "find", {"ok": True, "already_handled_by_tier1": True, "winner": "tier1_app"})
        assert session.acted == ['open "Antigravity"']

        # Turn 2: new VAD start releases the claim lock so a normal cloud tool_call runs.
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("tool_call", call_id="t2", name="act", args={"lines": ['open "Notes"']}))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)
        assert any(
            cid == "t2" and res.get("ok") is True and not res.get("already_handled_by_tier1") for cid, _, res in replies
        )

    asyncio.run(run())
    err_log = capsys.readouterr().err
    assert "skip=claimed_by_tier1" in err_log
    assert "turn_trace turn=" in err_log
    assert "anti-gravity" not in err_log


def test_addendum_2_stale_turn_epoch_cancels_delayed_action(tmp_path: Path, monkeypatch, capsys):
    agent, session, _ = _fake_agent(tmp_path, monkeypatch)
    entered = asyncio.Event()
    clicked = []

    async def slow_ax_click(_text: str):
        entered.set()
        await asyncio.sleep(0.05)
        return True, None, 50

    session.try_ax_click = slow_ax_click

    async def run():
        t = asyncio.create_task(agent._run_hybrid_ax_click("click Settings", epoch=agent._turn_epoch))
        await entered.wait()
        await agent._spoken_stop()  # bumps turn epoch immediately
        await t
        # Also verify tool_act rejects a stale epoch before touching live_act.
        res = await agent.tool_act(['open "Notes"'], from_instant=True, epoch=0)
        assert res["ok"] is False and res["error"] == "stale_turn"
        assert clicked == [] and session.acted == []

    asyncio.run(run())
    assert "skip=stale_turn" in capsys.readouterr().err


def test_addendum_3_app_index_canonical_tiebreaks_and_skips_garbage(tmp_path: Path):
    apps = tmp_path / "Applications"
    sys_apps = tmp_path / "SystemApps"
    trash = apps / ".Trash"
    apps.mkdir()
    sys_apps.mkdir()
    trash.mkdir()
    (apps / "Visual Studio Code.app").mkdir()
    (apps / "Visual Studio Code 2.app").mkdir()
    (apps / "Visual Studio Code - Insiders.app").mkdir()
    (apps / "Visual Studio Code.bak.app").mkdir()
    (apps / ".HiddenApp.app").mkdir()
    (trash / "DeletedApp.app").mkdir()
    # Nested helper bundle inside Contents/ must never be indexed.
    helper = apps / "Visual Studio Code.app" / "Contents" / "Frameworks" / "Helper.app"
    helper.mkdir(parents=True)
    (sys_apps / "Notes.app").mkdir()

    dirs = (apps, sys_apps)
    assert app_index.resolve_app("vs code", dirs=dirs) == "Visual Studio Code"
    assert app_index.resolve_app("Visual Studio Code", dirs=dirs) == "Visual Studio Code"
    assert app_index.resolve_app("Visual Studio Code 2", dirs=dirs) == "Visual Studio Code 2"
    assert app_index.resolve_app("Visual Studio Code Insiders", dirs=dirs) == "Visual Studio Code - Insiders"
    assert app_index.resolve_app("Helper", dirs=dirs) is None
    assert app_index.resolve_app("HiddenApp", dirs=dirs) is None
    assert app_index.resolve_app("DeletedApp", dirs=dirs) is None
    ties = app_index.duplicate_tiebreaks(dirs=dirs)
    assert any("Visual Studio Code (over" in n for n in ties)


def test_addendum_4_ocr_window_crop_and_single_accurate_retry(monkeypatch):
    # Create an image with two regions; verify crop drops background coordinates.
    img = Image.new("RGB", (1000, 600), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 300, 120), fill=(240, 240, 240))
    draw.rectangle((600, 300, 900, 400), fill=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    jpg = buf.getvalue()

    calls: list[tuple[str, int, int]] = []

    def fake_ocr_lines(frame_bytes: bytes, timeout_s: float, *, level: str = "fast"):
        with Image.open(io.BytesIO(frame_bytes)) as im:
            calls.append((level, im.width, im.height))
        return []  # force miss to verify retry count

    monkeypatch.setattr(ocr_ground, "VISION_AVAILABLE", True)
    monkeypatch.setattr(ocr_ground, "_ocr_lines", fake_ocr_lines)

    # With allow_accurate_retry=True: exactly 1 fast + 1 accurate pass, both cropped.
    assert (
        ocr_ground.find_text_via_ocr(
            "Submit",
            jpg,
            1000,
            600,
            window_rect=(580, 280, 340, 140),
            timeout_s=1.0,
            allow_accurate_retry=True,
        )
        is None
    )
    assert [c[0] for c in calls] == ["fast", "accurate"]
    assert all(w < 400 and h < 200 for _, w, h in calls)

    # With allow_accurate_retry=False: single fast pass only.
    calls.clear()
    assert ocr_ground.find_text_via_ocr("Submit", jpg, 1000, 600, allow_accurate_retry=False) is None
    assert [c[0] for c in calls] == ["fast"]

    # Strict crop ignores background outside window_rect via Session.try_ax_click app guard.
    from freefall.server.session import Session

    class StubSession:
        mode = "drive"
        platform = "macos"
        capabilities = {"ax.query"}
        state = {"frontmost_app": "Gemini"}
        target_app = None
        ax_windows = [[580, 280, 340, 140]]
        live = None
        ax_called = False

        async def ax_query(self):
            self.ax_called = True
            return []

    st = StubSession()
    assert asyncio.run(Session.try_ax_click(st, "open anti-gravity")) == (False, None, 0)
    assert st.ax_called is False


def test_addendum_5_system_events_breaker_opens_and_returns_grant_msg(monkeypatch):
    mac_general.reset_system_events_breaker()
    run_calls = 0

    def fake_run(*args, **kwargs):
        nonlocal run_calls
        run_calls += 1
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="(-1743) Not authorized to send Apple events")

    monkeypatch.setattr(mac_general.subprocess, "run", fake_run)
    ok1, err1 = mac_general.run_menu_action(("File", "Save"))
    assert ok1 is False and err1 == mac_general.SYSTEM_EVENTS_GRANT_MSG
    assert run_calls == 1
    assert mac_general.system_events_breaker_state()["open"] is True

    # Repeat call short-circuits in 0 ms without calling subprocess.run again.
    ok2, err2 = mac_general.run_menu_action(("Edit", "Copy"))
    assert ok2 is False and err2 == mac_general.SYSTEM_EVENTS_GRANT_MSG
    assert run_calls == 1
    mac_general.reset_system_events_breaker()


def test_addendum_6_negative_correction_evicts_alias_and_opens_app(tmp_path: Path, monkeypatch):
    alias_file = tmp_path / "ui_aliases.json"
    monkeypatch.setattr(ui_aliases, "DEFAULT_ALIASES_PATH", alias_file)
    ui_aliases.reset_aliases(alias_file)

    # Low-precision partial match is refused by anti-poisoning guard.
    assert (
        ui_aliases.record_alias(
            "Gemini",
            "anti-gravity",
            "Antigravity student plan details",
            path=alias_file,
            precision_ratio=0.25,
            verified=True,
        )
        is False
    )

    # Valid alias recorded -> negative correction "no, open the app" evicts it and launches Antigravity.
    assert (
        ui_aliases.record_alias("Gemini", "anti-gravity", "Antigravity", path=alias_file, precision_ratio=1.0) is True
    )
    assert ui_aliases.lookup_alias("Gemini", "anti-gravity", path=alias_file) == "Antigravity"

    agent, session, _ = _fake_agent(tmp_path, monkeypatch)
    dirs = (tmp_path / "Applications", tmp_path / "SystemApps")
    monkeypatch.setattr("freefall.live.agent.resolve_app", lambda p: app_index.resolve_app(p, dirs=dirs))

    async def run():
        await agent._on_event(LiveEvent("transcript_in", text="no, open the app", final=True))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run())
    assert ui_aliases.lookup_alias("Gemini", "anti-gravity", path=alias_file) is None
    assert session.acted == ['open "Antigravity"']
    ui_aliases.reset_aliases(alias_file)


def test_addendum_7_diag_exits_zero_without_leaking_secrets_or_urls(capsys):
    rc = diag.run_diag()
    out = capsys.readouterr().out
    assert rc == 0
    assert "apps_indexed=" in out
    assert "shortcuts_toml" in out
    assert "ui_aliases" in out
    assert "vision_ocr" in out
    assert "system_events_breaker" in out
    assert "https://" not in out
    assert "http://" not in out
    assert "AIza" not in out
    assert "sk-" not in out
