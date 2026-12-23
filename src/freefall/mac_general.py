"""Universal whole-macOS control helpers (zero `shell=True`, argv-only).

Covers:
1. Native macOS menu-bar control (`AXMenuBar`) via argv-escaped System Events.
2. Universal window & space management with visible-screen bounds clamping.
3. Safe Finder & file operations scoped strictly to user directories
   (`~/Desktop`, `~/Documents`, `~/Downloads`), gating overwrites/deletes.
4. Smart focus recovery picking a single unambiguous non-secure editable field.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .mac_control import discover_mac_apps, resolve_installed_app

_SE_COOLDOWN_S = 60.0
_se_fail_count = 0
_se_open_until = 0.0
SYSTEM_EVENTS_GRANT_MSG = "Grant System Events under Privacy & Security → Automation for Freefall."
_SE_AUTH_ERR_RX = re.compile(
    r"-1743|not\s+authoriz|not\s+allowed\s+to\s+send\s+apple\s+events|assistive\s+access", re.I
)


def system_events_breaker_state(*, now: float | None = None) -> dict[str, Any]:
    ts = time.monotonic() if now is None else float(now)
    rem = max(0.0, _se_open_until - ts)
    return {
        "open": rem > 0.0,
        "consecutive_failures": _se_fail_count,
        "cooldown_remaining_s": round(rem, 1),
    }


def reset_system_events_breaker() -> None:
    global _se_fail_count, _se_open_until
    _se_fail_count = 0
    _se_open_until = 0.0


def _check_se_breaker() -> str | None:
    if system_events_breaker_state()["open"]:
        return SYSTEM_EVENTS_GRANT_MSG
    return None


def _record_se_success() -> None:
    reset_system_events_breaker()


def _record_se_failure(stderr_text: str = "", *, timed_out: bool = False) -> str | None:
    global _se_fail_count, _se_open_until
    if timed_out or _SE_AUTH_ERR_RX.search(stderr_text or ""):
        _se_fail_count += 1
        _se_open_until = time.monotonic() + _SE_COOLDOWN_S
        return SYSTEM_EVENTS_GRANT_MSG
    return None


_BAD_SHELL_CHARS = re.compile(r"[`$;|<>\\]|\$\(|&&")
_FILLER_PREFIX = re.compile(
    r"^(?:hey\s+crewdive|hey\s+freefall|can\s+you|could\s+you|go\s+ahead\s+and|please|hey|hi|okay|ok|crewdive|freefall|just|now)(?:[,:\s]+|$)",
    re.I,
)
_PLEASE_SUFFIX = re.compile(r"\s+please[.!?]*$", re.I)

# ------------------------------------------------------------------ menu bar
_MENU_EXPLICIT_RX = re.compile(
    r"^(?:in\s+(?:the\s+)?menu\s*bar\s+(?:click|open|select|press)|menu\s*bar|menu)\s+(.+)$",
    re.I,
)
_MENU_IMPLICIT_RX = re.compile(
    r"^(?:click|open|select)\s+(File|Edit|View|Window|Help|Format|Insert|Go|Bookmarks|History|Tabs|Profiles|Develop|Tools|Run|Terminal|Selection|Debug|Shell|Note|Notes|Font|Arrange|Share|Playback|Controls|Accounts)\s+([A-Za-z0-9][A-Za-z0-9 /+_-]{0,40})$",
    re.I,
)
_DESTRUCTIVE_MENU_RX = re.compile(
    r"\b(?:delete|move\s+to\s+trash|empty\s+trash|erase|format|factory\s+reset|reset\s+all|"
    r"quit|send|purchase|buy|pay|checkout|sign\s+out|log\s+out|shut\s*down|restart|remove)\b",
    re.I,
)
_MENU_STOP_WORDS = frozenset({"and", "then", "or"})


def strip_fillers(text: str) -> str:
    cur = " ".join((text or "").strip().split())
    for _ in range(6):
        m = _FILLER_PREFIX.match(cur)
        if not m:
            break
        cur = cur[m.end() :].lstrip()
    cur = _PLEASE_SUFFIX.sub("", cur).strip().rstrip(".!?").strip()
    return cur


def _split_menu_path(raw: str) -> tuple[str, ...] | None:
    cleaned = raw.strip().strip("\"'")
    if not cleaned or len(cleaned) > 100 or _BAD_SHELL_CHARS.search(cleaned):
        return None
    if ">" in cleaned:
        parts = [" ".join(p.strip().split()) for p in cleaned.split(">")]
    else:
        tokens = cleaned.split()
        if not tokens or len(tokens) > 5:
            return None
        if any(t.lower() in _MENU_STOP_WORDS for t in tokens):
            return None
        if len(tokens) == 1:
            parts = [tokens[0]]
        else:
            # First word is the top-level menu bar item ("File", "View", "Edit"...);
            # the remaining words form the menu item label ("Zoom In", "Save As").
            parts = [tokens[0], " ".join(tokens[1:])]
    if not parts or len(parts) > 4:
        return None
    if any(not p or len(p) > 40 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .,+_/-]*", p) for p in parts):
        return None
    return tuple(parts)


def parse_menu_command(text: str) -> tuple[str, ...] | None:
    """Parse natural macOS menu-bar commands without hijacking app opens."""
    if not isinstance(text, str):
        return None
    s = strip_fillers(text)
    if not s or len(s) > 110 or _BAD_SHELL_CHARS.search(s):
        return None
    if m := _MENU_EXPLICIT_RX.fullmatch(s):
        return _split_menu_path(m.group(1))
    if m := _MENU_IMPLICIT_RX.fullmatch(s):
        top = m.group(1).strip()
        sub = " ".join(m.group(2).strip().split())
        if any(w.lower() in _MENU_STOP_WORDS for w in sub.split()):
            return None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .,+_/-]*", sub):
            return None
        return (top, sub)
    return None


def is_destructive_menu_path(path: tuple[str, ...]) -> bool:
    return bool(_DESTRUCTIVE_MENU_RX.search(" ".join(path)))


_MENU_SCRIPT = """on run argv
  set topName to item 1 of argv
  tell application "System Events"
    set frontProc to first application process whose frontmost is true
    set mb to menu bar 1 of frontProc
    set topItem to first menu bar item of mb whose name is topName
    if (count of argv) is 1 then
      click topItem
      return "opened"
    end if
    set curMenu to menu 1 of topItem
    repeat with i from 2 to (count of argv)
      set targetName to item i of argv
      set matchedItem to missing value
      repeat with mi in (every menu item of curMenu)
        try
          set nm to name of mi
          if nm is not missing value then
            if nm is targetName or nm is (targetName & "…") or nm is (targetName & "...") then
              set matchedItem to mi
              exit repeat
            end if
          end if
        end try
      end repeat
      if matchedItem is missing value then
        return "not_found"
      end if
      if i < (count of argv) then
        set curMenu to menu 1 of matchedItem
      else
        click matchedItem
        return "clicked"
      end if
    end repeat
  end tell
