"""Deterministic CPU-only Typing Engine & Click Consistency Eval Corpus (30+ cases).

Cross-OS safe (mocks Pasteboard, frames, AX state, and CGEvent/Wire calls so macOS,
Ubuntu, and Windows CI all execute identically with zero network or real input).
Prints a compact `TYPING_CLICK_EVAL_SCORECARD` summary.
"""

from __future__ import annotations

import asyncio
import io
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.typing_engine import (
    CONFIRMED_EDITABLE,
    CONFIRMED_SECURE,
    UNVERIFIED_WEB_OR_UNKNOWN,
    choose_strategy,
    classify_focus,
    display_point_parity,
    is_auth_or_payment_context,
    parse_typing_command,
    paste_with_restore,
    verify_click_effect,
    verify_type_landed,
)


def _jpeg(
    color: tuple[int, int, int], *, width: int = 400, height: int = 200, mark: tuple[int, int, int, int] | None = None
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    if mark is not None:
        ImageDraw.Draw(img).rectangle(mark, fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


class FakePasteboard:
    def __init__(self, initial: list[dict[str, bytes]] | None = None):
        self.items: list[dict[str, bytes]] = [dict(i) for i in (initial or [{"public.utf8-plain-text": b"PRIOR_CLIP"}])]
        self.writes: list[str] = []
        self.restores: int = 0

    def snapshot(self) -> list[dict[str, bytes]]:
        return [dict(i) for i in self.items]

    def write_text(self, text: str) -> bool:
        self.writes.append(text)
        self.items = [{"public.utf8-plain-text": text.encode("utf-8")}]
        return True

    def restore(self, items: list[dict[str, bytes]]) -> bool:
        self.restores += 1
        self.items = [dict(i) for i in items]
        return True


def test_typing_and_click_eval_scorecard():
    cases: list[tuple[str, object]] = []
    t0 = time.perf_counter()

    # 1. Parsing cases (10 cases)
    p1 = parse_typing_command("type hello world")
    cases.append(("parse_simple_type", p1 is not None and p1.text == "hello world" and not p1.press_enter))
    p2 = parse_typing_command("write meeting notes")
    cases.append(("parse_write_notes", p2 is not None and p2.text == "meeting notes"))
    p3 = parse_typing_command("type hello, how are you? and press enter")
    cases.append(("parse_punct_and_enter", p3 is not None and p3.text == "hello, how are you?" and p3.press_enter))
    p4 = parse_typing_command("dictate CrewDive works, nicely!")
    cases.append(("parse_dictate_comma", p4 is not None and p4.text == "CrewDive works, nicely!"))
    p5 = parse_typing_command("click Search and type macbook pro")
    cases.append(("parse_click_and_type", p5 is not None and p5.click_target == "Search" and p5.text == "macbook pro"))
    p6 = parse_typing_command("click the Ask box and type hello, world and press return")
    cases.append(
        (
            "parse_click_type_return",
            p6 is not None and p6.click_target == "Ask box" and p6.text == "hello, world" and p6.press_enter,
        )
    )
    p7 = parse_typing_command("type hello and send")
    cases.append(
        ("parse_type_and_send_flag", p7 is not None and p7.text == "hello" and p7.press_enter and p7.send_requested)
    )
    p8 = parse_typing_command("type of model we use")
    cases.append(("reject_type_of_question", p8 is None))
    p9 = parse_typing_command("Write omw in Notes")
    cases.append(("reject_tasky_write_omw_in_notes", p9 is None))
    p10 = parse_typing_command("enter macbook pro")
    cases.append(("parse_enter_short", p10 is not None and p10.text == "macbook pro"))

    # 2. 3-state focus classifier & auth/payment matrix (10 cases)
    s1, r1, _ = classify_focus({"role": "AXSecureTextField", "title": "Password"})
    cases.append(("focus_secure_role", s1 == CONFIRMED_SECURE and r1 == "secure_field"))
    s2, _, _ = classify_focus({"role": "AXTextField", "title": "One-time code"})
    cases.append(("focus_secure_otp_label", s2 == CONFIRMED_SECURE))
    s3, _, _ = classify_focus(None, frontmost_app="Keychain Access")
    cases.append(("focus_secure_app", s3 == CONFIRMED_SECURE))
    s4, r4, _ = classify_focus(None, frontmost_app="Google Chrome", url="https://example.com/login")
    cases.append(("focus_auth_login_url_gated", s4 == UNVERIFIED_WEB_OR_UNKNOWN and r4 == "auth_or_payment"))
    s5, r5, _ = classify_focus(None, frontmost_app="Google Chrome", window_title="Checkout - Billing")
    cases.append(("focus_payment_title_gated", s5 == UNVERIFIED_WEB_OR_UNKNOWN and r5 == "auth_or_payment"))
    s6, r6, _ = classify_focus(None, frontmost_app="Safari", url="https://bank.example/otp")
    cases.append(("focus_bank_otp_gated", s6 == UNVERIFIED_WEB_OR_UNKNOWN and r6 == "auth_or_payment"))
    s7, r7, _ = classify_focus({"role": "AXTextArea", "title": "Note Body"}, frontmost_app="Notes")
    cases.append(("focus_notes_editable", s7 == CONFIRMED_EDITABLE and r7 == "ax_focus_editable"))
    unique_input = [{"role": "AXTextField", "label": "Search", "x": 100, "y": 80, "w": 300, "h": 34}]
    s8, r8, e8 = classify_focus(None, unique_input, frontmost_app="Google Chrome", window_title="Docs")
    cases.append(
        ("focus_probe_unique_input", s8 == CONFIRMED_EDITABLE and r8 == "probe_unique_input" and e8 is not None)
    )
    multi_inputs = [
        {"role": "AXSearchField", "label": "Find", "x": 10, "y": 10, "w": 160, "h": 28},
        {"role": "AXTextArea", "label": "Message", "x": 200, "y": 500, "w": 600, "h": 120},
    ]
    s9, r9, e9 = classify_focus(None, multi_inputs, frontmost_app="Antigravity", window_title="Workspace")
    cases.append(
        ("focus_probe_known_composer", s9 == CONFIRMED_EDITABLE and r9 == "probe_composer" and e9["label"] == "Message")
    )
    s10, r10, _ = classify_focus(None, multi_inputs, frontmost_app="UnknownRandomApp", window_title="Canvas")
    cases.append(("focus_unknown_app_multi_unverified", s10 == UNVERIFIED_WEB_OR_UNKNOWN and r10 == "ambiguous_inputs"))

    # 3. Strategy selection (4 cases)
    cases.append(("strategy_short_ascii_cgevent", choose_strategy("hello") == "cgevent"))
    cases.append(("strategy_long_text_paste", choose_strategy("hello world from crewdive") == "paste"))
    cases.append(("strategy_telugu_unicode_paste", choose_strategy("నమస్కారం") == "paste"))
    cases.append(("strategy_emoji_multiline_paste", choose_strategy("hi 😀\nline2") == "paste"))

    # 4. Retina 1x / 2x Y-flip + window-crop coordinate parity (4 cases)
    cases.append(("parity_1x_center", display_point_parity((0.4, 0.2, 0.2, 0.1), 1280, 800, scale=1.0) == (640, 600)))
    cases.append(("parity_2x_retina", display_point_parity((0.4, 0.2, 0.2, 0.1), 2560, 1600, scale=2.0) == (640, 600)))
    cases.append(
        (
            "parity_crop_1x",
            display_point_parity((0.0, 0.0, 1.0, 1.0), 1280, 800, window_rect=(400, 200, 400, 200), scale=1.0)
            == (600, 300),
        )
    )
    cases.append(
        (
            "parity_crop_2x",
            display_point_parity((0.0, 0.0, 1.0, 1.0), 2560, 1600, window_rect=(400, 200, 400, 200), scale=2.0)
            == (600, 300),
        )
    )

    # 5. Auth/payment URL helper + ROI verification (4 cases)
    cases.append(("auth_url_true", is_auth_or_payment_context("Chrome", "Sign in", "https://accounts.example/login")))
    cases.append(("auth_url_false", not is_auth_or_payment_context("Chrome", "Python Docs", "https://docs.python.org")))
    blank = _jpeg((255, 255, 255))
    typed = _jpeg((255, 255, 255), mark=(120, 80, 240, 110))
    cases.append(
        (
            "verify_type_roi_changed",
            verify_type_landed(before_jpeg=blank, after_jpeg=typed, rect=(100, 60, 180, 70), width=400, height=200)
            == (True, "roi"),
        )
    )
    cases.append(
        (
            "verify_type_roi_unchanged",
            verify_type_landed(before_jpeg=blank, after_jpeg=blank, rect=(100, 60, 180, 70), width=400, height=200)
            == (False, "none"),
        )
    )
    cases.append(
        (
            "verify_click_focus_change",
            verify_click_effect(before_role="AXButton", after_role="AXTextField") == (True, "focus"),
        )
    )
    cases.append(
        (
            "verify_click_no_effect",
            verify_click_effect(
                before_role="AXButton",
                after_role="AXButton",
                before_jpeg=blank,
                after_jpeg=blank,
                click_point=(100, 100),
                width=400,
                height=200,
            )
            == (False, "none"),
        )
    )

    passed = sum(1 for _, ok in cases if ok)
    failed = [name for name, ok in cases if not ok]
    ms = (time.perf_counter() - t0) * 1000.0
    print(f"\nTYPING_CLICK_EVAL_SCORECARD total={len(cases)} passed={passed} failed={len(failed)} total_ms={ms:.2f}")
    assert not failed, f"Failed cases: {failed}"


def test_clipboard_paste_save_and_restore_zero_plaintext_log(capsys):
    pb = FakePasteboard([{"public.utf8-plain-text": b"USER_SECRET_CLIP", "public.html": b"<b>keep</b>"}])
    pasted = []
    ok = paste_with_restore(
        "నమస్కారం 😀, super-secret-typed-text",
        lambda: (pasted.append(pb.items[0]["public.utf8-plain-text"].decode("utf-8")), True)[1],
        pasteboard=pb,
        settle_s=0.0,
    )
    assert ok is True
    assert pasted == ["నమస్కారం 😀, super-secret-typed-text"]
    assert pb.restores == 1
    assert pb.items == [{"public.utf8-plain-text": b"USER_SECRET_CLIP", "public.html": b"<b>keep</b>"}]
    err = capsys.readouterr().err
    assert "typing_engine strategy=paste" in err
    assert "super-secret-typed-text" not in err
    assert "USER_SECRET_CLIP" not in err
    assert "నమస్కారం" not in err


def _make_live_agent(*, state: dict, frames: list, pasteboard=None, ask_confirm=None, try_ax=None):
    class Clock:
        t = 10.0

        def now(self) -> float:
            self.t += 0.005
            return self.t

    frame_idx = [0]

    def newest():
        if not frames:
            return None
        return frames[min(frame_idx[0], len(frames) - 1)]

    class FakeSession:
        def __init__(self):
            self.clock = Clock()
            self.mode = "drive"
            self.platform = "macos"
            self.state = dict(state)
            self.target_app = None
            self.last_scroll = None
            self.acted: list[str] = []
            self.pasteboard = pasteboard
            self.ring = SimpleNamespace(newest=newest, wait_for=AsyncMock(return_value=newest()))
            if ask_confirm is not None:
                self.ask_user_confirm = ask_confirm
            if try_ax is not None:
                self.try_ax_click = try_ax

        def has_pending_confirm(self):
            return False

        async def wait_for_focus_ready(self, max_wait_s: float = 0.35):
            return isinstance(self.state.get("ax_focus"), dict)

        @contextmanager
        def live_turn(self):
            yield True

        async def live_act(self, lines):
            self.acted.extend(lines)
            if len(frames) > 1 and any(l.startswith(("type ", "press cmd+v")) for l in lines):
                frame_idx[0] = min(frame_idx[0] + 1, len(frames) - 1)
            return [f"{l} (ok)" for l in lines]

        async def emit(self, kind, **data):
            pass

    replies = []

    async def send_tool_result(cid, name, res):
        replies.append((cid, name, res))

    backend = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=send_tool_result)
    session = FakeSession()
    agent = LiveAgent(session, backend, None, None)
    return agent, session, backend, replies


def test_post_type_zero_diff_retries_once_with_alternate_strategy(capsys):
    blank = SimpleNamespace(width=400, height=200, jpeg=_jpeg((255, 255, 255)), seq=1)
    pb = FakePasteboard()
    agent, session, backend, _ = _make_live_agent(
        state={"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Note"}},
        frames=[blank, blank],  # zero change on both attempts -> 1 retry then honest failure message
        pasteboard=pb,
    )

    async def run():
        await agent._on_event(LiveEvent("transcript_in", text="type hello world now", final=True))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run())
    assert any(cmd == "press cmd+v" for cmd in session.acted)
    assert any(cmd.startswith("type ") for cmd in session.acted)
    assert pb.restores == 1
    assert any("couldn't confirm the text landed" in str(c.args[0]) for c in backend.send_text.call_args_list)
    err = capsys.readouterr().err
    assert "verified=no" in err
    assert "hello world now" not in err


