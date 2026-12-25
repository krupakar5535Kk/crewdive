"""Resolve a spoken target ("the search field", "the second result") to a point.

Order, cheapest first:
1. the accessibility tree from the client (zero model cost, a few ms);
2. a grounding model on the newest frame (configurable: Gemini computer use,
   any vision model through a provider spec, or a local MLX/LM Studio server
   through `openai-compatible:` / `lmstudio:`).

The live model never sends raw coordinates it is unsure of: it names the
target and this module finds it.
"""

from __future__ import annotations

import asyncio
import difflib
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..capture.ring import FrameRing
from ..commands import POINTER, Command, parse_line
from ..elements import ElementStore, ElementTable
from ..providers.base import Message
from ..types import Frame

TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXCheckBox",
    "AXRadioButton",
    "AXTab",
    "AXMenuItem",
}
ROLE_WORDS: dict[str, set[str]] = {
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "link": {"AXLink"},
    "checkbox": {"AXCheckBox"},
    "tab": {"AXTab", "AXRadioButton"},
    "menu": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
}
ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "last": -1,
}
STOP = {
    "the",
    "a",
    "an",
    "on",
    "in",
    "of",
    "to",
    "at",
    "for",
    "please",
    "that",
    "this",
    "it",
    "one",
    "item",
    "element",
    "named",
    "called",
    "labeled",
    "with",
    "list",
    "page",
    "screen",
    "window",
    "click",
    "open",
    "press",
    "tap",
}
INTERACTIVE = (
    TEXT_ROLES | BUTTON_ROLES | {"AXCell", "AXRow", "AXMenuBarItem", "AXDisclosureTriangle", "AXImage", "AXStaticText"}
)


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


@dataclass
class Found:
    x: int
    y: int
    label: str
    via: str  # "ax" | "grounder:<name>"
    ms: float
    score: float = 1.0
    role: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "label": self.label, "via": self.via, "ms": round(self.ms, 1)}


def candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def describe(c: dict) -> str:
    name = next((c[k] for k in ("title", "label", "placeholder", "id") if c.get(k)), "")
    return f"{c.get('role', '')} '{name}'".strip()


def score_candidate(target_words: list[str], roles: set[str] | None, c: dict) -> float:
    cw = set(words(candidate_text(c)))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = sum(
            1 for w in target_words if w in cw or any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2)
        )
        s = hit / len(target_words)
    role = c.get("role", "")
    if roles:
        s = s + 0.3 if role in roles else s * 0.5
    if role == "AXStaticText":
        s *= 0.8
    elif role not in INTERACTIVE:
        s *= 0.6
    if c.get("w", 1) <= 0 or c.get("h", 1) <= 0:
        s = 0.0
    return min(s, 1.0)


def match_ax(target: str, candidates: list[dict], threshold: float = 0.5) -> tuple[dict, float] | None:
    """Best AX candidate for a description, with ordinals ("second result")."""
    toks = words(target)
    ordinal = next((ORDINALS[t] for t in toks if t in ORDINALS), None)
    roles: set[str] | None = None
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t]
    content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
    scored = [(score_candidate(content, roles, c), c) for c in candidates]
    scored = [(s, c) for s, c in scored if s > 0]
    if not scored:
        return None
    best = max(s for s, _ in scored)
    if best < threshold:
        return None
    if ordinal is None:
        # Equal matches: what sits in an open menu, popover, sheet or dialog
        # wins (it is on top; the one behind may be covered), then the higher.
        s, c = max(scored, key=lambda sc: (sc[0], bool(sc[1].get("layer")), -sc[1].get("y", 0)))
        return c, s
    # Ordinals: among good matches, keep the most common role (rows of
    # results rather than the heading that also says "results"), then count
    # in reading order.
    group = [(s, c) for s, c in scored if s >= best - 0.15]
    counts: dict[str, int] = {}
    for _, c in group:
        counts[c.get("role", "")] = counts.get(c.get("role", ""), 0) + 1
    role = max(counts, key=lambda r: (counts[r], r in INTERACTIVE and r != "AXStaticText"))
    group = sorted(
        (c for _, c in group if c.get("role", "") == role), key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0))
    )
    if not group:
        return None
    i = len(group) - 1 if ordinal == -1 else ordinal - 1
    if i >= len(group):
        return None
    return group[i], best