end run"""


def run_menu_action(path: tuple[str, ...], *, confirmed: bool = False) -> tuple[bool, str | None]:
    """Traverse frontmost app's `AXMenuBar` via argv-escaped System Events (`shell=False`)."""
    if not path or len(path) > 4:
        return False, "invalid_menu_path"
    if any(not p or _BAD_SHELL_CHARS.search(p) for p in path):
        return False, "invalid_menu_path"
    if is_destructive_menu_path(path) and not confirmed:
        return False, f"confirm_required:destructive_menu:{' > '.join(path)}"
    if msg := _check_se_breaker():
        return False, msg
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", _MENU_SCRIPT, "--", *path],
            shell=False,
            check=False,
            timeout=5,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        _record_se_failure(timed_out=True)
        return False, SYSTEM_EVENTS_GRANT_MSG
    except OSError:
        return False, "menu_unavailable"
    out = proc.stdout.strip()
    if proc.returncode != 0:
        if msg := _record_se_failure(proc.stderr or ""):
            return False, msg
        return False, "menu_ax_error"
    _record_se_success()
    if out == "not_found":
        return False, f"menu_item_not_found:{' > '.join(path)}"
    return True, None


# --------------------------------------------------------- window & spaces
@dataclass(frozen=True)
class WindowAction:
    action: str  # maximize | snap_left | snap_right | center | minimize | hide_app | close_window | next_window | next_space | prev_space
    app: str = ""
    destructive: bool = False


_WIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "maximize",
        re.compile(r"^(?:maximize(?:\s+(?:the\s+|this\s+)?window)?|fill(?:\s+the)?\s+screen|full\s+width)$", re.I),
    ),
    (
        "snap_left",
        re.compile(
            r"^(?:(?:snap|move|put)\s+(?:the\s+|this\s+)?(?:window\s+)?(?:to\s+)?(?:the\s+)?left(?:\s+half)?|left\s+half)$",
            re.I,
        ),
    ),
    (
        "snap_right",
        re.compile(
            r"^(?:(?:snap|move|put)\s+(?:the\s+|this\s+)?(?:window\s+)?(?:to\s+)?(?:the\s+)?right(?:\s+half)?|right\s+half)$",
            re.I,
        ),
    ),
    (
        "center",
        re.compile(r"^(?:center(?:\s+(?:the\s+|this\s+)?window)?|centre(?:\s+(?:the\s+|this\s+)?window)?)$", re.I),
    ),
    ("minimize", re.compile(r"^(?:minimize|minimise)(?:\s+(?:the\s+|this\s+)?window)?$", re.I)),
    ("close_window", re.compile(r"^close\s+(?:the\s+|this\s+)?window$", re.I)),
    ("next_window", re.compile(r"^(?:next|switch)\s+window$", re.I)),
    ("next_space", re.compile(r"^(?:(?:move|switch|go)\s+(?:to\s+)?(?:the\s+)?)?next\s+space$", re.I)),
    ("prev_space", re.compile(r"^(?:(?:move|switch|go)\s+(?:to\s+)?(?:the\s+)?)?(?:previous|prev)\s+space$", re.I)),
)
_HIDE_APP_RX = re.compile(r"^hide\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9 .+'_-]{0,48})$", re.I)

WINDOW_PRESS_LINES: dict[str, str] = {
    "next_window": "press cmd+`",
    "next_space": "press control+right",
    "prev_space": "press control+left",
    "minimize": "press cmd+m",
}


def parse_window_command(text: str, *, apps: dict[str, str] | None = None) -> WindowAction | None:
    if not isinstance(text, str):
        return None
    s = strip_fillers(text)
    if not s or len(s) > 72 or _BAD_SHELL_CHARS.search(s):
        return None
    for action, rx in _WIN_PATTERNS:
        if rx.fullmatch(s):
            return WindowAction(action=action, destructive=(action == "close_window"))
    if m := _HIDE_APP_RX.fullmatch(s):
        raw_app = m.group(1).strip()
        if raw_app.lower() in {"this app", "the app", "app", "current app"}:
            return WindowAction(action="hide_app", app="")
        installed = resolve_installed_app(raw_app, apps=apps)
        if installed:
            return WindowAction(action="hide_app", app=installed)
    return None


