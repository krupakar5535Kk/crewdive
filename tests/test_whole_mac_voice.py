"""Whole-Mac voice control tests: dynamic app discovery, dictation, shortcuts,
system/media bounds, fast AX click selection, voice confirmation, and
unbuffered redacted Live agent logging. Zero real apps, audio, or network."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall import instant
from freefall.commands import Command, parse_line
from freefall.live.agent import LiveAgent, _safe_log_args, _safe_log_line
from freefall.live.base import LiveEvent
from freefall.mac_control import (
    discover_mac_apps,
    is_sensitive_ax,
    parse_ax_click,
    parse_system_control,
    parse_voice_confirm,
    resolve_installed_app,
    run_system_control,
    select_unique_ax,
)
from freefall.server.dispatch import macos_open_url_in_browser


# ------------------------------------------------ 1. Dynamic app discovery
def test_dynamic_app_discovery_and_switching(tmp_path, monkeypatch):
    apps_dir = tmp_path / "Applications"
    sys_apps = tmp_path / "SystemApps"
    apps_dir.mkdir()
    sys_apps.mkdir()
    (apps_dir / "Google Chrome.app").mkdir()
    (apps_dir / "Visual Studio Code.app").mkdir()
    (sys_apps / "Notes.app").mkdir()
    (sys_apps / "Terminal.app").mkdir()
    (sys_apps / "FakeFile.txt").write_text("not an app")

    discovered = discover_mac_apps((apps_dir, sys_apps))
    assert resolve_installed_app("notes", discovered) == "Notes"
    assert resolve_installed_app("chrome", discovered) == "Google Chrome"
    assert resolve_installed_app("vscode", discovered) == "Visual Studio Code"
    assert resolve_installed_app("Terminal.app", discovered) == "Terminal"
    assert resolve_installed_app("FakeFile", discovered) is None
    assert resolve_installed_app("NotInstalled; whoami", discovered) is None

    monkeypatch.setattr(instant, "discover_mac_apps", lambda: discovered)
    monkeypatch.setattr(instant, "resolve_installed_app", lambda n, a=None: resolve_installed_app(n, discovered))

    for phrase, expected in [
        ("open Notes", 'open "Notes"'),
        ("launch Terminal", 'open "Terminal"'),
        ("switch to Chrome", 'open "Google Chrome"'),
        ("focus Notes", 'open "Notes"'),
        ("bring up VS Code", 'open "Visual Studio Code"'),
        ("go to Notes", 'open "Notes"'),
    ]:
        intent = instant.match(phrase, platform="macos")
        assert intent is not None, phrase
        assert instant.plan(intent, 1280, 800) == [expected], phrase

    assert instant.match("launch FakeAppThatDoesNotExist", platform="macos") is None
    assert instant.match("switch to `; rm -rf ~`", platform="macos") is None
    # Bare "open YouTube" keeps upstream literal app-refusal contract.
    assert instant.match("open YouTube", platform="macos") == instant.Intent("open", text="YouTube")


# ------------------------------------------- 2. Dictation & safe shortcuts
def test_dictation_preserves_verbatim_text_and_shortcuts():
    for phrase, expected in [
        ("type hello world the quick brown fox", 'type "hello world the quick brown fox"'),
        ("dictate CrewDive Voice Control works!", 'type "CrewDive Voice Control works!"'),
        ("dictate the quick brown fox and the lazy dog", 'type "the quick brown fox and the lazy dog"'),
        ("enter text Hello, World!", 'type "Hello, World!"'),
        ("write hello world", 'type "hello world"'),
    ]:
        intent = instant.match(phrase, platform="macos")
        assert intent is not None, phrase
        lines = instant.plan(intent, 1280, 800)
        assert lines == [expected], phrase
        assert isinstance(parse_line(lines[0]), Command)

    # Global and browser-only shortcuts.
    assert instant.plan(instant.match("select all", platform="macos"), 1280, 800) == ["press cmd+a"]
    assert instant.plan(instant.match("copy", platform="macos"), 1280, 800) == ["press cmd+c"]
    assert instant.plan(instant.match("paste", platform="macos"), 1280, 800) == ["press cmd+v"]
    assert instant.plan(instant.match("cut", platform="macos"), 1280, 800) == ["press cmd+x"]
    assert instant.plan(instant.match("redo", platform="macos"), 1280, 800) == ["press cmd+shift+z"]
    assert instant.plan(instant.match("save", platform="macos"), 1280, 800) == ["press cmd+s"]
    assert instant.plan(instant.match("new window", platform="macos"), 1280, 800) == ["press cmd+n"]
    assert instant.plan(instant.match("close window", platform="macos"), 1280, 800) == ["press cmd+w"]
    assert instant.plan(instant.match("hide app", platform="macos"), 1280, 800) == ["press cmd+h"]
    assert instant.plan(instant.match("minimize", platform="macos"), 1280, 800) == ["press cmd+m"]
    assert instant.plan(instant.match("spotlight", platform="macos"), 1280, 800) == ["press cmd+space"]
    assert instant.plan(instant.match("clear that", platform="macos"), 1280, 800) == [
        "press cmd+a",
        "press backspace",
    ]
    assert instant.plan(instant.match("new tab", platform="macos", app="Google Chrome"), 1280, 800) == ["press cmd+t"]
    assert instant.plan(instant.match("close tab", platform="macos", app="Google Chrome"), 1280, 800) == ["press cmd+w"]
    assert instant.plan(instant.match("address bar", platform="macos", app="Google Chrome"), 1280, 800) == [
        "press cmd+l"
    ]
    assert instant.match("close tab", platform="macos", app="Notes") is None
    assert instant.plan(instant.match("find on page Python", platform="macos", app="Google Chrome"), 1280, 800) == [
        "press cmd+f",
        'type "Python"',
    ]
    assert instant.match("find Jev on this page", platform="macos", app="Google Chrome") is None


# ------------------------------------ 3. Browser chains & domain navigation
def test_browser_chains_and_safe_domain_navigation():
    assert instant.plan(
        instant.match("open the YouTube in the Chrome and search best music", platform="macos"), 1280, 800
    ) == ['open "Google Chrome"', 'open "https://www.youtube.com/results?search_query=best+music"']
    assert instant.plan(
        instant.match("open ChatGPT and search what is the best and top five laptops", platform="macos"), 1280, 800
    ) == ['open "https://chatgpt.com/?q=what+is+the+best+and+top+five+laptops"']
    assert instant.plan(instant.match("go to example.com", platform="macos"), 1280, 800) == [
        'open "https://example.com"'
    ]
    assert instant.match("go to file:///etc/passwd", platform="macos") is None
    assert instant.match("go to javascript:alert(1)", platform="macos") is None
    assert macos_open_url_in_browser("NotABrowser", "https://example.com") == (False, "open_failed")
    assert macos_open_url_in_browser("Google Chrome", "file:///etc/passwd") == (False, "open_invalid_url")


# ----------------------------------------- 4. System/media strict bounds
def test_system_and_media_bounds():
    assert parse_system_control("volume up") == ("volume_up", None)
    assert parse_system_control("volume down") == ("volume_down", None)
    assert parse_system_control("set volume to 40") == ("volume_set", 40)
    assert parse_system_control("set volume to 0") == ("volume_set", 0)
    assert parse_system_control("set volume to 100") == ("volume_set", 100)
    assert parse_system_control("mute") == ("mute", None)
    assert parse_system_control("unmute audio") == ("unmute", None)
    assert parse_system_control("pause") == ("media_play_pause", None)
    assert parse_system_control("next track") == ("media_next", None)
    assert parse_system_control("previous song") == ("media_prev", None)
    assert parse_system_control("set volume to 999") is None
    assert parse_system_control("set volume to -5") is None
    assert parse_system_control("set volume to 50; rm -rf /") is None
    assert parse_system_control("play best music on YouTube") is None
    assert run_system_control("volume_set", 999) == (False, "volume_out_of_range")
    assert run_system_control("rm_rf") == (False, "unsupported_system_control")
    assert instant.match("set volume to 40", platform="macos") == instant.Intent("system", text="volume_set", count=40)


# ------------------------------------------------ 5. Fast AX click path
def test_fast_ax_click_uniqueness_and_sensitivity():
    assert parse_ax_click("click Search") == "Search"
    assert parse_ax_click("tap the Ask anything input box") == "Ask anything input box"
    assert parse_ax_click("press enter") is None
    assert parse_ax_click("press cmd+t") is None
    assert parse_ax_click("click the second video") is None
    assert parse_ax_click("click it") is None
    assert parse_ax_click("click Search and press enter") is None

    cands = [
        {"role": "AXButton", "label": "Search", "x": 100, "y": 50, "w": 80, "h": 30},
        {"role": "AXButton", "label": "Delete account", "x": 200, "y": 50, "w": 120, "h": 30},
        {"role": "AXTextField", "placeholder": "Password", "x": 300, "y": 50, "w": 150, "h": 30},
        {"role": "AXButton", "label": "Open", "x": 400, "y": 50, "w": 60, "h": 30},
        {"role": "AXButton", "label": "Open", "x": 500, "y": 50, "w": 60, "h": 30},
    ]
    assert select_unique_ax("Search", cands) == (140, 65, "Search")
    assert select_unique_ax("nonexistent", cands) is None
    assert select_unique_ax("Open", cands) is None  # ambiguous
    assert is_sensitive_ax(cands[1]) and select_unique_ax("Delete account", cands) is None
    assert is_sensitive_ax(cands[2]) and select_unique_ax("Password", cands) is None


# --------------------------------------------- 6. Negative & security cases
@pytest.mark.parametrize(
    "text",
    [
        "click the second video",
        "delete this email",
        "read my screen",
        "open Notes; rm -rf ~",
        "open ChatGPT and ask `whoami`",
        "open YouTube and search a && b",
        "shutdown computer",
        "sudo rm -rf /",
    ],
)
def test_negative_and_injection_phrases_do_not_route_unsafely(text):
    assert instant.match(text, platform="macos") is None


# ----------------------- 7. Live streaming, dedup, voice confirm, stderr log
def test_voice_confirm_and_live_agent_stderr_redaction(capsys):
    assert parse_voice_confirm("yes") is True
    assert parse_voice_confirm("Go ahead.") is True
    assert parse_voice_confirm("no") is False
    assert parse_voice_confirm("Cancel!") is False
    assert parse_voice_confirm("maybe later") is None

    assert "<len=17>" in _safe_log_line('type "top-secret-phrase"')
    assert "<redacted>" in _safe_log_line("dictate top-secret-phrase")
    assert "top-secret-phrase" not in _safe_log_args({"lines": ['type "top-secret-phrase"']})

    class Clock:
        def __init__(self):
            self.t = 50.0

        def now(self):
            return self.t

    class FakeSession:
        def __init__(self, mode="drive"):
            self.clock = Clock()
            self.mode = mode
            self.platform = "macos"
            self.state = {"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Note"}}
            self.target_app = None
            self.last_scroll = None
            self.calls = []
            self.confirms = []
            self.emitted = []
            self.system_calls = []
            self.ax_calls = 0
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))

        def system_runner(self, action, value):
            self.system_calls.append((action, value))
            return True, None

        def has_pending_confirm(self):
            return bool(self.confirms)

        def answer_pending_confirm(self, approved):
            if not self.confirms:
                return False
            self.confirms.pop(0)(approved)
            return True

        async def try_ax_click(self, text):
            self.ax_calls += 1
            return True, None, 12

        @contextmanager
        def live_turn(self):
            yield True

        async def live_act(self, lines):
            self.calls.extend(lines)
            return [f"{line} (ok)" for line in lines]

        async def emit(self, kind, **data):
            self.emitted.append((kind, data))

    async def run():
        s = FakeSession(mode="drive")
        backend = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=AsyncMock())
        agent = LiveAgent(s, backend, None, None)

        # Partial fragment must NOT execute early.
        await agent._on_event(LiveEvent("transcript_in", text="dictate ", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="my-secret-dictation", final=False))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls == []

        # Empty final=True flushes the accumulated utterance ONCE.
        await agent._on_event(LiveEvent("transcript_in", text="", final=True))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls == ['type "my-secret-dictation"']

        # Same-turn duplicate Gemini act() for the exact typed line is deduplicated.
        dup = await agent.tool_act(['type "my-secret-dictation"'])
        assert dup.get("ok") is True and dup.get("dedup") is True
        assert s.calls == ['type "my-secret-dictation"']

        # Next turn: pending confirmation answered hands-free by voice.
        await agent._on_event(LiveEvent("turn_complete"))
        answered = []
        s.confirms.append(answered.append)
        await agent._on_event(LiveEvent("transcript_in", text="yes", final=True))
        await asyncio.gather(*list(agent.tasks))
        assert answered == [True]

        # Next turn: fast AX click fires directly.
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="click Search", final=True))
        await asyncio.gather(*list(agent.tasks))
        assert s.ax_calls == 1

        # Next turn: system control runs cleanly.
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="set volume to 35", final=True))
        await asyncio.gather(*list(agent.tasks))
        assert s.system_calls == [("volume_set", 35)]

        # Guide mode never auto-executes.
        sg = FakeSession(mode="guide")
        bg = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=AsyncMock())
        ag = LiveAgent(sg, bg, None, None)
        await ag._on_event(LiveEvent("transcript_in", text="set volume to 20", final=True))
        await asyncio.gather(*list(ag.tasks))
        assert sg.system_calls == []

    asyncio.run(run())
    captured = capsys.readouterr()
    assert "live_tx_in final=True" in captured.err
    assert "route=instant kind=type ok=True" in captured.err
    assert "route=confirm kind=voice_confirm ok=True" in captured.err
    assert "route=ax_click kind=click ok=True" in captured.err
    assert "route=system kind=volume_set ok=True" in captured.err
    assert "my-secret-dictation" not in captured.err
    assert "my-secret-dictation" not in captured.out


def test_step3_live_turn_finalization_denial_latch_syntax_and_log_masking(capsys, monkeypatch):
    from freefall.live.agent import FOCUS_UNKNOWN_HINT, LIVE_PROMPT, _sanitize_error
    from freefall.open_links import KNOWN_SITES

    # Error sanitizer masks raw typed text everywhere.
    masked = _sanitize_error('type "private user text" (denied: the focused element is unknown (not confirmed))')
    assert "private user text" not in masked
    assert "<len=17>" in masked
    assert "focused element is unknown" in masked

    assert KNOWN_SITES["claude"] == "https://claude.ai/"
    assert "open Notes, copy the text in Antigravity, and open Claude AI" in LIVE_PROMPT

    class Clock:
        def __init__(self):
            self.t = 100.0

        def now(self):
            return self.t

    class FakeSession:
        def __init__(self):
            self.clock = Clock()
            self.mode = "drive"
            self.platform = "macos"
            self.state = {"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Note"}}
            self.target_app = None
            self.last_scroll = None
            self.calls = []
            self.deny_next = False
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))

        @contextmanager
        def live_turn(self):
            yield True

        async def live_act(self, lines):
            self.calls.extend(lines)
            if self.deny_next:
                self.deny_next = False
                return [f"{lines[0]} (denied: the focused element is unknown (not confirmed))"]
            return [f"{line} (ok)" for line in lines]

        async def emit(self, kind, **data):
            pass

    async def run():
        s = FakeSession()
        backend = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=AsyncMock())
        agent = LiveAgent(s, backend, None, None)

        # 1. Malformed click @400,200 returns immediate corrective hint.
        bad = await agent.tool_act(["click @400,200"])
        assert bad["ok"] is False
        assert "Use: click 400 200" in bad["error"]

        # 2. Buffered chunks without finished=True flush ONCE on turn_complete / tool_call / model_turn.
        await agent._on_event(LiveEvent("transcript_in", text="scroll ", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="down", final=False))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls == []
        await agent._on_event(LiveEvent("transcript_out", text="Scrolling."))
        await agent._on_event(LiveEvent("turn_complete"))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls == ["scroll 640 400 0 360"]

        # 3. Unknown-focus denial returns non-retry hint, and DOES NOT poison next-turn instant press!
        s.deny_next = True
        denied = await agent.tool_act(['type "sensitive phrase"'])
        assert denied["ok"] is False and denied.get("hint") == FOCUS_UNKNOWN_HINT
        await agent._on_event(LiveEvent("activity", active=True))
        assert agent.denials == 0
        await agent._on_event(LiveEvent("transcript_in", text="press return", final=False))
        await agent._on_event(LiveEvent("transcript_out", text="Done."))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls[-1] == "press return"

        # 4. Trailing "once" on non-query opens is stripped; "open Claude AI" prefers Claude.app if installed.
        assert instant.match("open Safari once", platform="macos") == instant.Intent("open", text="Safari")
        assert instant.match("open Notes, copy the text in Antigravity, and open Claude AI", platform="macos") is None
        claude_intent = instant.match("open Claude AI", platform="macos")
        assert claude_intent is not None and claude_intent.kind == "open"
        # Pure open chain stays intact and never truncates (deterministic across OSes).
        fake_installed = {"notes": "Notes", "chrome": "Google Chrome", "google chrome": "Google Chrome"}
        monkeypatch.setattr(instant, "resolve_installed_app", lambda n, a=None: fake_installed.get(n.lower()))
        chain = instant.match("open Notes and open Chrome", platform="macos")
        assert chain is not None and chain.targets == ("Notes", "Google Chrome")

        # 5. Tool call event finalizes buffered user_text once (via=tool_call).
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="volume up", final=False))
        s.system_runner = lambda action, value: (True, None)
        await agent._on_event(LiveEvent("tool_call", call_id="c1", name="say", args={"text": "ok"}))
        await asyncio.gather(*list(agent.tasks))

    asyncio.run(run())
    captured = capsys.readouterr()
    assert "via=model_turn" in captured.err
    assert "via=tool_call" in captured.err
    assert "sensitive phrase" not in captured.err


def test_audio_out_match_none_finalizes_once_and_emits_audio_end(capsys):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.agent import LiveAgent
    from freefall.live.base import LiveEvent

    class Clock:
        def __init__(self):
            self.t = 50.0

        def now(self):
            return self.t

    emitted = []

    class FakeSession:
        def __init__(self):
            self.clock = Clock()
            self.mode = "drive"
            self.platform = "macos"
            self.state = {"frontmost_app": "Notes", "ax_focus": {"role": "AXTextArea", "title": "Note"}}
            self.target_app = None
            self.last_scroll = None
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))
            self.emit_media = AsyncMock()

        @contextmanager
        def live_turn(self):
            yield True

        async def emit(self, kind, **data):
            emitted.append((kind, data))

    async def run():
        s = FakeSession()
        backend = SimpleNamespace(
            full_duplex=False,
            connect=AsyncMock(),
            send_text=AsyncMock(),
            send_tool_result=AsyncMock(),
            close=AsyncMock(),
        )
        agent = LiveAgent(s, backend, None, None, speak=True)
        agent._last_frontmost_app = "Notes"

        # Conversational query (match=none) followed by 10 streaming audio_out chunks.
        await agent._on_event(LiveEvent("transcript_in", text="who are you", final=False))
        for _ in range(10):
            await agent._on_event(LiveEvent("audio_out", audio=b"\x01\x00" * 480))
        await agent._on_event(LiveEvent("turn_complete"))
        await asyncio.gather(*list(agent.tasks))

        # Switching frontmost app on the next turn sends one compact context note.
        s.state["frontmost_app"] = "Antigravity"
        await agent._on_event(LiveEvent("turn_complete"))
        await asyncio.gather(*list(agent.tasks))
        assert backend.send_text.await_count == 1
        assert "frontmost=Antigravity" in backend.send_text.await_args.args[0]

    asyncio.run(run())
    captured = capsys.readouterr()
    tx_lines = [line for line in captured.err.splitlines() if "live_tx_in final=True" in line]
    assert len(tx_lines) == 1
    assert "match=none" in tx_lines[0]
    assert "who are you" not in captured.err
    assert "audio_stats turn=1 chunks=10 bytes=9600" in captured.err
    assert ("live.activity", {"who": "agent", "active": False, "audio_end": True}) in emitted


def test_context_prompt_and_raw_no_frame_message():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.agent import LiveAgent
    from freefall.server.dispatch import SessionBrain

    async def run():
        s = SimpleNamespace(
            clock=SimpleNamespace(now=lambda: 1.0),
            mode="drive",
            state={"frontmost_app": "Notes"},
            ring=SimpleNamespace(newest=lambda: None),
        )
        backend = SimpleNamespace(full_duplex=False, connect=AsyncMock(), close=AsyncMock())
        agent = LiveAgent(s, backend, None, None)
        agent.loops = []
        system = None

        async def capture_connect(sys_prompt, tools):
            nonlocal system
            system = sys_prompt

        backend.connect.side_effect = capture_connect
        agent._last_frontmost_app = agent._frontmost_app()
        await backend.connect("base" + agent._context_suffix(), [])
        assert "[Freefall context] mode=drive frontmost=Notes" in system

        # SessionBrain.raw explains Screen Recording clearly when no frame exists.
        brain = SessionBrain.__new__(SessionBrain)
        brain.ring = SimpleNamespace(newest=lambda: None)
        try:
            await brain.raw(['open "Notes"'])
        except ValueError as exc:
            assert "Privacy & Security → Screen & System Audio Recording" in str(exc)
        else:
            raise AssertionError("expected ValueError when no frame is present")

    asyncio.run(run())
    assert instant.match("open antigravity", platform="macos") is not None


def test_hybrid_vad_audio_stream_end_and_adaptive_resolve_wait():
    import struct
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.agent import LiveAgent, RESOLVE_WAIT_AFTER_ACT_S, RESOLVE_WAIT_IDLE_S
    from freefall.live.base import LiveEvent

    loud = struct.pack("<" + "h" * 480, *([8000] * 480))
    quiet = b"\x00\x00" * 480

    async def run():
        now = [10.0]
        s = SimpleNamespace(
            clock=SimpleNamespace(now=lambda: now[0]),
            mode="drive",
            state={"frontmost_app": "Finder"},
            ring=SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800)),
            emit=AsyncMock(),
        )
        backend = SimpleNamespace(
            full_duplex=False,
            send_audio=AsyncMock(),
            send_audio_end=AsyncMock(),
        )
        agent = LiveAgent(s, backend, None, None)

        # Idle silence before any speech must NOT trigger send_audio_end.
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 0

        # Default hybrid_vad_end is False on gemini-live-1 (never splits mid-sentence pauses).
        agent.feed_audio(loud)
        now[0] = 12.00
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 0

        # When explicitly opted in, still requires >= 0.90 s silence.
        agent.hybrid_vad_end = True
        agent.hybrid_vad_silence_s = 0.90

        # Speech followed by 0.50 s silence (< 0.90 s) must NOT flush early.
        agent.feed_audio(loud)
        agent.feed_audio(None)
        await agent._audio()
        now[0] = 12.50
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 0

        # Silence reaching 1.00 s (>= 0.90 s) flushes ONCE, then stays latched.
        now[0] = 13.00
        agent.feed_audio(quiet)
        now[0] = 13.80
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 1

        # Server activity(active=False) clears speech state so no extra flush fires.
        agent.feed_audio(loud)
        agent.feed_audio(None)
        await agent._audio()
        await agent._on_event(LiveEvent("activity", active=False))
        now[0] = 15.50
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 1

        # Full-duplex backend never sends audio_stream_end.
        agent.duplex = True
        agent.feed_audio(loud)
        now[0] = 17.50
        agent.feed_audio(quiet)
        agent.feed_audio(None)
        await agent._audio()
        assert backend.send_audio_end.await_count == 1

        # Adaptive AX retry window: 0.5 s idle, 1.5 s right after an action.
        agent.last_act_t = None
        assert agent._resolve_wait_s() == RESOLVE_WAIT_IDLE_S
        agent.last_act_t = now[0] - 0.8
        assert agent._resolve_wait_s() == RESOLVE_WAIT_AFTER_ACT_S
        agent.last_act_t = now[0] - 3.0
        assert agent._resolve_wait_s() == RESOLVE_WAIT_IDLE_S

    asyncio.run(run())