# ----------------------------------------- fuzzy + synonym + alias resolver
UI_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("log in", "login", "sign in", "signin", "continue"),
    ("sign up", "signup", "create account", "register", "join"),
    ("search", "find", "ask anything", "ask", "query"),
    ("settings", "preferences", "options", "config"),
    ("close", "dismiss", "cancel", "done"),
    ("submit", "send", "go", "next", "continue", "confirm"),
)
_CLICKABLE_ROLES = BUTTON_ROLES | {"AXButton", "AXLink", "AXMenuItem", "AXTab"}
_UI_FILLER_WORDS = frozenset({"click", "tap", "press", "focus", "the", "a", "an", "on", "button", "link", "please"})
_CHROMIUM_APP_HINTS = (
    "chrome",
    "chromium",
    "edge",
    "brave",
    "arc",
    "chatgpt",
    "claude",
    "antigravity",
    "code",
    "electron",
)


def normalize_ui_text(text: str | None) -> str:
    if not isinstance(text, str):
        return ""
    raw = re.sub(r"[^a-z0-9\s]+", " ", text.lower())
    toks = [t for t in raw.split() if t and t not in _UI_FILLER_WORDS]
    return " ".join(toks)


def _candidate_label(c: dict[str, Any]) -> str:
    return str(next((c[k] for k in ("label", "title", "placeholder", "id") if c.get(k)), "")).strip()


def _synonym_groups_for(norm_text: str) -> set[int]:
    groups: set[int] = set()
    if not norm_text:
        return groups
    for idx, grp in enumerate(UI_SYNONYM_GROUPS):
        for term in grp:
            if re.search(rf"(?:^|\s){re.escape(term)}(?:\s|$)", norm_text):
                groups.add(idx)
                break
    return groups


def score_ui_candidate(
    target: str,
    candidate: dict[str, Any],
    *,
    alias_label: str | None = None,
) -> float:
    """Role-aware fuzzy + synonym + alias confidence in `[0.0, 1.0]`."""
    if not isinstance(candidate, dict) or candidate.get("w", 1) <= 0 or candidate.get("h", 1) <= 0:
        return 0.0
    label = _candidate_label(candidate)
    if not label:
        return 0.0
    nt = normalize_ui_text(target)
    nl = normalize_ui_text(label)
    if not nt or not nl:
        return 0.0

    role = str(candidate.get("role") or "")
    role_bonus = 0.04 if role in _CLICKABLE_ROLES else (-0.08 if role not in INTERACTIVE else 0.0)

    # Tier 1: exact normalized label match.
    if nt == nl:
        return min(1.0, 0.96 + max(0.0, role_bonus))
    # Tier 2: learned alias cache match.
    if alias_label and normalize_ui_text(alias_label) == nl:
        return min(0.96, 0.92 + max(0.0, role_bonus))

    tt = set(nt.split())
    lt = set(nl.split())
    inter = len(tt & lt)
    union = max(1, len(tt | lt))
    coverage = inter / max(1, len(lt))
    # Precision guard: prevent short queries (e.g. "antigravity", "notes", "claude")
    # from auto-clicking long multi-word sidebar titles ("Antigravity student plan details").
    low_precision = len(lt) >= 2 and coverage < 0.55

    # Exact phrase containment (guarded when candidate is much longer than query).
    if len(nt) >= 3 and (nt in nl or nl in nt):
        if low_precision and len(lt) >= 3:
            return 0.42
        return min(0.90, 0.84 + role_bonus)

    jaccard = inter / union
    # Synonym group bonus: "continue with login" matches "Log in", "Continue with Google", "Continue with Apple".
    tg = _synonym_groups_for(nt)
    lg = _synonym_groups_for(nl)
    syn_hit = bool(tg & lg)
    seq_ratio = difflib.SequenceMatcher(None, nt, nl).ratio()

    base = max(jaccard * 0.85, seq_ratio * 0.78)
    if syn_hit:
        base = max(base, 0.68 + (0.08 if inter > 0 else 0.0))
    if low_precision and not (syn_hit and len(tt) >= 2 and len(lt) <= 3):
        base = min(base, 0.42)
    if base < 0.35:
        return 0.0
    return max(0.0, min(0.88, base + role_bonus))


