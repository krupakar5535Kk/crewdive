"""Multi-strategy typing engine, 3-state focus classifier, and effect verification.

Zero `shell=True`, zero plaintext logging (only lengths and strategy names),
and lazy macOS framework imports so Linux/Windows CI stays clean.

Design note on `AXEnhancedUserInterface`:
We intentionally do NOT flip `AXEnhancedUserInterface` globally on Chromium
windows (matching `SecureFieldMask.swift`, because it alters window behavior).
Instead we combine a safe read-only focus probe, known-composer selection,
auth/payment URL/title gating, and explicit user confirmation for unverifiable
non-auth web inputs.
"""

from __future__ import annotations

import io
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Protocol

from PIL import Image, ImageChops, ImageStat

CONFIRMED_SECURE = "secure"
CONFIRMED_EDITABLE = "editable"
UNVERIFIED_WEB_OR_UNKNOWN = "unverified"
UNKNOWN = "unknown"
DEFAULT_PASTE_SETTLE_S = 0.18

SECURE_ROLES = frozenset({"AXSecureTextField"})
EDITABLE_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXWebArea"})
COMPOSER_APPS = frozenset(
    {
        "notes",
        "textedit",
        "antigravity",
        "visual studio code",
        "code",
        "cursor",
        "claude",
        "chatgpt",
        "gemini",
        "slack",
        "discord",
        "notion",
        "obsidian",
        "messages",
    }
)
SECURE_APP_HINTS = (
    "keychain",
    "securityagent",
    "usernotificationcenter",
    "loginwindow",
    "lock screen",
    "1password",
    "bitwarden",
    "lastpass",
    "dashlane",
)

_AUTH_PAYMENT_RX = re.compile(
    r"\b(?:login|log\s+in|sign\s+in|signin|auth|oauth|sso|2fa|mfa|otp|one[- ]time|"
    r"passcode|password|pin|cvv|keychain|touch\s*id|checkout|payment|billing|bank|banking|"
    r"credit\s+card|debit\s+card|wallet|stripe|paypal)\b",
    re.I,
)
_SECURE_LABEL_RX = re.compile(
    r"\b(?:password|passcode|pin|secret|token|otp|one[- ]time|cvv|security\s+code|ssn|keychain|recovery\s+key)\b",
    re.I,
)
_LEADING_FILLER_RX = re.compile(
    r"^(?:hey\s+crewdive|hey\s+freefall|can\s+you|could\s+you|please|okay|ok|hey|hi|just)(?:[,:\s]+|$)",
    re.I,
)
_CLICK_AND_TYPE_RX = re.compile(
    r"^(?:click|tap|focus)\s+(?:(?:on|in|into)\s+)?(?:the\s+)?(.+?)\s+and\s+(?:type|dictate|write|enter(?:\s+text)?)\s+(.+)$",
    re.I | re.S,
)
_DIRECT_TYPE_RX = re.compile(
    r"^(type|dictate|write|enter\s+text|enter)\s+(.+)$",
    re.I | re.S,
)
_TRAILING_ENTER_RX = re.compile(
    r"^(.*?)(?:,?\s+and\s+(?:(?:press|hit)\s+(enter|return)|send(?:\s+it)?))\s*[.!?]*$",
    re.I | re.S,
)
_CONVERSATIONAL_TYPE_RX = re.compile(
    r"^(?:of|is|are|was|were|does|do|did|can|could|should|would|will|has|have|had|that|this|which|what|for|in|to)\b",
    re.I,
)
_TASKY_WRITE_RX = re.compile(r"\b(?:in|into|on|onto|to|for|from|about|email|reply|message)\b", re.I)
_PUNCT_NEED_PASTE_RX = re.compile(r"[,;:\"'!?@#$%^&*()\[\]{}<>\\|`~]")


@dataclass(frozen=True)
class TypingIntent:
    text: str
    click_target: str | None = None
    press_enter: bool = False
    send_requested: bool = False
    explicit_verb: str = "type"


