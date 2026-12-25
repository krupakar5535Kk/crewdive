"""The always-on live session: one realtime model hears the user and watches
the screen; its function calls become Freefall line commands.

    mic PCM ──────────────┐
    screen frames (≤fps) ─┼─> LiveBackend (Gemini Live / OpenAI Realtime / Qwen)
                          │         │ tool calls          │ transcripts, audio
                          │         v                     v
                          │   act / find / check / say / task   -> client bubble, speaker
                          │     │      │      │            └─ delegate -> planner loop
                          │     │      │      └─ Decider (Decisions API)
                          │     │      └─ Resolver: AX tree -> grounding model
                          │     └─ Session.live_act -> safety gate -> computer.commands
"""

from __future__ import annotations

import asyncio
from asyncio import to_thread as _to_thread
import json
import re
import sys
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image, ImageChops

from .. import draw, episodes, instant
from ..app_index import discover_canonical_apps, resolve_app
from ..audio.utterance import is_stop
from ..commands import POINTER, VERB_ALIASES, Command, Rejected, parse_line, quote
from ..decide.base import Question
from ..mac_control import parse_ax_click, parse_voice_confirm
from ..mac_general import (
    FOCUS_AMBIGUOUS_PROMPT,
    FileAction,
    WindowAction,
    is_destructive_menu_path,
    parse_file_command,
    parse_menu_command,
    parse_window_command,
    run_file_action,
    run_menu_action,
    run_window_action,
)
from ..ocr_ground import warmup_ocr_async
from ..redact import redact
from ..types import Frame, ToolSpec
from ..typing_engine import (
    CONFIRMED_EDITABLE,
    CONFIRMED_SECURE,
    DEFAULT_PASTE_SETTLE_S,
    MacPasteboard,
    TypingIntent,
    UNVERIFIED_WEB_OR_UNKNOWN,
    alternate_strategy,
    choose_strategy,
    classify_focus,
    parse_typing_command,
    verify_type_landed,
    write_ax_value_focused,
)
from ..ui_aliases import clear_turn_blocklist, evict_last_alias, parse_negative_correction
from ..user_shortcuts import UserShortcut, match_shortcut, plan_shortcut
from .base import PER_MINUTE, LiveBackend, LiveEvent, Usage
from .resolve import Found, Resolver


def _log(msg: str) -> None:
    """Write unbuffered diagnostic lines to stderr (Freefall.app keeps stderr in brain.log)."""
    print(msg, file=sys.stderr, flush=True)


LIVE_PROMPT = f"""You are Freefall, a whole-Mac voice and screen assistant on the user's {"Windows PC" if sys.platform == "win32" else "Mac"}. You hear the user live and see their screen as a video (about one frame per second; the newest frame is the current screen).

Act with tools immediately whenever the request asks to open/switch any app, visit a site, search, click a menu-bar item, snap/move/hide a window, find/open/create a user file or folder, type/dictate text, press shortcuts, scroll, click, control volume/media, or navigate — NEVER answer verbally ("Sure, opening...") without calling a tool first. For any unfamiliar Mac instruction not handled automatically, call `act` or `task(op="delegate", text=<complete verbatim user instruction>)` immediately. Harmless steps need no permission. Keep spoken replies to one short natural sentence (under ~12 words when confirming an action) and never read out coordinates or typed text.

Tools:
- act(lines): run Freefall command lines in order, one per item:
    open "Notes"       open "https://..."
    click @"target"    double @"target"    move @"target"    scroll @"target" 0 5
    type "hello"       press return        press {"ctrl" if sys.platform == "win32" else "cmd"}+c       press {"ctrl" if sys.platform == "win32" else "cmd"}+v       wait 300
  FORBIDDEN in act(lines): NEVER write `click @400,200` / `click @(400, 200)` / `@x,y`, NEVER write `click x=415 y=82`, NEVER write raw `click X Y` without a find ref, NEVER write shell flags like `open -a Foo` (always write `open "Foo"`), NEVER write shell commands, NEVER invent verbs. Write brackets literally: `press cmd+[` (NOT `cmd+bracketleft`).
  App vs UI rule: When the user says "open <AppName>" without "chat"/"tab"/"link"/"sidebar", ALWAYS call `open "<AppName>"` for the macOS app — NEVER click a chat/history item on the current webpage that shares the name.
  Prefer open for apps and sites (one fast step): e.g. open "Notes", open "Claude" (or open "https://claude.ai/" if absent), open "Google Chrome" then open "https://www.youtube.com/results?search_query=best+music". Never use Spotlight/clicking Dock when open works.
  If a tool returns dedup=true ("already executed"), do NOT retry, re-type, or open duplicate tabs — just confirm briefly.
  If a click returns ambiguous=true with `choices`, ask the user that short question naming those options immediately — do NOT guess or retry blindly.
  If `type` or `press return` is denied with "focused element is unknown", STOP retrying it in a loop! Either click the visible input box once (`click @"input field"`) or ask the user once to focus it or say yes to continue.
  @"target" is a short description of a visible element ("search field", "Search button", "Ask anything"); Freefall locates it via Accessibility first. A ref from find (`click @t1` — always include `@` or reuse the exact ref returned by find) also works. Never write raw `@x,y` or `x=.. y=..` coordinates.
  To fill a field: click @"the field", then type "text", then press return if it should submit.
- find(target): check whether an element exists and where; returns a ref like t1 (pass it as `click @t1`).
- check(question): yes/no question about the current screen, answered by a fast verifier. Use it to confirm an outcome instead of guessing.
- say(text): show a short message on screen (for things the user must read).
- draw(lines): draw on the user's screen to show where, never acting, one line per item:
    circle @"target" 30    step 1 @"target" "Type here"    label @"target" "This one"    arrow 40 40 @"target"
    answer "a written answer with details"    clear
  @"target" becomes the target's centre. Drawings fade after a few seconds; Esc clears them.
- task(op, text): op "delegate" hands long or multi-step cross-app/visual jobs to the planner (always pass the user's COMPLETE multi-step instruction verbatim — never truncate e.g. "open Notes, copy the text in Antigravity, and open Claude AI" down to "open Notes"), "add" notes a task for later, "status" lists tasks, "stop" stops the delegated job.

If a tool fails, fix it once or tell the user in a few words. If the user corrects you, follow the correction. Spelled letters ("J E V") mean that exact word."""

INSTANT_DEDUP_S = 6.0
HYBRID_VAD_SILENCE_S = 0.90
PENDING_CONFIRM_TTL_S = 15.0
PREWARM_COOLDOWN_S = 0.50
RESOLVE_WAIT_IDLE_S = 0.50
RESOLVE_WAIT_AFTER_ACT_S = 1.50
RESOLVE_SETTLE_WINDOW_S = 2.0
HYBRID_TAB_KEYS = frozenset({("control", "tab"), ("control", "shift", "tab")})
_TYPE_ARG_RX = re.compile(r'^(type\s+)"(?:\\.|[^"\\])*"', re.I)
_TYPE_ANYWHERE_RX = re.compile(r'\b(type|dictate|write|find)\s+"((?:\\.|[^"\\])*)"', re.I)
_SPOKEN_TYPE_RX = re.compile(r"^\s*(?:type|write|dictate|enter\s+text)\s+.+$", re.I)
_BAD_AT_COORD_RX = re.compile(
    r"^\s*(?:click|double|double_click|right_click|move|hover|scroll)\s+@\(?\s*(-?\d+)\s*,\s*(-?\d+)\s*\)?",
    re.I,
)
_BAD_KV_COORD_RX = re.compile(
    r"^\s*(?:click|double|double_click|right_click|move|hover|scroll)\s+x\s*=\s*(-?\d+)\s*,?\s*y\s*=\s*(-?\d+)",
    re.I,
)
_BARE_REF_RX = re.compile(
    r"^\s*(click|double|double_click|right_click|move|hover|focus|press|scroll|point)\s+(t\d+)\b(.*)$",
    re.I,
)
_OPEN_FLAG_A_RX = re.compile(r"^\s*open\s+-a\s+", re.I)
_PREWARM_APP_RX = re.compile(r"\b(?:open|switch|launch|go\s+to|focus)\b", re.I)
_PREWARM_CLICK_RX = re.compile(r"\b(?:click|tap|press|find|search|select|hit|button|box|field|bar)\b", re.I)
_DEPENDENT_AFTER_TYPE_DENY_PREFIXES = (
    "press return",
    "press enter",
    "press cmd+return",
    "press ctrl+return",
    "type ",
    "send",
)
_PROTECTED_CONFIRM_WORDS = (
    "password",
    "secure",
    "keychain",
    "credential",
    "payment",
    "otp",
    "card",
    "secret",
    "token",
    "bank",
    "auth",
)


@dataclass(frozen=True)
class PendingConfirm:
    action_cmd: str
    target_app: str | None
    expires_at: float
    reason: str
    epoch: int
    kind: str = "confirm"
    text: str | None = None


def _is_dependent_after_type_denial(batch: tuple[str, ...]) -> bool:
    for line in batch:
        low = line.strip().lower()
        if any(low.startswith(p) for p in _DEPENDENT_AFTER_TYPE_DENY_PREFIXES):
            return True
    return False


def _classify_confirmable_denial(resolved: str, status: str) -> tuple[str, str] | None:
    """Classify a denied command eligible for follow-up voice yes/no (never secure/auth)."""
    low_s = (status or "").lower()
    if any(tok in low_s for tok in _PROTECTED_CONFIRM_WORDS):
        return None
    low_r = (resolved or "").strip().lower()
    if "quits or closes" in low_s or low_r in ("press cmd+w", "press cmd+q", "press control+w", "press alt+f4"):
        return ("close", "quits or closes")
    if "focused element is unknown" in low_s and low_r.startswith("type "):
        return ("type", "unverified_web_box")
    if "delete" in low_s:
        return ("delete", "delete")
    if "send" in low_s:
        return ("send", "send")
    if "not confirmed" in low_s and not low_r.startswith("type "):
        return ("confirm", "not confirmed")
    return None


def _error_code_from_err(err: str, skip: str = "none") -> str:
    if skip in (
        "secure_blocked",
        "auth_gated",
        "confirm_required",
        "stale_turn",
        "unverified",
        "ambiguous",
        "correction_evicted",
        "dry_run",
        "unavailable",
        "no_match",
        "click_target_not_found",
        "click_failed",
        "cancelled",
    ):
        return skip
    low = (err or "").lower()
    if not low or low == "none":
        return "none"
    if "keyerror" in low:
        return "key_error"
    if "skipped:" in low:
        return "skipped_after_deny"
    if "focused element is unknown" in low:
        return "focus_unknown"
    if "quits or closes" in low or "not confirmed" in low:
        return "denied_confirm"
    if "could not find" in low:
        return "not_found"
    if "not a command" in low or "invalid format" in low:
        return "bad_command"
    if "password" in low or "secure" in low or "protected" in low:
        return "secure_blocked"
    if "login" in low or "payment" in low:
        return "auth_gated"
    return "error"


def _is_multi_step_claim_bypass(ev: LiveEvent, claimed_winner: str = "") -> bool:
    """Allow >=3-line continuations and rapid follow-up type/press after an app open."""
    if ev.name != "act":
        return False
    raw = ev.args.get("lines")
    if isinstance(raw, str):
        lines = [l.strip() for l in raw.splitlines() if l.strip()]
    elif isinstance(raw, (list, tuple)):
        lines = [l.strip() for l in raw if isinstance(l, str) and l.strip()]
    else:
        return False
    if len(lines) >= 3:
        return True
    # Rapid back-to-back flow: "open notes" -> "type hello" -> "press enter"
    # must never be swallowed by the tier1_app claim lock.
    if (
        claimed_winner == "tier1_app"
        and lines
        and all(l.lower().startswith(("type ", "press ", "hotkey ")) for l in lines)
    ):
        return True
    return False


FOCUS_UNKNOWN_HINT = (
    "STOP retrying type/press enter in a loop. Click the visible input box once "
    '(using click @"field" or a find ref) or ask the user once to focus it or say yes to continue.'
)


def _safe_log_line(line: str) -> str:
    """Redact typed text payloads and secrets before writing to brain.log."""
    raw = (line or "").replace("\n", " ").strip()
    cleaned = _TYPE_ARG_RX.sub(lambda m: f"{m.group(1)}<len={len(raw) - len(m.group(1)) - 2}>", raw)
    if cleaned == raw:
        cleaned = _SPOKEN_TYPE_RX.sub("type <redacted>", raw)
    return redact(cleaned)[:160]


def _sanitize_error(err: str) -> str:
    """Mask quoted text payloads in `type`, `dictate`, `write`, `find` errors for brain.log."""
    if not err:
        return "none"
    cleaned = _TYPE_ANYWHERE_RX.sub(lambda m: f"{m.group(1)} <len={len(m.group(2))}>", str(err).replace("\n", " "))
    return redact(cleaned)[:180]


def _safe_log_args(args: dict[str, Any]) -> str:
    safe: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if k == "lines" and isinstance(v, list):
            safe[k] = [_safe_log_line(str(item)) for item in v[:12]]
        elif k == "lines" and isinstance(v, str):
            safe[k] = [_safe_log_line(item) for item in v.splitlines()[:12] if item.strip()]
        else:
            safe[k] = redact(str(v).replace("\n", " "))[:120]
    return json.dumps(safe, ensure_ascii=False)[:260]