def candidate_precision_ratio(target: str, label: str) -> float:
    nt = normalize_ui_text(target)
    nl = normalize_ui_text(label)
    if not nt or not nl:
        return 0.0
    if nt == nl:
        return 1.0
    tt = set(nt.split())
    lt = set(nl.split())
    return len(tt & lt) / max(1, len(lt))


def format_ambiguity_prompt(choices: list[str]) -> str:
    clean = [c.strip() for c in choices if c and c.strip()][:3]
    if not clean:
        return "I found multiple matching buttons — which one?"
    if len(clean) == 1:
        return f"Did you mean {clean[0]}?"
    if len(clean) == 2:
        return f"I see {clean[0]} and {clean[1]} — which one?"
    return f"I see {clean[0]}, {clean[1]}, and {clean[2]} — which one?"


def resolve_ax_candidates(
    target: str,
    candidates: list[dict[str, Any]] | None,
    *,
    app: str | None = None,
    alias_path=None,
    min_score: float = 0.58,
    tie_margin: float = 0.14,
) -> dict[str, Any]:
    """Classify AX/OCR candidates as unique `match`, `ambiguous`, or `miss`."""
    from ..ui_aliases import lookup_alias

    if not target or not candidates:
        return {"status": "miss"}
    alias_label = lookup_alias(app, normalize_ui_text(target), path=alias_path)
    scored: list[tuple[float, dict[str, Any], str]] = []
    for c in candidates:
        sc = score_ui_candidate(target, c, alias_label=alias_label)
        if sc >= min_score:
            scored.append((sc, c, _candidate_label(c)))
    if not scored:
        return {"status": "miss"}
    scored.sort(
        key=lambda item: (item[0], bool(item[1].get("layer")), item[1].get("role") in _CLICKABLE_ROLES), reverse=True
    )
    top_score, top_c, top_lbl = scored[0]
    if top_score >= 0.94 and (len(scored) == 1 or top_score - scored[1][0] >= 0.05):
        via = "alias" if (alias_label and normalize_ui_text(alias_label) == normalize_ui_text(top_lbl)) else "ax"
        return {
            "status": "match",
            "candidate": top_c,
            "score": top_score,
            "label": top_lbl,
            "via": via,
            "precision_ratio": candidate_precision_ratio(target, top_lbl),
        }
    # Group distinct competing labels within tie_margin for immediate spoken disambiguation.
    seen_labels: set[str] = set()
    close: list[tuple[float, dict[str, Any], str]] = []
    for sc, c, lbl in scored:
        key = normalize_ui_text(lbl)
        if not key or key in seen_labels:
            continue
        if top_score - sc <= tie_margin:
            seen_labels.add(key)
            close.append((sc, c, lbl))
        if len(close) >= 3:
            break
    if len(close) >= 2:
        choices = [lbl for _, _, lbl in close]
        return {
            "status": "ambiguous",
            "choices": choices,
            "candidates": [c for _, c, _ in close],
            "prompt": format_ambiguity_prompt(choices),
        }
    via = "alias" if (alias_label and normalize_ui_text(alias_label) == normalize_ui_text(top_lbl)) else "ax"
    return {
        "status": "match",
        "candidate": top_c,
        "score": top_score,
        "label": top_lbl,
        "via": via,
        "precision_ratio": candidate_precision_ratio(target, top_lbl),
    }


_SEARCH_ALIAS_PHRASES = frozenset(
    {"search field", "search box", "search bar", "search input", "search", "find box", "find field"}
)
_ADDRESS_ALIAS_PHRASES = frozenset({"address bar", "url bar", "location bar", "address field", "omnibox"})
_COMPOSER_ALIAS_PHRASES = frozenset(
    {
        "prompt box",
        "chat box",
        "message box",
        "input box",
        "text box",
        "input field",
        "text field",
        "ask box",
        "ask anything",
        "composer",
    }
)