def compute_window_frame(action: str, visible_bounds: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Compute clamped `(x, y, w, h)` within `visible_bounds = (vx, vy, vw, vh)`."""
    vx, vy, vw, vh = (
        int(visible_bounds[0]),
        int(visible_bounds[1]),
        max(1, int(visible_bounds[2])),
        max(1, int(visible_bounds[3])),
    )
    if action == "maximize":
        x, y, w, h = vx, vy, vw, vh
    elif action == "snap_left":
        x, y, w, h = vx, vy, max(1, vw // 2), vh
    elif action == "snap_right":
        half = max(1, vw // 2)
        x, y, w, h = vx + half, vy, max(1, vw - half), vh
    elif action == "center":
        w = max(1, min(vw, int(round(vw * 0.72))))
        h = max(1, min(vh, int(round(vh * 0.78))))
        x = vx + (vw - w) // 2
        y = vy + (vh - h) // 2
    else:
        raise ValueError(f"unsupported window geometry action: {action!r}")
    # Clamp strictly inside visible bounds.
    x = max(vx, min(x, vx + vw - 1))
    y = max(vy, min(y, vy + vh - 1))
    w = max(1, min(w, vx + vw - x))
    h = max(1, min(h, vy + vh - y))
    return (x, y, w, h)


_SCREEN_BOUNDS_SCRIPT = """tell application "Finder" to get bounds of window of desktop"""
_SET_WIN_FRAME_SCRIPT = """on run argv
  set tx to (item 1 of argv) as integer
  set ty to (item 2 of argv) as integer
  set tw to (item 3 of argv) as integer
  set th to (item 4 of argv) as integer
  tell application "System Events"
    set frontProc to first application process whose frontmost is true
    if (count of windows of frontProc) is 0 then return "no_window"
    set w to front window of frontProc
    set position of w to {tx, ty}
    set size of w to {tw, th}
    return name of frontProc
  end tell
end run"""
_HIDE_PROC_SCRIPT = """on run argv
  tell application "System Events"
    if (count of argv) is 0 then
      set p to first application process whose frontmost is true
    else
      set p to first application process whose name is (item 1 of argv)
    end if
    set visible of p to false
    return name of p
  end tell
end run"""


def nsscreen_visible_to_quartz(
    visible_frame: tuple[float, float, float, float],
    screen_frame: tuple[float, float, float, float],
) -> tuple[int, int, int, int]:
    """Convert AppKit `NSScreen.visibleFrame` (bottom-left) to Quartz top-left `(x, y, w, h)`."""
    vx, vy, vw, vh = visible_frame
    _sx, sy, _sw, sh = screen_frame
    qx = int(round(vx))
    qy = int(round((sy + sh) - (vy + vh)))
    qw = max(1, int(round(vw)))
    qh = max(1, int(round(vh)))
    return (qx, max(0, qy), qw, qh)


def _read_visible_bounds() -> tuple[int, int, int, int]:
    """Read `NSScreen.mainScreen().visibleFrame()` (Dock & menu-bar aware), with safe fallback."""
    try:
        import AppKit  # type: ignore

        scr = AppKit.NSScreen.mainScreen()
        if scr is not None:
            vf = scr.visibleFrame()
            sf = scr.frame()
            qx, qy, qw, qh = nsscreen_visible_to_quartz(
                (vf.origin.x, vf.origin.y, vf.size.width, vf.size.height),
                (sf.origin.x, sf.origin.y, sf.size.width, sf.size.height),
            )
            if qw >= 320 and qh >= 240:
                return (qx, qy, qw, qh)
    except Exception:
        pass
    try:
        import ctypes
        import ctypes.util

        lib = ctypes.util.find_library("CoreGraphics")
        if lib:

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            class _CGSize(ctypes.Structure):
                _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

            class _CGRect(ctypes.Structure):
                _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

            cg = ctypes.CDLL(lib)
            cg.CGMainDisplayID.restype = ctypes.c_uint32
            cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
            cg.CGDisplayBounds.restype = _CGRect
            r = cg.CGDisplayBounds(cg.CGMainDisplayID())
            x1, y1 = int(r.origin.x), int(r.origin.y)
            w, h = int(r.size.width), int(r.size.height)
            if w >= 320 and h >= 240:
                top = max(y1, 25) if y1 == 0 else y1
                return (x1, top, w, max(240, h - (top - y1)))
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", _SCREEN_BOUNDS_SCRIPT],
            shell=False,
            check=False,
            timeout=2,
            capture_output=True,
            text=True,
        )
    except (subprocess.TimeoutExpired, OSError):
        return (0, 25, 1440, 875)
    if proc.returncode != 0:
        return (0, 25, 1440, 875)
    nums = [int(n) for n in re.findall(r"-?\d+", proc.stdout)]
    if len(nums) != 4:
        return (0, 25, 1440, 875)
    x1, y1, x2, y2 = nums
    top = max(y1, 25) if y1 == 0 else y1
    return (x1, top, max(320, x2 - x1), max(240, y2 - top))


def run_window_action(
    wa: WindowAction,
    *,
    confirmed: bool = False,
    screen_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Execute a universal window action; returns `(ok, err, press_line_or_none)`."""
    if wa.action in WINDOW_PRESS_LINES:
        return True, None, WINDOW_PRESS_LINES[wa.action]
    if wa.action == "close_window":
        if not confirmed:
            return False, "confirm_required:close_window", None
        return True, None, "press cmd+w"
    if wa.action == "hide_app":
        if msg := _check_se_breaker():
            return False, msg, None
        args = [wa.app] if wa.app else []
        try:
            proc = subprocess.run(
                ["/usr/bin/osascript", "-e", _HIDE_PROC_SCRIPT, "--", *args],
                shell=False,
                check=False,
                timeout=4,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired:
            _record_se_failure(timed_out=True)
            return False, SYSTEM_EVENTS_GRANT_MSG, None
        except OSError:
            return False, "window_unavailable", None
        if proc.returncode != 0:
            if msg := _record_se_failure(proc.stderr or ""):
                return False, msg, None
            return False, "hide_failed", None
        _record_se_success()
        return True, None, None
    if wa.action in ("maximize", "snap_left", "snap_right", "center"):
        if msg := _check_se_breaker():
            return False, msg, None
        bounds = screen_bounds if screen_bounds is not None else _read_visible_bounds()
        x, y, w, h = compute_window_frame(wa.action, bounds)
        try:
            proc = subprocess.run(
                ["/usr/bin/osascript", "-e", _SET_WIN_FRAME_SCRIPT, "--", str(x), str(y), str(w), str(h)],
                shell=False,
                check=False,
                timeout=4,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired:
            _record_se_failure(timed_out=True)
            return False, SYSTEM_EVENTS_GRANT_MSG, None
        except OSError:
            return False, "window_unavailable", None
        if proc.returncode != 0:
            if msg := _record_se_failure(proc.stderr or ""):
                return False, msg, None
            return False, "window_ax_error", None
        _record_se_success()
        if proc.stdout.strip() == "no_window":
            return False, "no_window", None
        return True, None, None
    return False, f"unsupported_window_action:{wa.action}", None


# ------------------------------------------------------ safe Finder & files
USER_FILE_ROOTS: tuple[Path, ...] = (
    Path.home() / "Desktop",
    Path.home() / "Documents",
    Path.home() / "Downloads",
)
_ROOT_NAMES: dict[str, Path] = {
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "downloads": Path.home() / "Downloads",
}
_SENSITIVE_PARTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".freefall",
        ".config",
        "keychains",
        ".env",
        "secrets",
        "credentials",
        "id_rsa",
        "id_ed25519",
    }
)
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keychain-db")


@dataclass(frozen=True)
class FileAction:
    op: str  # find | open | reveal | mkdir | delete
    name: str
    location: str = ""
    destructive: bool = False


_FIND_FILE_RX = re.compile(r"^(?:find|search\s+for|locate)\s+file\s+(.+)$", re.I)
_OPEN_FILE_RX = re.compile(r"^open\s+file\s+(.+)$", re.I)
_REVEAL_FILE_RX = re.compile(r"^(?:reveal|show)\s+(.+?)\s+in\s+finder$", re.I)
_MKDIR_RX = re.compile(
    r"^(?:create|make|new)\s+(?:a\s+)?folder\s+(?:named\s+|called\s+)?(.+?)(?:\s+(?:on|in)\s+(?:the\s+|my\s+)?(desktop|documents|downloads))?$",
    re.I,
)
_DELETE_FILE_RX = re.compile(
    r"^(?:delete|remove)\s+(?:the\s+)?(?:file|folder)\s+(.+)$|^move\s+(.+?)\s+to\s+(?:the\s+)?trash$",
    re.I,
)


def _clean_file_name(raw: str) -> str | None:
    name = " ".join(raw.strip().strip("\"'").split())
    if not name or len(name) > 80:
        return None
    if name.startswith(".") or ".." in name or "/" in name or "\\" in name:
        return None
    if _BAD_SHELL_CHARS.search(name):
        return None
    if name.lower() in _SENSITIVE_PARTS or name.lower().endswith(_SENSITIVE_SUFFIXES):
        return None
    return name


def parse_file_command(text: str) -> FileAction | None:
    if not isinstance(text, str):
        return None
    s = strip_fillers(text)
    if not s or len(s) > 120 or _BAD_SHELL_CHARS.search(s):
        return None
    if m := _DELETE_FILE_RX.fullmatch(s):
        name = _clean_file_name(m.group(1) or m.group(2) or "")
        return FileAction(op="delete", name=name, destructive=True) if name else None
    if m := _FIND_FILE_RX.fullmatch(s):
        name = _clean_file_name(m.group(1))
        return FileAction(op="find", name=name) if name else None
    if m := _OPEN_FILE_RX.fullmatch(s):
        name = _clean_file_name(m.group(1))
        return FileAction(op="open", name=name) if name else None
    if m := _REVEAL_FILE_RX.fullmatch(s):
        name = _clean_file_name(m.group(1))
        return FileAction(op="reveal", name=name) if name else None
    if m := _MKDIR_RX.fullmatch(s):
        name = _clean_file_name(m.group(1))
        loc = (m.group(2) or "desktop").lower()
        return FileAction(op="mkdir", name=name, location=loc) if name else None
    return None


def _is_sensitive_path(path: Path) -> bool:
    for part in path.parts:
        low = part.lower()
        if low in _SENSITIVE_PARTS or low.endswith(_SENSITIVE_SUFFIXES):
            return True
    return False


def _is_within_allowed_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    if _is_sensitive_path(resolved):
        return False
    for r in roots:
        try:
            rr = r.resolve(strict=False)
            if resolved.is_relative_to(rr):
                return True
        except OSError:
            continue
    return False


def find_user_files(
    name: str,
    *,
    roots: tuple[Path, ...] | None = None,
    max_results: int = 5,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> list[Path]:
    """Bounded case-insensitive file search scoped strictly to user directories."""
    clean = _clean_file_name(name)
    if not clean:
        return []
    needle = clean.lower()
    scan_roots = roots if roots is not None else USER_FILE_ROOTS
    matches: list[Path] = []
    visited = 0
    stack: list[tuple[Path, int]] = [(r, 0) for r in scan_roots]
    while stack and visited < max_entries and len(matches) < max_results:
        cur, depth = stack.pop(0)
        if not _is_within_allowed_roots(cur, scan_roots):
            continue
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for entry in it:
                visited += 1
                if visited >= max_entries:
                    break
                if entry.name.startswith("."):
                    continue
                p = Path(entry.path)
                if _is_sensitive_path(p) or not _is_within_allowed_roots(p, scan_roots):
                    continue
                if needle in entry.name.lower():
                    matches.append(p)
                    if len(matches) >= max_results:
                        break
                try:
                    if depth < max_depth and entry.is_dir(follow_symlinks=False):
                        stack.append((p, depth + 1))
                except OSError:
                    continue
    return matches


def run_file_action(
    fa: FileAction,
    *,
    roots: tuple[Path, ...] | None = None,
    confirmed: bool = False,
) -> tuple[bool, str | None, list[str]]:
    """Run one safe scoped Finder/file operation; never silently deletes or overwrites."""
    scan_roots = roots if roots is not None else USER_FILE_ROOTS
    if fa.op == "delete":
        if not confirmed:
            return False, f"confirm_required:delete_file:{fa.name}", []
        return False, "delete_requires_explicit_finder_confirmation", []

    if fa.op == "mkdir":
        if roots is not None:
            base = next((r for r in roots if r.name.lower() == fa.location.lower()), roots[0])
        else:
            base = _ROOT_NAMES.get(fa.location.lower(), Path.home() / "Desktop")
        clean = _clean_file_name(fa.name)
        if not clean:
            return False, "invalid_folder_name", []
        target = base / clean
        if not _is_within_allowed_roots(target, scan_roots):
            return False, "path_outside_allowed_roots", []
        if target.exists():
            return False, f"confirm_required:folder_exists:{clean}", [str(target)]
        try:
            target.mkdir(parents=False, exist_ok=False)
            return True, None, [str(target)]
        except OSError:
            return False, "mkdir_failed", []

    hits = find_user_files(fa.name, roots=scan_roots)
    if not hits:
        return False, f"file_not_found:{fa.name}", []
    display = [str(p) for p in hits]
    if fa.op == "find":
        return True, None, display
    if fa.op in ("open", "reveal"):
        if len(hits) > 1 and not confirmed:
            return False, f"ambiguous_file:{len(hits)}", display
        cmd = ["/usr/bin/open", "-R", str(hits[0])] if fa.op == "reveal" else ["/usr/bin/open", str(hits[0])]
        try:
            proc = subprocess.run(cmd, shell=False, check=False, timeout=4, capture_output=True, text=True)
        except (subprocess.TimeoutExpired, OSError):
            return False, "open_file_failed", display
        if proc.returncode != 0:
            return False, "open_file_failed", display
        return True, None, [str(hits[0])]
    return False, f"unsupported_file_op:{fa.op}", []


# ---------------------------------------------------- smart focus recovery
EDITABLE_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})
_SECURE_FIELD_RX = re.compile(r"\b(?:password|passcode|pin|secret|token|otp|one[- ]time|cvv|card\s+number)\b", re.I)
_SENSITIVE_FOCUS_RX = re.compile(
    r"\b(?:mail|messages|slack|discord|teams|whatsapp|telegram|terminal|iterm|passwords|keychain|"
    r"bank|checkout|payment|billing|send|compose|reply|comment|post)\b",
    re.I,
)
FOCUS_AMBIGUOUS_PROMPT = "Which box should I type into? Click it or tell me its label."
FOCUS_SECURE_PROMPT = "That looks like a password field, so please click and type there yourself."
FOCUS_SENSITIVE_PROMPT = "This input looks sensitive. Click it or say yes to continue."


