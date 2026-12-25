"""Unit tests for universal whole-Mac control (`mac_general.py`), smart focus
recovery, and post-action verification in `LiveAgent`."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from freefall import mac_general as mg
from freefall.live.agent import LIVE_PROMPT, LiveAgent


def test_menu_bar_parsing_and_destructive_gating(monkeypatch):
    assert mg.parse_menu_command("click File Export") == ("File", "Export")
    assert mg.parse_menu_command("menu File Save") == ("File", "Save")
    assert mg.parse_menu_command("in the menu bar click Edit Paste") == ("Edit", "Paste")
    assert mg.parse_menu_command("open View Zoom In") == ("View", "Zoom In")
    assert mg.parse_menu_command("menu View") == ("View",)
    # Must never hijack normal app/site opens or shell-injected inputs.
    assert mg.parse_menu_command("open Notes") is None
    assert mg.parse_menu_command("open Chrome") is None
    assert mg.parse_menu_command("open YouTube") is None
    assert mg.parse_menu_command("open Notes and Chrome") is None
    assert mg.parse_menu_command("menu File; rm -rf /") is None
    assert mg.parse_menu_command("menu File $(whoami)") is None

    assert mg.is_destructive_menu_path(("File", "Move to Trash")) is True
    assert mg.is_destructive_menu_path(("Finder", "Empty Trash")) is True
    assert mg.is_destructive_menu_path(("App", "Quit")) is True
    assert mg.is_destructive_menu_path(("Mail", "Send")) is True
    assert mg.is_destructive_menu_path(("File", "Export")) is False

    # Destructive item refused without confirmed=True without invoking osascript.
    called = []
    monkeypatch.setattr(mg.subprocess, "run", lambda *a, **kw: called.append(a))
    ok, err = mg.run_menu_action(("Finder", "Empty Trash"), confirmed=False)
    assert ok is False and "confirm_required:destructive_menu" in (err or "")
    assert called == []

    # Non-destructive uses argv list (shell=False) with `--` separator.
    def fake_run(argv, **kw):
        called.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="clicked\n")

    monkeypatch.setattr(mg.subprocess, "run", fake_run)
    ok, err = mg.run_menu_action(("View", "Zoom In"))
    assert ok is True and err is None
    argv, kw = called[0]
    assert kw["shell"] is False
    assert argv[-3:] == ["--", "View", "Zoom In"]


def test_window_parsing_and_bounds_clamping():
    fake_apps = {"notes": "Notes", "google chrome": "Google Chrome"}
    assert mg.parse_window_command("maximize window", apps=fake_apps).action == "maximize"
    assert mg.parse_window_command("fill screen", apps=fake_apps).action == "maximize"
    assert mg.parse_window_command("snap left", apps=fake_apps).action == "snap_left"
    assert mg.parse_window_command("right half", apps=fake_apps).action == "snap_right"
    assert mg.parse_window_command("center window", apps=fake_apps).action == "center"
    assert mg.parse_window_command("minimize window", apps=fake_apps).action == "minimize"
    assert mg.parse_window_command("hide Notes", apps=fake_apps) == mg.WindowAction("hide_app", app="Notes")
    assert mg.parse_window_command("hide NonexistentApp", apps=fake_apps) is None
    cw = mg.parse_window_command("close window", apps=fake_apps)
    assert cw is not None and cw.action == "close_window" and cw.destructive is True
    assert mg.parse_window_command("next window", apps=fake_apps).action == "next_window"
    assert mg.parse_window_command("move to next space", apps=fake_apps).action == "next_space"
    assert mg.parse_window_command("previous space", apps=fake_apps).action == "prev_space"

    # Clamped visible bounds math (e.g. 1440x875 starting at y=25).
    bounds = (0, 25, 1440, 875)
    assert mg.compute_window_frame("maximize", bounds) == (0, 25, 1440, 875)
    assert mg.compute_window_frame("snap_left", bounds) == (0, 25, 720, 875)
    assert mg.compute_window_frame("snap_right", bounds) == (720, 25, 720, 875)
    cx, cy, cw_px, ch_px = mg.compute_window_frame("center", bounds)
    assert cx >= 0 and cy >= 25 and cx + cw_px <= 1440 and cy + ch_px <= 900

    # Destructive close_window blocked unless confirmed.
    ok, err, line = mg.run_window_action(cw, confirmed=False)
    assert ok is False and err == "confirm_required:close_window" and line is None


def test_finder_file_scoping_collision_and_delete_gating(tmp_path: Path):
    desktop = tmp_path / "Desktop"
    docs = tmp_path / "Documents"
    outside = tmp_path / "Outside"
    desktop.mkdir()
    docs.mkdir()
    outside.mkdir()
    (desktop / "project_notes.txt").write_text("hi")
    (desktop / ".env").write_text("SECRET=1")
    (docs / "id_rsa").write_text("nope")
    (outside / "project_secret.txt").write_text("outside")
    try:
        (desktop / "escape_link.txt").symlink_to(outside / "project_secret.txt")
    except OSError:
        pass

    assert mg.parse_file_command("find file project_notes").op == "find"
    assert mg.parse_file_command("open file ../etc/passwd") is None
    assert mg.parse_file_command("find file .env") is None
    assert mg.parse_file_command("create folder StudyNotes on Desktop") == mg.FileAction(
        "mkdir", "StudyNotes", "desktop"
    )
    del_act = mg.parse_file_command("delete file project_notes.txt")
    assert del_act is not None and del_act.destructive is True

    # Bounded scan sees allowed match and skips dotfiles, sensitive names, and outside symlinks.
    hits = mg.find_user_files("project", roots=(desktop, docs))
    assert [h.name for h in hits] == ["project_notes.txt"]
    assert mg.find_user_files("id_rsa", roots=(desktop, docs)) == []

    # Folder create succeeds once, then gates collision.
    ok, err, created = mg.run_file_action(mg.FileAction("mkdir", "StudyNotes", "desktop"), roots=(desktop, docs))
    assert ok is True and err is None and Path(created[0]).is_dir()
    ok2, err2, _ = mg.run_file_action(mg.FileAction("mkdir", "StudyNotes", "desktop"), roots=(desktop, docs))
    assert ok2 is False and "confirm_required:folder_exists" in (err2 or "")

    # Delete never silently executes.
    ok3, err3, _ = mg.run_file_action(del_act, roots=(desktop, docs), confirmed=False)
    assert ok3 is False and "confirm_required:delete_file" in (err3 or "")
    ok4, err4, _ = mg.run_file_action(del_act, roots=(desktop, docs), confirmed=True)
    assert ok4 is False and err4 == "delete_requires_explicit_finder_confirmation"


def test_smart_focus_recovery_and_post_action_verification():
    # Pure picker checks.
    one_safe = [{"role": "AXTextArea", "label": "Note body", "x": 100, "y": 100, "w": 400, "h": 300}]
    assert mg.pick_unique_editable_input(one_safe, frontmost_app="Notes")[0] == "ok"
    assert mg.pick_unique_editable_input(one_safe, frontmost_app="Mail")[0] == "confirm"
    only_pw = [{"role": "AXSecureTextField", "label": "Password", "x": 10, "y": 10, "w": 100, "h": 24}]
    assert mg.pick_unique_editable_input(only_pw, frontmost_app="Safari")[0] == "secure"
    two_inputs = [
        {"role": "AXTextField", "label": "From", "x": 10, "y": 10, "w": 100, "h": 24},
        {"role": "AXTextField", "label": "To", "x": 10, "y": 50, "w": 100, "h": 24},
    ]
    assert mg.pick_unique_editable_input(two_inputs, frontmost_app="Notes")[0] == "ambiguous"
    assert mg.pick_unique_editable_input([], frontmost_app="Notes")[0] == "ambiguous"

    from contextlib import contextmanager

    class FakeSession:
        def __init__(self):
            self.clock = SimpleNamespace(now=lambda: 10.0)
            self.mode = "drive"
            self.platform = "macos"
            self.state = {"frontmost_app": "Notes"}
            self.ring = SimpleNamespace(newest=lambda: SimpleNamespace(width=1280, height=800))
            self.calls = []
            self.ax_items = one_safe
            self.typed_once_denied = True

        @contextmanager
        def live_turn(self):
            yield True

        async def ax_query(self):
            return self.ax_items

        async def wait_for_focus_ready(self, max_wait_s=0.35):
            return isinstance(self.state.get("ax_focus"), dict)

        async def live_act(self, lines):
            line = lines[0]
            self.calls.append(line)
            if line.startswith("type ") and self.typed_once_denied:
                self.typed_once_denied = False
                return [f"{line} (denied: the focused element is unknown (not confirmed))"]
            if line.startswith("click "):
                self.state["ax_focus"] = {"role": "AXTextArea"}
                self.typed_once_denied = False
                return [f"{line} (ok)"]
            if line.startswith("open "):
                self.state["frontmost_app"] = "Terminal"
                return [f"{line} (ok)"]
            return [f"{line} (ok)"]

    async def run():
        s = FakeSession()
        backend = SimpleNamespace(full_duplex=False, send_text=AsyncMock(), send_tool_result=AsyncMock())
        agent = LiveAgent(s, backend, None, None)

        # 1. Unique editable field -> proactively clicks once via typing_engine, verifies ax_focus, then types once.
        res = await agent.tool_act(['type "hello"'])
        assert res["ok"] is True
        assert s.calls == ["click 300 250", 'type "hello"']

        # 2. Password field -> blocked proactively before any live_act call, zero retry loop.
        s.calls.clear()
        s.state.pop("ax_focus", None)
        s.typed_once_denied = True
        s.ax_items = only_pw
        pw_res = await agent.tool_act(['type "secret123"'])
        assert pw_res["ok"] is False
        assert "password" in (pw_res.get("hint") or "").lower()
        assert s.calls == []

        # 3. Post-action verification reports frontmost delta after open.
        open_res = await agent.tool_act(['open "Terminal"'])
        assert open_res["ok"] is True
        assert open_res["verified"] == {"frontmost": "Terminal", "changed": True}

    asyncio.run(run())
    assert "menu-bar" in LIVE_PROMPT
    assert "complete verbatim user instruction" in LIVE_PROMPT
