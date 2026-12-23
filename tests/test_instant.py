"""Instant commands: matched before any model call, run through the safety
gate and the session's mode. No TCP, no model, no key, no real input."""

import asyncio
import json
import socket
import statistics
import sys
import time
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from freefall import instant
from freefall.commands import Command, Rejected, parse_line
from freefall.config import Config
from freefall.safety.gate import SafetyGate
from freefall.server import Hub
from freefall.server.session import HEADER
from brain_host import as_brain_host
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection


# ------------------------------------------------------------------ grammar
@pytest.mark.parametrize(
    "text, kind, extra",
    [
        ("scroll down", "scroll", dict(dy=360)),
        ("Scroll up 5", "scroll", dict(dy=-600)),
        ("scroll down by 2 notches", "scroll", dict(dy=240)),
        ("scroll down a bit", "scroll", dict(dy=120)),
        ("scroll up a lot", "scroll", dict(dy=-960)),
        ("please scroll down.", "scroll", dict(dy=360)),
        ("Scroll down a full page", "scroll", dict(pages=1.0, dy=0)),
        ("scroll down a page", "scroll", dict(pages=1.0)),
        ("scroll up one whole screen", "scroll", dict(pages=-1.0)),
        ("scroll down 2 pages", "scroll", dict(pages=2.0)),
        ("scroll down three pages", "scroll", dict(pages=3.0)),
        ("scroll up half a page", "scroll", dict(pages=-0.5)),
        ("page down", "scroll", dict(pages=1.0)),
        ("Page up.", "scroll", dict(pages=-1.0)),
        ("Another page, please", "scroll", dict(pages=1.0)),
        ("one more page", "scroll", dict(pages=1.0)),
        ("next tab", "press", dict(keys=("control", "tab"))),
        ("go to the previous tab", "press", dict(keys=("control", "shift", "tab"))),
        ("zoom in", "press", dict(keys=("cmd", "="))),
        ("zoom out", "press", dict(keys=("cmd", "-"))),
        ("press cmd+t", "press", dict(keys=("cmd", "t"))),
        # Any whitespace after the verb, not just a literal space (#422):
        # pasted text with a tab or nonbreaking space is still this command.
        ("press\tcmd+t", "press", dict(keys=("cmd", "t"))),
        ("press\u00a0cmd+t", "press", dict(keys=("cmd", "t"))),
        ("press command shift t", "press", dict(keys=("cmd", "shift", "t"))),
        ("press return", "press", dict(keys=("return",))),
        ("click", "click", dict(count=1, button="left")),
        ("double click", "click", dict(count=2)),
        ("double\tclick", "click", dict(count=2)),
        ("right-click here", "click", dict(button="right")),
        ("right\u00a0click", "click", dict(button="right")),
        # A run of whitespace between the modifier and "click" is still that
        # click (#422): pasted text often carries tabs, double spaces or
        # nonbreaking spaces, and none of them may downgrade the action.
        ("double  click", "click", dict(count=2)),
        ("right  click", "click", dict(button="right")),
        ("double\u00a0\u00a0click", "click", dict(count=2)),
        ("right \t click", "click", dict(button="right")),
        ("double \u00a0 click", "click", dict(count=2)),
        ("right\u2003click", "click", dict(button="right")),
        ("type hello world", "type", dict(text="hello world")),
        ('type "see you at 5, ok"', "type", dict(text="see you at 5, ok")),
        ("type\thello", "type", dict(text="hello")),
        ("type\u00a0hello", "type", dict(text="hello")),
        ("open Safari", "open", dict(text="Safari")),
        ("open\tSafari", "open", dict(text="Safari")),
        ("open\u00a0Safari", "open", dict(text="Safari")),
        ("open the Downloads folder", "open", dict(text="Downloads")),
        ("open System Settings", "open", dict(text="System Settings")),
        ("open ~/Projects", "open", dict(text="~/Projects")),
    ],
)
def test_grammar_matches(text, kind, extra):
    m = instant.match(text, platform="macos")  # cmd zoom; ctrl off macOS (test_platform.py)
    assert m is not None and m.kind == kind
    for k, v in extra.items():
        assert getattr(m, k) == v


@pytest.mark.parametrize(
    "text",
    [
        "find the cheapest flight to Lisbon",
        "open settings and turn on dark mode",
        "open the file in Preview",
        "type a reply to Anna",
        "type thanks, see you then",
        "press the blue button",
        "scroll down and click buy",
        "scroll down 500",
        "click the Send button",
        "again",  # no scroll yet
        "a little more",
        "",
        "   ",
        "type",
        "open",
    ],
)
def test_everything_else_goes_to_the_model(text):
    assert instant.match(text) is None