def _has_rect(c: object) -> bool:
    if not isinstance(c, dict):
        return False
    x, y, w, h = c.get("x"), c.get("y"), c.get("w"), c.get("h")
    return (
        all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y, w, h))
        and float(w) > 0
        and float(h) > 0
    )


def match_semantic_input_role(
    target: str,
    candidates: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], float] | None:
    """Resolve generic input phrases ("search field", "address bar", "prompt box") via AX role/geometry."""
    from ..typing_engine import _is_secure_element

    if not target or not candidates:
        return None
    norm = " ".join(re.sub(r"[^a-z0-9\s]+", " ", target.lower()).split())
    norm = re.sub(r"^(?:the|a|an)\s+", "", norm).strip()
    if norm in _SEARCH_ALIAS_PHRASES:
        kind = "search"
    elif norm in _ADDRESS_ALIAS_PHRASES:
        kind = "address"
    elif norm in _COMPOSER_ALIAS_PHRASES:
        kind = "composer"
    else:
        return None

    editable = [
        c
        for c in candidates
        if _has_rect(c)
        and str(c.get("role") or "") in TEXT_ROLES
        and c.get("editable") is not False
        and c.get("enabled") is not False
        and not _is_secure_element(c)
    ]
    if not editable:
        return None

    def _score(c: dict[str, Any]) -> tuple[float, float]:
        role = str(c.get("role") or "")
        txt = candidate_text(c).lower()
        y = float(c.get("y", 0))
        w = float(c.get("w", 0))
        h = float(c.get("h", 0))
        focused = bool(c.get("focused"))
        area = w * h
        if kind == "search":
            if role == "AXSearchField":
                return (0.94, -y)
            if any(k in txt for k in ("search", "find", "query", "ask")):
                return (0.86 if role in ("AXComboBox", "AXTextField") else 0.80, -y)
            if role in ("AXComboBox", "AXTextField") and y < 220 and w >= 120:
                return (0.72, -y)
            return (0.0, 0.0)
        if kind == "address":
            if any(k in txt for k in ("address", "url", "location", "omnibox", "search or enter", "search google")):
                return (0.92, -y)
            if role in ("AXComboBox", "AXTextField") and y < 160 and w >= 180:
                return (0.78, w - y)
            return (0.0, 0.0)
        # Composer / prompt / chat / input box: prefer semantic label, then focus, then largest area.
        if any(k in txt for k in ("ask", "message", "prompt", "chat", "type", "write", "reply", "note")):
            return (0.88 if role == "AXTextArea" else 0.82, area)
        if focused:
            return (0.80, area)
        if w >= 120 and h >= 24:
            return (0.74 if role == "AXTextArea" else 0.68, area)
        return (0.0, 0.0)

    best_c, best_pair = max(((c, _score(c)) for c in editable), key=lambda item: item[1])
    if best_pair[0] <= 0.0:
        return None
    return best_c, best_pair[0]


def _is_sparse_chromium_ax(candidates: list[dict[str, Any]] | None, app: str | None = None) -> bool:
    """True when a likely Chromium/Electron window returned sparse web AX controls."""
    if app and not any(h in app.lower() for h in _CHROMIUM_APP_HINTS):
        return False
    if not candidates:
        return True
    interactive = sum(1 for c in candidates if isinstance(c, dict) and c.get("role") in INTERACTIVE)
    return len(candidates) <= 2 or interactive == 0