def _is_open_only(lines: tuple[str, ...]) -> bool:
    return bool(lines) and all(line.strip().lower().startswith("open ") for line in lines)


ACT_LINE_LIMIT = 12
OUT_RATE = 24_000  # the agent's voice, PCM16 mono, to the client
# Agent voice counts as still playing this long after its estimated end:
# the client starts playing a little after the audio arrives here.
PLAYBACK_SLACK_S = 1.0
NOT_PLAYING = float("-inf")
BARGED_IN = "stopped: the user started talking over you"
HEARD_STOP = "refused: the user said stop; nothing runs until they ask again"

TOOLS = [
    ToolSpec(
        "act",
        (
            'Run Freefall command lines in order: open "Notes", open "https://...", click @"target", '
            'double @"target", type "hello", press return, press cmd+c, press cmd+v, scroll @"target" 0 5, wait 300. '
            "NEVER use `click @400,200` / `@x,y`, shell commands, or invented verbs."
        ),
        {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One command per item, at most {ACT_LINE_LIMIT} per call.",
                }
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "find",
        "Locate a visible UI element by description. Returns a ref (t1, t2...) for act, or found=false.",
        {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    ToolSpec(
        "check",
        "Ask a fast verifier a yes/no question about the current screen, e.g. 'Does the result list show Jev?'.",
        {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    ),
    ToolSpec(
        "say",
        "Show a short message to the user on screen.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "draw",
        'Draw on the user\'s screen to show where (circle, arrow, step badge, label, answer card, clear). Never acts. Use @"description" for a place.',
        {
            "type": "object",
            "properties": {
                "lines": {"type": "array", "items": {"type": "string"}, "description": "One draw line per item."}
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "task",
        "Task list and delegation. op: delegate (pass the COMPLETE multi-step instruction verbatim — never truncate it), add, status, stop.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["delegate", "add", "status", "stop"]},
                "text": {"type": "string"},
            },
            "required": ["op"],
        },
    ),
]

_VERB = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?([A-Za-z_]+)\b")
REF = re.compile(r'(?:(?<=^)|(?<=[\s(,]))@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)\b)')
# Lines whose @"target" / @tN become coordinates: pointer actions, and
# Guide's `point` (it shows a place, never acts), whose target is only the
# word right after it: `point "instruction"` is text and stays verbatim.
REF_VERBS = POINTER | {"point"}
RAW_TOLERANCE_PX = 16


@dataclass
class LiveMetrics:
    started_t: float = 0.0
    frames_sent: int = 0
    frames_skipped: int = 0
    crops_sent: int = 0
    audio_s: float = 0.0
    tool_calls: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    decisions: int = 0
    decision_tokens: int = 0
    interrupts: int = 0
    errors: list[str] = field(default_factory=list)
    speech_events: list[tuple[float, bool]] = field(default_factory=list)


def voiced(pcm: bytes, threshold: float = 0.01) -> bool:
    """Cheap energy check on PCM16LE (RMS over full scale)."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2][:4800])  # first 100 ms is plenty
    if not a:
        return False
    return math.sqrt(sum(x * x for x in a[::4]) / len(a[::4])) / 32768 > threshold


def diff_box(
    prev: Image.Image | None, cur: Image.Image, threshold: int = 24
) -> tuple[float, tuple[int, int, int, int] | None]:
    """(changed fraction 0..1, bounding box in `cur` pixels) between frames."""
    if prev is None or prev.size != cur.size:
        return 1.0, (0, 0, cur.width, cur.height)
    w = 160
    h = max(1, round(cur.height * w / cur.width))
    a = prev.convert("L").resize((w, h))
    b = cur.convert("L").resize((w, h))
    d = ImageChops.difference(a, b).point(lambda v: 255 if v > threshold else 0)
    box = d.getbbox()
    if box is None:
        return 0.0, None
    sx, sy = cur.width / w, cur.height / h
    full = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx) + 1, int(box[3] * sy) + 1)
    frac = (box[2] - box[0]) * (box[3] - box[1]) / (w * h)
    return frac, full


QUEUED_AFTER_DENY = "skipped: an earlier action was denied, so this one did not run"

# Outcome words that mean the line did not run. They also appear inside text
# the user asked to type, so only the outcome is inspected, never the command.
_ACT_FAIL = ("denied", "error", "skipped", "busy", "refused")


def _escaped(text: str, i: int) -> bool:
    """Whether the quote at text[i] is escaped: an odd run of backslashes
    before it. quote() writes a name ending in a backslash as two backslashes
    and then the closing quote, which is not escaped."""
    n = 0
    while i - n - 1 >= 0 and text[i - n - 1] == "\\":
        n += 1
    return n % 2 == 1


def _trailing_group(text: str) -> str | None:
    """The text inside the last balanced parenthesis group at the end of
    `text`, or None. Parentheses inside double-quoted text (element names,
    typed text; inner quotes are backslash-escaped) do not count."""
    if not text.endswith(")"):
        return None
    depth, quoted = 0, False
    for i in range(len(text) - 1, -1, -1):
        c = text[i]
        if c == '"' and not _escaped(text, i):
            quoted = not quoted
        elif quoted:
            continue
        elif c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                return text[i + 1 : -1]
    return None


def act_denied(status: str) -> bool:
    """True when one `act` or `draw` result says the safety gate or the user
    denied that line: a bare `denied: ...` or the brain's trailing
    `(denied: ...)` group."""
    text = (status or "").strip()
    if text.startswith("denied"):
        return True
    return (_trailing_group(text) or "").startswith("denied")


def act_failed(status: str) -> bool:
    """True when one `act` result says that line did not run.

    A result is either a bare outcome (`busy: ...`, `denied: ...`) or a command
    plus the outcome the brain appends (`type "busy" (ok)`,
    `click 1 2 (denied: risk 1.00 (not confirmed))`).
    """
    text = (status or "").strip()
    if not text or text == "no result":
        return True
    # Only the brain's own trailing group counts: a reason can quote an
    # element name such as button "Send (ok)", which must never read as ok.
    outcome = _trailing_group(text)
    if outcome is None or not outcome.startswith((*_ACT_FAIL, "ok", "pointer ")):
        # No outcome group the brain wrote (bare "busy: ...", or a status
        # that cannot be read): fail closed, so it never lets a batch go on.
        return not text.endswith("(ok)")
    if outcome.startswith("ok"):
        return False
    if outcome.startswith("pointer "):
        kind = outcome.split()[1].rstrip(",") if len(outcome.split()) > 1 else ""
        return kind not in {"done", "pressed"}
    return outcome.startswith(_ACT_FAIL)


class LiveAgent:
    def __init__(
        self,
        session,
        backend: LiveBackend,
        resolver: Resolver,
        decider,
        *,
        crop_below: float = 0.3,
        keepalive_s: float = 60.0,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        burst_s: float = 2.0,
        speak: bool = False,
    ):
        self.s = session
        self.backend = backend
        self.resolver = resolver
        self.decider = decider
        self.crop_below = crop_below
        self.keepalive_s = keepalive_s
        # Frame pacing (LiveKit-style): the backend's max fps while the user
        # speaks or the agent acts, one frame per `idle_gap_s` otherwise.
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        # For `burst_s` after an act line ran, changed frames go out at the
        # backend's `burst_fps` (public #71): the next step usually depends
        # on what the action just changed on screen.
        self.burst_s = burst_s
        # Spoken replies are opt-in: the model's voice goes to the client only
        # when it asked for it (live.start speak: true); transcripts always do.
        self.speak = speak
        self.last_voice_t = -1e9
        self.last_tool_t = -1e9
        self.trace: list[dict[str, Any]] = []
        self.metrics = LiveMetrics()
        self.refs: dict[str, Found] = {}
        self.tasks: set[asyncio.Task] = set()
        self._tool_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_calls: set[str] = set()
        # Answers to finished calls by id (the newest 64): a call the
        # server delivers again, after a reconnect, gets its answer again
        # and never runs a second time.
        self._answered: dict[str, dict] = {}
        self.repeated_calls = 0
        self.loops: list[asyncio.Task] = []
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self.act_lock = asyncio.Lock()
        # Bumped when an act or draw line is denied. A call queued behind the
        # denied one (waiting on act_lock) sees it change and does not run.
        self.denials = 0
        self.last_act_t: float | None = None
        self.agent_text = ""
        self.user_text = ""
        self.closed = False
        # Full-duplex models (gemini-live-duplex-1) send no `interrupted` and
        # cancel no tool calls: the agent does both when the user talks.
        self.duplex = getattr(backend, "full_duplex", False) is True
        self.playing_until = NOT_PLAYING  # session clock: estimated end of the voice sent
        self._barged: set[str] = set()  # call ids cancelled by a barge-in
        # Set by a spoken "stop" until the user speaks again: the agent's
        # voice is dropped and its tool calls (duplex ones come late) refused.
        self.heard_stop = False
        # Hybrid instant fast-path state: dedup recent open commands (6 s) and
        # same-turn executed commands (so Gemini never double-types or double-opens).
        self._recent_open_lines: list[tuple[float, str]] = []
        self._turn_executed_sigs: set[tuple[str, ...]] = set()
        self._instant_checked_utterance = False
        # Per-turn streaming audio telemetry (redacted, metadata only).
        self._audio_turn_id = 0
        self._audio_chunks = 0
        self._audio_bytes = 0
        self._audio_last_t: float | None = None
        self._audio_dt_ms: list[float] = []
        self._last_frontmost_app: str | None = None
        # Turn epoch / Tier-1 claim lock / single-line redacted turn_trace state.
        self._turn_epoch = 0
        self._turn_trace_id = 0
        self._claimed_turn_epoch: int | None = None
        self._claimed_winner = ""
        self._turn_t0: float | None = None
        self._pending_confirm: PendingConfirm | None = None
        self._last_denied_kind = ""
        self._last_turn_meta: dict[str, Any] = {}
        self._last_prewarm_t = -1e9
        self._speculative_frontmost: str | None = None
        cfg = getattr(session, "cfg", None)
        # Opt-in client audioStreamEnd backstop; default False on gemini-live-1
        # where server silenceDurationMs is already 300 ms.
        raw_end = getattr(cfg, "live_hybrid_vad_end", False)
        self.hybrid_vad_end = raw_end is True
        raw_sil = getattr(cfg, "live_hybrid_vad_silence_s", HYBRID_VAD_SILENCE_S)
        self.hybrid_vad_silence_s = (
            max(0.90, float(raw_sil))
            if isinstance(raw_sil, (int, float)) and not isinstance(raw_sil, bool)
            else HYBRID_VAD_SILENCE_S
        )

    # ---------------------------------------------------------------- context & telemetry
    def _frontmost_app(self) -> str | None:
        state = getattr(self.s, "state", None)
        if not isinstance(state, dict):
            return None
        front = state.get("frontmost_app")
        if isinstance(front, str) and front.strip():
            return front.strip()
        return None

    def _context_suffix(self) -> str:
        parts = []
        mode = getattr(self.s, "mode", None)
        if isinstance(mode, str) and mode.strip():
            parts.append(f"mode={mode.strip()}")
        front = self._frontmost_app()
        if front:
            parts.append(f"frontmost={front}")
        return f"\n\n[Freefall context] {' '.join(parts)}" if parts else ""

    def _record_audio_chunk(self, nbytes: int) -> None:
        now_m = time.monotonic()
        chunks = getattr(self, "_audio_chunks", 0)
        if chunks == 0:
            self._audio_turn_id = getattr(self, "_audio_turn_id", 0) + 1
            self._audio_bytes = 0
            self._audio_dt_ms = []
            self._audio_last_t = now_m
        else:
            last_t = getattr(self, "_audio_last_t", None)
            if last_t is not None:
                dt_list = getattr(self, "_audio_dt_ms", None)
                if dt_list is None:
                    dt_list = []
                    self._audio_dt_ms = dt_list
                if len(dt_list) < 512:
                    dt_list.append(max(0.0, (now_m - last_t) * 1000.0))
            self._audio_last_t = now_m
        self._audio_chunks = chunks + 1
        self._audio_bytes = getattr(self, "_audio_bytes", 0) + int(nbytes)

    def _emit_audio_stats_and_reset(self, reason: str) -> None:
        chunks = getattr(self, "_audio_chunks", 0)
        if chunks > 0:
            dts = sorted(getattr(self, "_audio_dt_ms", None) or [])
            if dts:
                p50 = round(dts[len(dts) // 2], 1)
                p95 = round(dts[min(len(dts) - 1, int((len(dts) - 1) * 0.95))], 1)
                mx = round(dts[-1], 1)
            else:
                p50 = p95 = mx = 0.0
            tid = getattr(self, "_audio_turn_id", 0)
            nbytes = getattr(self, "_audio_bytes", 0)
            _log(
                f"audio_stats turn={tid} chunks={chunks} bytes={nbytes} "
                f"dt_p50_ms={p50} dt_p95_ms={p95} dt_max_ms={mx} "
                f"prebuf_ms=240 rate_in={OUT_RATE} rate_out=48000 reason={reason}"
            )
        self._audio_chunks = 0
        self._audio_bytes = 0
        self._audio_last_t = None
        self._audio_dt_ms = []

    # ---------------------------------------------------------------- lifecycle
    def _bump_turn_epoch(self, reason: str = "") -> int:
        epoch = getattr(self, "_turn_epoch", 0) + 1
        self._turn_epoch = epoch
        self._claimed_turn_epoch = None
        self._claimed_winner = ""
        clock = getattr(self.s, "clock", None)
        self._turn_t0 = clock.now() if clock is not None else time.monotonic()
        if reason == "vad_start":
            clear_turn_blocklist()
        return epoch

    def _is_stale(self, epoch: int | None) -> bool:
        return epoch is not None and epoch != getattr(self, "_turn_epoch", 0)

    def _claim_turn(self, epoch: int, winner: str) -> None:
        self._claimed_turn_epoch = epoch
        self._claimed_winner = winner

    def _emit_turn_trace(
        self,
        winner: str,
        *,
        t1_ms: int = 0,
        t2_ms: int = 0,
        t3_ms: int = 0,
        total_ms: int | None = None,
        skip: str = "none",
        type_mode: str = "none",
        focus_state: str = "none",
        verified: str = "none",
        ax_ms: int = 0,
        ocr_ms: int = 0,
        gate_ms: int = 0,
        inject_ms: int = 0,
        route: str = "",
        intent_class: str = "none",
        ok: bool | None = None,
        error_code: str = "none",
        is_negative_feedback: bool = False,
        chars: int = 0,
    ) -> None:
        tid = getattr(self, "_turn_trace_id", 0) + 1
        self._turn_trace_id = tid
        if total_ms is None:
            t0 = getattr(self, "_turn_t0", None)
            clock = getattr(self.s, "clock", None)
            if t0 is not None and clock is not None:
                total_ms = max(0, round((clock.now() - t0) * 1000))
            else:
                total_ms = max(0, int(t1_ms) + int(t2_ms) + int(t3_ms))
        _log(
            f"turn_trace turn={tid} winner={winner} t1_ms={int(t1_ms)} "
            f"t2_ms={int(t2_ms)} t3_ms={int(t3_ms)} total_ms={int(total_ms)} "
            f"skip={skip} type_mode={type_mode} focus_state={focus_state} verified={verified} "
            f"ax_ms={int(ax_ms)} ocr_ms={int(ocr_ms)} gate_ms={int(gate_ms)} inject_ms={int(inject_ms)}"
        )
        if getattr(self.s, "live", None) is self and not getattr(self.s, "local", False):
            ep_ok = (skip in ("none", "dedup", "claimed_by_tier1", "dry_run")) if ok is None else bool(ok)
            ep_err = error_code if error_code != "none" else _error_code_from_err("", skip=skip)
            ep_chars = chars if chars > 0 else len((getattr(self, "user_text", "") or "").strip())
            episodes.record_episode(
                turn_id=tid,
                winner=winner,
                route=route or winner,
                app=self._frontmost_app(),
                intent_class=intent_class,
                t1_ms=t1_ms,
                t2_ms=t2_ms,
                t3_ms=t3_ms,
                total_ms=total_ms,
                ax_ms=ax_ms,
                ocr_ms=ocr_ms,
                gate_ms=gate_ms,
                inject_ms=inject_ms,
                focus_state=focus_state,
                type_mode=type_mode,
                verified=verified,
                ok=ep_ok,
                error_code=ep_err,
                is_negative_feedback=is_negative_feedback,
                chars=ep_chars,
            )

    def _maybe_speculative_prewarm(self, partial_text: str) -> None:
        """Debounced, read-only pre-warm on `final=False` partial transcripts (never acts)."""
        text = (partial_text or "").strip()
        if len(text) < 4:
            return
        now = time.monotonic()
        if now - getattr(self, "_last_prewarm_t", -1e9) < PREWARM_COOLDOWN_S:
            return
        self._last_prewarm_t = now
        self._speculative_frontmost = self._frontmost_app()
        if _PREWARM_APP_RX.search(text):
            try:
                discover_canonical_apps()
            except Exception:
                pass
        if _PREWARM_CLICK_RX.search(text):
            try:
                warmup_ocr_async()
            except Exception:
                pass

    async def start(self) -> None:
        self._last_frontmost_app = self._frontmost_app()
        warmup_ocr_async()
        await self.backend.connect(LIVE_PROMPT + self._context_suffix(), TOOLS)
        self.metrics.started_t = self.s.clock.now()
        self.loops = [
            asyncio.create_task(self._events()),
            asyncio.create_task(self._frames()),
            asyncio.create_task(self._audio()),
        ]

    async def close(self) -> None:
        self.closed = True
        self.cancel_tools()
        # A provider disconnect initiates shutdown from the event loop task itself.
        others = [t for t in self.loops if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        await self.backend.close()

    def cancel_tools(self) -> list[asyncio.Task]:
        """Cancel the running tool calls and return them, so a caller can wait
        until they have let go of the session. The calling task is left
        alone: `task stop` is itself a tool and has to finish Session.stop
        and send its reply."""
        caller = asyncio.current_task()
        cancelled = [t for t in list(self.tasks) if t is not caller and not t.done()]
        for t in cancelled:
            t.cancel()
        return cancelled

    def feed_audio(self, pcm: bytes) -> None:
        """Client mic PCM16 24 kHz. Never blocks the receive loop."""
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------- pumps
    async def _audio(self) -> None:
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            self.metrics.audio_s += len(pcm) / 2 / 24000
            now = self.s.clock.now()
            if voiced(pcm):
                self.last_voice_t = now
                self._audio_speech_open = True
                self._audio_end_sent = False
            elif (
                getattr(self, "hybrid_vad_end", False)
                and not self.duplex
                and getattr(self, "_audio_speech_open", False)
                and not getattr(self, "_audio_end_sent", False)
                and now - self.last_voice_t >= getattr(self, "hybrid_vad_silence_s", HYBRID_VAD_SILENCE_S)
            ):
                end_fn = getattr(self.backend, "send_audio_end", None)
                if callable(end_fn):
                    self._audio_speech_open = False
                    self._audio_end_sent = True
                    await self.backend.send_audio(pcm, 24000)
                    await end_fn()
                    continue
            await self.backend.send_audio(pcm, 24000)

    def frame_gap(self) -> float:
        """Seconds between frames right now (see __init__)."""
        now = self.s.clock.now()
        fast = 1.0 / max(0.05, self.backend.max_fps)
        if self.last_act_t is not None and now - self.last_act_t < self.burst_s:
            burst = getattr(self.backend, "burst_fps", self.backend.max_fps)
            return min(fast, 1.0 / max(0.05, burst))
        busy = now - self.last_voice_t < 1.0 or now - self.last_tool_t < self.busy_hold_s or bool(self.tasks)
        return fast if busy else max(fast, self.idle_gap_s)

    def frame_held(self, f: Frame) -> bool:
        """True while the client holds frames, or for a frame from before the
        hold cleared (Session.frame_hold): such a frame is never sent, at any
        rate. Without a session hold check, nothing counts as held."""
        hold = getattr(self.s, "frame_hold", None)
        return hold is not None and hold(f) is not None

    async def _frames(self) -> None:
        """Change-gated frames at <= the backend's fps (paced by activity);
        crops of small changes for backends that bill each image separately."""
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        while True:
            f = await ring.wait_for(lambda f, after=last_seq: f.seq > after, timeout=5)
            if f is None:
                f = ring.newest()
                idle = getattr(self.backend, "idle_s", 0.0)
                # While the client holds frames the newest one may be stale:
                # never resend it as if it were the screen now.
                held = getattr(self.s, "frames_held", None) is not None or (f is not None and self.frame_held(f))
                if f is not None and prev is not None and idle > self.keepalive_s and not held:
                    await self.backend.send_frame(f)  # keeps the 120 s idle timer away
                continue
            # Wait out the gap, but wake early when the user starts talking.
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            last_seq = f.seq
            if self.frame_held(f):
                self.metrics.frames_skipped += 1
                continue
            try:
                decoded = await _to_thread(self._decode_and_diff, f.jpeg, prev)
            except Exception:
                continue
            if decoded is None:
                continue
            img, frac, box = decoded
            if box is None:
                self.metrics.frames_skipped += 1
                continue
            send, note = f, ""
            if self.backend.prefers_crops and prev is not None and frac < self.crop_below:
                send, note = await _to_thread(self._crop, f, img, box)
                self.metrics.crops_sent += 1
            if await self.backend.send_frame(send, note):
                self.metrics.frames_sent += 1
                last_sent = time.monotonic()
                prev = img

    @staticmethod
    def _decode_and_diff(jpeg: bytes, prev: Image.Image | None):
        with Image.open(BytesIO(jpeg)) as im:
            img = im.convert("RGB")
        frac, box = diff_box(prev, img)
        return img, frac, box

    def _crop(self, f: Frame, img: Image.Image, box) -> tuple[Frame, str]:
        x0, y0, x1, y1 = box
        pad = 24
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(img.width, x1 + pad), min(img.height, y1 + pad)
        buf = BytesIO()
        img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=75)
        note = f"Screen update: only the region x={x0} y={y0} w={x1 - x0} h={y1 - y0} of the {img.width}x{img.height} screen changed; this image is that region."
        return Frame(
            buf.getvalue(), x1 - x0, y1 - y0, f.t, seq=f.seq, meta=dict(f.meta, crop=[x0, y0, x1 - x0, y1 - y0])
        ), note

    async def _events(self) -> None:
        async for ev in self.backend.events():
            try:
                await self._on_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics.errors.append(f"{type(exc).__name__}: {exc}"[:200])
            if ev.kind == "closed":
                if self.s.live is self:
                    await self.s.live_stop(disconnected=True)
                return

    async def _on_event(self, ev: LiveEvent) -> None:
        s = self.s
        if ev.kind == "tool_call":
            if getattr(self, "user_text", "").strip() and not getattr(self, "_instant_checked_utterance", False):
                self._finalize_user_text("tool_call")
            if ev.call_id and (ev.call_id in self._tool_tasks or ev.call_id in self._answered):
                # The same call again (a reconnect that resends it): never a
                # second click. A running call answers when it finishes.
                self.repeated_calls += 1
                self.trace.append({"t": round(s.clock.now(), 3), "repeated_call": ev.name})
                if ev.call_id in self._answered:
                    await self._reply(ev, self._answered[ev.call_id])
                return
            if self.heard_stop:
                self.trace.append({"t": round(s.clock.now(), 3), "refused_after_stop": ev.name})
                await self._reply(ev, {"ok": False, "error": HEARD_STOP})
                return
            claimed_ep = getattr(self, "_claimed_turn_epoch", None)
            cur_ep = getattr(self, "_turn_epoch", 0)
            winner = getattr(self, "_claimed_winner", "tier1_app") or "tier1_app"
            if (
                ev.name in ("act", "find")
                and claimed_ep is not None
                and claimed_ep == cur_ep
                and not _is_multi_step_claim_bypass(ev, winner)
            ):
                self.trace.append({"t": round(s.clock.now(), 3), "claimed_by_tier1": ev.name, "winner": winner})
                self._emit_turn_trace(winner, skip="claimed_by_tier1")
                await self._reply(ev, {"ok": True, "already_handled_by_tier1": True, "winner": winner})
                return
            t = asyncio.create_task(self._tool(ev))
            self.tasks.add(t)
            if ev.call_id:
                self._tool_tasks[ev.call_id] = t

            def _done(task: asyncio.Task, cid: str = ev.call_id) -> None:
                self.tasks.discard(task)
                if cid:
                    self._cancelled_calls.discard(cid)
                    self._barged.discard(cid)
                    # Cancelled before it answered: still never run again.
                    self._answered.setdefault(cid, {"ok": False, "error": "cancelled"})
                    if self._tool_tasks.get(cid) is task:
                        self._tool_tasks.pop(cid, None)

            t.add_done_callback(_done)
        elif ev.kind == "tool_cancel":
            for cid in ev.args.get("ids") or ():
                cid_str = str(cid)
                task = self._tool_tasks.get(cid_str)
                if task is not None and not task.done():
                    self._cancelled_calls.add(cid_str)
                    task.cancel()
        elif ev.kind == "transcript_in":
            if not ev.final:
                self.user_text += ev.text
            elif ev.text:
                prev = self.user_text.strip()
                cur = ev.text.strip()
                if prev and cur and not cur.lower().startswith(prev[: min(len(prev), 12)].lower()):
                    self.user_text = (self.user_text + ev.text).strip()
                else:
                    self.user_text = ev.text
            # final=True with empty text preserves accumulated chunks.
            self.trace.append({"t": round(s.clock.now(), 3), "user": self.user_text[-200:]})
            await s.emit("live.transcript", role="user", text=self.user_text[-400:], final=ev.final)
            if ev.final:
                await self._finalize_user_text_async("finished")
            else:
                self._maybe_speculative_prewarm(self.user_text)
                _log(f"live_tx_in final=False chars={len(self.user_text)} match=pending")
        elif ev.kind == "transcript_out":
            if self.heard_stop:
                return
            self._finalize_user_text("model_turn")
            self.agent_text += ev.text
            await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=False)
        elif ev.kind == "audio_out":
            if self.speak and not self.heard_stop:
                self._finalize_user_text("audio_out")
                self._record_audio_chunk(len(ev.audio))
                now = s.clock.now()
                self.playing_until = max(now, self.playing_until) + len(ev.audio) / 2 / OUT_RATE
                await s.emit_media(3, ev.audio)
        elif ev.kind == "activity":
            self.metrics.speech_events.append((s.clock.now(), ev.active))
            self.trace.append({"t": round(s.clock.now(), 3), "vad": "start" if ev.active else "end"})
            if ev.active:
                self._bump_turn_epoch("vad_start")
                self.user_text = ""
                self._instant_checked_utterance = False
                self._turn_executed_sigs.clear()
                self.denials = 0
                if self.duplex:
                    self.heard_stop = False
                    await self._barge_in()
            else:
                self._audio_speech_open = False
                self._audio_end_sent = False
            await s.emit("live.activity", who="user", active=ev.active)
        elif ev.kind == "interrupted":
            # Discard the partial reply before either turn_complete or the next reply arrives.
            self._bump_turn_epoch("interrupted")
            if getattr(self, "_audio_chunks", 0) > 0:
                self._emit_audio_stats_and_reset("interrupted")
            self.agent_text = ""
            self.playing_until = NOT_PLAYING
            self.metrics.interrupts += 1
            await s.emit("live.activity", who="agent", active=False, interrupted=True)
        elif ev.kind == "turn_complete":
            self._finalize_user_text("turn_complete")
            if self.agent_text.strip():
                self.trace.append({"t": round(s.clock.now(), 3), "agent": self.agent_text[-200:]})
                await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=True)
            if getattr(self, "_audio_chunks", 0) > 0:
                self._emit_audio_stats_and_reset("turn_complete")
                await s.emit("live.activity", who="agent", active=False, audio_end=True)
            self.agent_text = ""
            self.user_text = ""
            self._instant_checked_utterance = False
            self._claimed_turn_epoch = None
            self._claimed_winner = ""
            self._audio_speech_open = False
            self._audio_end_sent = False
            self._turn_executed_sigs.clear()
            self.denials = 0
            cur_front = self._frontmost_app()
            prev_front = getattr(self, "_last_frontmost_app", None)
            if cur_front and prev_front is not None and cur_front != prev_front and not self.duplex:
                self._last_frontmost_app = cur_front
                t = asyncio.create_task(self._send_note(f"[Freefall context] frontmost={cur_front}"))
                self.tasks.add(t)
                t.add_done_callback(self.tasks.discard)
            elif cur_front:
                self._last_frontmost_app = cur_front
        elif ev.kind == "usage" and ev.usage:
            self.metrics.usage.add(ev.usage)
        elif ev.kind == "error":
            self.metrics.errors.append(ev.text[:200])

    async def _barge_in(self) -> None:
        """The user started talking on a full-duplex backend, which sends no
        `interrupted` and cancels nothing itself: tool calls still running
        stop before their next line and answer that the user talked over
        them, and while the agent's voice is still playing the client is
        told to drop it (`interrupted`), as the server does on other models."""
        s = self.s
        self._bump_turn_epoch("barge_in")
        for cid, task in list(self._tool_tasks.items()):
            if not task.done():
                self._barged.add(cid)
                task.cancel()
        if s.clock.now() < self.playing_until + PLAYBACK_SLACK_S:
            self.playing_until = NOT_PLAYING
            self.agent_text = ""
            self.metrics.interrupts += 1
            self.trace.append({"t": round(s.clock.now(), 3), "barge_in": True})
            await s.emit("live.activity", who="agent", active=False, interrupted=True)

    async def _spoken_stop(self) -> None:
        """The user's whole utterance was a stop word ("stop", "arrête"...):
        stop like Esc twice (tools, a delegated job), drop the agent's queued
        voice, and refuse its tool calls until the user speaks again."""
        s = self.s
        self._bump_turn_epoch("spoken_stop")
        self.heard_stop = True
        self.playing_until = NOT_PLAYING
        self.agent_text = ""
        self.trace.append({"t": round(s.clock.now(), 3), "spoken_stop": True})
        await s.emit("live.activity", who="agent", active=False, interrupted=True)
        await s.stop()

    # -------------------------------------------------------- hybrid instant
    def _active_pending_confirm(self) -> PendingConfirm | None:
        pc = getattr(self, "_pending_confirm", None)
        if pc is None:
            return None
        clock = getattr(self.s, "clock", None)
        now = clock.now() if clock is not None else time.monotonic()
        if now > pc.expires_at:
            self._pending_confirm = None
            return None
        return pc

    def _save_pending_confirm(
        self,
        action_cmd: str,
        target_app: str | None,
        reason: str,
        epoch: int | None,
        *,
        kind: str = "confirm",
        text: str | None = None,
    ) -> None:
        low_reason = (reason or "").lower()
        if any(tok in low_reason for tok in _PROTECTED_CONFIRM_WORDS):
            return
        clock = getattr(self.s, "clock", None)
        now = clock.now() if clock is not None else time.monotonic()
        self._pending_confirm = PendingConfirm(
            action_cmd=action_cmd,
            target_app=target_app,
            expires_at=now + PENDING_CONFIRM_TTL_S,
            reason=reason,
            epoch=getattr(self, "_turn_epoch", 0) if epoch is None else epoch,
            kind=kind,
            text=text,
        )

    def _clear_pending_confirm(self) -> None:
        self._pending_confirm = None

    def _has_pending_confirm(self) -> bool:
        fn = getattr(self.s, "has_pending_confirm", None)
        return bool((fn and fn()) or self._active_pending_confirm() is not None)

    def _maybe_answer_confirm(self, text: str, *, epoch: int | None = None, t1_ms: int = 0) -> bool:
        ans = parse_voice_confirm(text)
        # Active SafetyGate confirm.request dialog takes priority.
        s_has = getattr(self.s, "has_pending_confirm", None)
        if s_has and s_has():
            if ans is None:
                return False
            fn = getattr(self.s, "answer_pending_confirm", None)
            if fn and fn(ans):
                self.trace.append({"t": round(self.s.clock.now(), 3), "voice_confirm": ans})
                _log(f"route=confirm kind=voice_confirm ok=True elapsed_ms=0 approved={ans}")
                if not self.duplex:
                    note = "approved" if ans else "cancelled"
                    t = asyncio.create_task(self._send_note(f"[Freefall note] Pending confirmation {note} by voice."))
                    self.tasks.add(t)
                    t.add_done_callback(self.tasks.discard)
                return True
            return False
        pc = self._active_pending_confirm()
        if pc is None:
            return False
        if ans is None:
            # Unrelated utterance clears stale pending confirmation silently.
            self._clear_pending_confirm()
            return False
        self._clear_pending_confirm()
        cur_ep = getattr(self, "_turn_epoch", 0) if epoch is None else epoch
        self._claim_turn(cur_ep, "tier1_confirm")
        task = asyncio.create_task(self._run_pending_confirm(pc, approved=ans, epoch=cur_ep, t1_ms=t1_ms))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True

    async def _run_pending_confirm(self, pc: PendingConfirm, *, approved: bool, epoch: int, t1_ms: int = 0) -> None:
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_confirm", t1_ms=t1_ms, skip="stale_turn", intent_class="confirm")
            return
        if not approved:
            _log(f"route=confirm kind={pc.kind} ok=True elapsed_ms=0 approved=False")
            self._emit_turn_trace(
                "tier1_confirm",
                t1_ms=t1_ms,
                total_ms=t1_ms,
                skip="cancelled",
                intent_class="confirm",
                ok=True,
            )
            if not self.duplex:
                await self._send_note("[Freefall note] Cancelled. Confirm briefly.")
            return
        if pc.kind == "type" and pc.text is not None:
            res = await self._execute_typing_text(
                pc.text,
                epoch=epoch,
                voice_confirmed=True,
                from_tool_act=False,
            )
            ms = round((self.s.clock.now() - t0) * 1000)
            ok = bool(res.get("ok", False))
            _log(f"route=confirm kind=type ok={ok} elapsed_ms={ms} approved=True")
            self._emit_turn_trace(
                "tier1_confirm",
                t1_ms=t1_ms + ms,
                total_ms=t1_ms + ms,
                skip=str(res.get("skip") or ("none" if ok else "error")),
                type_mode=str(res.get("type_mode") or "none"),
                focus_state=str(res.get("focus_state") or "none"),
                verified=str(res.get("verified") or "none"),
                ax_ms=int(res.get("ax_ms") or 0),
                gate_ms=int(res.get("gate_ms") or 0),
                inject_ms=int(res.get("inject_ms") or 0),
                intent_class="confirm",
                ok=ok,
            )
            if ok and not self.duplex and not self._is_stale(epoch):
                await self._send_note("[Freefall note] Typed the requested text. Confirm briefly without repeating it.")
            return
        grant = getattr(self.s, "grant_voice_confirm", None)
        clear_vc = getattr(self.s, "clear_voice_confirm", None)
        gate_t0 = time.perf_counter()
        if callable(grant):
            grant(pc.action_cmd, ttl_s=5.0)
        try:
            out = await self.s.live_act([pc.action_cmd])
        finally:
            if callable(clear_vc):
                clear_vc()
        gate_ms = round((time.perf_counter() - gate_t0) * 1000)
        status = out[-1] if out else "no result"
        ok = bool(out) and not act_failed(status)
        if ok:
            self._record_executed((pc.action_cmd,))
            self._instant_checked_utterance = True
        ms = round((self.s.clock.now() - t0) * 1000)
        err = _sanitize_error(status) if not ok else "none"
        _log(f"route=confirm kind={pc.kind} ok={ok} elapsed_ms={ms} approved=True err={err}")
        self._emit_turn_trace(
            "tier1_confirm",
            t1_ms=t1_ms + ms,
            total_ms=t1_ms + ms,
            skip="none" if ok else "error",
            gate_ms=gate_ms,
            intent_class="confirm",
            ok=ok,
            error_code=_error_code_from_err(err),
        )
        if ok and not self.duplex and not self._is_stale(epoch):
            await self._send_note("[Freefall note] Done. Confirm briefly.")

    async def _send_note(self, text: str) -> None:
        try:
            await self.backend.send_text(text)
        except Exception as exc:
            self.metrics.errors.append(f"hybrid note: {exc}"[:200])

    def _match_utterance(self, text: str) -> tuple[str, Any]:
        cleaned = (text or "").strip()
        if not cleaned:
            return "none", None
        if self._has_pending_confirm() and parse_voice_confirm(cleaned) is not None:
            return "confirm", None
        if parse_negative_correction(cleaned) is not None:
            return "correction", None
        s = self.s
        mode = getattr(s, "mode", None)
        if mode != "guide" and not is_stop(cleaned):
            if sc := match_shortcut(cleaned):
                return "shortcut", sc
            if menu_path := parse_menu_command(cleaned):
                return "menu", menu_path
            if win_act := parse_window_command(cleaned):
                return "window", win_act
            if file_act := parse_file_command(cleaned):
                return "file", file_act
        front = getattr(s, "state", {}).get("frontmost_app") if isinstance(getattr(s, "state", None), dict) else None
        app = getattr(s, "target_app", None) or (front if isinstance(front, str) else None)
        intent = instant.match(
            cleaned,
            last_scroll=getattr(s, "last_scroll", None),
            now=s.clock.now(),
            platform=getattr(s, "platform", None),
            app=app,
        )
        if mode != "guide" and not is_stop(cleaned):
            t_intent = parse_typing_command(cleaned)
            if t_intent is not None and (
                t_intent.click_target is not None or t_intent.press_enter or intent is None or intent.kind == "type"
            ):
                return "type_pipeline", t_intent
        if intent is not None:
            return intent.kind, intent
        if parse_ax_click(cleaned):
            return "ax_click", None
        return "none", None

    def _classify_utterance(self, text: str) -> str:
        kind, _ = self._match_utterance(text)
        return kind

    def _prune_recent_opens(self, now: float) -> None:
        recent = getattr(self, "_recent_open_lines", None)
        if recent is None:
            self._recent_open_lines = []
            return
        self._recent_open_lines = [(t, line) for t, line in recent if 0 <= now - t <= INSTANT_DEDUP_S]

    def _is_recent_dup(self, batch: tuple[str, ...]) -> bool:
        sig = tuple(line.strip() for line in batch)
        turn_sigs = getattr(self, "_turn_executed_sigs", None)
        if turn_sigs is not None and sig in turn_sigs:
            return True
        if not _is_open_only(batch):
            return False
        now = self.s.clock.now()
        self._prune_recent_opens(now)
        seen = {line for _, line in self._recent_open_lines}
        return all(line.strip() in seen for line in batch)

    def _record_executed(self, batch: tuple[str, ...]) -> None:
        sig = tuple(line.strip() for line in batch)
        turn_sigs = getattr(self, "_turn_executed_sigs", None)
        if turn_sigs is None:
            turn_sigs = set()
            self._turn_executed_sigs = turn_sigs
        turn_sigs.add(sig)
        if not _is_open_only(batch):
            return
        now = self.s.clock.now()
        self._prune_recent_opens(now)
        for line in sig:
            self._recent_open_lines.append((now, line))

    def _handle_negative_correction(self, cleaned: str, *, epoch: int, t1_ms: int) -> bool:
        corr = parse_negative_correction(cleaned)
        if corr is None:
            return False
        _evicted, _prev_app, prev_phrase = evict_last_alias()
        if corr == "open_app" and prev_phrase:
            installed = resolve_app(prev_phrase)
            if installed:
                self._claim_turn(epoch, "tier1_app")
                task = asyncio.create_task(self._run_correction_open(installed, epoch=epoch, t1_ms=t1_ms))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
                return True
        self._emit_turn_trace("miss", t1_ms=t1_ms, skip="correction_evicted")
        if not self.duplex:
            t = asyncio.create_task(
                self._send_note("[Freefall note] Cleared the wrong match. Ask briefly which app or button to open.")
            )
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
        return True

    async def _run_correction_open(self, app_name: str, *, epoch: int, t1_ms: int) -> None:
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="stale_turn")
            return
        res = await self.tool_act([f'open "{app_name}"'], from_instant=True, epoch=epoch)
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="stale_turn")
            return
        ok = bool(res.get("ok", False))
        self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="correction_evicted" if ok else "error")
        if ok and not self.duplex:
            await self._send_note(f"[Freefall note] Cleared the wrong match and opened {app_name}. Confirm briefly.")

    def _finalize_user_text(self, via: str) -> None:
        if self._instant_checked_utterance or self.heard_stop or self.closed:
            return
        cleaned = (self.user_text or "").strip()
        if not cleaned:
            return
        # Mark checked unconditionally so subsequent streaming audio_out chunks
        # never re-classify or spam brain.log when match=none.
        self._instant_checked_utterance = True
        self.denials = 0
        epoch = self._bump_turn_epoch("finalize")
        t1_0 = time.monotonic()
        match_kind, intent = self._match_utterance(cleaned)
        t1_ms = round((time.monotonic() - t1_0) * 1000)
        if match_kind != "correction":
            clear_turn_blocklist()
        _log(f"live_tx_in final=True chars={len(cleaned)} match={match_kind} via={via}")
        if self._maybe_answer_confirm(cleaned, epoch=epoch, t1_ms=t1_ms):
            return
        if self._handle_negative_correction(cleaned, epoch=epoch, t1_ms=t1_ms):
            return
        self._dispatch_hybrid_instant(cleaned, intent, epoch=epoch, t1_ms=t1_ms)

    async def _finalize_user_text_async(self, via: str) -> None:
        if self._instant_checked_utterance or self.heard_stop or self.closed:
            return
        cleaned = (self.user_text or "").strip()
        if not cleaned:
            return
        self._instant_checked_utterance = True
        self.denials = 0
        epoch = self._bump_turn_epoch("finalize")
        t1_0 = time.monotonic()
        match_kind, intent = self._match_utterance(cleaned)
        t1_ms = round((time.monotonic() - t1_0) * 1000)
        if match_kind != "correction":
            clear_turn_blocklist()
        _log(f"live_tx_in final=True chars={len(cleaned)} match={match_kind} via={via}")
        if self._maybe_answer_confirm(cleaned, epoch=epoch, t1_ms=t1_ms):
            return
        if self.duplex and is_stop(cleaned):
            await self._spoken_stop()
            return
        if self._handle_negative_correction(cleaned, epoch=epoch, t1_ms=t1_ms):
            return
        self._dispatch_hybrid_instant(cleaned, intent, epoch=epoch, t1_ms=t1_ms)

    def _schedule_hybrid_instant(self, text: str) -> None:
        if self._instant_checked_utterance or self.heard_stop or self.closed:
            return
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._instant_checked_utterance = True
        epoch = self._bump_turn_epoch("schedule")
        t1_0 = time.monotonic()
        _, intent = self._match_utterance(cleaned)
        t1_ms = round((time.monotonic() - t1_0) * 1000)
        self._dispatch_hybrid_instant(cleaned, intent, epoch=epoch, t1_ms=t1_ms)

    def _dispatch_hybrid_instant(self, cleaned: str, payload: Any, *, epoch: int | None = None, t1_ms: int = 0) -> None:
        s = self.s
        cur_epoch = getattr(self, "_turn_epoch", 0) if epoch is None else epoch
        if getattr(s, "mode", None) == "guide" or is_stop(cleaned):
            return
        if isinstance(payload, UserShortcut):
            self._claim_turn(cur_epoch, "shortcut")
            task = asyncio.create_task(self._run_user_shortcut(payload, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if isinstance(payload, tuple) and payload and all(isinstance(x, str) for x in payload):
            self._claim_turn(cur_epoch, "menu")
            task = asyncio.create_task(self._run_general_action("menu", payload, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if isinstance(payload, WindowAction):
            self._claim_turn(cur_epoch, "window")
            task = asyncio.create_task(self._run_general_action("window", payload, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if isinstance(payload, FileAction):
            self._claim_turn(cur_epoch, "file")
            task = asyncio.create_task(self._run_general_action("file", payload, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if isinstance(payload, TypingIntent):
            self._claim_turn(cur_epoch, "tier1_type")
            task = asyncio.create_task(self._run_typing_pipeline(payload, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        intent = payload
        if intent is not None:
            allowed = intent.kind in ("open", "scroll", "type", "macro", "system") or (
                intent.kind == "press" and (intent.keys in HYBRID_TAB_KEYS or len(intent.keys) >= 1)
            )
            if not allowed:
                return
            if intent.kind in ("open", "system"):
                self._claim_turn(cur_epoch, "tier1_app")
            task = asyncio.create_task(self._run_hybrid_instant(cleaned, intent, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if parse_ax_click(cleaned) and getattr(s, "try_ax_click", None) is not None:
            task = asyncio.create_task(self._run_hybrid_ax_click(cleaned, epoch=cur_epoch, t1_ms=t1_ms))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _run_user_shortcut(self, sc: UserShortcut, *, epoch: int | None = None, t1_ms: int = 0) -> None:
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace("shortcut", t1_ms=t1_ms, skip="stale_turn")
            return
        lines, sys_ops = plan_shortcut(sc, platform=getattr(self.s, "platform", None))
        ok = True
        err = "none"
        if lines:
            res = await self.tool_act(lines, from_instant=True, epoch=epoch)
            ok = bool(res.get("ok", False))
            if not ok:
                err = _sanitize_error(str(res.get("error", "")))
        if self._is_stale(epoch):
            self._emit_turn_trace("shortcut", t1_ms=t1_ms, skip="stale_turn")
            return
        if ok and sys_ops:
            if getattr(self.s, "mode", None) == "dry-run":
                pass
            else:
                runner = getattr(self.s, "system_runner", None)
                if runner is None:
                    ok, err = False, "system_unavailable"
                else:
                    for action, val in sys_ops:
                        if self._is_stale(epoch):
                            self._emit_turn_trace("shortcut", t1_ms=t1_ms, skip="stale_turn")
                            return
                        s_ok, s_err = await _to_thread(runner, action, val)
                        if not s_ok:
                            ok, err = False, str(s_err or "system_failed")
                            break
        ms = round((self.s.clock.now() - t0) * 1000)
        _log(f"route=shortcut kind={sc.name.lower().replace(' ', '_')} ok={ok} elapsed_ms={ms} err={err}")
        self._emit_turn_trace("shortcut", t1_ms=t1_ms + ms, total_ms=t1_ms + ms, skip="none" if ok else "error")
        if ok and not self.duplex and not self._is_stale(epoch):
            await self._send_note(f"[Freefall note] Ran shortcut {sc.name}. Do not repeat; confirm briefly.")

    async def _ask_general_confirm(self, summary: str) -> bool:
        ask_fn = getattr(self.s, "ask_user_confirm", None)
        if callable(ask_fn):
            return bool(await ask_fn(summary))
        return False

    async def _run_general_action(self, kind: str, payload: Any, *, epoch: int | None = None, t1_ms: int = 0) -> None:
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
            return
        mode = getattr(self.s, "mode", None)
        ok = False
        err = "none"
        note = ""
        if mode == "dry-run":
            _log(f"route={kind} kind={kind} ok=True elapsed_ms=0 err=dry_run")
            self._emit_turn_trace(kind, t1_ms=t1_ms, skip="dry_run")
            return
        if kind == "menu":
            approved = False
            if is_destructive_menu_path(payload):
                approved = await self._ask_general_confirm(f"Click destructive menu item {' > '.join(payload)}?")
                if self._is_stale(epoch):
                    self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
                    return
                if not approved:
                    err = "confirm_required:destructive_menu"
            if err == "none":
                ok, m_err = await _to_thread(run_menu_action, payload, confirmed=approved)
                err = m_err or "none"
                note = f"Ran menu {' > '.join(payload)}."
        elif kind == "window":
            approved = False
            if payload.destructive:
                approved = await self._ask_general_confirm(f"Run window action {payload.action}?")
                if self._is_stale(epoch):
                    self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
                    return
                if not approved:
                    err = f"confirm_required:{payload.action}"
            if err == "none":
                ok, w_err, press_line = await _to_thread(run_window_action, payload, confirmed=approved)
                if self._is_stale(epoch):
                    self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
                    return
                if ok and press_line:
                    res = await self.tool_act([press_line], from_instant=True, epoch=epoch)
                    ok = bool(res.get("ok", False))
                    err = _sanitize_error(str(res.get("error", ""))) if not ok else "none"
                else:
                    err = w_err or "none"
                note = f"Ran window action {payload.action}."
        elif kind == "file":
            approved = False
            if payload.destructive:
                approved = await self._ask_general_confirm(f"Confirm file action {payload.op} on {payload.name}?")
                if self._is_stale(epoch):
                    self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
                    return
                if not approved:
                    err = f"confirm_required:{payload.op}"
            if err == "none":
                ok, f_err, hits = await _to_thread(run_file_action, payload, confirmed=approved)
                err = f_err or "none"
                note = f"File {payload.op}: {len(hits)} match(es)."
        if self._is_stale(epoch):
            self._emit_turn_trace(kind, t1_ms=t1_ms, skip="stale_turn")
            return
        ms = round((self.s.clock.now() - t0) * 1000)
        _log(f"route={kind} kind={kind} ok={ok} elapsed_ms={ms} err={_sanitize_error(err) if not ok else 'none'}")
        self._emit_turn_trace(kind, t1_ms=t1_ms + ms, total_ms=t1_ms + ms, skip="none" if ok else "error")
        if not self.duplex:
            if ok:
                await self._send_note(f"[Freefall note] {note} Confirm briefly.")
            elif err.startswith("confirm_required:"):
                await self._send_note("[Freefall note] Confirmation required before that action. Ask the user briefly.")

    async def _run_hybrid_ax_click(self, text: str, *, epoch: int | None = None, t1_ms: int = 0) -> None:
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace("ax_click", t1_ms=t1_ms, skip="stale_turn")
            return
        status_task: asyncio.Task | None = None

        async def _emit_working_later() -> None:
            await asyncio.sleep(0.40)
            emit_fn = getattr(self.s, "emit", None)
            if callable(emit_fn) and not self._is_stale(epoch):
                await emit_fn("computer.label.updated", label="Working")

        try:
            status_task = asyncio.create_task(_emit_working_later())
            async with self.act_lock:
                if self._is_stale(epoch):
                    self._emit_turn_trace("ax_click", t1_ms=t1_ms, skip="stale_turn")
                    return
                with self.s.live_turn() as held:
                    if not held:
                        return
                    handled, err, ms = await self.s.try_ax_click(text)
        except Exception as exc:
            _log(f"route=ax_click kind=click ok=False elapsed_ms=0 err={redact(str(exc))[:120]}")
            self._emit_turn_trace("miss", t1_ms=t1_ms, skip="error")
            return
        finally:
            if status_task is not None and not status_task.done():
                status_task.cancel()
        if self._is_stale(epoch):
            self._emit_turn_trace("ax_click", t1_ms=t1_ms, t2_ms=ms, skip="stale_turn")
            return
        if not handled:
            self._emit_turn_trace("miss", t1_ms=t1_ms, t2_ms=ms, skip="no_match")
            return
        via = str(getattr(self.s, "_last_ax_via", "ax") or "ax")
        winner = "ocr" if via == "ocr" else "ax_click"
        if isinstance(err, str) and err.startswith("ambiguous:"):
            prompt = err.removeprefix("ambiguous:").strip()
            _log(f"route=ax_click kind=disambiguate ok=False elapsed_ms={ms} err=ambiguous")
            self._emit_turn_trace(winner, t1_ms=t1_ms, t2_ms=ms, total_ms=t1_ms + ms, skip="ambiguous")
            self.trace.append({"t": round(t0, 3), "ms": ms, "route": "ax_click", "ok": False, "error": "ambiguous"})
            if not self.duplex:
                await self._send_note(f"[Freefall note] {prompt} Ask the user briefly without retrying.")
            return
        ok = err is None
        _log(f"route=ax_click kind=click ok={ok} elapsed_ms={ms} err={redact(err or 'none')[:120]}")
        self._emit_turn_trace(winner, t1_ms=t1_ms, t2_ms=ms, total_ms=t1_ms + ms, skip="none" if ok else "error")
        self.trace.append({"t": round(t0, 3), "ms": ms, "route": "ax_click", "ok": ok, "error": err})
        if ok and not self.duplex:
            await self._send_note("[Freefall note] Clicked matching element via Accessibility. Confirm briefly.")

    async def _run_hybrid_instant(
        self, text: str, intent: instant.Intent, *, epoch: int | None = None, t1_ms: int = 0
    ) -> None:
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="stale_turn")
            return
        if intent.kind == "system":
            runner = getattr(self.s, "system_runner", None)
            if getattr(self.s, "mode", None) == "dry-run":
                _log(f"route=system kind={intent.text} ok=True elapsed_ms=0 err=none")
                self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="dry_run")
                return
            if runner is None:
                _log(f"route=system kind={intent.text} ok=False elapsed_ms=0 err=unavailable")
                self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="unavailable")
                return
            val = intent.count if intent.text == "volume_set" else None
            ok, err = await asyncio.to_thread(runner, intent.text, val)
            if self._is_stale(epoch):
                self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="stale_turn")
                return
            ms = round((self.s.clock.now() - t0) * 1000)
            _log(f"route=system kind={intent.text} ok={ok} elapsed_ms={ms} err={err or 'none'}")
            self._emit_turn_trace("tier1_app", t1_ms=t1_ms + ms, total_ms=t1_ms + ms, skip="none" if ok else "error")
            if ok and not self.duplex:
                await self._send_note(f"[Freefall note] Executed system control {intent.text}. Confirm briefly.")
            return
        frame = self.s.ring.newest()
        width, height = (frame.width, frame.height) if frame is not None else (0, 0)
        try:
            lines = instant.plan(intent, width, height)
        except instant.InstantError as exc:
            _log(f"route=instant kind={intent.kind} ok=False elapsed_ms=0 err={redact(str(exc))[:120]}")
            self._emit_turn_trace("miss", t1_ms=t1_ms, skip="instant_error")
            return
        result = await self.tool_act(lines, from_instant=True, epoch=epoch)
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_app", t1_ms=t1_ms, skip="stale_turn")
            return
        ms = round((self.s.clock.now() - t0) * 1000)
        ok = bool(result.get("ok", False))
        err = _sanitize_error(str(result.get("error", ""))) if not ok else "none"
        route = "dedup" if result.get("dedup") else "instant"
        _log(f"route={route} kind={intent.kind} ok={ok} elapsed_ms={ms} err={err}")
        self._emit_turn_trace(
            "tier1_app",
            t1_ms=t1_ms + ms,
            total_ms=t1_ms + ms,
            skip="dedup" if result.get("dedup") else ("none" if ok else "error"),
        )
        self.trace.append(
            {
                "t": round(t0, 3),
                "ms": ms,
                "route": route,
                "tool": "act",
                "args": {"lines": [_safe_log_line(l) for l in lines]},
                "result": result,
            }
        )
        if ok and not result.get("dedup") and not self.duplex:
            await self._send_note(
                "[Freefall note] Already executed: "
                + "; ".join(_safe_log_line(l) for l in lines)
                + ". Do not repeat these commands; confirm briefly."
            )

    # ------------------------------------------------------------------- tools
    async def _tool(self, ev: LiveEvent) -> None:
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        task_key = id(asyncio.current_task())
        meta_map = getattr(self, "_turn_meta_by_task", None)
        if not isinstance(meta_map, dict):
            meta_map = {}
            self._turn_meta_by_task = meta_map
        meta_map[task_key] = {}
        self._last_turn_meta = meta_map[task_key]
        handler = {
            "act": self.tool_act,
            "find": self.tool_find,
            "check": self.tool_check,
            "say": self.tool_say,
            "task": self.tool_task,
            "draw": self.tool_draw,
        }.get(ev.name)
        try:
            result = await handler(**ev.args) if handler else {"ok": False, "error": f"unknown tool {ev.name}"}
        except asyncio.CancelledError:
            if ev.call_id in self._cancelled_calls:
                self._cancelled_calls.discard(ev.call_id)
                raise
            barged = ev.call_id in self._barged
            self._barged.discard(ev.call_id)
            result = {"ok": False, "error": BARGED_IN if barged else "stopped by the user"}
            await self._reply(ev, result)
            raise
        except TypeError as exc:
            result = {"ok": False, "error": f"bad arguments: {exc}"[:200]}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        done = self.s.clock.now()
        self.last_tool_t = done
        ok = bool(result.get("ok", True))
        route = (
            "dedup"
            if result.get("dedup")
            else (
                "planner"
                if ev.name == "task" and ev.args.get("op") == "delegate"
                else "live_act"
                if ev.name == "act"
                else f"live_{ev.name}"
            )
        )
        self.metrics.tool_calls.append({"t": t0, "done_t": done, "name": ev.name, "args": ev.args, "ok": ok})
        self.trace.append(
            {
                "t": round(t0, 3),
                "ms": round((done - t0) * 1000),
                "route": route,
                "tool": ev.name,
                "args": ev.args,
                "result": result,
            }
        )
        err = _sanitize_error(str(result.get("error", ""))) if not ok else "none"
        elapsed_ms = round((done - t0) * 1000)
        task_key = id(asyncio.current_task())
        meta_map = getattr(self, "_turn_meta_by_task", None)
        meta = dict(meta_map.pop(task_key, {}) if isinstance(meta_map, dict) else {})
        if not meta and isinstance(getattr(self, "_last_turn_meta", None), dict):
            meta = dict(self._last_turn_meta)
            self._last_turn_meta = {}
        res_obj = getattr(self, "resolver", None)
        ax_ms = int(meta.get("ax_ms") or getattr(res_obj, "last_ax_ms", 0) or 0)
        ocr_ms = int(meta.get("ocr_ms") or getattr(res_obj, "last_ocr_ms", 0) or 0)
        gate_ms = int(meta.get("gate_ms") or 0)
        inject_ms = int(meta.get("inject_ms") or 0)
        type_mode = str(meta.get("type_mode") or "none")
        focus_state = str(meta.get("focus_state") or "none")
        verified = str(meta.get("verified") or "none")
        skip_val = str(meta.get("skip") or ("dedup" if result.get("dedup") else ("none" if ok else "error")))
        intent_cls = str(meta.get("intent_class") or ev.name)
        _log(f"route={route} kind={ev.name} ok={ok} elapsed_ms={elapsed_ms} err={err}")
        self._emit_turn_trace(
            "cloud",
            t3_ms=elapsed_ms,
            total_ms=elapsed_ms,
            skip=skip_val,
            type_mode=type_mode,
            focus_state=focus_state,
            verified=verified,
            ax_ms=ax_ms,
            ocr_ms=ocr_ms,
            gate_ms=gate_ms,
            inject_ms=inject_ms,
            route=route,
            intent_class=intent_cls,
            ok=ok,
            error_code=_error_code_from_err(err, skip=skip_val),
        )
        await self._reply(ev, result)

    async def _reply(self, ev: LiveEvent, result: dict) -> None:
        if ev.call_id:
            self._answered[ev.call_id] = result
            while len(self._answered) > 64:
                self._answered.pop(next(iter(self._answered)))
        try:
            await self.backend.send_tool_result(ev.call_id, ev.name, result)
        except Exception as exc:
            self.metrics.errors.append(f"tool reply: {exc}"[:200])

    def _ref(self, found: Found) -> str:
        key = f"t{len(self.refs) + 1}"
        self.refs[key] = found
        return key

    async def tool_find(self, target: str = "") -> dict:
        f = await self.resolver.find(target, wait_s=0.6)
        if f is None:
            return {"ok": True, "found": False, "target": target}
        await self.s.emit(
            "ink.draw",
            shape="circle",
            params={"x": f.x - 14, "y": f.y - 14, "w": 28, "h": 28},
            color="#4285ff",
            ttl_ms=900,
        )
        return {"ok": True, "found": True, "ref": self._ref(f), "label": f.label, "via": f.via}

    def _resolve_wait_s(self) -> float:
        """Keep the full 1.5 s AX retry right after an action; shorten to 0.5 s on a static screen."""
        if self.last_act_t is not None and (self.s.clock.now() - self.last_act_t) < RESOLVE_SETTLE_WINDOW_S:
            return RESOLVE_WAIT_AFTER_ACT_S
        return RESOLVE_WAIT_IDLE_S

    async def _resolve_line(self, line: str) -> tuple[str | None, str | None]:
        """Replace @"target" / @tN / bare tN (when in self.refs) with coordinates. Returns (line, error)."""
        if m_bad := _BAD_AT_COORD_RX.match(line):
            x, y = m_bad.group(1), m_bad.group(2)
            return None, f'Invalid format {line!r}. Use: click {x} {y} or click @"element label"'
        if _BAD_KV_COORD_RX.match(line):
            return (
                None,
                f'Invalid format {line!r}. Use click @"element label" or a ref from find (@t1), not x= y= coordinates.',
            )
        if _OPEN_FLAG_A_RX.match(line):
            return None, 'Do not pass shell flag -a to open. Write: open "App Name"'
        if m_ref := _BARE_REF_RX.match(line):
            ref_key = m_ref.group(2)
            if ref_key in self.refs:
                line = f"{m_ref.group(1)} @{ref_key}{m_ref.group(3)}"
        m_verb = _VERB.match(line)
        verb = VERB_ALIASES.get(m_verb.group(1).lower(), m_verb.group(1).lower()) if m_verb else ""
        resolved = line
        if verb in REF_VERBS and REF.search(resolved):
            parts: list[str] = []
            pos = 0
            target_at = len(line) - len(line[m_verb.end() :].lstrip())
            for m in REF.finditer(resolved):
                if verb == "point" and m.start() != target_at:
                    continue
                parts.append(resolved[pos : m.start()])
                desc = m.group(1) or m.group(2)
                if desc:
                    f = await self.resolver.find(desc, wait_s=self._resolve_wait_s())
                    if f is None:
                        return None, f"could not find {desc!r} on screen"
                    self._ref(f)
                else:
                    f = self.refs.get(m.group(3))
                    if f is None:
                        return None, f"unknown ref {m.group(3)}"
                parts.append(f"{f.x} {f.y}")
                pos = m.end()
            parts.append(resolved[pos:])
            resolved = "".join(parts)
        frame = self.s.ring.newest()
        p = parse_line(resolved, width=frame.width if frame else None, height=frame.height if frame else None)
        if isinstance(p, Rejected):
            return None, f"bad line {line!r}: {p.reason}"
        if p is None:
            return None, f"not a command: {line!r}"
        if p.verb in POINTER and not (getattr(self, "_in_instant_act", False) and p.verb == "scroll"):
            if p.verb == "drag":
                if not all(k in p.args for k in ("x1", "y1", "x2", "y2")):
                    return None, f"bad line {line!r}: missing coordinates"
                pts = [(p.args["x1"], p.args["y1"]), (p.args["x2"], p.args["y2"])]
            else:
                if "x" not in p.args or "y" not in p.args:
                    return None, f"bad line {line!r}: missing coordinates"
                pts = [(p.args["x"], p.args["y"])]
            for x, y in pts:
                near = any(
                    abs(f.x - x) <= RAW_TOLERANCE_PX and abs(f.y - y) <= RAW_TOLERANCE_PX for f in self.refs.values()
                )
                if not near:
                    return None, f'{line!r}: use @"description" or a find ref, not raw coordinates'
        return resolved, None

    async def _execute_typing_text(
        self,
        text: str,
        *,
        epoch: int | None = None,
        press_enter: bool = False,
        voice_confirmed: bool = False,
        from_tool_act: bool = False,
    ) -> dict[str, Any]:
        """Shared `typing_engine` execution path for both Tier-1 and Gemini `live_act` `type`."""
        state = getattr(self.s, "state", None) if isinstance(getattr(self.s, "state", None), dict) else {}
        front = self._frontmost_app() or "this app"
        win_title = state.get("window_title") if isinstance(state.get("window_title"), str) else None
        url = state.get("url") if isinstance(state.get("url"), str) else None

        ax_t0 = time.perf_counter()
        ax_focus = state.get("ax_focus") if isinstance(state.get("ax_focus"), dict) else None
        cands = None
        if not isinstance(ax_focus, dict):
            ax_fn = getattr(self.s, "ax_query", None)
            if callable(ax_fn):
                try:
                    async with asyncio.timeout(0.30):
                        cands = await ax_fn()
                except Exception:
                    cands = None
        ax_ms = round((time.perf_counter() - ax_t0) * 1000)

        focus_state, reason, probe_el = classify_focus(
            ax_focus,
            cands,
            frontmost_app=front,
            window_title=win_title,
            url=url,
        )
        if focus_state == CONFIRMED_SECURE:
            return {
                "ok": False,
                "status": "denied: That's a password or protected field — type that yourself.",
                "error": "That's a password or protected field — type that yourself.",
                "type_mode": "none",
                "focus_state": focus_state,
                "verified": "no",
                "skip": "secure_blocked",
                "ax_ms": ax_ms,
                "gate_ms": 0,
                "inject_ms": 0,
                "intent_class": "type",
            }
        if focus_state == UNVERIFIED_WEB_OR_UNKNOWN and reason == "auth_or_payment":
            return {
                "ok": False,
                "status": "denied: This looks like a login or payment screen — type that yourself.",
                "error": "This looks like a login or payment screen — type that yourself.",
                "type_mode": "none",
                "focus_state": focus_state,
                "verified": "no",
                "skip": "auth_gated",
                "ax_ms": ax_ms,
                "gate_ms": 0,
                "inject_ms": 0,
                "intent_class": "type",
            }
        if focus_state == UNVERIFIED_WEB_OR_UNKNOWN and not voice_confirmed:
            prompt = f"I can't verify the web box — say yes to type in {front}."
            if not from_tool_act:
                ask_fn = getattr(self.s, "ask_user_confirm", None)
                approved = False
                if callable(ask_fn):
                    approved = bool(await ask_fn(prompt))
                if self._is_stale(epoch):
                    return {
                        "ok": False,
                        "status": "stale_turn",
                        "error": "stale_turn",
                        "type_mode": "none",
                        "focus_state": focus_state,
                        "verified": "no",
                        "skip": "stale_turn",
                        "ax_ms": ax_ms,
                        "gate_ms": 0,
                        "inject_ms": 0,
                        "intent_class": "type",
                    }
                if not approved:
                    self._save_pending_confirm(
                        f"type {quote(text)}",
                        front,
                        "unverified_web_box",
                        epoch,
                        kind="type",
                        text=text,
                    )
                    return {
                        "ok": False,
                        "status": prompt,
                        "error": prompt,
                        "confirm_prompt": prompt,
                        "type_mode": "none",
                        "focus_state": focus_state,
                        "verified": "no",
                        "skip": "confirm_required",
                        "ax_ms": ax_ms,
                        "gate_ms": 0,
                        "inject_ms": 0,
                        "intent_class": "type",
                    }
            else:
                # Cloud `live_act`: delegate non-auth unverified typing through WireGate
                # (preserving confirm.request safety contracts); save pending_confirm if denied.
                type_cmd = f"type {quote(text)}"
                gate_t0 = time.perf_counter()
                out = await self.s.live_act([type_cmd])
                gate_ms = round((time.perf_counter() - gate_t0) * 1000)
                status = out[-1] if out else "no result"
                ok_w = bool(out) and not act_failed(status)
                if not ok_w:
                    if act_denied(status) and _classify_confirmable_denial(type_cmd, status) is not None:
                        self._save_pending_confirm(
                            type_cmd,
                            front,
                            "unverified_web_box",
                            epoch,
                            kind="type",
                            text=text,
                        )
                    return {
                        "ok": False,
                        "status": status,
                        "error": status,
                        "confirm_prompt": prompt if act_denied(status) else None,
                        "type_mode": "none",
                        "focus_state": focus_state,
                        "verified": "no",
                        "skip": "confirm_required" if act_denied(status) else "error",
                        "ax_ms": ax_ms,
                        "gate_ms": gate_ms,
                        "inject_ms": 0,
                        "intent_class": "type",
                    }
                return {
                    "ok": True,
                    "status": status,
                    "error": "",
                    "type_mode": "cgevent",
                    "focus_state": focus_state,
                    "verified": "yes",
                    "skip": "none",
                    "ax_ms": ax_ms,
                    "gate_ms": gate_ms,
                    "inject_ms": gate_ms,
                    "intent_class": "type",
                }
        elif (
            probe_el is not None
            and front != "this app"
            and reason in ("probe_unique_input", "probe_composer")
            and all(
                isinstance(probe_el.get(k), (int, float)) and not isinstance(probe_el.get(k), bool)
                for k in ("x", "y", "w", "h")
            )
        ):
            cx = int(probe_el["x"] + probe_el["w"] / 2)
            cy = int(probe_el["y"] + probe_el["h"] / 2)
            await self.s.live_act([f"click {cx} {cy}"])
            wait_fn = getattr(self.s, "wait_for_focus_ready", None)
            if callable(wait_fn):
                await wait_fn(max_wait_s=0.35)

        ring = getattr(self.s, "ring", None)
        before_frame = ring.newest() if ring is not None else None
        before_val = (
            ax_focus.get("value") if isinstance(ax_focus, dict) and isinstance(ax_focus.get("value"), str) else None
        )
        pb = getattr(self.s, "pasteboard", None)
        if pb is None and sys.platform == "darwin" and getattr(self.s, "live", None) is self:
            pb = MacPasteboard()
        strategy = choose_strategy(text, focus_state)
        used = strategy
        mod = "cmd" if getattr(self.s, "platform", "macos") == "macos" else "control"
        gate_ms = 0
        inject_t0 = time.perf_counter()
        last_status = ""
        last_denied = False

        async def _act_line(cmd_line: str) -> tuple[bool, str]:
            nonlocal gate_ms, last_status, last_denied
            grant = getattr(self.s, "grant_voice_confirm", None)
            clear_vc = getattr(self.s, "clear_voice_confirm", None)
            g0 = time.perf_counter()
            if voice_confirmed and callable(grant):
                grant(cmd_line, ttl_s=5.0)
            try:
                out = await self.s.live_act([cmd_line])
            finally:
                if voice_confirmed and callable(clear_vc):
                    clear_vc()
            gate_ms += round((time.perf_counter() - g0) * 1000)
            status_line = out[-1] if out else "no result"
            last_status = status_line
            last_denied = act_denied(status_line)
            return bool(out) and not act_failed(status_line), status_line

        async def _inject(mode_name: str) -> bool:
            if self._is_stale(epoch):
                return False
            if mode_name == "paste" and pb is not None:
                saved = await _to_thread(pb.snapshot)
                wrote = await _to_thread(pb.write_text, text)
                if not wrote:
                    return False
                try:
                    ok_p, _ = await _act_line(f"press {mod}+v")
                    if ok_p:
                        await asyncio.sleep(DEFAULT_PASTE_SETTLE_S)
                    return ok_p
                finally:
                    await _to_thread(pb.restore, saved)
            if mode_name == "ax" and focus_state == CONFIRMED_EDITABLE:
                return await _to_thread(write_ax_value_focused, text)
            ok_t, _ = await _act_line(f"type {quote(text)}")
            return ok_t

        is_sim = (
            getattr(self.s, "mode", None) == "dry-run"
            or getattr(self.s, "local", False) is True
            or "simulated" in last_status.lower()
        )
        ok_inj = await _inject(strategy)
        is_sim = is_sim or "simulated" in last_status.lower()
        after_frame = ring.newest() if ring is not None else None
        cur_state = getattr(self.s, "state", None) if isinstance(getattr(self.s, "state", None), dict) else {}
        cur_focus = cur_state.get("ax_focus") if isinstance(cur_state.get("ax_focus"), dict) else None
        after_val = (
            cur_focus.get("value") if isinstance(cur_focus, dict) and isinstance(cur_focus.get("value"), str) else None
        )
        has_signal = not is_sim and (
            (before_val is not None and after_val is not None)
            or (getattr(before_frame, "jpeg", None) is not None and getattr(after_frame, "jpeg", None) is not None)
        )
        rect = None
        if isinstance(probe_el, dict) and all(k in probe_el for k in ("x", "y", "w", "h")):
            rect = (probe_el["x"], probe_el["y"], probe_el["w"], probe_el["h"])
        landed, _vmethod = (
            verify_type_landed(
                ax_value_before=before_val,
                ax_value_after=after_val,
                before_jpeg=getattr(before_frame, "jpeg", None),
                after_jpeg=getattr(after_frame, "jpeg", None),
                rect=rect,
                width=getattr(after_frame, "width", 0) if after_frame else 0,
                height=getattr(after_frame, "height", 0) if after_frame else 0,
            )
            if has_signal
            else (ok_inj, "sim" if is_sim else "ack")
        )
        verified_tag = ("sim" if is_sim else "yes") if landed else "no"

        if (not ok_inj or not landed) and not last_denied and not self._is_stale(epoch):
            alt = alternate_strategy(strategy, focus_state)
            if alt is not None:
                if front and front != "this app":
                    await self.s.live_act([f'open "{front}"'])
                    await asyncio.sleep(0.15)
                ok_inj = await _inject(alt)
                used = alt
                after_frame = ring.newest() if ring is not None else None
                cur_state = getattr(self.s, "state", None) if isinstance(getattr(self.s, "state", None), dict) else {}
                cur_focus = cur_state.get("ax_focus") if isinstance(cur_state.get("ax_focus"), dict) else None
                after_val = (
                    cur_focus.get("value")
                    if isinstance(cur_focus, dict) and isinstance(cur_focus.get("value"), str)
                    else None
                )
                landed, _vmethod = (
                    verify_type_landed(
                        ax_value_before=before_val,
                        ax_value_after=after_val,
                        before_jpeg=getattr(before_frame, "jpeg", None),
                        after_jpeg=getattr(after_frame, "jpeg", None),
                        rect=rect,
                        width=getattr(after_frame, "width", 0) if after_frame else 0,
                        height=getattr(after_frame, "height", 0) if after_frame else 0,
                    )
                    if has_signal
                    else (ok_inj, "ack")
                )
                verified_tag = "retry" if landed else "no"

        if landed and press_enter and not self._is_stale(epoch):
            await self.s.live_act(["press return"])

        inject_ms = round((time.perf_counter() - inject_t0) * 1000)
        final_status = last_status or (f"type {quote(text)} (ok)" if landed else "unverified")
        err_msg = (
            ""
            if landed
            else (
                final_status
                if last_denied
                else "I couldn't confirm the text landed — click inside the box once and say type again."
            )
        )
        if last_denied and _classify_confirmable_denial(f"type {quote(text)}", final_status) is not None:
            self._save_pending_confirm(
                f"type {quote(text)}",
                front,
                "unverified_web_box",
                epoch,
                kind="type",
                text=text,
            )
        out_dict: dict[str, Any] = {
            "ok": landed,
            "status": final_status,
            "error": err_msg,
            "type_mode": used,
            "focus_state": focus_state,
            "verified": verified_tag,
            "skip": "none" if landed else ("confirm_required" if last_denied else "unverified"),
            "ax_ms": ax_ms,
            "gate_ms": gate_ms,
            "inject_ms": inject_ms,
            "intent_class": "type",
        }
        if last_denied and "focused element is unknown" in final_status.lower():
            out_dict["confirm_prompt"] = f"I can't verify the web box — say yes to type in {front}."
        return out_dict

    async def _run_typing_pipeline(self, t_intent: TypingIntent, *, epoch: int | None = None, t1_ms: int = 0) -> None:
        """Ordered typing pipeline: click -> focus wait -> 3-state classify -> inject -> verify -> optional Enter."""
        t0 = self.s.clock.now()
        if self._is_stale(epoch):
            self._emit_turn_trace("tier1_type", t1_ms=t1_ms, skip="stale_turn", intent_class="type")
            return
        if t_intent.click_target:
            try_click = getattr(self.s, "try_ax_click", None)
            clicked = False
            if callable(try_click):
                handled, c_err, _ms = await try_click(f"click {t_intent.click_target}")
                if self._is_stale(epoch):
                    self._emit_turn_trace("tier1_type", t1_ms=t1_ms, skip="stale_turn", intent_class="type")
                    return
                clicked = bool(handled and c_err is None)
            if not clicked and getattr(self, "resolver", None) is not None:
                f = await self.resolver.find(t_intent.click_target, wait_s=0.6)
                if self._is_stale(epoch):
                    self._emit_turn_trace("tier1_type", t1_ms=t1_ms, skip="stale_turn", intent_class="type")
                    return
                if f is None:
                    self._emit_turn_trace("miss", t1_ms=t1_ms, skip="click_target_not_found", intent_class="type")
                    return
                c_out = await self.s.live_act([f"click {f.x} {f.y}"])
                if not c_out or act_failed(c_out[-1]):
                    self._emit_turn_trace("miss", t1_ms=t1_ms, skip="click_failed", intent_class="type")
                    return
            wait_fn = getattr(self.s, "wait_for_focus_ready", None)
            if callable(wait_fn):
                await wait_fn(max_wait_s=0.35)

        res = await self._execute_typing_text(
            t_intent.text,
            epoch=epoch,
            press_enter=t_intent.press_enter,
            voice_confirmed=False,
            from_tool_act=False,
        )
        landed = bool(res.get("ok", False))
        skip_val = str(res.get("skip") or ("none" if landed else "unverified"))
        if landed:
            self._record_executed((f"type {quote(t_intent.text)}",))
            self._instant_checked_utterance = True
        ms = round((self.s.clock.now() - t0) * 1000)
        _log(f"route=instant kind=type ok={landed} elapsed_ms={ms} err={'none' if landed else skip_val}")
        self._emit_turn_trace(
            "tier1_type",
            t1_ms=t1_ms + ms,
            total_ms=t1_ms + ms,
            skip=skip_val,
            type_mode=str(res.get("type_mode") or "none"),
            focus_state=str(res.get("focus_state") or "none"),
            verified=str(res.get("verified") or "none"),
            ax_ms=int(res.get("ax_ms") or 0),
            gate_ms=int(res.get("gate_ms") or 0),
            inject_ms=int(res.get("inject_ms") or 0),
            route="instant",
            intent_class="type",
            ok=landed,
        )
        if not self.duplex and not self._is_stale(epoch):
            if landed:
                await self._send_note("[Freefall note] Typed the requested text. Confirm briefly without repeating it.")
            elif skip_val in ("secure_blocked", "auth_gated", "confirm_required"):
                await self._send_note(f"[Freefall note] {res.get('error')}")
            elif skip_val != "stale_turn":
                await self._send_note(
                    "[Freefall note] I couldn't confirm the text landed — click inside the box once and say type again."
                )

    async def _try_smart_focus_recovery(self, resolved: str) -> tuple[bool, str | None, str | None]:
        """Single-shot bounded AX focus recovery for `type` / `press return` in ordinary apps.

        Uses the 3-state focus classifier (supports unique editable inputs and main
        composers in known chat/editor apps; never touches password/auth/payment).
        """
        ax_fn = getattr(self.s, "ax_query", None)
        if not callable(ax_fn):
            return False, None, FOCUS_UNKNOWN_HINT
        try:
            async with asyncio.timeout(0.45):
                cands = await ax_fn()
        except Exception:
            return False, None, FOCUS_UNKNOWN_HINT
        state = getattr(self.s, "state", None) if isinstance(getattr(self.s, "state", None), dict) else {}
        f_state, _reason, el = classify_focus(
            state.get("ax_focus") if isinstance(state.get("ax_focus"), dict) else None,
            cands,
            frontmost_app=self._frontmost_app(),
            window_title=state.get("window_title") if isinstance(state.get("window_title"), str) else None,
            url=state.get("url") if isinstance(state.get("url"), str) else None,
        )
        if f_state == CONFIRMED_SECURE:
            return False, None, "That's a password or protected field — type that yourself."
        if f_state != CONFIRMED_EDITABLE or el is None:
            return False, None, FOCUS_AMBIGUOUS_PROMPT
        if not all(
            isinstance(el.get(k), (int, float)) and not isinstance(el.get(k), bool) for k in ("x", "y", "w", "h")
        ):
            return False, None, FOCUS_UNKNOWN_HINT
        cx = int(el["x"] + el["w"] / 2)
        cy = int(el["y"] + el["h"] / 2)
        click_out = await self.s.live_act([f"click {cx} {cy}"])
        click_status = click_out[-1] if click_out else "no result"
        if act_failed(click_status):
            return False, None, FOCUS_UNKNOWN_HINT
        wait_fn = getattr(self.s, "wait_for_focus_ready", None)
        if callable(wait_fn):
            await wait_fn(max_wait_s=0.35)
        state = getattr(self.s, "state", None)
        if not (isinstance(state, dict) and isinstance(state.get("ax_focus"), dict)):
            return False, None, FOCUS_AMBIGUOUS_PROMPT
        retry_out = await self.s.live_act([resolved])
        retry_status = retry_out[-1] if retry_out else "no result"
        if act_failed(retry_status):
            return False, retry_status, FOCUS_UNKNOWN_HINT
        return True, retry_status, None

    async def _verify_post_action(self, resolved: str, pre_front: str | None) -> dict[str, Any] | None:
        """Lightweight bounded post-action frontmost/focus delta check (<= 450 ms)."""
        low = resolved.strip().lower()
        if not (low.startswith("open ") or low.startswith("click ")):
            return None
        post_front = self._frontmost_app()
        if low.startswith("open ") and pre_front is not None and post_front == pre_front:
            waited = 0.0
            while waited < 0.45:
                await asyncio.sleep(0.075)
                waited += 0.075
                post_front = self._frontmost_app()
                if post_front != pre_front:
                    break
        if pre_front is None and post_front is None:
            return None
        return {"frontmost": post_front, "changed": post_front != pre_front}

    async def tool_act(
        self, lines: list[str] | str = (), *, from_instant: bool = False, epoch: int | None = None
    ) -> dict:
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        # Refuse an oversized batch before taking the turn or sending a line.
        # Running only its first lines and reporting success would make the
        # model retry the whole batch and repeat the part that already ran.
        if len(lines) > ACT_LINE_LIMIT:
            return {"ok": False, "done": [], "error": f"act accepts at most {ACT_LINE_LIMIT} lines. No lines ran."}
        batch = tuple(lines)  # the checked batch, unchanged across awaits
        done: list[str] = []
        last_verified: dict[str, Any] | None = None
        denials = self.denials
        async with self.act_lock:
            if self._is_stale(epoch):
                return {"ok": False, "done": done, "error": "stale_turn"}
            if not from_instant and self.denials != denials:
                if getattr(self, "_last_denied_kind", "") != "type" or _is_dependent_after_type_denial(batch):
                    return {"ok": False, "done": done, "error": QUEUED_AFTER_DENY}
            if self._is_recent_dup(batch):
                return {"ok": True, "dedup": True, "done": [], "note": "already executed"}
            # One turn for the whole batch: a typed request, an instant
            # command or a delegated task cannot start between two lines
            # (while the next target is looked up) and act in the middle.
            with self.s.live_turn() as held:
                if not held:
                    return {
                        "ok": False,
                        "done": done,
                        "error": "busy: another action is running (task stop to cancel it)",
                    }
                for idx, line in enumerate(batch):
                    if self._is_stale(epoch):
                        return {"ok": False, "done": done, "error": "stale_turn"}
                    self._in_instant_act = from_instant
                    try:
                        resolved, err = await self._resolve_line(line.strip())
                    finally:
                        self._in_instant_act = False
                    if self._is_stale(epoch):
                        return {"ok": False, "done": done, "error": "stale_turn"}
                    if err:
                        return {"ok": False, "done": done, "error": err}
                    frame = self.s.ring.newest()
                    parsed = parse_line(
                        resolved,
                        width=frame.width if frame else None,
                        height=frame.height if frame else None,
                    )
                    pre_front = self._frontmost_app()
                    if isinstance(parsed, Command) and parsed.verb == "type" and not from_instant:
                        t_res = await self._execute_typing_text(
                            str(parsed.args.get("text") or ""),
                            epoch=epoch,
                            press_enter=False,
                            voice_confirmed=False,
                            from_tool_act=True,
                        )
                        t_meta = {
                            "type_mode": t_res.get("type_mode", "none"),
                            "focus_state": t_res.get("focus_state", "none"),
                            "verified": t_res.get("verified", "none"),
                            "ax_ms": t_res.get("ax_ms", 0),
                            "gate_ms": t_res.get("gate_ms", 0),
                            "inject_ms": t_res.get("inject_ms", 0),
                            "skip": t_res.get("skip", "none"),
                            "intent_class": "type",
                        }
                        self._last_turn_meta = t_meta
                        meta_map = getattr(self, "_turn_meta_by_task", None)
                        if isinstance(meta_map, dict):
                            meta_map[id(asyncio.current_task())] = t_meta
                        status = str(t_res.get("status") or t_res.get("error") or "no result")
                        done.append(status)
                        self.last_act_t = self.s.clock.now()
                        if not t_res.get("ok"):
                            if act_denied(status) or t_res.get("skip") in (
                                "confirm_required",
                                "secure_blocked",
                                "auth_gated",
                            ):
                                self.denials += 1
                                self._last_denied_kind = "type"
                            reply = {"ok": False, "done": done, "error": t_res.get("error") or status}
                            if t_res.get("confirm_prompt"):
                                reply["confirm_prompt"] = t_res["confirm_prompt"]
                            if t_res.get("skip") in ("secure_blocked", "auth_gated"):
                                reply["hint"] = str(t_res.get("error") or status)
                            elif t_res.get("confirm_prompt") or "focused element is unknown" in status.lower():
                                reply["hint"] = FOCUS_UNKNOWN_HINT
                            return reply
                        continue
                    gate_t0 = time.perf_counter()
                    out = await self.s.live_act([resolved])
                    gate_ms = round((time.perf_counter() - gate_t0) * 1000)
                    meta_map = getattr(self, "_turn_meta_by_task", None)
                    task_key = id(asyncio.current_task())
                    meta = dict(meta_map.get(task_key, {}) if isinstance(meta_map, dict) else {})
                    meta["gate_ms"] = int(meta.get("gate_ms") or 0) + gate_ms
                    if isinstance(meta_map, dict):
                        meta_map[task_key] = meta
                    self._last_turn_meta = meta
                    status = out[-1] if out else "no result"
                    if act_failed(status) and "focused element is unknown" in status.lower():
                        low_r = resolved.strip().lower()
                        if low_r.startswith(("type ", "press return", "press enter")):
                            recovered, retried, hint = await self._try_smart_focus_recovery(resolved)
                            if recovered and retried is not None:
                                status = retried
                            else:
                                done.append(status)
                                self.last_act_t = self.s.clock.now()
                                if act_denied(status):
                                    self.denials += 1
                                    self._last_denied_kind = "type" if low_r.startswith("type ") else "other"
                                return {"ok": False, "done": done, "error": retried or status, "hint": hint}
                    done.append(status)
                    self.last_act_t = self.s.clock.now()
                    if act_failed(status):
                        if act_denied(status):
                            self.denials += 1
                            self._last_denied_kind = "type" if resolved.strip().lower().startswith("type ") else "other"
                            cd = _classify_confirmable_denial(resolved, status)
                            if cd is not None:
                                c_kind, c_reason = cd
                                self._save_pending_confirm(
                                    resolved,
                                    pre_front,
                                    c_reason,
                                    epoch,
                                    kind=c_kind,
                                    text=(
                                        str(parsed.args.get("text") or "")
                                        if c_kind == "type" and isinstance(parsed, Command)
                                        else None
                                    ),
                                )
                        reply = {"ok": False, "done": done, "error": status}
                        if "focused element is unknown" in status.lower():
                            reply["hint"] = FOCUS_UNKNOWN_HINT
                        return reply
                    verified = await self._verify_post_action(resolved, pre_front)
                    if verified is not None:
                        last_verified = verified
                    # After opening/switching an app, briefly poll for ax_focus before typing/keys.
                    if (
                        resolved.strip().lower().startswith("open ")
                        and idx + 1 < len(batch)
                        and batch[idx + 1].strip().lower().startswith(("type ", "press ", "hotkey "))
                    ):
                        wait_fn = getattr(self.s, "wait_for_focus_ready", None)
                        if wait_fn is not None:
                            await wait_fn()
            self._record_executed(batch)
            self._instant_checked_utterance = True
        result: dict[str, Any] = {"ok": True, "done": done}
        if last_verified is not None:
            result["verified"] = last_verified
        return result

    async def tool_draw(self, lines: list[str] | str = ()) -> dict:
        """Draw lines only (draw.py), through the same path as act: the brain's
        draw limits, the client's checks. @"target" becomes its centre."""
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        frame = self.s.ring.newest()
        ready: list[str] = []
        for line in lines[:12]:
            line = line.strip()
            while m := REF.search(line):
                desc = m.group(1) or m.group(2)
                f = await self.resolver.find(desc) if desc else self.refs.get(m.group(3))
                if f is None:
                    return {"ok": False, "error": f"could not find {desc or m.group(3)!r} on screen"}
                if desc:
                    self._ref(f)
                line = line[: m.start()] + f"{f.x} {f.y}" + line[m.end() :]
            p = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
            if not isinstance(p, Command) or p.verb not in draw.ALL_DRAW_VERBS:
                reason = p.reason if isinstance(p, Rejected) else "not a draw line"
                return {"ok": False, "error": f"{line!r}: {reason}"}
            ready.append(p.raw)
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": [], "error": QUEUED_AFTER_DENY}
            out = await self.s.live_act(ready)
            if any(act_denied(o) for o in out):
                self.denials += 1
        failed = any(o.startswith("busy") or "denied" in o or "error" in o or "not drawn" in o for o in out)
        return {"ok": not failed, "done": out}

    async def tool_check(self, question: str = "") -> dict:
        if self.last_act_t is not None:
            # look at a frame taken after the last action
            await self.s.ring.wait_for(lambda f: f.t > self.last_act_t + 0.15, timeout=1.2)
        frame = self.s.ring.newest()
        if frame is None:
            return {"ok": False, "error": "no screen frame"}
        q = Question(name="check", kind="predicate", instructions=question or "Is the task done?")
        async with asyncio.timeout(8):
            answers = await self.decider.decide([q], images=[frame])
        self.metrics.decisions += 1
        p = answers[0].probability if answers else None
        if p is None:
            return {"ok": False, "error": "no answer"}
        return {"ok": True, "answer": "yes" if p >= 0.5 else "no", "probability": round(p, 2)}

    async def tool_say(self, text: str = "") -> dict:
        await self.s.emit("say", text=text[:300])
        return {"ok": True}

    async def tool_task(self, op: str = "status", text: str = "") -> dict:
        s = self.s
        if op == "delegate":
            if not text.strip():
                return {"ok": False, "error": "delegate needs text"}
            try:
                # The live model wrote this text: never a user task for memory.
                t = await s.start(text, user=False)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            watcher = asyncio.create_task(self._watch_delegate(t["task_id"]))
            self.tasks.add(watcher)
            watcher.add_done_callback(self.tasks.discard)
            return {
                "ok": True,
                "task_id": t["task_id"],
                "state": t["state"],
                "note": "the planner is working; you will get a note when it ends",
            }
        if op == "add":
            t = s.tasks.add(text)
            await s.publish_tasks()
            return {"ok": True, "task_id": t.id}
        if op == "stop":
            await s.stop()
            return {"ok": True}
        return {"ok": True, "tasks": [s.describe(t) for t in s.tasks.recent(8)]}

    async def _watch_delegate(self, task_id: int) -> None:
        job = self.s.job
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)
        d = self.s.describe(self.s.tasks.get(task_id))
        note = (d.get("notes") or [""])[-1]
        await self.backend.send_text(f"[Freefall note] Delegated task #{task_id} ended ({d['state']}): {note}"[:500])

    # ----------------------------------------------------------------- report
    def summary(self) -> dict[str, Any]:
        m = self.metrics
        mins = max(1e-6, (self.s.clock.now() - m.started_t) / 60)
        return {
            "provider": self.backend.name,
            "frames_sent": m.frames_sent,
            "frames_per_min": round(m.frames_sent / mins, 1),
            "crops_sent": m.crops_sent,
            "audio_s": round(m.audio_s, 1),
            "tool_calls": len(m.tool_calls),
            "usage": json.loads(json.dumps(m.usage.__dict__)),
            "cost_usd": round(m.usage.cost(self.backend.model) + mins * PER_MINUTE.get(self.backend.model, 0.0), 5),
            "resolver": dict(self.resolver.stats),
            "decisions": m.decisions,
            "interrupts": m.interrupts,
            "errors": m.errors[-5:],
        }