@pytest.mark.parametrize("gap", [" \t\u00a0", " " * 600], ids=["mixed", "padded"])
def test_strip_only_the_separators_of_trailing_words(gap):
    assert instant.match(f"open my Rain  Notes{gap}APP,{gap}Please.!") == instant.Intent("open", text="Rain  Notes")
    assert instant.match(f"open the Downloads{gap}folder{gap}application") == instant.Intent("open", text="Downloads")
    assert instant.match(f"press the ctrl+t{gap}keys{gap}please") == instant.Intent("press", keys=("control", "t"))
    assert instant.match(f'type "hello  there"{gap}please') == instant.Intent("type", text="hello  there")
    assert instant.match(f"scroll down,,{gap}please!") is None


def test_padded_requests_match_or_fall_through_promptly():
    # Pasted columns can contain long runs of spaces. As in the safety
    # timing test, take the best of three to tolerate a busy runner.
    gap = " " * 1900
    elapsed = []
    for _ in range(3):
        start = time.perf_counter()
        assert instant.match(f'type "A{gap}B"') == instant.Intent("type", text=f"A{gap}B")
        assert instant.match(f"press ctrl{gap}t") == instant.Intent("press", keys=("control", "t"))
        assert instant.match(f"open Downloads{gap}folder") == instant.Intent("open", text="Downloads")
        assert instant.match(f"open Notes{gap}and type hello") is None
        assert instant.match(f"scroll down,{gap}please continue") is None
        elapsed.append(time.perf_counter() - start)
    assert min(elapsed) < 0.05, elapsed


def test_again_and_a_little_more_only_within_15_s_of_a_scroll():
    last = (100.0, 0, 360)
    again = instant.match("again", last_scroll=last, now=114.9)
    assert again.kind == "repeat" and again.scale == 1.0
    more = instant.match("a little more", last_scroll=last, now=101)
    assert more.kind == "repeat" and more.scale == 0.5
    assert instant.plan(more, 200, 100) == ["scroll 100 50 0 180"]
    assert instant.plan(again, 200, 100) == ["scroll 100 50 0 360"]
    assert instant.match("again", last_scroll=last, now=115.1) is None
    assert instant.match("keep going", last_scroll=(0, 0, -120), now=3).dy == -120
    # Half of a one-line scroll is still one line, same direction.
    assert instant.plan(instant.match("a bit more", last_scroll=(0, 0, -40), now=1), 10, 10) == ["scroll 5 5 0 -40"]


def test_a_page_is_most_of_the_frame_height_and_another_page_repeats_it():
    """Demo parity: "Scroll down a full page" then "Another page, please" run
    with no model call, so they fit a 3 to 4 second budget."""
    page = instant.match("Scroll down a full page")
    assert instant.plan(page, 1280, 800) == ["scroll 640 400 0 680"]  # 85% of 800
    assert instant.plan(instant.match("scroll up 2 pages"), 1280, 800) == ["scroll 640 400 0 -1360"]
    assert instant.plan(instant.match("scroll down half a page"), 1280, 800, (10, 20)) == ["scroll 10 20 0 340"]
    # Within 15 s of a scroll, "another page" repeats that scroll, direction included.
    up = instant.match("Another page, please", last_scroll=(100.0, 0, -680), now=105.0)
    assert up.kind == "repeat" and instant.plan(up, 1280, 800) == ["scroll 640 400 0 -680"]
    # Later than that, or with no scroll before, it is one page down.
    late = instant.match("another page", last_scroll=(100.0, 0, -680), now=130.0)
    assert late.kind == "scroll" and late.pages == 1.0
    assert instant.match("another one", last_scroll=(100.0, 0, 680), now=101.0).kind == "repeat"
    # Not page scrolls: these still go to the model.
    for text in (
        "another",
        "another one",
        "scroll down 40 pages",
        "scroll down a page and click the link",
        "go to the next page of results",
        "another tab",
    ):
        assert instant.match(text) is None, text


