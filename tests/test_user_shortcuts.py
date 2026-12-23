"""Unit tests for optional user-editable shortcuts (`~/.config/freefall/shortcuts.toml`)."""

import os
from pathlib import Path

from freefall import instant, user_shortcuts as us

FAKE_APPS = {
    "notes": "Notes",
    "terminal": "Terminal",
    "safari": "Safari",
    "google chrome": "Google Chrome",
    "chrome": "Google Chrome",
}


def test_load_reload_and_exact_phrase_matching(tmp_path: Path):
    cfg = tmp_path / "shortcuts.toml"
    cfg.write_text(
        """
[[shortcut]]
name = "Study"
phrases = ["study mode"]
steps = [
  { type = "open_app", target = "Notes" },
  { type = "open_url", target = "https://example.com", browser = "Google Chrome" },
]

[[shortcut]]
name = "Quiet"
phrases = ["quiet mode"]
type = "volume"
value = 25
""",
        encoding="utf-8",
    )
    sc = us.match_shortcut("Hey CrewDive, please study mode.", path=cfg, apps=FAKE_APPS)
    assert sc is not None and sc.name == "Study"
    lines, sys_ops = us.plan_shortcut(sc, platform="macos")
    assert lines == ['open "Google Chrome"', 'open "https://example.com"'] or lines == [
        'open "Notes"',
        'open "Google Chrome"',
        'open "https://example.com"',
    ]
    assert lines == ['open "Notes"', 'open "Google Chrome"', 'open "https://example.com"']
    assert sys_ops == []

    # Never hijacks longer natural sentences.
    assert us.match_shortcut("study mode and click the second link", path=cfg, apps=FAKE_APPS) is None
    assert us.match_shortcut("quiet mode right now please turn off wifi", path=cfg, apps=FAKE_APPS) is None

    # Live reload when (mtime_ns, size) changes.
    cfg.write_text(
        """
[[shortcut]]
name = "Mute"
phrases = ["mute mac"]
type = "mute"
value = true
""",
        encoding="utf-8",
    )
    st = cfg.stat()
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert us.match_shortcut("study mode", path=cfg, apps=FAKE_APPS) is None
    mute_sc = us.match_shortcut("mute mac", path=cfg, apps=FAKE_APPS)
    assert mute_sc is not None
    assert us.plan_shortcut(mute_sc, platform="macos") == ([], [("mute", None)])


def test_validation_rejects_bad_entries_and_malformed_toml(tmp_path: Path, capsys):
    # Missing file returns empty silently.
    assert us.load_shortcuts(tmp_path / "missing.toml", apps=FAKE_APPS) == {}

    # Malformed TOML warns once and fails gracefully.
    bad = tmp_path / "bad.toml"
    bad.write_text("[[shortcut]\nname = ", encoding="utf-8")
    assert us.load_shortcuts(bad, apps=FAKE_APPS) == {}
    err = capsys.readouterr().err
    assert "failed to parse" in err

    # Unsafe / invalid entries are skipped individually while good ones load.
    mixed = tmp_path / "mixed.toml"
    mixed.write_text(
        """
[[shortcut]]
name = "JSBad"
phrases = ["js bad"]
type = "open_url"
target = "javascript:alert(1)"

[[shortcut]]
name = "FileBad"
phrases = ["file bad"]
type = "open_url"
target = "file:///etc/passwd"

[[shortcut]]
name = "ShellBad"
phrases = ["shell bad"]
type = "open_app"
target = "Notes; rm -rf /"

[[shortcut]]
name = "UnknownApp"
phrases = ["unknown app"]
type = "open_app"
target = "TotallyFakeApp"

[[shortcut]]
name = "VolHigh"
phrases = ["vol high"]
type = "volume"
value = 101

[[shortcut]]
name = "VolBool"
phrases = ["vol bool"]
type = "volume"
value = true

[[shortcut]]
name = "BadType"
phrases = ["bad type"]
type = "shell"
target = "ls"

[[shortcut]]
name = "BadMacro"
phrases = ["bad macro"]
type = "macro"
target = "format_disk"

[[shortcut]]
name = "GoodTab"
phrases = ["fresh tab"]
type = "macro"
target = "new_tab"
""",
        encoding="utf-8",
    )
    table = us.load_shortcuts(mixed, apps=FAKE_APPS)
    assert list(table.keys()) == ["fresh tab"]
    assert us.plan_shortcut(table["fresh tab"], platform="macos") == (["press cmd+t"], [])


def test_guide_mode_skip_bare_youtube_and_generic_example_toml():
    from types import SimpleNamespace
    from freefall.live.agent import LiveAgent

    # Guide mode never matches or dispatches user shortcuts.
    s = SimpleNamespace(mode="guide", state={}, target_app=None, clock=SimpleNamespace(now=lambda: 1.0))
    agent = LiveAgent(s, SimpleNamespace(full_duplex=False), None, None)
    kind, payload = agent._match_utterance("open crewdive repo")
    assert kind != "shortcut"
    assert agent._match_utterance("study mode")[0] == "none"
    agent._dispatch_hybrid_instant("open crewdive repo", payload)
    assert len(agent.tasks) == 0

    # Bare "open YouTube" contract stays intact in instant.match.
    yt = instant.match("open YouTube", platform="macos")
    assert yt is not None and yt.kind == "open" and yt.text == "YouTube"

    # Public example file parses cleanly with zero personal handles.
    example = Path(__file__).resolve().parents[1] / "examples" / "shortcuts.example.toml"
    text = example.read_text(encoding="utf-8")
    assert "krupakar" not in text.lower()
    table = us.load_shortcuts(example, apps=FAKE_APPS)
    assert "open workspace" in table and "open example site" in table
    assert "quiet mode" in table and "mute mac" in table and "unmute mac" in table