class ProviderGrounder:
    """Ask a vision model for one `click X Y` line on the newest frame.

    Works with `gemini-computer-use:<model>` (native computer-use actions on
    a 0-999 grid, mapped back to frame pixels by the adapter), any provider
    that takes images, and local servers (MLX via `mlx_vlm.server` or LM
    Studio) through `openai-compatible:` / `lmstudio:` specs.
    """

    def __init__(self, spec: str, config):
        from ..providers import get_provider

        self.spec = spec
        self.provider = get_provider(spec, config)
        self.name = spec
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
        from ..commands import GRID, NORM1000, coordinate_space, grid_to_frame

        grid = coordinate_space(self.provider) == NORM1000  # e.g. Gemini models point on a 0-1000 grid
        units = (
            f"on a 0-{GRID} grid (0 0 top-left, {GRID} {GRID} bottom-right)"
            if grid
            else f"in screenshot pixels (the screenshot is {frame.width}x{frame.height})"
        )
        prompt = (
            f"Click the center of: {target}.\n"
            f'Reply with exactly one line `click X Y` {units}, or `say "not found"` if it is not visible.'
        )
        msgs = [
            Message("system", "You are a GUI grounding model. Output one command line only."),
            Message("user", prompt),
        ]
        text = ""
        self.calls += 1
        async for chunk in self.provider.stream(msgs, images=[frame], max_tokens=200):
            text += chunk
        t = getattr(self.provider, "timing", None)
        self.input_tokens += getattr(t, "input_tokens", 0) or 0
        self.output_tokens += getattr(t, "output_tokens", 0) or 0
        for line in text.splitlines():
            if grid:
                p = parse_line(line, width=GRID + 1, height=GRID + 1)
                p = grid_to_frame(p, frame.width, frame.height) if isinstance(p, Command) else p
            else:
                p = parse_line(line, width=frame.width, height=frame.height)
            if isinstance(p, Command) and p.verb in POINTER and "x" in p.args:
                return int(p.args["x"]), int(p.args["y"])
        return None


AxQuery = Callable[[], Awaitable[list[dict] | None]]
AX_POLL_S = 0.25


