"""Instant commands: a small English grammar matched before any model call.

    open <app or folder>       -> open "<name>"
    scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
    scroll down a [full] page | page down | scroll up 2 pages | half a page
                               -> scroll X Y 0 DY   (a page is 85% of the frame height)
    next tab | previous tab    -> press control+tab | press control+shift+tab
    zoom in | zoom out         -> press cmd+= | press cmd+-   (ctrl on Windows and Linux)
    find | open the find bar | go back | go forward | reload | new tab | undo
    (and Spanish: buscar en esta página, atrás, adelante, recargar, nueva pestaña, deshacer)
                               -> press cmd+f | cmd+[ | cmd+] | cmd+r | cmd+t | cmd+z
                                  (ctrl+f, alt+left, alt+right, ctrl+r, ctrl+t, ctrl+z off macOS)
                                  all but undo only in a known browser (is_browser)
    press <key chord>          -> press <chord>
    click | double click | right click   -> at the pointer
    type <text>                -> type "<text>"
    again | a little more      -> within 15 s of a scroll: the same scroll
                                  (a little more: half of it)
    another page | one more page -> the same scroll again within 15 s, else one page down

A match becomes ordinary command lines. The session runs them through the
safety gate and its mode (dry-run, background, drive) exactly like lines a
model wrote. Anything else, including a phrase that only looks like one of
these ("open the settings and turn on dark mode", "type a reply to Anna"),
returns None and goes to the model as before. No model, network or key is
needed for a match.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from .act.keys import parse_combo
from .platforms import resolve_platform
from .commands import MAX_TYPE_CHARS, quote
from .commands import MAX_OPEN_CHARS as MAX_LINK_CHARS
from .mac_control import discover_mac_apps, parse_system_control, resolve_installed_app
from .open_links import KNOWN_SITES, instant_link, link_error, search_url

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120  # one scroll notch: 3 lines of 40 px in screenshot space
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60
PAGE_FRACTION = 0.85  # a page: this much of the frame height, so a little context stays
MAX_PAGES = 10

# Words that make a phrase a task for the model rather than an instant command.
_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_MAC_APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "chrome canary": "Google Chrome Canary",
    "edge": "Microsoft Edge",
    "brave": "Brave Browser",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "code": "Visual Studio Code",
    "iterm": "iTerm",
    "iterm2": "iTerm",
    "sublime": "Sublime Text",
    "chatgpt": "ChatGPT",
}
_BROWSER_ALT = r"(?:chrome|google chrome|safari|brave|brave browser|edge|microsoft edge|firefox|arc)"
_SITE_ALT = r"(?:youtube|google|gmail|chatgpt|claude)"
_OPT_ART = r"(?:(?:the|a|an)\s+)?"
_SEARCH_VERB = r"(?:search(?:\s+for)?|ask|find|play|look\s+up)"
_NON_QUERY_TRAILING = re.compile(r"\s(?:for me|right now|quickly|once|bro)$", re.I)
_TENGLISH_OPEN = re.compile(r"^(?:the |my )?([^ ]+(?: [^ ]+){0,3}) open (?:chey|cheyyi|cheyi|cheyandi)$", re.I)
_IN_BROWSER_OPEN = re.compile(
    rf"^(?:in|on|using)\s+{_OPT_ART}({_BROWSER_ALT})[,]?\s+open\s+{_OPT_ART}(.+)$",
    re.I,
)
_OPEN_SITE_IN_BROWSER_AND_SEARCH = re.compile(
    rf"^open\s+{_OPT_ART}({_SITE_ALT})(?:\s+for\s+me)?\s+(?:in|on|using)\s+{_OPT_ART}({_BROWSER_ALT})\s+and\s+{_SEARCH_VERB}\s+(.+)$",
    re.I,
)
_OPEN_IN_BROWSER = re.compile(
    rf"^open\s+{_OPT_ART}(.+?)(?:\s+for\s+me)?\s+(?:in|on|using)\s+{_OPT_ART}({_BROWSER_ALT})(?:\s+(?:for me|right now|quickly|bro))?$",
    re.I,
)
_COMPOUND_OPEN = re.compile(
    r"^open\s+(?:(?:the|a|an|my)\s+)?(.+?)(?:\s+(?:app|application))?(?:\s+for\s+me)?\s+and\s+(.+)$",
    re.I,
)
_OPEN_AND_SEARCH_SITE = re.compile(
    rf"^(?:open\s+{_OPT_ART})?({_SITE_ALT})(?:\s+for\s+me)?\s+and\s+{_SEARCH_VERB}\s+(.+)$",
    re.I,
)
_SEARCH_ON_SITE = re.compile(
    rf"^(?:(?:search(?:\s+for)?|ask|play|look\s+up)\s+(.+?)\s+(?:on|in)\s+{_OPT_ART}(youtube|google|chatgpt)"
    rf"|(?:search|ask)\s+{_OPT_ART}(youtube|google|chatgpt)\s+(?:for|about)?\s*(.+)"
    rf"|(?:on|in)\s+{_OPT_ART}(youtube|google|chatgpt)[,:]?\s+(?:search(?:\s+for)?|ask|play|look\s+up)\s+(.+))$",
    re.I,
)
_DESK_ACTION_GUARD = re.compile(
    r"(?:\b(?:click|double[- ]?click|right[- ]?click|tap|drag|select|scroll|delete|remove|send|post|pay|buy|login|sign ?in)\b"
    r"|\b(?:on|in)\s+(?:this|the)\s+(?:page|screen|window|tab|document|file|folder|app|finder|xcode|mail|notes|terminal)\b"
    r"|\b(?:second|third|fourth|fifth|left|right|top|bottom|this|that)\s+(?:video|link|result|button|item|email|file|tab)\b)",
    re.I,
)
_SHELL_BAD = re.compile(r"[`$;|<>]|\$\(|&&")
# Bounded prefix loop avoids nested \s+ backtracking on padded inputs.
_LEADING_FILLER = re.compile(
    r"^(?:hey\s+freefall|hey\s+crewdive|go\s+ahead\s+and|can\s+you|could\s+you|please|hey|hi|okay|ok|crewdive|freefall|just|now)(?:[,:\s]+|$)",
    re.I,
)
# For trailing words (also app, folder and key below), match only the last
# separator and strip the rest. On a miss, \s+ retries at every space in a run.
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$", re.I)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I)
# Common app shortcuts, English and Spanish, by exact phrasing only: anything
# longer ("find Jev on this page", "go back to the inbox") goes to the model.
# Each is one key chord, so nothing is typed and no text field is involved.
_SHORTCUT_PHRASES = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
        r"|abr[ea]\s+(?:la\s+)?barra\s+de\s+b[uú]squeda|buscar\s+en\s+(?:la|esta)\s+p[aá]gina"
    ),
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page|(?:ir\s+)?atr[aá]s|vuelve\s+atr[aá]s|volver(?:\s+atr[aá]s)?|regresar",
    "forward": r"go\s+forward|(?:ir\s+)?adelante|avanzar",  # a bare "forward" could mean an email
    "reload": (
        r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?"
        r"|(?:recarga|recargar|actualiza|actualizar)(?:\s+(?:la|esta)\s+p[aá]gina)?"
    ),
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab|(?:abr[ea]\s+)?(?:una\s+)?nueva\s+pesta[nñ]a",
    "close_tab": r"close\s+(?:the\s+|this\s+)?tab",
    "address_bar": r"(?:focus\s+|go\s+to\s+|select\s+)?(?:the\s+)?address\s+bar",
    "undo": r"undo(?:\s+(?:that|it|this))?|deshac(?:er|e)(?:\s+eso)?",
    "redo": r"redo(?:\s+(?:that|it|this))?",
    "select_all": r"select\s+all",
    "copy": r"copy(?:\s+(?:that|it|this))?",
    "paste": r"paste(?:\s+(?:that|it|this))?",
    "cut": r"cut(?:\s+(?:that|it|this))?",
    "save": r"save(?:\s+(?:that|it|this|the\s+file|file))?",
    "new_window": r"(?:open\s+)?(?:a\s+)?new\s+window",
    "close_window": r"close\s+(?:the\s+|this\s+)?window",
    "hide_app": r"hide\s+(?:the\s+|this\s+)?app",
    "switch_app": r"(?:switch|next)\s+app",
    "minimize": r"minimize(?:\s+(?:the\s+|this\s+)?window)?",
    "spotlight": r"(?:open\s+)?spotlight",
}
_SHORTCUT = re.compile("^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$", re.I)
# These keys mean something else outside a browser: cmd+r is Run in Xcode and
# Reply in Mail, cmd+[ outdents in code editors, cmd+t opens the Fonts panel
# in Mail, cmd+f finds in the source, not on a page. They run locally only
# when the app input goes to is a known browser; anywhere else (or when the
# brain does not know the app) the phrase goes to the model. Undo is global.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab", "close_tab", "address_bar"})
MAC_ONLY_SHORTCUTS = frozenset({"hide_app", "minimize", "spotlight"})
# Browser app names as the clients report them (macOS localizedName, the
# Windows and Linux target's name), lowercased, without ".exe".
_BROWSER_NAMES = frozenset(
    {
        "chrome",
        "msedge",
        "edge",
        "arc",
        "orion",
        "zen",
        "zen browser",
        "duckduckgo",
        "librewolf",
        "tor browser",
        "mullvad browser",
        "waterfox",
        "floorp",
        "vivaldi",
        "sigmaos",
        "dia",
        "comet",
        "thorium",
        "yandex",
        "whale",
        "naver whale",
        "epiphany",
        "gnome web",
        "konqueror",
    }
)
# Families with channels and editions: "Google Chrome Canary", "Firefox
# Developer Edition", "Safari Technology Preview", "Microsoft Edge Beta".
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera)"
    r"(?:\s.*)?$"
)


def is_browser(app: str | None) -> bool:
    """True when `app` (a reported or target app name) is a known web browser."""
    if not isinstance(app, str):
        return False
    name = re.sub(r"\.exe$", "", app.strip().lower()).strip()
    return name in _BROWSER_NAMES or bool(_BROWSER_FAMILY.match(name))


def _shortcut_keys(name: str, platform: str | None) -> tuple[str, ...]:
    mac = resolve_platform(platform) == "macos"
    mod = "cmd" if mac else "control"
    if name == "back":
        return ("cmd", "[") if mac else ("alt", "left")
    if name == "forward":
        return ("cmd", "]") if mac else ("alt", "right")
    if name == "redo":
        return (mod, "shift", "z")
    if name == "switch_app":
        return ("cmd", "tab") if mac else ("alt", "tab")
    if name == "spotlight":
        return ("cmd", "space")
    key = {
        "find": "f",
        "reload": "r",
        "new_tab": "t",
        "close_tab": "w",
        "address_bar": "l",
        "undo": "z",
        "select_all": "a",
        "copy": "c",
        "paste": "v",
        "cut": "x",
        "save": "s",
        "new_window": "n",
        "close_window": "w",
        "hide_app": "h",
        "minimize": "m",
    }[name]
    return (mod, key)


_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)


class InstantError(ValueError):
    """A matched command that cannot run here; the message is for the user."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | click | type | repeat
    text: str = ""  # open: the name; type: the text
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0  # repeat: 1 = again, 0.5 = a little more
    pages: float = 0.0  # scroll: signed pages (down > 0); plan() turns it into pixels of the frame
    targets: tuple[str, ...] = ()  # compound open workflows: ordered open targets