def test_plan_lines_parse_and_pass_through_the_gate():
    lines = []
    for text in ["scroll down", "next tab", "zoom in", "press cmd+t", "type hi", "open Safari"]:
        lines += instant.plan(instant.match(text, platform="macos"), 640, 400)
    assert lines == [
        "scroll 320 200 0 360",
        "press control+tab",
        "press cmd+=",
        "press cmd+t",
        'type "hi"',
        'open "Safari"',
    ]
    for line in lines:
        assert isinstance(parse_line(line, width=640, height=400), Command)
    # The click needs the pointer; outside the frame it is refused.
    click = instant.match("click")
    assert instant.plan(click, 640, 400, (10, 20)) == ["click 10 20"]
    assert instant.plan(instant.match("right click"), 640, 400, (10, 20)) == ["click 10 20 right"]
    assert instant.plan(instant.match("double click"), 640, 400, (10, 20)) == ["double 10 20"]
    with pytest.raises(instant.InstantError):
        instant.plan(click, 640, 400, None)
    with pytest.raises(instant.InstantError):
        instant.plan(click, 640, 400, (700, 20))
    # Scrolls land at the pointer when it is over the frame.
    assert instant.plan(instant.match("scroll up"), 640, 400, (5, 6)) == ["scroll 5 6 0 -360"]


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_open_is_a_gated_command(monkeypatch, platform):
    # The client's own platform, with its brain on the same machine.
    as_brain_host(monkeypatch, platform)
    gate = SafetyGate(platform=platform)
    cmd = parse_line('open "Safari"')
    assert isinstance(cmd, Command) and cmd.verb == "open" and cmd.args["text"] == "Safari"
    assert isinstance(parse_line('open ""'), Rejected)
    assert gate.needs_risk_check(cmd)
    # Scrolls and the tab and zoom combos are navigation: no risk call.
    for text in ["scroll down", "next tab", "previous tab", "zoom in", "zoom out"]:
        line = instant.plan(instant.match(text, platform=platform), 640, 400)[0]
        assert not gate.needs_risk_check(parse_line(line, width=640, height=400)), line
    # Dangerous text typed instantly is still denied by the gate's rules.
    typed = instant.plan(instant.match('type "sudo rm -rf /"', platform=platform), 10, 10)[0]
    assert asyncio.run(gate.check(parse_line(typed))).action == "deny"


def test_pointer_maps_through_region_or_display():
    class F:
        width, height = 128, 96
        meta = {"display": 7}

    displays = {7: {"id": 7, "width_pt": 64, "height_pt": 48, "scale": 2, "origin": [100, 50]}}
    assert instant.pointer_in_frame(110, 60, F, displays) == (20, 20)
    assert instant.pointer_in_frame(99, 60, F, displays) is None
    assert instant.pointer_in_frame(110, 60, F, {}) is None
    F.meta = {"display": 7, "region": [0, 0, 256, 192]}
    assert instant.pointer_in_frame(128, 96, F, displays) == (64, 48)
    assert instant.pointer_in_frame(float("nan"), 1, F, displays) is None


# ------------------------------------------------------------- session wire
def frame(seq=17, color="white", ts=0.5):
    buf = BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "JPEG")
    return HEADER.pack(1, ts, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data


class NoNetwork:
    """Fails and counts any attempt to reach the network (unix sockets pass).

    On Windows only, a connection to a socket this process listens on passes
    too: it never leaves the process, asyncio builds its self-pipe that way
    there, and the test server listens on loopback TCP (ws_test_server).
    The Windows proactor connects with ConnectEx, not socket.connect, so there
    an asyncio connection to an IP literal is not seen by this guard."""

    def __init__(self, monkeypatch):
        self.calls = []
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        real_listen = socket.socket.listen
        listening = set()
        me = self

        def listen(sock, *args):
            result = real_listen(sock, *args)
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                listening.add(sock.getsockname()[:2])
            return result

        def leaves_process(sock, address):
            return sock.family in (socket.AF_INET, socket.AF_INET6) and tuple(address[:2]) not in listening

        def connect(sock, address):
            if leaves_process(sock, address):
                me.calls.append(("connect", address))
                raise AssertionError(f"network call to {address}")
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if leaves_process(sock, address):
                me.calls.append(("connect_ex", address))
                raise AssertionError(f"network call to {address}")
            return real_connect_ex(sock, address)

        def getaddrinfo(*args, **kwargs):
            me.calls.append(("getaddrinfo", args[:2]))
            raise AssertionError("DNS lookup")

        def no_model(*args, **kwargs):
            me.calls.append(("model", args[:1]))
            raise AssertionError("a model was built")

        if sys.platform == "win32":
            monkeypatch.setattr(socket.socket, "listen", listen)
        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        monkeypatch.setattr("freefall.server.session.get_provider", no_model)


@asynccontextmanager
async def client(mode="dry-run", **cfg):
    # A real provider and decider spec with no key set: instant commands must
    # not need either.
    config = Config(**{"provider": "openai:gpt-6-luna", "decider": "openai:gpt-6-luna", "stt": "fake:search", **cfg})
    hub = Hub(config, owner_token=APP_OWNER_TOKEN)  # the app that started the brain
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", "drive"],
                drive_consent=True,
                **owner_fields(),
                displays=[dict(id=7, width_pt=64, height_pt=48, scale=2, origin=[100, 50])],
            )
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def page_moved(ws, s, color):
    """The client's next frame after an action: `color` differs from the last
    frame's when the screen moved, and is the same picture when it did not."""
    await asyncio.sleep(0.05)
    seq = s.ring.seq + 1
    await ws.send(frame(seq, color=color, ts=1.0 + seq))
    await send(ws, "media.frame.meta", seq=seq, display=7)


