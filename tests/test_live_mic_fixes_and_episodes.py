"""Regression & eval tests for the 6 live-mic fixes, episodes flywheel, and speculative pre-warm.

Cross-OS safe (mocks Pasteboard, frames, AX state, Vision OCR, and Wire calls).
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import stat
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from freefall import diag, episodes, ocr_ground
from freefall.commands import Command
from freefall.live import agent as agent_mod
from freefall.live.agent import QUEUED_AFTER_DENY, LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.resolve import Found, Resolver, match_semantic_input_role
from freefall.safety.gate import Verdict
from freefall.server.dispatch import WireGate
from freefall.typing_engine import DEFAULT_PASTE_SETTLE_S, paste_with_restore


def _jpeg(
    color: tuple[int, int, int],
    *,
    width: int = 400,
    height: int = 200,
    mark: tuple[int, int, int, int] | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    if mark is not None:
        ImageDraw.Draw(img).rectangle(mark, fill=(10, 10, 10))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


class FakePasteboard:
    def __init__(self):
        self.items = [{"public.utf8-plain-text": b"PRIOR_CLIP"}]
        self.restores = 0

    def snapshot(self):
        return [dict(i) for i in self.items]

    def write_text(self, text: str) -> bool:
        self.items = [{"public.utf8-plain-text": text.encode("utf-8")}]
        return True

    def restore(self, items) -> bool:
        self.restores += 1
        self.items = [dict(i) for i in items]
        return True


def _make_agent(
    *,
    state: dict | None = None,
    frames: list | None = None,
    pasteboard=None,
    ax_cands: list[dict] | None = None,
    live_act_fn=None,
    resolver=None,
):
    class Clock:
        t = 100.0

        def now(self) -> float:
            self.t += 0.005
            return self.t

    clock = Clock()
    frame_idx = [0]
    f_list = frames or []

    def newest():
        if not f_list:
            return None
        return f_list[min(frame_idx[0], len(f_list) - 1)]

    class FakeSession:
        def __init__(self):
            self.clock = clock
            self.mode = "drive"
            self.platform = "macos"
            self.state = dict(state or {})
            self.target_app = None
            self.last_scroll = None
            self.acted: list[str] = []
            self.pasteboard = pasteboard
            self._voice_confirm_cmd = None
            self.ring = SimpleNamespace(newest=newest, wait_for=AsyncMock(return_value=newest()), seq=1)

        def has_pending_confirm(self):
            return False

        def grant_voice_confirm(self, cmd_raw: str, ttl_s: float = 5.0) -> None:
            self._voice_confirm_cmd = (cmd_raw.strip(), self.clock.now() + ttl_s)

        def clear_voice_confirm(self) -> None:
            self._voice_confirm_cmd = None

        def consume_voice_confirm(self, cmd_raw: str) -> bool:
            slot = self._voice_confirm_cmd
            if not slot:
                return False
            exp_cmd, exp_t = slot
            self._voice_confirm_cmd = None
            return self.clock.now() <= exp_t and cmd_raw.strip() == exp_cmd

        async def ax_query(self):
            return ax_cands

        async def wait_for_focus_ready(self, max_wait_s: float = 0.35):
            return isinstance(self.state.get("ax_focus"), dict)

        @contextmanager
        def live_turn(self):
            yield True

        async def live_act(self, lines):
            self.acted.extend(lines)
            if live_act_fn is not None:
                return await live_act_fn(self, lines)
            if len(f_list) > 1 and any(l.startswith(("type ", "press cmd+v")) for l in lines):
                frame_idx[0] = min(frame_idx[0] + 1, len(f_list) - 1)
            return [f"{l} (ok)" for l in lines]

        async def emit(self, kind, **data):
            pass

    replies: list[tuple[str, str, dict]] = []

    async def send_tool_result(cid, name, res):
        replies.append((cid, name, res))

    backend = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=send_tool_result)
    session = FakeSession()
    agent = LiveAgent(session, backend, resolver, None)
    return agent, session, backend, replies


def test_default_paste_settle_is_180ms():
    assert DEFAULT_PASTE_SETTLE_S == 0.18
    assert inspect.signature(paste_with_restore).parameters["settle_s"].default == 0.18


def test_cloud_live_act_type_routes_through_typing_engine_and_populates_trace(capsys):
    f1 = SimpleNamespace(width=400, height=200, jpeg=_jpeg((255, 255, 255)), seq=1)
    f2 = SimpleNamespace(width=400, height=200, jpeg=_jpeg((255, 255, 255), mark=(40, 40, 220, 80)), seq=2)
    pb = FakePasteboard()
    agent, session, _, replies = _make_agent(
        state={"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Body"}},
        frames=[f1, f2],
        pasteboard=pb,
    )

    async def run():
        await agent._on_event(
            LiveEvent("tool_call", call_id="c1", name="act", args={"lines": ['type "hello world from crewdive"']})
        )
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run())
    assert "press cmd+v" in session.acted
    assert pb.restores == 1
    assert replies and replies[0][2]["ok"] is True
    err = capsys.readouterr().err
    assert "type_mode=paste" in err
    assert "focus_state=editable" in err
    assert "verified=yes" in err
    assert "ax_ms=" in err and "gate_ms=" in err and "inject_ms=" in err
    assert "hello world from crewdive" not in err


def test_cloud_live_act_type_composer_probe_secure_auth_and_unverified_confirm():
    # 1. Composer probe recovers editable box without prior ax_focus.
    f1 = SimpleNamespace(width=800, height=600, jpeg=_jpeg((255, 255, 255), width=800, height=600), seq=1)
    f2 = SimpleNamespace(
        width=800,
        height=600,
        jpeg=_jpeg((255, 255, 255), width=800, height=600, mark=(180, 440, 620, 520)),
        seq=2,
    )
    pb = FakePasteboard()
    composer = {"role": "AXTextArea", "label": "Message", "x": 150, "y": 420, "w": 520, "h": 120}
    a1, s1, _, r1 = _make_agent(
        state={"frontmost_app": "Antigravity", "window_title": "Workspace"},
        frames=[f1, f2],
        pasteboard=pb,
        ax_cands=[composer],
    )

    async def run1():
        await a1._on_event(
            LiveEvent("tool_call", call_id="p1", name="act", args={"lines": ['type "hello composer test"']})
        )
        await asyncio.gather(*list(a1.tasks), return_exceptions=True)

    asyncio.run(run1())
    assert any(l.startswith("click 410 480") for l in s1.acted)
    assert "press cmd+v" in s1.acted
    assert r1[0][2]["ok"] is True

    # 2. AXSecureTextField blocked with zero live_act calls.
    a2, s2, _, r2 = _make_agent(
        state={"frontmost_app": "Chrome", "ax_focus": {"role": "AXSecureTextField", "title": "Password"}},
    )
    asyncio.run(a2.tool_act(['type "secret123"']))
    assert s2.acted == [] and r2 == []

    # 3. Auth URL blocked with zero live_act calls.
    a3, s3, _, _ = _make_agent(
        state={"frontmost_app": "Google Chrome", "url": "https://accounts.example/login"},
    )
    res3 = asyncio.run(a3.tool_act(['type "user@example.com"']))
    assert res3["ok"] is False and s3.acted == []

    # 4. Unverifiable non-auth web box denied -> saves pending_confirm + crisp confirm prompt.
    async def deny_unknown(_sess, lines):
        return [f"{lines[0]} (denied: the focused element is unknown (not confirmed))"]

    a4, _, _, _ = _make_agent(
        state={"frontmost_app": "Google Chrome", "window_title": "Docs"},
        live_act_fn=deny_unknown,
    )
    res4 = asyncio.run(a4.tool_act(['type "hello docs"']))
    assert res4["ok"] is False
    assert "can't verify the web box" in str(res4.get("confirm_prompt", ""))
    assert a4._pending_confirm is not None and a4._pending_confirm.kind == "type"


def test_pending_confirm_state_machine_yes_no_expiry_and_protected(capsys):
    attempts = [0]

    async def cmd_w_gate(sess, lines):
        attempts[0] += 1
        if lines == ["press cmd+w"] and not sess.consume_voice_confirm("press cmd+w"):
            return ["press cmd+w (denied: quits or closes: cmd+w (not confirmed))"]
        return [f"{lines[0]} (ok)"]

    agent, session, _, replies = _make_agent(
        state={"frontmost_app": "Google Chrome"},
        live_act_fn=cmd_w_gate,
    )

    async def run_yes():
        res = await agent.tool_act(["press cmd+w"])
        assert res["ok"] is False and agent._pending_confirm is not None
        assert agent._pending_confirm.action_cmd == "press cmd+w"
        await agent._on_event(LiveEvent("transcript_in", text="okay", final=True))
        # Duplicate cloud tool_call on the same epoch is blocked by Tier-1 claim lock.
        await agent._on_event(LiveEvent("tool_call", call_id="dup1", name="act", args={"lines": ["press cmd+w"]}))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run_yes())
    assert attempts[0] == 2
    assert any(cid == "dup1" and r.get("already_handled_by_tier1") is True for cid, _, r in replies)
    assert "winner=tier1_confirm" in capsys.readouterr().err

    # "no" / "never mind" cancels cleanly without executing.
    agent._save_pending_confirm("press cmd+w", "Google Chrome", "quits or closes", 1, kind="close")
    before_len = len(session.acted)

    async def run_no():
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="never mind", final=True))
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)

    asyncio.run(run_no())
    assert len(session.acted) == before_len
    assert agent._pending_confirm is None

    # Expired (> 15s) clears silently.
    agent._save_pending_confirm("press cmd+w", "Google Chrome", "quits or closes", 1, kind="close")
    session.clock.t += 20.0
    assert agent._active_pending_confirm() is None

    # Unrelated command clears pending_confirm silently.
    agent._save_pending_confirm("press cmd+w", "Google Chrome", "quits or closes", 1, kind="close")
    assert agent._maybe_answer_confirm("what time is it") is False
    assert agent._pending_confirm is None

    # Protected password/payment reason is NEVER saved.
    agent._save_pending_confirm("press return", "Chrome", "password field confirmation", 1, kind="confirm")
    assert agent._pending_confirm is None

    # WireGate.ask honors single-use exact voice confirm only on non-protected verdicts.
    class StubWireSession:
        def __init__(self):
            self._slot = ("press cmd+w", 999.0)
            self.asked = False

        def consume_voice_confirm(self, raw: str) -> bool:
            if not self._slot:
                return False
            cmd_raw, _ = self._slot
            self._slot = None
            return raw == cmd_raw

        async def label(self, _text: str):
            self.asked = True

    ws = StubWireSession()
    gate = WireGate.__new__(WireGate)
    gate.s = ws
    assert (
        asyncio.run(
            gate.ask(
                Command("press", {"keys": ["cmd", "w"]}, "press cmd+w"), Verdict("confirm", "quits or closes: cmd+w")
            )
        )
        is True
    )
    assert ws.asked is False

    ws2 = StubWireSession()
    gate2 = WireGate.__new__(WireGate)
    gate2.s = ws2
    gate2.held = set()
    ws2._slot = ("press return", 999.0)

    async def fail_request(*_a, **_kw):
        return False

    ws2.request = fail_request
    ws2.cmd_id = "1"
    ws2.mode = "drive"
    assert (
        asyncio.run(
            gate2.ask(Command("press", {"keys": ["return"]}, "press return"), Verdict("confirm", "password submit"))
        )
        is False
    )
    assert ws2.asked is True


def test_bare_find_ref_normalization_and_kv_coord_hint():
    agent, session, _, _ = _make_agent(
        frames=[SimpleNamespace(width=1280, height=800)],
    )
    agent.refs["t6"] = Found(640, 320, "Submit", "ax", 4.0, 0.95, "AXButton")

    res_ok = asyncio.run(agent.tool_act(["click t6"]))
    assert res_ok["ok"] is True
    assert session.acted == ["click 640 320"]

    res_unknown = asyncio.run(agent.tool_act(["click t99"]))
    assert res_unknown["ok"] is False

    res_kv = asyncio.run(agent.tool_act(["click x=415 y=82"]))
    assert res_kv["ok"] is False
    assert "@t1" in res_kv["error"] and "x= y=" in res_kv["error"]


def test_semantic_input_role_malformed_candidate_and_ocr_accurate_retry(monkeypatch, capsys):
    # Semantic AX matching for "search field", "address bar", "prompt box" — never secure.
    cands = [
        {"role": "AXSecureTextField", "label": "Password", "x": 100, "y": 100, "w": 200, "h": 30},
        {"role": "AXComboBox", "label": "Address and search bar", "x": 200, "y": 48, "w": 640, "h": 32},
        {"role": "AXTextArea", "label": "Ask anything", "x": 240, "y": 520, "w": 560, "h": 90},
        {"role": "AXButton", "label": "BrokenNoRect"},  # missing x/y/w/h -> must NOT KeyError
    ]
    assert match_semantic_input_role("search field", cands)[0]["role"] == "AXComboBox"
    assert match_semantic_input_role("address bar", cands)[0]["role"] == "AXComboBox"
    assert match_semantic_input_role("prompt box", cands)[0]["role"] == "AXTextArea"

    # Malformed candidate without x/y/w/h must never crash Resolver.find with KeyError: 'x'.
    async def ax_only_malformed():
        return [{"role": "AXButton", "label": "Submit"}]

    frame = SimpleNamespace(width=1280, height=800, jpeg=_jpeg((255, 255, 255), width=1280, height=800))
    ocr_kwargs: list[dict] = []

    def fake_ocr(target, jpeg, w, h, **kwargs):
        ocr_kwargs.append(kwargs)
        return None

    with monkeypatch.context() as mp:
        mp.setattr("freefall.ocr_ground.find_text_via_ocr", fake_ocr)
        resolver = Resolver(ax_only_malformed, None, lambda: frame, window_rect=lambda: (10, 20, 800, 600))
        found = asyncio.run(resolver.find("Submit", wait_s=0.05))
        assert found is None
        assert ocr_kwargs and ocr_kwargs[0]["allow_accurate_retry"] is True
        assert ocr_kwargs[0]["window_rect"] == (10, 20, 800, 600)
        assert ocr_kwargs[0]["timeout_s"] == 1.2

        # Explicit semantic role resolves before invoking OCR.
        ocr_kwargs.clear()

        async def ax_with_search():
            return cands

        resolver2 = Resolver(ax_with_search, None, lambda: frame)
        found2 = asyncio.run(resolver2.find("search field", wait_s=0.05))
        assert found2 is not None and found2.via in ("ax", "ax+role")
        assert ocr_kwargs == []

        async def ax_role_only():
            return [{"role": "AXSearchField", "label": "Find", "x": 200, "y": 48, "w": 300, "h": 30}]

        resolver3 = Resolver(ax_role_only, None, lambda: frame)
        found3 = asyncio.run(resolver3.find("search field", wait_s=0.05))
        assert found3 is not None and found3.via == "ax+role"
        assert ocr_kwargs == []

    # OCR fast miss triggers exactly one accurate retry (and logs ocr_mode=accurate, no OCR text).
    calls: list[str] = []

    def fake_ocr_lines(_img_bytes, timeout_s, *, level="fast"):
        calls.append(level)
        if level == "accurate":
            return [("SecretPageWord", (0.4, 0.4, 0.2, 0.1))]
        return []

    monkeypatch.setattr(ocr_ground, "VISION_AVAILABLE", True)
    monkeypatch.setattr(ocr_ground, "_ocr_lines", fake_ocr_lines)
    res_ocr = ocr_ground.find_text_via_ocr(
        "SecretPageWord",
        _jpeg((255, 255, 255)),
        400,
        200,
        timeout_s=1.2,
        allow_accurate_retry=True,
    )
    assert res_ocr is not None and res_ocr["status"] == "match"
    assert calls == ["fast", "accurate"]
    err = capsys.readouterr().err
    assert "ocr_mode=accurate" in err
    assert "SecretPageWord" not in err


def test_scoped_denial_skips_return_but_allows_unrelated_open_and_find():
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow_deny_type(_sess, lines):
        if lines[0].startswith("type "):
            entered.set()
            await gate.wait()
            return [f"{lines[0]} (denied: the focused element is unknown (not confirmed))"]
        return [f"{lines[0]} (ok)"]

    resolver = SimpleNamespace(
        find=AsyncMock(return_value=Found(100, 100, "Search", "ax", 1.0, 0.9, "AXButton")),
        last_ax_ms=1,
        last_ocr_ms=0,
    )
    agent, session, _, _ = _make_agent(
        state={"frontmost_app": "Google Chrome"},
        frames=[SimpleNamespace(width=1280, height=800)],
        live_act_fn=slow_deny_type,
        resolver=resolver,
    )

    async def run():
        t_type = asyncio.create_task(agent.tool_act(['type "hello"']))
        await entered.wait()
        t_ret = asyncio.create_task(agent.tool_act(["press return"]))
        t_open = asyncio.create_task(agent.tool_act(['open "Notes"']))
        t_find = asyncio.create_task(agent.tool_find("Search"))
        await asyncio.sleep(0.02)
        gate.set()
        r_type, r_ret, r_open, r_find = await asyncio.gather(t_type, t_ret, t_open, t_find)
        return r_type, r_ret, r_open, r_find

    r_type, r_ret, r_open, r_find = asyncio.run(run())
    assert r_type["ok"] is False
    assert r_ret == {"ok": False, "done": [], "error": QUEUED_AFTER_DENY}
    assert r_open["ok"] is True
    assert r_find["ok"] is True and r_find["found"] is True
    assert 'open "Notes"' in session.acted


def test_episodes_flywheel_private_mode_redacted_and_diag_summary(tmp_path, monkeypatch, capsys):
    ep_dir = tmp_path / "episodes"
    assert episodes.record_episode(
        turn_id=1,
        winner="tier1_app",
        route="instant",
        app="/Applications/Google Chrome.app",
        intent_class="open",
        t1_ms=120,
        total_ms=120,
        ok=True,
        chars=11,
        episodes_dir=ep_dir,
    )
    assert episodes.record_episode(
        turn_id=2,
        winner="cloud",
        route="live_act",
        app="Notes",
        intent_class="type",
        t3_ms=420,
        total_ms=420,
        ax_ms=12,
        gate_ms=30,
        inject_ms=210,
        focus_state="editable",
        type_mode="paste",
        verified="yes",
        ok=False,
        error_code="unverified",
        chars=26,
        episodes_dir=ep_dir,
    )
    files = list(ep_dir.glob("*.jsonl"))
    assert len(files) == 1
    if os.name == "posix":
        assert stat.S_IMODE(ep_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    raw = files[0].read_text(encoding="utf-8")
    assert "/Applications/" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert rows[0]["app"] == "Google Chrome"
    assert rows[1]["type_mode"] == "paste" and rows[1]["inject_ms"] == 210
    assert set(rows[0].keys()) == {
        "ts",
        "turn_id",
        "app",
        "intent_class",
        "winner",
        "route",
        "t1_ms",
        "t2_ms",
        "t3_ms",
        "total_ms",
        "ax_ms",
        "ocr_ms",
        "gate_ms",
        "inject_ms",
        "focus_state",
        "type_mode",
        "verified",
        "ok",
        "error_code",
        "is_negative_feedback",
        "chars",
    }
    summary = episodes.summarize_episodes(ep_dir)
    assert summary == {
        "episodes_total": 2,
        "ok_rate": 0.5,
        "p50_ms": 120,
        "p95_ms": 420,
        "tier1_share": 0.5,
    }
    monkeypatch.setattr(episodes, "DEFAULT_EPISODES_DIR", ep_dir)
    monkeypatch.setattr(diag, "_ocr_health", lambda: {"available": False, "warm_ms": None})
    diag.run_diag()
    out = capsys.readouterr().out
    assert "episodes_total=2 ok_rate=0.5 p50_ms=120 p95_ms=420 tier1_share=0.5" in out


def test_speculative_partial_prewarm_read_only_and_debounced(monkeypatch):
    app_calls = [0]
    ocr_calls = [0]

    def fake_apps():
        app_calls[0] += 1
        return {}, {}, []

    def fake_warm():
        ocr_calls[0] += 1

    monkeypatch.setattr(agent_mod, "discover_canonical_apps", fake_apps)
    monkeypatch.setattr(agent_mod, "warmup_ocr_async", fake_warm)
    agent, session, _, _ = _make_agent(state={"frontmost_app": "Safari"})

    async def run():
        await agent._on_event(LiveEvent("transcript_in", text="open chrome and click search", final=False))
        # Second partial within 0.50 s cooldown must be debounced.
        await agent._on_event(LiveEvent("transcript_in", text=" button", final=False))

    asyncio.run(run())
    assert app_calls[0] == 1
    assert ocr_calls[0] == 1
    assert agent._speculative_frontmost == "Safari"
    assert session.acted == []
