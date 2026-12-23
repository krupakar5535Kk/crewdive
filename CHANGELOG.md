# Changelog

All notable changes to CrewDive are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased] — 2026-12-23 (Typing Engine, 3-State Focus Classifier & Click Verification)

### Added
- **Multi-strategy typing engine (`src/freefall/typing_engine.py`)**: Tier-1 direct typing and `click <target> and type <text>` parser, 3-state focus classifier (`secure` / `editable` / `unverified`) with auth/payment URL/title gating and safe known-composer probing, clipboard save/restore paste (`NSPasteboard`, zero plaintext logged), `CGEvent` / `AXValue` fallback strategies, in-memory ROI pixel-diff verification, post-click effect verification, and `1x`/`2x`/crop coordinate parity helper.
- **Typing & click consistency eval corpus (`tests/test_typing_and_click_eval.py`)**: 34 deterministic CPU-only cross-OS cases plus clipboard restore, post-type retry, secure/unverified gating, rapid back-to-back `open → type → press enter`, and post-click OCR escalation tests.

### Fixed
- **Typing blocked on unknown focus (`live/agent.py`, `typing_engine.py`)**: stopped cascading `denials` across turns, routed direct typing through the 3-state focus classifier and verified fallback injector, and blocked password-only candidate windows as `CONFIRMED_SECURE`.
- **Intermittent clicks & rapid-turn drops (`server/session.py`, `live/agent.py`)**: added pre-click app-switch settle (`<= 250 ms`), post-click effect check with single non-destructive `AX → OCR` escalation, and allowed follow-up `type`/`press`/`hotkey` lines past `tier1_app` claim locks.
- **Expanded redacted `turn_trace`**: added `type_mode=`, `focus_state=`, and `verified=` fields (metadata only).

## [Unreleased] — 2026-12-22 (`cd4cec9..69324df`)

Summary of verified commits built on top of MIT-licensed upstream [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) (`v0.3.0`, `67d3757`).

### Added
- **Canonical app index & STT normalizer (`src/freefall/app_index.py`)**: top-level-only `.app` scanning (skips `.Trash`, dotfiles, `*.bak*`, `~`, nested `Contents/`), punctuation/hyphen/space normalization (`"anti-gravity"` → `Antigravity`), deterministic duplicate tie-breaking, and explicit-variant respect (`2`, `copy`, `insiders`, `beta`, `canary`). (`69324df`)
- **Read-only diagnostics (`src/freefall/diag.py`)**: `python -m freefall.diag` reports indexed app counts, tie-breaks, `shortcuts.toml` status/mode, `ui_aliases` count/mode, warm Vision OCR latency, and `System Events` breaker state without printing URLs, keys, handles, or OCR text. (`69324df`)
- **Golden CPU-only voice eval corpus (`tests/test_voice_eval_corpus.py`)**: 44 routing/sidebar-trap cases plus 7 hardening tests covering claim locks, stale-turn cancellation, bundle tie-breaking, window-cropped OCR retries, `System Events` circuit breaking, alias eviction, and redacted diagnostics. (`69324df`)
- **Optional on-device macOS Vision OCR (`src/freefall/ocr_ground.py`, `pyproject.toml` `ocr-macos`, `tests/test_ocr_ground.py`)**: in-memory `VNRecognizeTextRequest` grounding with `Quartz.CGImageSourceCreateWithData`, frontmost-window cropping, bounded single `fast → accurate` retry on explicit UI click misses only, and idempotent async warm-up. (`574b4c7`, `e465560`, `69324df`)
- **Fuzzy/synonym AX resolver & local alias cache (`src/freefall/live/resolve.py`, `src/freefall/ui_aliases.py`, `tests/test_fuzzy_resolve_and_aliases.py`)**: role-aware synonym matching, close-tie disambiguation prompts, atomic `chmod 600` LRU alias persistence, anti-poisoning precision threshold (`0.55`), and negative-feedback eviction (`"not that"`, `"wrong one"`, `"no, open the app"`). (`574b4c7`, `69324df`)
- **Whole-Mac menu, window, file, and shortcut control (`src/freefall/mac_general.py`, `src/freefall/user_shortcuts.py`, `examples/shortcuts.example.toml`)**: `AXMenuBar` navigation, `NSScreen.visibleFrame`-clamped window snapping, scoped Finder file actions, single-shot smart focus recovery, and stdlib `tomllib` local shortcuts. (`28d1d2f`, `574b4c7`)
- **CoreAudio jitter-buffered Live audio tests (`app/Tests/FreefallClientTests/VoicePlayerRingTests.swift`)** and `LiveActivity.audio_end` protocol field (`protocol/freefall-protocol.v1.json`, `app/Sources/FreefallCore/Protocol.swift`). (`cd4cec9`)