async def ack(ws, c, ok=True, error=None):
    r = dict(cmd_id=c["cmd_id"], at=1, ok=ok)
    if error:
        r["error"] = error
    await send(ws, "computer.command.results", results=[r])


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_no_network_passes_only_this_process_listeners_and_only_on_windows(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    net = NoNetwork(monkeypatch)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        own = server.getsockname()
        blocked = [("127.0.0.1", 9), ("127.0.0.2", own[1])]  # a local model server; same port, other host
        if platform == "win32":
            with socket.socket() as inside:
                inside.connect(own)
        else:
            blocked.insert(0, own)  # macOS and Linux stay as strict as before
        for address in blocked:
            with socket.socket() as outside, pytest.raises(AssertionError, match="network call"):
                outside.connect(address)
    assert net.calls == [("connect", a) for a in blocked]


def test_done_check_scroll_down_text_to_posted_event_under_50_ms_no_network(monkeypatch):
    """Done check: typed "scroll down" -> `computer.commands` posted to the
    client and acknowledged, under 50 ms, with zero network calls."""
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    net = NoNetwork(monkeypatch)
    to_command, to_ack = [], []

    async def run():
        async with client("dry-run") as (ws, s):
            for _ in range(7):
                t0 = time.perf_counter()
                await send(ws, "input.text.append", text="scroll down")
                c = (await until(ws, "computer.commands"))["cmds"][0]
                to_command.append((time.perf_counter() - t0) * 1000)
                assert c["line"] == "scroll 64 48 0 360" and c["mode"] == "dry-run"
                await ack(ws, c)
                report = await until(ws, "clock.report", cmd_id=c["cmd_id"])
                to_ack.append((time.perf_counter() - t0) * 1000)
                assert report["inf"] is not None
                await until(ws, "computer.label.updated", label="Listening")
                await asyncio.wait_for(s.job, 1)

    asyncio.run(run())
    print(
        f"\ninstant scroll: text->posted median {statistics.median(to_command):.1f} ms "
        f"(max {max(to_command):.1f}), text->acknowledged median {statistics.median(to_ack):.1f} ms "
        f"(max {max(to_ack):.1f}), network calls {len(net.calls)}"
    )
    assert net.calls == []
    assert statistics.median(to_command) < 50
    assert statistics.median(to_ack) < 50


def test_instant_runs_through_gate_and_mode(monkeypatch):
    NoNetwork(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            await send(ws, "input.text.append", text="next tab")
            safety = await until(ws, "computer.safety.finished")
            assert safety["outcome"] == "allow"  # control+tab is a safe navigation combo
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press control+tab" and c["mode"] == "background"
            await ack(ws, c)
            done = await until(ws, "task.updated", state="done")
            assert done["title"] == "next tab"
            await asyncio.wait_for(s.job, 1)

            # The gate's rules apply: dangerous text is denied, nothing is sent.
            await send(ws, "input.text.append", text='type "sudo rm -rf ~"')
            assert (await until(ws, "computer.safety.finished"))["outcome"] == "block"
            err = await until(ws, "error", code="instant")
            assert "did not run" in err["message"]
            await asyncio.wait_for(s.job, 1)
            assert not any(v == "type" for _, v, _ in s.acted)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_scroll_down_is_done_only_when_the_screen_moves(monkeypatch, mode):
    """Public benchmark: "scroll down" was reported done while the page stayed
    still. The client accepting the scroll is not enough: the next frames must
    show a change, else the task stops and says nothing moved."""
    NoNetwork(monkeypatch)

    async def scroll(ws, s, then_frame):
        await send(ws, "input.text.append", text="scroll down")
        c = (await until(ws, "computer.commands"))["cmds"][0]
        assert c["line"] == "scroll 64 48 0 360"
        await ack(ws, c)
        if then_frame is not None:
            await page_moved(ws, s, then_frame)

    async def run():
        async with client(mode) as (ws, s):
            s.cfg.app_response_timeout_s = 0.3
            # The page moved: a changed frame after the scroll.
            await scroll(ws, s, "gray")
            await until(ws, "task.updated", title="scroll down", state="done")
            await asyncio.wait_for(s.job, 2)
            # The page stayed still: the next frame is the same picture.
            await scroll(ws, s, "gray")
            err = await until(ws, "error", code="instant")
            assert "nothing on screen moved" in err["message"]
            await asyncio.wait_for(s.job, 2)
            assert s.stopped
            # No new frame at all: it cannot say it scrolled either.
            s.stopped.clear()
            await scroll(ws, s, None)
            err = await until(ws, "error", code="instant")
            assert "no new screen frame" in err["message"]
            await asyncio.wait_for(s.job, 2)
            assert s.stopped

    asyncio.run(run())


def test_dry_run_scroll_does_not_wait_for_the_screen(monkeypatch):
    NoNetwork(monkeypatch)

    async def run():
        async with client("dry-run") as (ws, s):
            await send(ws, "input.text.append", text="scroll down")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", title="scroll down", state="done")
            await asyncio.wait_for(s.job, 1)
            assert not s.stopped

    asyncio.run(run())


def test_again_repeats_the_last_scroll_and_click_uses_the_pointer(monkeypatch):
    NoNetwork(monkeypatch)

    async def run():
        async with client("drive") as (ws, s):
            await send(ws, "input.text.append", text="scroll down 2", pointer=dict(x=110, y=60))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "scroll 20 20 0 240" and c["mode"] == "drive"
            await ack(ws, c)
            await page_moved(ws, s, "gray")
            await asyncio.wait_for(s.job, 1)
            # No pointer with this request (typed): the frame centre.
            await send(ws, "input.text.append", text="a little more")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "scroll 64 48 0 120"
            await ack(ws, c)
            await page_moved(ws, s, "silver")
            await asyncio.wait_for(s.job, 1)
            assert not s.stopped
            # A typed "click" has no pointer: nothing is clicked.
            await send(ws, "input.text.append", text="click")
            assert "pointer" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(s.job, 1)
            await send(ws, "input.text.append", text="click", pointer=dict(x=110, y=60))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 20 20" and c["target"] == dict(x=20, y=20, display=7)
            await ack(ws, c)
            await asyncio.wait_for(s.job, 1)
            # Outside the frame: no click, a plain-words error.
            await send(ws, "input.text.append", text="click", pointer=dict(x=10, y=10))
            assert "pointer" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(s.job, 1)
            # A client refusal ends the instant task with its reason.
            await send(ws, "input.text.append", text="open Nonexistent App")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "Nonexistent"'
            await ack(ws, c, ok=False, error="open_not_found")
            assert "no app or folder" in (await until(ws, "error", code="instant"))["message"]

    asyncio.run(run())


def test_spoken_click_lands_at_the_pointer_from_push_to_talk(monkeypatch):
    """Voice: synthesized PCM and a fake recognizer, never the microphone."""
    NoNetwork(monkeypatch)

    async def run():
        async with client("dry-run", stt="fake:click") as (ws, s):
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 1200)  # a square wave, not silence
            await send(ws, "input.audio.end", pointer=dict(x=132, y=74))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 64 48" and c["mode"] == "dry-run"
            await ack(ws, c)
            await until(ws, "task.updated", title="click", state="done")

    asyncio.run(run())


def test_unmatched_text_still_goes_to_the_model(monkeypatch):
    built = []

    class Planner:
        name = "fake:test"
        timing = None

        async def stream(self, *a, **kw):
            yield 'done "ok"\n'

    def provider(*args, **kwargs):
        built.append(args[0])
        return Planner()

    monkeypatch.setattr("freefall.server.session.get_provider", provider)
    monkeypatch.setenv(
        "OPENAI_API_KEY", "test-key"
    )  # stand-in planner: no real key, but a task's start checks that one is set (missing_key)

    async def run():
        async with client("dry-run", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="find the cheapest flight")
            await until(ws, "computer.label.updated", label="Thinking")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])  # the model's done line
            await asyncio.wait_for(s.job, 3)
            # "again" with no scroll in the last 15 s is not instant either.
            await send(ws, "input.text.append", text="again")
            await until(ws, "computer.label.updated", label="Thinking")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await asyncio.wait_for(s.job, 3)

    asyncio.run(run())
    assert built == ["openai:gpt-6-luna", "openai:gpt-6-luna"]