def _resolve_app_target(name: str, platform: str | None) -> str:
    if name.lower().endswith(".app"):
        return name
    if resolve_platform(platform) == "macos":
        if installed := resolve_installed_app(name):
            return installed
        key = " ".join(name.lower().split())
        if mapped := _MAC_APP_ALIASES.get(key):
            return mapped
    return name


def _is_compound_browser(name: str) -> bool:
    key = " ".join(name.strip().lower().split())
    return is_browser(name) or key in {"chrome", "chrome canary", "edge", "brave", "google chrome"}


def _safe_query_url(engine: str, query: str) -> str | None:
    q = " ".join(query.strip().strip("\"'").split())
    if not q or len(q) > 200 or _SHELL_BAD.search(q) or _DESK_ACTION_GUARD.search(q):
        return None
    if re.search(r"\b(?:and|then)\s+(?:click|delete|send|pay|buy|open|close|quit)\b", q, re.I):
        return None
    return search_url(engine, q)


def _strip_leading_fillers(text: str) -> str:
    """Strip conversational prefixes cleanly without regex backtracking or touching query text."""
    cur = text.strip()
    for _ in range(8):
        m = _LEADING_FILLER.match(cur)
        if not m:
            break
        cur = cur[m.end() :].lstrip()
    return cur