def test_secure_field_blocks_and_unverified_web_box_asks_once(capsys):
    # 1. Password field strictly blocked with zero injection.
    agent_sec, sess_sec, back_sec, _ = _make_live_agent(
        state={"frontmost_app": "Chrome", "ax_focus": {"role": "AXSecureTextField", "title": "Password"}},
        frames=[],
    )

    async def run_sec():
        await agent_sec._on_event(LiveEvent("transcript_in", text="type mysecret123", final=True))
        await asyncio.gather(*list(agent_sec.tasks), return_exceptions=True)

    asyncio.run(run_sec())
    assert sess_sec.acted == []
    assert any("password or protected field" in str(c.args[0]).lower() for c in back_sec.send_text.call_args_list)
    assert "mysecret123" not in capsys.readouterr().err

    # 2. Unverifiable non-auth web box triggers one crisp confirmation prompt (denied -> zero injection).
    asked: list[str] = []

    async def ask_no(prompt: str) -> bool:
        asked.append(prompt)
        return False

    agent_u, sess_u, _, _ = _make_live_agent(
        state={"frontmost_app": "Google Chrome", "window_title": "Docs"},
        frames=[],
        ask_confirm=ask_no,
    )

    async def run_u():
        await agent_u._on_event(LiveEvent("transcript_in", text="type hello world", final=True))
        await asyncio.gather(*list(agent_u.tasks), return_exceptions=True)

    asyncio.run(run_u())
    assert len(asked) == 1 and "can't verify the web box" in asked[0]
    assert sess_u.acted == []