@pytest.mark.parametrize(
    "request_text, expected_line, refusal, expected_err",
    [
        ("open Nonexistent App", 'open "Nonexistent"', "open_not_found", "no app or folder"),
        ("open example.com", 'open "https://example.com"', "open_not_found", "no app or folder"),
        # Public #923 with the lead's rule: an app name with a spoken full
        # stop stays an app, and a host keeps its https link.
        ("Open Notes.", 'open "Notes"', "open_not_found", "no app or folder"),
        ("Open Amazon.com.", 'open "https://Amazon.com"', "open_not_found", "no app or folder"),
        ("open YouTube", 'open "YouTube"', "off_target_app", "only acts in its target app"),
    ],
)
def test_open_refusals_stay_instant_and_never_call_planner(
    monkeypatch, request_text, expected_line, refusal, expected_err
):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text=request_text)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == expected_line
            await ack(ws, c, ok=False, error=refusal)
            err = await until(ws, "error", code="instant")
            assert expected_err in err["message"]
            await until(ws, "computer.label.updated", label="Listening")
            await asyncio.wait_for(s.job, 3)
            assert s.stopped

    asyncio.run(run())
    assert net.calls == []


@pytest.mark.parametrize(
    "text, expected_lines",
    [
        ("open Chrome", ['open "Google Chrome"']),
        ("chrome open chey", ['open "Google Chrome"']),
        ("in Chrome open YouTube", ['open "Google Chrome"', 'open "https://www.youtube.com"']),
        ("open YouTube in Chrome", ['open "Google Chrome"', 'open "https://www.youtube.com"']),
        ("open Chrome and go to YouTube", ['open "Google Chrome"', 'open "https://www.youtube.com"']),
        (
            "open Chrome and search YouTube and open it",
            ['open "Google Chrome"', 'open "https://www.youtube.com"'],
        ),
        ("open Gmail", ['open "https://mail.google.com"']),
        ("open Google", ['open "https://www.google.com"']),
        ("open ChatGPT", ['open "https://chatgpt.com"']),
        (
            "open YouTube and search best music",
            ['open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "in Chrome open YouTube and search best music",
            ['open "Google Chrome"', 'open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "search best music on YouTube",
            ['open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "play best music on YouTube",
            ['open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "open ChatGPT and ask best mobiles under 15k",
            ['open "https://chatgpt.com/?q=best+mobiles+under+15k"'],
        ),
        (
            "open ChatGPT in Chrome",
            ['open "Google Chrome"', 'open "https://chatgpt.com"'],
        ),
        (
            "open the YouTube in the Chrome",
            ['open "Google Chrome"', 'open "https://www.youtube.com"'],
        ),
        (
            "in the Chrome open the YouTube",
            ['open "Google Chrome"', 'open "https://www.youtube.com"'],
        ),
        (
            "in the Chrome, open the YouTube",
            ['open "Google Chrome"', 'open "https://www.youtube.com"'],
        ),
        (
            "open the YouTube in the Chrome and search best music",
            ['open "Google Chrome"', 'open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "open the YouTube in the Chrome and search for the best music",
            ['open "Google Chrome"', 'open "https://www.youtube.com/results?search_query=the+best+music"'],
        ),
        (
            "open ChatGPT and search what is the best and top five laptops",
            ['open "https://chatgpt.com/?q=what+is+the+best+and+top+five+laptops"'],
        ),
        (
            "please can you open the ChatGPT for me and ask top 5 laptops",
            ['open "https://chatgpt.com/?q=top+5+laptops"'],
        ),
        (
            "open ChatGPT and ask write a poem for me",
            ['open "https://chatgpt.com/?q=write+a+poem+for+me"'],
        ),
        ("hey crewdive open the Chrome right now", ['open "Google Chrome"']),
        ("ok please just open Gmail", ['open "https://mail.google.com"']),
        ("go ahead and open the Google", ['open "https://www.google.com"']),
        ("open the Chrome bro", ['open "Google Chrome"']),
        (
            "ask what is the best and top five laptops on the ChatGPT",
            ['open "https://chatgpt.com/?q=what+is+the+best+and+top+five+laptops"'],
        ),
        (
            "search best music on the YouTube",
            ['open "https://www.youtube.com/results?search_query=best+music"'],
        ),
        (
            "open ChatGPT and look up best laptops",
            ['open "https://chatgpt.com/?q=best+laptops"'],
        ),
        (
            "open YouTube and search AT&T plans",
            ['open "https://www.youtube.com/results?search_query=AT%26T+plans"'],
        ),
    ],
)
def test_v030_fast_browser_site_and_chatgpt_routing(text, expected_lines):
    intent = instant.match(text, platform="macos")
    assert intent is not None, text
    lines = instant.plan(intent, 1280, 800)
    assert lines == expected_lines
    for line in lines:
        assert isinstance(parse_line(line), Command), line


@pytest.mark.parametrize(
    "text",
    [
        "click the first video",
        "click the second video",
        "click the second link",
        "read this page",
        "what is on my screen",
        "open the link on the left",
        "delete this email",
        "search my files",
        "open YouTube and search `rm -rf /`",
        "open ChatGPT and ask hello; whoami",
        "open ChatGPT and ask hello && whoami",
        "open ChatGPT and ask a | cat /etc/passwd",
        "open YouTube and search $(id)",
        "open the YouTube in the Chrome and search $(id)",
        "open the YouTube in the Chrome and search foo; rm -rf /",
        "in Chrome open YouTube and click Sign in",
    ],
)
def test_v030_screen_dependent_and_injection_queries_return_none(text):
    assert instant.match(text, platform="macos") is None, text


def test_v030_live_prompt_includes_open_and_no_truncation():
    from freefall.live.agent import LIVE_PROMPT, TOOLS

    assert 'open "Notes"' in LIVE_PROMPT
    assert "COMPLETE multi-step instruction" in LIVE_PROMPT
    assert "NEVER answer verbally" in LIVE_PROMPT
    assert "dedup=true" in LIVE_PROMPT
    assert "click @400,200" in LIVE_PROMPT
    assert "FORBIDDEN" in LIVE_PROMPT
    task_tool = next(t for t in TOOLS if t.name == "task")
    assert "COMPLETE multi-step instruction" in task_tool.description


def test_v030_compound_open_stops_on_first_step_error(monkeypatch):
    NoNetwork(monkeypatch)
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive") as (ws, s):
            await send(ws, "input.text.append", text="in Chrome open YouTube")
            c1 = (await until(ws, "computer.commands"))["cmds"][0]
            assert c1["line"] == 'open "Google Chrome"'
            await ack(ws, c1, ok=False, error="open_failed")
            err = await until(ws, "error", code="instant")
            assert "open_failed" in err["message"]
            await asyncio.wait_for(s.job, 1)
            assert s.stopped and not s.acted

    asyncio.run(run())


def test_v030_live_hybrid_transcript_runs_and_dedups():
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.agent import LiveAgent, _safe_log_args, _safe_log_line
    from freefall.live.base import LiveEvent

    assert "<len=18>" in _safe_log_line('type "super-secret-value"')
    assert "<redacted>" in _safe_log_line("type super-secret-value")
    assert "super-secret-value" not in _safe_log_args({"lines": ['type "super-secret-value"']})

    class Clock:
        def __init__(self):
            self.t = 100.0

        def now(self):
            return self.t

    class FakeSession:
        def __init__(self, mode="drive"):
            self.clock = Clock()
            self.mode = mode
            self.platform = "macos"
            self.state = {"frontmost_app": "Finder"}
            self.target_app = None
            self.last_scroll = None
            self.calls = []
            self.emitted = []
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))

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
        backend = SimpleNamespace(
            full_duplex=False,
            send_text=AsyncMock(),
            send_tool_result=AsyncMock(),
        )
        agent = LiveAgent(s, backend, None, None)

        # Case 1: finalized transcript triggers hybrid open immediately, and follow-up
        # Gemini act() calls (full batch or URL-only subset) dedup cleanly.
        await agent._on_event(
            LiveEvent("transcript_in", text="open the YouTube in the Chrome and search best music", final=True)
        )
        await asyncio.gather(*list(agent.tasks))
        expected = [
            'open "Google Chrome"',
            'open "https://www.youtube.com/results?search_query=best+music"',
        ]
        assert s.calls == expected
        backend.send_text.assert_awaited_once()
        assert "Already executed" in backend.send_text.await_args.args[0]

        dup_full = await agent.tool_act(expected)
        dup_sub = await agent.tool_act([expected[1]])
        assert dup_full.get("ok") is True and dup_full.get("dedup") is True
        assert dup_sub.get("ok") is True and dup_sub.get("dedup") is True
        assert s.calls == expected

        # Turn completes -> next utterance works without needing an activity event.
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="open the ", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="ChatGPT and ask top 5 laptops", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="", final=True))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls == expected + ['open "https://chatgpt.com/?q=top+5+laptops"']

        # After dedup window expires, repeating the same command runs again.
        s.clock.t += 10.0
        await agent._on_event(LiveEvent("turn_complete"))
        await agent._on_event(LiveEvent("transcript_in", text="open Gmail", final=False))
        await agent._on_event(LiveEvent("transcript_out", text="Sure, opening Gmail!"))
        await asyncio.gather(*list(agent.tasks))
        assert s.calls[-1] == 'open "https://mail.google.com"'

        # Guide mode never executes hybrid open commands.
        sg = FakeSession(mode="guide")
        bg = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=AsyncMock())
        ag = LiveAgent(sg, bg, None, None)
        await ag._on_event(LiveEvent("transcript_in", text="open Gmail", final=True))
        await asyncio.gather(*list(ag.tasks))
        assert sg.calls == []

    asyncio.run(run())