def _match_site_or_search_tail(tail: str) -> tuple[str, ...] | None:
    """Match a site open or site search tail safely, returning ordered open URLs."""
    t = tail.strip().rstrip(" .!?")
    if not t or _DESK_ACTION_GUARD.search(t):
        return None
    low = t.lower()
    if m := re.fullmatch(
        rf"(?:(?:open|go to|visit|launch)\s+)?{_OPT_ART}({_SITE_ALT})(?:\s+(?:for me|right now|quickly|bro))?", low
    ):
        return (KNOWN_SITES[m.group(1)],)
    if m := re.fullmatch(rf"search(?:\s+for)?\s+{_OPT_ART}({_SITE_ALT})\s+and\s+open\s+it", low):
        return (KNOWN_SITES[m.group(1)],)
    if m := _OPEN_AND_SEARCH_SITE.fullmatch(t):
        url = _safe_query_url(m.group(1), m.group(2))
        return (url,) if url else None
    if m := _SEARCH_ON_SITE.fullmatch(t):
        if m.group(1):
            url = _safe_query_url(m.group(2), m.group(1))
        elif m.group(3):
            url = _safe_query_url(m.group(3), m.group(4))
        else:
            url = _safe_query_url(m.group(5), m.group(6))
        return (url,) if url else None
    if m := re.fullmatch(rf"{_SEARCH_VERB}\s+(.+)", t, re.I):
        return None  # bare search without site stays safe/explicit unless matched elsewhere
    return None