def _is_secure_candidate(c: dict[str, Any]) -> bool:
    role = str(c.get("role") or "")
    if "secure" in role.lower() or "password" in role.lower():
        return True
    if c.get("secure") is True or c.get("password") is True:
        return True
    blob = " ".join(str(c.get(k) or "") for k in ("label", "title", "placeholder", "id"))
    return bool(_SECURE_FIELD_RX.search(blob))


def pick_unique_editable_input(
    candidates: list[dict[str, Any]] | None,
    *,
    frontmost_app: str | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Select an unambiguous editable input for safe one-shot focus recovery.

    Returns `(status, element, prompt)` where status is one of:
    - `"ok"`: exactly one visible non-secure, non-sensitive editable input
    - `"confirm"`: exactly one visible non-secure input, but app/field looks sensitive
    - `"secure"`: only secure/password fields are present
    - `"ambiguous"`: zero or multiple non-secure editable inputs (never guess)
    """
    if not candidates:
        return "ambiguous", None, FOCUS_AMBIGUOUS_PROMPT
    editable_safe: list[dict[str, Any]] = []
    saw_secure = False
    for c in candidates:
        if not isinstance(c, dict):
            continue
        if c.get("w", 0) <= 0 or c.get("h", 0) <= 0:
            continue
        role = str(c.get("role") or "")
        if "secure" in role.lower():
            saw_secure = True
            continue
        if role not in EDITABLE_ROLES:
            continue
        if _is_secure_candidate(c):
            saw_secure = True
            continue
        editable_safe.append(c)
    if not editable_safe:
        if saw_secure:
            return "secure", None, FOCUS_SECURE_PROMPT
        return "ambiguous", None, FOCUS_AMBIGUOUS_PROMPT
    if len(editable_safe) != 1:
        return "ambiguous", None, FOCUS_AMBIGUOUS_PROMPT
    el = editable_safe[0]
    blob = " ".join(
        str(x or "") for x in (frontmost_app, el.get("label"), el.get("title"), el.get("placeholder"), el.get("id"))
    )
    if _SENSITIVE_FOCUS_RX.search(blob):
        return "confirm", el, FOCUS_SENSITIVE_PROMPT
    return "ok", el, None


def installed_app_snapshot() -> dict[str, str]:
    """Convenience wrapper returning installed macOS app map for callers."""
    return discover_mac_apps()