def test_rapid_back_to_back_open_type_enter_not_dropped(monkeypatch, tmp_path):
    from freefall import app_index, instant

    apps = tmp_path / "Applications"
    apps.mkdir()
    (apps / "Notes.app").mkdir()
    dirs = (apps,)
    exact_m, base_m, _ = app_index.discover_canonical_apps(dirs=dirs)
    merged = dict(base_m)
    merged.update(exact_m)
    monkeypatch.setattr(instant, "discover_mac_apps", lambda: merged)
    monkeypatch.setattr(instant, "resolve_installed_app", lambda n, a=None: app_index.resolve_app(n, dirs=dirs))

    agent, session, _, replies = _make_live_agent(
        state={"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Body"}},
        frames=[SimpleNamespace(width=1280, height=800)],
    )

    async def run():
        # Turn 1: Tier 1 claims "open notes".
        await agent._on_event(LiveEvent("transcript_in", text="open notes", final=True))
        # Rapid follow-up type + press enter on SAME epoch MUST NOT be dropped by claim lock.
        await agent._on_event(LiveEvent("tool_call", call_id="t1", name="act", args={"lines": ['type "hello"']}))
        await agent._on_event(LiveEvent("tool_call", call_id="t2", name="act", args={"lines": ["press return"]}))
        # Duplicate open/find on same epoch STILL gets blocked cleanly.
        await agent._on_event(LiveEvent("tool_call", call_id="d1", name="find", args={"target": "Notes sidebar"}))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run())
    assert 'open "Notes"' in session.acted
    assert 'type "hello"' in session.acted
    assert "press return" in session.acted
    assert any(cid == "d1" and res.get("already_handled_by_tier1") is True for cid, _, res in replies)