class Resolver:
    """Tiers: AX fuzzy match (free, ms) -> a choice question over the numbered
    AX table (Decisions API, text only) -> pixel grounder on the frame."""

    def __init__(
        self,
        ax_query: AxQuery | None,
        grounder: ProviderGrounder | None,
        frame: Callable[[], Frame | None],
        chooser=None,
        max_choices: int = 40,
        *,
        elements: ElementStore | None = None,
        ring: FrameRing | None = None,
        window_rect: Callable[[], tuple[int, int, int, int] | None] | None = None,
    ):
        self.ax_query = ax_query
        self.elements = elements
        self.ring = ring  # a changed frame wakes a pending AX retry
        self.window_rect = window_rect
        self.grounder = grounder
        self.frame = frame
        self.chooser = chooser  # a Decider; None disables the choice tier
        self.max_choices = max_choices
        self.stats = {"ax": 0, "ax_choice": 0, "grounder": 0, "miss": 0}
        self.last_ax_ms = 0
        self.last_ocr_ms = 0

    def _found(self, c: dict, via: str, t0: float, score: float) -> Found:
        return Found(
            int(c.get("x", 0) + c.get("w", 0) / 2),
            int(c.get("y", 0) + c.get("h", 0) / 2),
            describe(c),
            via,
            (time.perf_counter() - t0) * 1000,
            score,
            c.get("role", ""),
        )

    async def _choose(self, target: str, cands: list[dict]) -> dict | None:
        from ..decide.base import Question

        usable = [c for c in cands if c.get("w", 0) > 0 and c.get("h", 0) > 0][: self.max_choices]
        if not usable:
            return None
        # Reading order, numbered, so "second" and "below X" are answerable.
        usable.sort(key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0)))
        options = [
            f"{i + 1}. {describe(c)}" + (f" = {c['value'][:40]!r}" if c.get("value") else "")
            for i, c in enumerate(usable)
        ]
        options.append("none of these")
        q = Question(
            name="target",
            kind="choice",
            instructions=f"Elements of the app on screen, in reading order (top to bottom). Which one does the user mean by: {target!r}?",
            options=options,
        )
        try:
            async with asyncio.timeout(6):
                answers = await self.chooser.decide([q])
        except Exception:
            return None
        a = answers[0] if answers else None
        if a is None or not a.choice or a.choice == "none of these":
            return None
        p = (a.probabilities or {}).get(a.choice, a.confidence if a.confidence is not None else 1.0)
        if p is not None and p < 0.4:
            return None
        return usable[options.index(a.choice)] if a.choice in options else None

    async def _matching_table(self, target: str, previous: ElementTable | None) -> None:
        while True:
            previous = await self.elements.next_table(previous)
            if match_ax(target, list(previous.elements.values())):
                return

    async def _wait_for_retry(self, target: str, previous: ElementTable | None, delay: float, seq: int) -> None:
        """Wait up to `delay` for a reason to query AX again: a pushed table
        that matches (never act on its coordinates) or a changed screen frame
        after `seq` (public #71: the control usually appears with the frame,
        so the retry runs then instead of at the end of a fixed delay)."""
        waits = []
        if self.elements is not None:
            waits.append(self._matching_table(target, previous))
        if self.ring is not None:
            waits.append(self.ring.wait_for(lambda f: f.seq > seq and f.changed, timeout=delay))
        if not waits:
            await asyncio.sleep(delay)
            return
        tasks = [asyncio.ensure_future(w) for w in waits]
        try:
            # The table can be truncated or the client may not push one: the delay still bounds the wait.
            await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def find(self, target: str, *, wait_s: float = 1.5) -> Found | None:
        """AX first (retrying briefly: the element may be about to appear),
        semantic input role alias, then OCR (cropped + 1 accurate retry <= 1.2s),
        then the grounder."""
        t0 = time.perf_counter()
        self.last_ax_ms = 0
        self.last_ocr_ms = 0
        deadline = t0 + wait_s
        cands: list[dict] | None = None
        ax_t0 = time.perf_counter()
        while self.ax_query is not None:
            # A table can arrive while the client is answering ax.query.
            previous = self.elements.latest if self.elements is not None else None
            seq = self.ring.seq if self.ring is not None else 0  # a frame during the query wakes the retry
            cands = await self.ax_query()
            if cands is None:  # client cannot answer AX queries
                break
            usable_cands = [c for c in cands if _has_rect(c)]
            m = match_ax(target, usable_cands)
            if m:
                c, s = m
                self.last_ax_ms = round((time.perf_counter() - ax_t0) * 1000)
                self.stats["ax"] += 1
                return self._found(c, "ax", t0, s)
            sem = match_semantic_input_role(target, usable_cands)
            if sem:
                c, s = sem
                self.last_ax_ms = round((time.perf_counter() - ax_t0) * 1000)
                self.stats["ax"] += 1
                return self._found(c, "ax+role", t0, s)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            await self._wait_for_retry(target, previous, min(AX_POLL_S, remaining), seq)
        if self.ax_query is not None:
            self.last_ax_ms = round((time.perf_counter() - ax_t0) * 1000)
        if cands and self.chooser is not None:
            usable_choose = [c for c in cands if _has_rect(c)]
            c = await self._choose(target, usable_choose)
            if c is not None and _has_rect(c):
                self.stats["ax_choice"] += 1
                return self._found(c, "ax+choice", t0, 0.8)
        frame = self.frame()
        if frame is not None:
            from ..ocr_ground import find_text_via_ocr

            wr_fn = getattr(self, "window_rect", None)
            wr = wr_fn() if callable(wr_fn) else None
            ocr_t0 = time.perf_counter()
            ocr_res = await asyncio.to_thread(
                find_text_via_ocr,
                target,
                getattr(frame, "jpeg", None),
                frame.width,
                frame.height,
                timeout_s=1.2,
                window_rect=wr,
                allow_accurate_retry=True,
            )
            self.last_ocr_ms = round((time.perf_counter() - ocr_t0) * 1000)
            if ocr_res and ocr_res.get("status") == "match":
                cand = ocr_res.get("candidate")
                if _has_rect(cand):
                    self.stats["grounder"] += 1
                    return self._found(cand, "ocr", t0, float(ocr_res.get("score") or 0.7))
        if self.grounder is not None and frame is not None:
            try:
                async with asyncio.timeout(15):
                    pt = await self.grounder.locate(target, frame)
            except Exception:
                pt = None
            if pt:
                self.stats["grounder"] += 1
                return Found(
                    pt[0], pt[1], target, f"grounder:{self.grounder.name}", (time.perf_counter() - t0) * 1000, 0.7
                )
        self.stats["miss"] += 1
        return None