def _strip_leading_fillers(text: str) -> str:
    cur = text.strip()
    for _ in range(6):
        m = _LEADING_FILLER_RX.match(cur)
        if not m:
            break
        cur = cur[m.end() :].lstrip()
    return cur


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        return s[1:-1]
    return s


def _split_trailing_enter(body: str) -> tuple[str, bool, bool]:
    """Strip explicit trailing `and press enter` / `and send` without touching inner commas."""
    m = _TRAILING_ENTER_RX.fullmatch(body.strip())
    if not m:
        return body.strip(), False, False
    head = m.group(1).strip()
    if not head:
        return body.strip(), False, False
    send_req = m.group(2) is None
    return head, True, send_req


def parse_typing_command(text: str | None) -> TypingIntent | None:
    """Parse natural direct typing commands without hijacking questions or planner tasks."""
    if not isinstance(text, str):
        return None
    raw = _strip_leading_fillers(text)
    if not raw or len(raw) > 2000:
        return None

    m_ct = _CLICK_AND_TYPE_RX.fullmatch(raw)
    if m_ct:
        target = m_ct.group(1).strip().strip("\"'")
        tail = m_ct.group(2).strip()
        if not target or len(target) > 64 or re.search(r"[`$;|]", target):
            return None
        body, press_enter, send_req = _split_trailing_enter(tail)
        body = _unquote(body)
        if not body:
            return None
        return TypingIntent(
            text=body,
            click_target=target,
            press_enter=press_enter,
            send_requested=send_req,
            explicit_verb="click_and_type",
        )

    m_dt = _DIRECT_TYPE_RX.fullmatch(raw)
    if not m_dt:
        return None
    verb = " ".join(m_dt.group(1).lower().split())
    tail = m_dt.group(2).strip()
    if not tail:
        return None
    is_quoted = len(tail) >= 2 and tail[0] == tail[-1] and tail[0] in {'"', "'"}
    body, press_enter, send_req = _split_trailing_enter(tail)
    body = _unquote(body)
    if not body:
        return None

    if not is_quoted:
        low_body = body.lower()
        # Avoid hijacking conversational phrases like "type of model we use" or "enter a room".
        if verb in {"type", "enter"} and _CONVERSATIONAL_TYPE_RX.match(low_body):
            return None
        if verb == "enter" and re.match(r"^(?:a|an|the|my|this|that)\b", low_body):
            return None
        if verb == "type" and re.match(r"^(?:a\s+reply|a\s+message|an\s+email|something)\b", low_body):
            return None
        # Keep tasky unquoted `write ... in Notes` / `write a reply to Bob` on the planner path.
        if verb == "write" and (re.match(r"^(?:a|an|the|my|me)\b", low_body) or _TASKY_WRITE_RX.search(low_body)):
            return None

    return TypingIntent(
        text=body,
        click_target=None,
        press_enter=press_enter,
        send_requested=send_req,
        explicit_verb=verb,
    )


def is_auth_or_payment_context(
    frontmost_app: str | None = None,
    window_title: str | None = None,
    url: str | None = None,
) -> bool:
    """True when app, window title, or URL hints at authentication, password, or payment."""
    app_low = (frontmost_app or "").strip().lower()
    if app_low and any(h in app_low for h in SECURE_APP_HINTS):
        return True
    blob = " ".join(x for x in (window_title, url) if isinstance(x, str) and x.strip())
    return bool(blob and _AUTH_PAYMENT_RX.search(blob))


def _is_secure_element(el: dict[str, Any] | None) -> bool:
    if not isinstance(el, dict):
        return False
    role = str(el.get("role") or "")
    if role in SECURE_ROLES or "secure" in role.lower() or "password" in role.lower():
        return True
    if el.get("secure") is True or el.get("password") is True:
        return True
    blob = " ".join(str(el.get(k) or "") for k in ("label", "title", "placeholder", "description", "id", "dialog"))
    return bool(blob and _SECURE_LABEL_RX.search(blob))


def _is_editable_element(el: dict[str, Any] | None) -> bool:
    if not isinstance(el, dict) or _is_secure_element(el):
        return False
    if el.get("editable") is False or el.get("enabled") is False:
        return False
    role = str(el.get("role") or "")
    return role in EDITABLE_ROLES