def test_post_click_zero_effect_escalates_once_to_ocr(monkeypatch):
    from freefall.server import session as sess_mod

    blank_jpg = _jpeg((255, 255, 255))
    f2 = SimpleNamespace(width=400, height=200, jpeg=blank_jpg, seq=2)
    ocr_calls = 0

    def fake_ocr(*args, **kwargs):
        nonlocal ocr_calls
        ocr_calls += 1
        return {
            "status": "match",
            "candidate": {"role": "AXButton", "label": "Submit", "x": 180, "y": 80, "w": 60, "h": 30},
            "label": "Submit",
            "score": 0.92,
            "precision_ratio": 1.0,
            "sensitive": False,
        }

    monkeypatch.setattr("freefall.ocr_ground.find_text_via_ocr", fake_ocr)
    clicked: list[str] = []

    class FakeBrain:
        def __init__(self):
            self.timings = []

        async def raw(self, lines, stop_on_error=True):
            clicked.extend(lines)
            self.timings = [SimpleNamespace(extra={"verdict": "allow"})]

    class StubSession:
        mode = "drive"
        platform = "macos"
        capabilities = {"ax.query"}
        state = {"frontmost_app": "Chrome", "ax_focus": {"role": "AXButton"}}
        target_app = None
        ax_windows = [[0, 0, 400, 200]]
        live = None
        ring = SimpleNamespace(newest=lambda: f2, wait_for=AsyncMock(return_value=f2))

        async def ax_query(self):
            return [{"role": "AXButton", "label": "Submit", "x": 20, "y": 20, "w": 60, "h": 30}]

        def brain(self, decider=None, model=None):
            return FakeBrain()

    st = StubSession()
    handled, err, _ms = asyncio.run(sess_mod.Session.try_ax_click(st, "click Submit"))
    assert handled is True and err is None
    assert ocr_calls == 1
    assert clicked == ["click 50 35", "click 210 95"]
    assert st._last_ax_via == "ocr"