def _match_browser_or_site_open(s: str, platform: str | None) -> Intent | None:
    """Match fast single/compound browser, YouTube, Gmail, Google, and ChatGPT commands."""
    if len(s) > 260 or "  " in s or _DESK_ACTION_GUARD.search(s):
        return None
    s_non_query = _NON_QUERY_TRAILING.sub("", s).strip()
    # "chrome open chey"
    if resolve_platform(platform) == "macos":
        if m := _TENGLISH_OPEN.fullmatch(s_non_query):
            app_name = _resolve_app_target(m.group(1).strip(), platform)
            if _OPEN_NAME.match(app_name):
                return Intent("open", targets=(app_name,))
    # "in [the] Chrome[,] open [the] YouTube [and search ...]"
    if m := _IN_BROWSER_OPEN.fullmatch(s):
        browser = _resolve_app_target(m.group(1).strip(), platform)
        tail = m.group(2).strip()
        if urls := _match_site_or_search_tail(tail):
            return Intent("open", targets=(browser, *urls))
        return None
    # "open [the] YouTube in [the] Chrome and search/ask/find/play <query>"
    if m := _OPEN_SITE_IN_BROWSER_AND_SEARCH.fullmatch(s):
        site = m.group(1).strip().lower()
        browser = _resolve_app_target(m.group(2).strip(), platform)
        query = m.group(3)
        if site == "gmail":
            return None
        url = _safe_query_url(site, query)
        if url:
            return Intent("open", targets=(browser, url))
        return None
    # "open [the] YouTube in [the] Chrome"
    if m := _OPEN_IN_BROWSER.fullmatch(s):
        tail = m.group(1).strip()
        browser = _resolve_app_target(m.group(2).strip(), platform)
        if urls := _match_site_or_search_tail(tail):
            return Intent("open", targets=(browser, *urls))
        return None
    # "open Chrome and go to YouTube" / "open Chrome and search YouTube and open it" / "open ChatGPT [for me] and ask ..."
    if m := _COMPOUND_OPEN.fullmatch(s):
        first = m.group(1).strip()
        tail = m.group(2).strip()
        if _is_compound_browser(first):
            browser = _resolve_app_target(first, platform)
            if urls := _match_site_or_search_tail(tail):
                return Intent("open", targets=(browser, *urls))
            return None
        # "open YouTube and search best music" / "open ChatGPT and ask best mobiles under 15k"
        first_low = first.lower()
        if first_low in {"youtube", "google", "chatgpt"}:
            if sm := re.fullmatch(rf"{_SEARCH_VERB}\s+(.+)", tail, re.I):
                url = _safe_query_url(first_low, sm.group(1))
                if url:
                    return Intent("open", targets=(url,))
            return None
    # Direct site searches: "search best music on [the] YouTube", "play best music on YouTube", "ask [the] ChatGPT ..."
    if m := _SEARCH_ON_SITE.fullmatch(s):
        if m.group(1):
            url = _safe_query_url(m.group(2), m.group(1))
        elif m.group(3):
            url = _safe_query_url(m.group(3), m.group(4))
        else:
            url = _safe_query_url(m.group(5), m.group(6))
        if url:
            return Intent("open", targets=(url,))
    # Single known web sites (keep bare "open YouTube" literal to preserve v0.3.0 app-refusal contract).
    if m := re.fullmatch(rf"open\s+{_OPT_ART}(google|gmail|chatgpt)", s_non_query, re.I):
        return Intent("open", targets=(KNOWN_SITES[m.group(1).lower()],))
    # "open Claude" / "open Claude AI" / "open Claude once": prefer installed Claude.app, else https://claude.ai/.
    if re.fullmatch(rf"open\s+{_OPT_ART}claude(?:\s+ai)?(?:\s+app)?", s_non_query, re.I):
        if resolve_platform(platform) == "macos":
            if installed := resolve_installed_app("Claude"):
                return Intent("open", text=installed)
        return Intent("open", targets=(KNOWN_SITES["claude"],))
    # Safe explicit pure-open chains: "open Notes and open Claude AI" / "open Notes and switch to Antigravity".
    if re.search(r"\band\s+(?:open|launch|switch\s+to|focus)\b", s, re.I) and not re.search(
        r"\b(?:copy|paste|type|write|dictate|click|tap|delete|remove|send|search|ask|find|play)\b", s, re.I
    ):
        parts = re.split(r"\s+and\s+", s_non_query, flags=re.I)
        if 2 <= len(parts) <= 4:
            targets: list[str] = []
            for part in parts:
                pm = re.fullmatch(rf"(?:open|launch|switch\s+to|focus)\s+{_OPT_ART}(.+)", part.strip(), re.I)
                if not pm:
                    targets = []
                    break
                item = re.sub(
                    r"\s+(?:app|application|once|for me|right now|quickly|bro)$", "", pm.group(1).strip(), flags=re.I
                ).strip()
                if not item or _SHELL_BAD.search(item):
                    targets = []
                    break
                ilow = item.lower()
                if ilow in {"claude", "claude ai"}:
                    if resolve_platform(platform) == "macos" and (installed := resolve_installed_app("Claude")):
                        targets.append(installed)
                    else:
                        targets.append(KNOWN_SITES["claude"])
                elif ilow in KNOWN_SITES:
                    targets.append(KNOWN_SITES[ilow])
                elif resolve_platform(platform) == "macos" and (installed := resolve_installed_app(item)):
                    targets.append(installed)
                else:
                    targets = []
                    break
            if targets:
                return Intent("open", targets=tuple(targets))
    # Single known browser with optional conversational trailing filler ("open the Chrome right now", "open Safari once").
    if m := re.fullmatch(rf"open\s+{_OPT_ART}({_BROWSER_ALT})", s_non_query, re.I):
        return Intent("open", text=_resolve_app_target(m.group(1).strip(), platform))
    return None


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "“" and s[-1] == "”":
        return s[1:-1]
    return None