def test_v030_gemini_empty_finished_transcription_emits_final():
    from freefall.live.gemini import GeminiLiveBackend
    from freefall.providers.base import ProviderError

    class Stub:
        def __init__(self, msgs):
            self.msgs = list(msgs)

        async def recv_message(self):
            if not self.msgs:
                raise ProviderError("closed")
            return self.msgs.pop(0)

    b = GeminiLiveBackend(api_key="k")
    b.session = Stub(
        [
            {"serverContent": {"inputTranscription": {"text": "open Gmail"}}},
            {"serverContent": {"inputTranscription": {"finished": True}}},
        ]
    )

    async def run():
        return [e async for e in b.events() if e.kind == "transcript_in"]

    evs = asyncio.run(run())
    assert [(e.text, e.final) for e in evs] == [("open Gmail", False), ("", True)]


def test_v030_wiresink_routes_urls_to_last_opened_browser(monkeypatch):
    from freefall.server.dispatch import WireSink, macos_open_url_in_browser
    from freefall.types import Frame

    opened = []

    def fake_opener(browser, url, background=False):
        opened.append((browser, url, background))
        return True, None

    # Allowlist and scheme guards refuse bad values without spawning subprocess.
    assert macos_open_url_in_browser("NotABrowser", "https://example.com") == (False, "open_failed")
    assert macos_open_url_in_browser("Google Chrome", "file:///etc/passwd") == (False, "open_invalid_url")
    assert macos_open_url_in_browser("Google Chrome", "javascript:alert(1)") == (False, "open_invalid_url")

    async def run():
        async with client("drive") as (ws, s):
            s.browser_opener = fake_opener
            s.target_app = None
            s.platform = "macos"
            sink = WireSink(s)
            frame = Frame(b"", 1280, 800, s.clock.now(), seq=1)

            async def auto_ack_open():
                c = (await until(ws, "computer.commands"))["cmds"][0]
                assert c["line"] == 'open "Google Chrome"'
                await ack(ws, c)

            t = asyncio.create_task(auto_ack_open())
            s.cmd_id = "c_1"
            res1 = await sink.execute(parse_line('open "Google Chrome"'), frame)
            await t
            assert res1.error is None
            assert s.last_opened_browser == "Google Chrome"

            # Next HTTPS URL routes to Google Chrome directly via browser_opener.
            s.cmd_id = "c_2"
            res2 = await sink.execute(
                parse_line('open "https://www.youtube.com/results?search_query=best+music"'), frame
            )
            assert res2.error is None
            assert opened == [("Google Chrome", "https://www.youtube.com/results?search_query=best+music", False)]

            # Background mode passes background=True.
            s.mode = "background"
            s.cmd_id = "c_3"
            res3 = await sink.execute(parse_line('open "https://chatgpt.com/?q=top+5+laptops"'), frame)
            assert res3.error is None
            assert opened[-1] == ("Google Chrome", "https://chatgpt.com/?q=top+5+laptops", True)

            # target_app set or dry-run never bypasses client via browser_opener.
            s.target_app = "Safari"
            s.cmd_id = "c_4"

            async def auto_ack_safari():
                c = (await until(ws, "computer.commands"))["cmds"][0]
                await ack(ws, c)

            t2 = asyncio.create_task(auto_ack_safari())
            await sink.execute(parse_line('open "https://www.google.com"'), frame)
            await t2
            assert len(opened) == 2

    asyncio.run(run())