def _probe_safe_target(
    candidates: list[dict[str, Any]] | None,
    frontmost_app: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """Find either a unique editable input or the largest obvious composer in a known app."""
    if not candidates:
        return None, "no_candidates"
    editable = [
        c
        for c in candidates
        if isinstance(c, dict) and _is_editable_element(c) and float(c.get("w") or 0) > 0 and float(c.get("h") or 0) > 0
    ]
    if not editable:
        return None, "no_editable"
    if len(editable) == 1:
        return editable[0], "probe_unique_input"
    app_low = (frontmost_app or "").strip().lower()
    if any(name in app_low for name in COMPOSER_APPS):
        # Prefer multi-line composer / prompt box over tiny toolbar search fields.
        composers = [
            c
            for c in editable
            if float(c.get("w") or 0) >= 120
            and float(c.get("h") or 0) >= 24
            and not _AUTH_PAYMENT_RX.search(
                " ".join(str(c.get(k) or "") for k in ("label", "title", "placeholder", "id"))
            )
        ]
        if composers:
            composers.sort(
                key=lambda c: (
                    str(c.get("role") or "") == "AXTextArea",
                    float(c.get("w") or 0) * float(c.get("h") or 0),
                ),
                reverse=True,
            )
            return composers[0], "probe_composer"
    return None, "ambiguous_inputs"


def classify_focus(
    ax_focus: dict[str, Any] | None,
    candidates: list[dict[str, Any]] | None = None,
    *,
    frontmost_app: str | None = None,
    window_title: str | None = None,
    url: str | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """Classify focus into `secure`, `editable`, or `unverified` (never blind-guesses auth)."""
    if is_auth_or_payment_context(frontmost_app=frontmost_app) and any(
        h in (frontmost_app or "").strip().lower() for h in SECURE_APP_HINTS
    ):
        return CONFIRMED_SECURE, "secure_app", None

    if isinstance(ax_focus, dict):
        if _is_secure_element(ax_focus):
            return CONFIRMED_SECURE, "secure_field", None
        if _is_editable_element(ax_focus):
            return CONFIRMED_EDITABLE, "ax_focus_editable", ax_focus

    if is_auth_or_payment_context(frontmost_app=frontmost_app, window_title=window_title, url=url):
        return UNVERIFIED_WEB_OR_UNKNOWN, "auth_or_payment", None

    # If the window exposes only secure/password input(s), report CONFIRMED_SECURE.
    if candidates:
        input_like = [
            c
            for c in candidates
            if isinstance(c, dict)
            and (str(c.get("role") or "") in (EDITABLE_ROLES | SECURE_ROLES) or _is_secure_element(c))
        ]
        if input_like and all(_is_secure_element(c) for c in input_like):
            return CONFIRMED_SECURE, "secure_only_candidate", None

    target, reason = _probe_safe_target(candidates, frontmost_app)
    if target is not None:
        return CONFIRMED_EDITABLE, reason, target
    return UNVERIFIED_WEB_OR_UNKNOWN, reason, None


def choose_strategy(text: str, focus_state: str = CONFIRMED_EDITABLE) -> str:
    """Pick fastest reliable injection strategy (`paste` or `cgevent`)."""
    if len(text) > 12 or "\n" in text or "\r" in text or "\t" in text:
        return "paste"
    if any(ord(ch) > 127 for ch in text):
        return "paste"
    if _PUNCT_NEED_PASTE_RX.search(text):
        return "paste"
    return "cgevent"


def alternate_strategy(current: str, focus_state: str) -> str | None:
    if current == "paste":
        return "cgevent"
    if current == "cgevent":
        return "paste"
    if current == "ax":
        return None
    return "ax" if focus_state == CONFIRMED_EDITABLE else None


class Pasteboard(Protocol):
    def snapshot(self) -> list[dict[str, bytes]]:
        """Capture current pasteboard items (`{uti: raw_bytes}`)."""

    def write_text(self, text: str) -> bool:
        """Write UTF-8 text to pasteboard without logging its value."""

    def restore(self, items: list[dict[str, bytes]]) -> bool:
        """Restore previously captured pasteboard items verbatim."""


class MacPasteboard:
    """In-memory `AppKit.NSPasteboard` save/restore wrapper (macOS only, no shell)."""

    def snapshot(self) -> list[dict[str, bytes]]:
        if sys.platform != "darwin":
            return []
        try:
            from AppKit import NSPasteboard

            pb = NSPasteboard.generalPasteboard()
            out: list[dict[str, bytes]] = []
            for item in pb.pasteboardItems() or ():
                entry: dict[str, bytes] = {}
                for uti in item.types() or ():
                    data = item.dataForType_(uti)
                    if data is not None:
                        entry[str(uti)] = bytes(data)
                if entry:
                    out.append(entry)
            return out
        except Exception:
            return []

    def write_text(self, text: str) -> bool:
        if sys.platform != "darwin":
            return False
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString

            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            return bool(pb.setString_forType_(text, NSPasteboardTypeString))
        except Exception:
            return False

    def restore(self, items: list[dict[str, bytes]]) -> bool:
        if sys.platform != "darwin":
            return False
        try:
            from AppKit import NSPasteboard, NSPasteboardItem
            from Foundation import NSData

            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            if not items:
                return True
            restored = []
            for entry in items:
                pb_item = NSPasteboardItem.alloc().init()
                for uti, raw in entry.items():
                    data = NSData.dataWithBytes_length_(raw, len(raw))
                    pb_item.setData_forType_(data, uti)
                restored.append(pb_item)
            return bool(pb.writeObjects_(restored))
        except Exception:
            return False


def _log_typing(strategy: str, length: int, ok: bool, detail: str = "") -> None:
    suffix = f" detail={detail}" if detail else ""
    print(f"typing_engine strategy={strategy} len={int(length)} ok={ok}{suffix}", file=sys.stderr, flush=True)


def paste_with_restore(
    text: str,
    paste_hotkey_fn,
    *,
    pasteboard: Pasteboard | None = None,
    settle_s: float = DEFAULT_PASTE_SETTLE_S,
) -> bool:
    """Snapshot clipboard, paste via hotkey callback, wait for app read, restore prior bytes."""
    pb: Pasteboard = pasteboard if pasteboard is not None else MacPasteboard()
    saved = pb.snapshot()
    wrote = False
    ok = False
    try:
        wrote = pb.write_text(text)
        if not wrote:
            _log_typing("paste", len(text), False, "clipboard_write_failed")
            return False
        ok = bool(paste_hotkey_fn())
        if ok and settle_s > 0:
            time.sleep(settle_s)
    finally:
        if wrote:
            pb.restore(saved)
    _log_typing("paste", len(text), ok)
    return ok


def write_ax_value_focused(text: str) -> bool:
    """Best-effort `AXValue` fallback on a confirmed-editable focused macOS control."""
    if sys.platform != "darwin":
        return False
    try:
        import ApplicationServices as AS  # type: ignore

        sys_el = AS.AXUIElementCreateSystemWide()
        err, focused = AS.AXUIElementCopyAttributeValue(sys_el, "AXFocusedUIElement", None)
        if err != 0 or focused is None:
            return False
        err_r, role = AS.AXUIElementCopyAttributeValue(focused, "AXRole", None)
        if err_r != 0 or str(role or "") not in (EDITABLE_ROLES - {"AXWebArea"}):
            return False
        set_err = AS.AXUIElementSetAttributeValue(focused, "AXValue", text)
        ok = set_err == 0
        _log_typing("ax", len(text), ok)
        return ok
    except Exception:
        return False


def roi_changed(
    before_jpeg: bytes | None,
    after_jpeg: bytes | None,
    rect: tuple[int, int, int, int] | list[int] | None,
    width: int,
    height: int,
    *,
    scale: float = 1.0,
    threshold: float = 1.8,
) -> bool:
    """In-memory ROI pixel difference check (zero disk writes, zero text logged)."""
    if not before_jpeg or not after_jpeg or width <= 0 or height <= 0:
        return False
    try:
        sc = max(1.0, float(scale))
        if rect and len(rect) == 4:
            rx, ry, rw, rh = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            box = (
                max(0, int(round(rx * sc))),
                max(0, int(round(ry * sc))),
                min(width, int(round((rx + rw) * sc))),
                min(height, int(round((ry + rh) * sc))),
            )
        else:
            box = (0, 0, width, height)
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            return False
        with Image.open(io.BytesIO(before_jpeg)) as im1, Image.open(io.BytesIO(after_jpeg)) as im2:
            c1 = im1.convert("RGB").crop(box)
            c2 = im2.convert("RGB").crop(box)
            if c1.size != c2.size:
                return True
            diff = ImageChops.difference(c1, c2)
            means = ImageStat.Stat(diff).mean
            return (sum(means) / max(1, len(means))) >= threshold
    except Exception:
        return False


def verify_type_landed(
    *,
    ax_value_before: str | None = None,
    ax_value_after: str | None = None,
    before_jpeg: bytes | None = None,
    after_jpeg: bytes | None = None,
    rect: tuple[int, int, int, int] | list[int] | None = None,
    width: int = 0,
    height: int = 0,
    scale: float = 1.0,
) -> tuple[bool, str]:
    """Verify typed text landed via `AXValue` delta or in-memory ROI diff."""
    if ax_value_after is not None and ax_value_before is not None and ax_value_after != ax_value_before:
        return True, "ax_value"
    if roi_changed(before_jpeg, after_jpeg, rect, width, height, scale=scale):
        return True, "roi"
    return False, "none"


def verify_click_effect(
    *,
    before_role: str | None = None,
    after_role: str | None = None,
    before_app: str | None = None,
    after_app: str | None = None,
    before_title: str | None = None,
    after_title: str | None = None,
    before_jpeg: bytes | None = None,
    after_jpeg: bytes | None = None,
    click_point: tuple[int, int] | None = None,
    width: int = 0,
    height: int = 0,
    scale: float = 1.0,
    radius: int = 48,
) -> tuple[bool, str]:
    """Check whether a click produced an observable focus, app, title, or ROI change."""
    if after_role and after_role != before_role:
        return True, "focus"
    if after_app and before_app and after_app != before_app:
        return True, "app"
    if after_title and before_title and after_title != before_title:
        return True, "title"
    if click_point is not None and width > 0 and height > 0:
        cx, cy = int(click_point[0]), int(click_point[1])
        rect = (max(0, cx - radius), max(0, cy - radius), radius * 2, radius * 2)
        if roi_changed(before_jpeg, after_jpeg, rect, width, height, scale=scale):
            return True, "roi"
    return False, "none"


def display_point_parity(
    bbox: tuple[float, float, float, float],
    full_width: int,
    full_height: int,
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    scale: float = 1.0,
    margin: int = 12,
) -> tuple[int, int]:
    """Convert Vision normalized bottom-left bbox inside optional `window_rect` to Quartz top-left."""
    from .ocr_ground import vision_box_to_display_point

    if window_rect is None:
        return vision_box_to_display_point(bbox, full_width, full_height, scale=scale)
    wx, wy, ww, wh = (int(window_rect[0]), int(window_rect[1]), int(window_rect[2]), int(window_rect[3]))
    if ww <= 16 or wh <= 16:
        return vision_box_to_display_point(bbox, full_width, full_height, scale=scale)
    sc = max(1.0, float(scale))
    x0 = max(0, int(round((wx - margin) * sc)))
    y0 = max(0, int(round((wy - margin) * sc)))
    x1 = min(full_width, int(round((wx + ww + margin) * sc)))
    y1 = min(full_height, int(round((wy + wh + margin) * sc)))
    if x1 - x0 < 32 or y1 - y0 < 32:
        return vision_box_to_display_point(bbox, full_width, full_height, scale=scale)
    lx, ly = vision_box_to_display_point(bbox, x1 - x0, y1 - y0, scale=scale)
    return int(round(x0 / sc)) + lx, int(round(y0 / sc)) + ly