def match(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `last_scroll` is (time, dx, dy) of the last scroll that ran in this
    session; "again" and "a little more" match only within 15 s of it.
    `platform` (session.create; None: the brain's own OS): zoom uses ctrl off macOS.
    `app` is the app input goes to (the target app, else the frontmost app
    the client reports; None: unknown). Find, back, forward, reload and new
    tab match only when it is a known browser (BROWSER_ONLY).
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    # Do this before stripping sentence punctuation: a final dot or ! may
    # belong to the address or verbatim dictation.
    request = _strip_leading_fillers(text)
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")
    if dm := re.fullmatch(r"(?:dictate|enter\s+text)\s+(.+)", request.replace("’", "'"), re.I):
        raw_body = dm.group(1)
        body = _quoted(raw_body)
        if body is None:
            body = raw_body
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)
    if match_open := re.fullmatch(r"open\s+(.+)", request, re.I):
        rest = match_open[1]
        quoted = _quoted(rest)
        if quoted is not None or not any(c.isspace() for c in rest):
            link = instant_link(quoted or rest)
            # A dictated sentence ends in a full stop: "Open Amazon.com."
            # Retry an unquoted bare name without one trailing period, and
            # keep the result only when it is an https link to a host with a
            # real TLD. Quoted addresses and anything with a path, query or
            # fragment keep the period, which may belong to the address.
            # App names win: "Notes." and "Safari.app." are no host, so they
            # stay app names below. The retry runs before accepting a
            # scheme-like reading ("example.org:8443." reads as a scheme).
            if (
                quoted is None
                and rest.endswith(".")
                and not any(c in rest for c in "/#?")
                and (link is None or not link.startswith("https://"))
            ):
                retry = instant_link(rest[:-1])
                if retry is not None and retry.startswith("https://"):
                    link = retry
            if link:
                return Intent("open", text=link)
    s = request.replace("’", "'").rstrip(" .!").strip()
    if not s:
        return None
    low = s.lower()
    # Split the verb on any whitespace run, not just a literal space: pasted
    # or dictated text may carry a tab or nonbreaking space after the verb
    # ("press\tcmd+t"), which must not send the command to the model (#422).
    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    # Quoted words are text to act on, never a shortcut ("search 'undo'").
    if not any(q in s for q in "\"'“”‘«»"):
        # Dictation and some keyboards send decomposed accents ("atra" plus a
        # combining acute), which the phrases below never match. Normalise
        # only this copy: the text that gets typed must stay as it was sent.
        m = _SHORTCUT.match(unicodedata.normalize("NFC", low).lstrip("¡¿").strip())
        if m and m.lastgroup:
            if m.lastgroup in MAC_ONLY_SHORTCUTS and resolve_platform(platform) != "macos":
                return None
            if m.lastgroup in BROWSER_ONLY and not is_browser(app):
                # Not here, and not as anything else either: "open the find
                # bar" must not become `open "find bar"`.
                return None
            return Intent("press", keys=_shortcut_keys(m.lastgroup, platform))

    # Safe multi-step editing/find macros (always run through SafetyGate).
    if low in {"clear that", "clear this", "clear field", "clear text"}:
        mod = "cmd" if resolve_platform(platform) == "macos" else "control"
        return Intent("macro", targets=(f"press {mod}+a", "press backspace"))
    if fm := re.fullmatch(r"(?:find\s+on\s+page|search\s+on\s+page\s+for)\s+(.+)", s, re.I):
        if is_browser(app):
            q = _quoted(fm.group(1)) or fm.group(1).strip()
            if q and len(q) <= 120 and "\n" not in q and q.isprintable():
                mod = "cmd" if resolve_platform(platform) == "macos" else "control"
                return Intent("macro", targets=(f"press {mod}+f", "type " + quote(q)))
        return None

    if verb in {"type", "write"} and rest:
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task
            # ("type a reply to Anna" goes to the model; quote it to type it).
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    # Fast deterministic browser/site/search/ChatGPT routing before generic single-verb match.
    if fast := _match_browser_or_site_open(s, platform):
        return fast

    # Allowlisted macOS volume/media controls (checked AFTER "play ... on YouTube").
    if resolve_platform(platform) == "macos":
        if sys_cmd := parse_system_control(s):
            action, value = sys_cmd
            return Intent("system", text=action, count=value if value is not None else 0)

    # Dynamic installed-app launch/switch and safe domain navigation (`go to example.com`).
    if am := re.fullmatch(r"(?:launch|start|switch\s+to|focus|bring\s+up|go\s+to)\s+(?:(?:the|my)\s+)?(.+)", s, re.I):
        target_raw = am.group(1).strip()
        target_raw = re.sub(r"\s+(?:app|application|for me|right now|quickly|bro)$", "", target_raw, flags=re.I).strip()
        if not target_raw or _SHELL_BAD.search(target_raw):
            return None
        # `go to the previous tab` / `next tab` stay on tab shortcut handling below.
        if re.fullmatch(r"(?:next|previous|prev)\s+tab", target_raw, re.I):
            pass
        elif target_raw.lower() in KNOWN_SITES and s.lower().startswith("go to"):
            return Intent("open", text=KNOWN_SITES[target_raw.lower()])
        elif (
            s.lower().startswith("go to")
            and not any(c.isspace() for c in target_raw)
            and (link := instant_link(target_raw))
            and link.startswith("https://")
            and link_error(link) is None
        ):
            return Intent("open", text=link)
        elif resolve_platform(platform) == "macos":
            # Only dynamically discovered installed `.app` bundles (strict allowlist).
            if installed := resolve_installed_app(target_raw, discover_mac_apps()):
                return Intent("open", text=installed)

    if verb == "open" and rest:
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s(app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\sfolder$", "", name, flags=re.I).strip()
        name = re.sub(r"\s(once|now|right now|quickly|bro)$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        ):
            return None
        # Exact installed-app match wins even when an app name contains a word like "chat" ("open chat gpt").
        # Preserve literal `.app` suffixes for upstream open-links contracts ("open Safari.app").
        if resolve_platform(platform) == "macos" and not name.lower().endswith(".app"):
            if exact_app := resolve_installed_app(name):
                return Intent("open", text=exact_app)
        # Explicit UI qualifiers ("open the anti-gravity student plan chat") stay on UI path.
        # Keep bare macOS "open System Settings" / "open Settings" working cross-platform.
        if name.lower() not in {"settings", "system settings"} and re.search(
            r"\b(?:chat|link|tab|item|message|conversation|sidebar|menu|file|folder|button|page|settings?|plan|details|result|video|email|doc|document)\b",
            name,
            re.I,
        ):
            return None
        return Intent("open", text=_resolve_app_target(name, platform))

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _PAGE_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        n = _NUM.get(m.group(3)) or int(m.group(3))
        if not 1 <= n <= MAX_PAGES:
            return None
        return Intent("scroll", pages=float(sign * n))

    m = _PAGE_KEY.match(low)
    if m:
        return Intent("scroll", pages=1.0 if m.group(1) == "down" else -1.0)

    if _ANOTHER_PAGE.match(low):
        if last_scroll is not None and now is not None:
            t, dx, dy = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
                return Intent("repeat", dx=dx, dy=dy)
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None  # a bare "another" means nothing without a scroll just before
        return Intent("scroll", pages=1.0)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1) == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        shortcut = "cmd" if resolve_platform(platform) == "macos" else "control"  # ctrl on Windows and Linux
        return Intent("press", keys=(shortcut, "=") if m.group(1) == "in" else (shortcut, "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        keys = parse_combo("+".join(words))
        if keys is None:
            return None
        return Intent("press", keys=tuple(keys))

    m = _CLICK.match(low)
    if m:
        modifier = m.group(1)
        if modifier == "double":
            return Intent("click", count=2)
        if modifier == "right":
            return Intent("click", button="right")
        return Intent("click")

    m = _REPEAT.match(low)
    if m and last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            return Intent("repeat", dx=dx, dy=dy, scale=0.5 if m.group(2) else 1.0)
    return None


def _scaled(v: int, k: float) -> int:
    """`v` times `k`, at least one 40 px line, same direction."""
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def plan(intent: Intent, width: int, height: int, pointer: tuple[int, int] | None = None) -> list[str]:
    """Command lines for `intent` on a frame of `width` x `height` pixels.

    `pointer` is the user's pointer in that frame's pixels, or None when it
    is unknown or outside the frame. Scrolls land at the pointer when known
    (the pointer then does not jump), else at the frame centre. A click
    needs the pointer.
    """
    if width <= 0 or height <= 0:
        raise InstantError("no screen frame yet")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k == "scroll":
        dy = intent.dy
        if intent.pages:
            dy = int(math.copysign(max(NOTCH_PX, round(abs(intent.pages) * height * PAGE_FRACTION)), intent.pages))
        return [f"scroll {x} {y} {intent.dx} {dy}"]
    if k == "repeat":
        return [f"scroll {x} {y} {_scaled(intent.dx, intent.scale)} {_scaled(intent.dy, intent.scale)}"]
    if k == "press":
        return ["press " + "+".join(intent.keys)]
    if k == "type":
        return ["type " + quote(intent.text)]
    if k == "open":
        items = intent.targets or (intent.text,)
        lines = []
        for item in items:
            if error := link_error(item):
                raise InstantError(error)
            if len(item) > MAX_LINK_CHARS:
                raise InstantError(f"open address exceeds {MAX_LINK_CHARS} characters")
            lines.append("open " + quote(item))
        return lines
    if k == "macro":
        return list(intent.targets)
    if k == "system":
        raise InstantError("system control runs directly, not via command lines")
    if k == "click":
        if pointer is None:
            raise InstantError(
                "Point at what to click, then hold the talk keys and say “click”: "
                "the pointer is not over the screen Freefall sees."
            )
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    raise InstantError(f"unknown instant command {k!r}")


def pointer_in_frame(gx: float, gy: float, frame, displays: dict) -> tuple[int, int] | None:
    """Global Quartz point -> pixels of `frame`, or None when outside it.

    A cropped frame (target-app capture) carries `region` [x, y, w, h] in
    global points; a whole-display frame maps through its display's origin
    and size from `session.create`.
    """
    if not (isinstance(gx, (int, float)) and isinstance(gy, (int, float)) and math.isfinite(gx) and math.isfinite(gy)):
        return None
    region = frame.meta.get("region")
    if isinstance(region, list) and len(region) == 4 and all(isinstance(v, (int, float)) for v in region):
        ox, oy, w_pt, h_pt = region
    else:
        d = displays.get(frame.meta.get("display"))
        if not d:
            return None
        try:
            ox, oy = float(d["origin"][0]), float(d["origin"][1])
            w_pt, h_pt = float(d["width_pt"]), float(d["height_pt"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    if not (w_pt > 0 and h_pt > 0):
        return None
    lx, ly = gx - ox, gy - oy
    if not (0 <= lx < w_pt and 0 <= ly < h_pt):
        return None
    return int(lx * frame.width / w_pt), int(ly * frame.height / h_pt)