### Changed
- **Jitter-buffered Live playback (`app/Sources/FreefallClient/LiveSupport.swift`, `Audio.swift`, `BrainConnection.swift`, `ClientSession.swift`)**: replaced queued audio playback with `AVAudioSourceNode` + adaptive `PCMJitterRingBuffer` (`240 ms` base / `450 ms` max), linear `24 → 48 kHz` resampling, `6 ms` underrun fade, and best-effort Voice Processing / AEC. (`cd4cec9`)
- **Live pipeline & telemetry (`src/freefall/live/agent.py`, `src/freefall/live/gemini.py`, `src/freefall/live/interactions.py`, `src/freefall/server/session.py`, `src/freefall/server/dispatch.py`)**: off-loop frame decode/diff, adaptive AX resolve wait (`0.50 s` idle / `1.50 s` after act), opt-in Hybrid VAD `audioStreamEnd` (`>= 0.90 s` silence when enabled, default off on `gemini-live-1`), `LIVE_PROMPT` app-vs-sidebar rule prohibiting `open -a`, and redacted single-line `turn_trace` logs. (`cd4cec9`, `667e16a`, `69324df`)
- **App delegation (`src/freefall/mac_control.py`, `src/freefall/instant.py`)**: delegated app discovery/resolution to `app_index.py`, stripped trailing `"now"`, and added UI-qualifier guards while preserving literal `.app` suffixes and exact `"open ChatGPT"` / bare `"open YouTube"` contracts. (`69324df`)

### Fixed
- **App-vs-sidebar hijack (`instant.py`, `live/agent.py`, `server/session.py`, `live/resolve.py`)**: prevented short queries (e.g., `"open anti-gravity"`, `"open chat gpt"`, `"open notes"`) from triggering sidebar AX/OCR lookups or clicking long multi-word chat titles (`low_precision` cap at `0.42`). (`69324df`)
- **Duplicate/stale cloud tool calls (`live/agent.py`)**: added Tier-1 claim lock (`already_handled_by_tier1: true`, `skip=claimed_by_tier1`), `_turn_epoch` cancellation across stops/barge-ins/new utterances (`skip=stale_turn`), immediate rejection of `open -a ...` flags, and safe `getattr` handling for `__new__(LiveAgent)` test stubs. (`69324df`)
- **`System Events` stalls (`mac_general.py`)**: added `60.0 s` Automation circuit breaker returning `SYSTEM_EVENTS_GRANT_MSG` immediately after `-1743`, auth, or timeout errors. (`69324df`)
- **Window snapping offset (`mac_general.py`)**: switched from Finder Apple Events bounds query to `AppKit.NSScreen.mainScreen().visibleFrame()` converted to Quartz top-left coordinates. (`574b4c7`)

### Security
- **Zero-text-leak diagnostics**: `ocr_ground.py`, `diag.py`, and `turn_trace` emit metadata only (never raw spoken, typed, URL, or OCR text).
- **Sensitive target & alias protections**: `AXSecureTextField`, password, destructive, and query-string labels remain excluded from `ui_aliases.json` and gated on `SafetyGate`; `ocr_ground.py` flags sensitive matches before clicking; destructive menu/window/file actions remain confirmation-gated.
- **No `shell=True`**: all app/shortcut/system helpers execute via strict allowlists and argv-only subprocesses.
