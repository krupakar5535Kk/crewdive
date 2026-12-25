<p align="center">
  <img src="assets/crewdive-hero.svg" alt="CrewDive — Whole-Mac Voice & Screen Control" width="100%">
</p>

<p align="center">
  <strong>Open-source whole-Mac voice &amp; screen-control agent — a safety-gated alternative to OpenAI Skydive.</strong>
</p>

<p align="center">
  Intel (<code>x86_64</code>) &amp; Apple Silicon macOS · 4-Tier Hybrid Resolver · Accessibility + Cloud Vision · MIT Licensed
</p>

---

## Why CrewDive?

Most desktop voice agents hit one of two walls: closed, paid ecosystems, or open-source screen agents that stall because every simple instruction triggers a multi-second screenshot → vision-LLM → click loop.

**CrewDive** is an open-source, voice-first macOS desktop agent designed as a practical alternative to OpenAI Skydive. Speak naturally — open apps, dictate text, click visible controls, snap windows, click menu items, adjust system controls, or delegate multi-step tasks across your screen — and CrewDive routes each request to the fastest safe tier instead of pixel-hunting for everything.

## 4-Tier Hybrid Resolver

| Tier | Modules | Responsibility | Latency Class |
| --- | --- | --- | --- |
| **Tier 1 — Instant OS** | `app_index.py`, `user_shortcuts.py`, `instant.py`, `mac_general.py` | Top-level `.app` bundle index with STT normalization (`"anti-gravity"` → `Antigravity`) and canonical duplicate tie-breaking; optional local `~/.config/freefall/shortcuts.toml`; browser/search/dictation/system macros; `AXMenuBar` menus; Dock/menu-bar-aware `NSScreen.visibleFrame` window snapping; scoped Finder file ops (`~/Desktop`, `~/Documents`, `~/Downloads`) | Sub-ms lookup (`0.45 ms` avg in eval corpus); ~`160–480 ms` end-to-end via control socket |
| **Tier 2 — Fuzzy/Synonym AX + Aliases** | `live/resolve.py`, `ui_aliases.py` | Role-aware fuzzy + synonym Accessibility matching, candidate precision guard (`coverage < 0.55` capped to `0.42` so short queries never hijack long sidebar labels), instant spoken disambiguation on close ties, and local `chmod 600` LRU alias cache with anti-poisoning and negative-feedback eviction (`"not that"`, `"no, open the app"`) | ~`80–194 ms` end-to-end (`ax_click`) |
| **Tier 3 — On-Device OCR (Optional)** | `ocr_ground.py` | In-memory macOS `Vision` (`VNRecognizeTextRequest`) fallback when `pyobjc-framework-Vision` is installed (`pip install -e '.[ocr-macos]'`): frontmost-window crop, at most one bounded `fast → accurate` retry on explicit UI click misses only, non-blocking async warm-up, metadata-only logs (clean no-op when absent) | `15.6 ms` warm diag (`256×64`); `52.3–69.5 ms` synthetic login buttons (`fast`) |
| **Tier 4 — Cloud Vision Planner** | `live/agent.py`, `server/session.py` | Multi-step, cross-app, and screen-dependent instructions routed through Gemini Live / cloud vision with `SafetyGate`, post-action `frontmost_app` verification, and single-shot smart focus recovery | Seconds (model/network bound; `12,061 ms` observed for multi-turn visual fallback) |

**Strict app-vs-UI precedence:** Unqualified `"open <App>"` requests resolve to installed macOS apps at Tier 1 and never trigger AX/OCR sidebar clicks; explicit UI qualifiers (`chat`, `tab`, `link`, `sidebar`, `plan`, `details`, `page`, `settings`, etc.) stay on the UI click path.

## Reliability & Safety Architecture

- **Tier-1 claim lock:** When Tier 1 handles a turn (`tier1_app`, `shortcut`, `menu`, `window`, `file`), lagging duplicate `act`/`find` calls from the model on the same turn epoch return `already_handled_by_tier1: true` (`skip=claimed_by_tier1`), while `>= 3`-line continuations and subsequent turns run normally.
- **`turn_epoch` stale-turn cancellation:** New utterances, `"stop"`, interrupts, and barge-ins bump `_turn_epoch`, aborting delayed AX/OCR/tool executions before they click or type (`skip=stale_turn`).
- **Redacted `turn_trace` & Phase 1 episode flywheel (`episodes.py`):** Single-line per-turn stderr telemetry (`turn_trace turn=<id> winner=<...> t1_ms=<n> t2_ms=<n> t3_ms=<n> total_ms=<n> skip=<reason> type_mode=<paste|cgevent|ax|none> focus_state=<editable|secure|unverified|none> verified=<yes|no|retry|sim|none> ax_ms=<n> ocr_ms=<n> gate_ms=<n> inject_ms=<n>`) mirrored as `0o600` metadata-only JSONL under `~/.freefall/episodes/YYYY-MM-DD.jsonl` and summarized by `python -m freefall.diag` (zero raw spoken, typed, clipboard, or OCR text).
- **Multi-strategy typing engine (`typing_engine.py`):** Unified across both Tier-1 and Gemini `live_act` `type` calls — 3-state focus classifier (`CONFIRMED_SECURE` password/Keychain block, `CONFIRMED_EDITABLE` immediate type, `UNVERIFIED_WEB_OR_UNKNOWN` auth/payment gate or one crisp confirm prompt), clipboard save/restore paste (`180 ms` restore settle for heavy Electron/Chrome windows), `CGEvent` short ASCII path, `AXValue` fallback, and `<= 250 ms` post-type ROI/value verification with one alternate-strategy retry.
- **First-class `pending_confirm` & speculative pre-warm:** Denied confirmable actions (`press cmd+w`, `press cmd+q`, delete, send, unverifiable non-auth web typing) stay pending for `15 s` so short spoken replies (`"yes"`, `"okay"`, `"close it"`, `"type it"` / `"no"`, `"never mind"`) resolve at Tier 1 with single-use exact-command `WireGate` approval; partial transcripts (`final=False`) run debounced read-only app/OCR warm-ups only.
- **Pre/post-click verification & semantic input roles:** Pre-click target-app settle (`<= 250 ms`), semantic AX input matching (`"search field"`, `"address bar"`, `"prompt box"`), window-cropped OCR with bounded `fast → accurate` retry (`<= 1.2 s`), bare `find` ref normalization (`click t6` → `click @t6`), scoped intra-turn denial queuing, and rapid `open → type → press enter` claim-lock bypass.
- **`System Events` Automation circuit breaker:** Opens for `60.0 s` on `-1743`/auth/timeout failures and returns an actionable Privacy & Security grant hint immediately instead of stalling repeat calls.
- **`SafetyGate` & password masking:** Password/secure fields (`AXSecureTextField`) are masked and blocked from alias learning; destructive menu/window/file ops, sending, deleting, purchasing, and unknown-focus typing stay gated on explicit confirmation (`confirmRisky = 1`); `Esc` twice stops runs immediately.
- **`NSScreen.visibleFrame` window snapping:** Converts AppKit bottom-left visible bounds to Quartz top-left coordinates so snapped/centered/maximized windows stay clear of the menu bar and Dock.
- **Jitter-buffered CoreAudio (`AVAudioSourceNode`):** Streams 24 kHz Gemini Live voice off `@MainActor` via `PCMJitterRingBuffer` (`240 ms` base / `450 ms` max) with linear `24 → 48 kHz` resampling, `6 ms` underrun fade, and best-effort macOS Voice Processing / AEC.

## Execution Modes

| Mode | Focus Behavior | Input Execution | Use Case |
| --- | --- | --- | --- |
| **Dry-run** | No focus change | Simulated only | Safe testing & scripted demos |
| **Background** | Keeps your active window focused | Non-activating actions | Quiet multitasking |
| **Drive** | Activates target apps visibly | Full mouse/keyboard + `SafetyGate` | Hands-free whole-Mac control (`Esc` twice stops immediately) |
| **Guide** | Overlay annotations only | Zero input actions | Visual walkthroughs & explanations |

## Current Verification Status

Honest split between **measured unit/synthetic/control-socket results** and **live-microphone verification still pending** on a 2019 Intel MacBook Pro (`x86_64`, `i7-9750H`, 16 GB RAM, `macOS 26.6.2`, Python `3.12.16`):

### Measured Unit, Synthetic & Eval Suite Results (2026-12-22)

- **Golden voice routing eval corpus** (`tests/test_voice_eval_corpus.py`): **44/44 passed**, **100.0% Tier-1 accuracy**, **23/23 sidebar traps avoided**, **`0.45 ms` avg Tier-1 lookup**.
- **On-device `Vision` OCR** (`python -m freefall.diag` / synthetic login buttons): **`15.6 ms`** warm diag check (`256×64` JPEG); **`52.3 ms`** warm @ `1280×800` and **`69.5 ms`** warm @ `2048×1280` (`fast` mode on synthetic `i7-9750H` images).
- **Automated regression suites:** **`820 passed`** across 21 Python test files (`0` failed) and **`15/15` Swift client tests** (including `VoicePlayerRingTests`).
- **Known pre-existing limitation:** `tests/test_background_open_note.py::test_background_open_says_the_app_stays_behind_and_keys_go_to_it` (`1 failed, 4 passed`) fails because the intentional `"switch to <app>"` Tier-1 fast path handles `"switch to safari"` in `4 ms` instead of invoking the planner.

### Earlier Control-Socket Timings (Intel `x86_64`, `Drive` mode, `confirmRisky = 1`)

| Command | Route | End-to-End | Brain Time | Verification Source |
| --- | --- | ---: | ---: | --- |
| `Open Notes` *(dynamic app lookup)* | `instant` | `175 ms` | `98 ms` | Control socket (verified) |
| `Click the Ask anything input box` | `ax_click` | `194 ms` | `80 ms` | Control socket (verified) — vs `12,061 ms` vision loop |
| `clear that` (`cmd+a`, `backspace`) | `instant` (`macro`) | `160 ms` | `37 ms` | Control socket (verified) |
| `volume up` / `set volume to 39` | `system` | `482 ms` / `480 ms` | `450 ms` / `382 ms` | Control socket (verified) |
| `Scroll down` | `instant` | `1,083 ms` | `1,005 ms` | Control socket (verified) |
| Compound browser + search URL *(warm Chrome)* | `instant` | `314 ms` | `173 ms` | Control socket (verified, Safari untouched) |
| `dictate CrewDive test` *(unknown focus)* | `instant` (`type`) | `3,155 ms` | `3,018 ms` | Control socket — **blocked by `SafetyGate`** |
| Visual click *(multi-turn vision fallback)* | `planner` | `12,061 ms` | `11,923 ms` | Control socket (verified, cloud Gemini) |
| Live mic `transcript_in` → `turn_trace` → speech | `live_tx_in` | *Pending* | *Pending* | **Live-microphone re-test pending** (`"Open anti-gravity"` & `"Open the anti-gravity student plan chat"`) |

See [CREWDIVE_BENCHMARKS.md](CREWDIVE_BENCHMARKS.md) for CrewDive's 2026-12-22 synthetic/eval suite results, [BENCHMARKS.md](BENCHMARKS.md) for upstream rendered baselines, and [CHANGELOG.md](CHANGELOG.md) for release notes.

## Supported Capabilities

- **Apps & windows:** `open <App>`, `launch <App>`, `switch to <App>`, `focus <App>`, `bring up <App>`, window snap/center/maximize/hide/close *(destructive ops gated)*, `new window`, `spotlight`
- **Menu bar & files:** `menu bar File > Save`, `open File Save As` *(destructive menu items gated)*, scoped Finder find/open/create under `~/Desktop`, `~/Documents`, `~/Downloads`
- **Dictation & editing:** `dictate <text>` *(verbatim)*, `enter text <text>` *(verbatim)*, `type <text>`, `write <text>`, `select all`, `copy`, `paste`, `cut`, `undo`, `redo`, `save`, `clear that`, `press <key/chord>`
- **Accessibility & OCR clicking:** `click <label>`, `tap <label>`, `focus <label>` *(unique, non-sensitive hits click directly; close ties ask for disambiguation; sensitive labels stay gated)*
- **Browser & web navigation:** `new tab`, `close tab` *(gated)*, `next tab`, `previous tab`, `address bar`, `find on page <text>`, `go back`, `go forward`, `reload`, `go to <domain.tld>`, and compound browser-targeted searches
- **System & media:** `volume up`, `volume down`, `set volume to <0-100>`, `mute`, `unmute`, `play` / `pause`, `next track`, `previous track` *(allowlisted, `shell=False`)*
- **Voice confirmations & corrections:** While a `confirm.request` prompt is waiting, `"yes"` / `"allow"` / `"go ahead"` / `"confirm"` approves and `"no"` / `"cancel"` / `"stop"` denies; `"not that"` / `"wrong one"` / `"no, open the app"` evicts the most recent learned alias within `15 s`

## Quick Start (macOS)

### Prerequisites
- macOS 14+ (verified on Intel `x86_64`, `macOS 26.6.2`)
- Swift Command Line Tools (`swift --version` — full Xcode not required)
- Python 3.12 (`venv`)
- A **Gemini API key** for Live voice & cloud planning (stored in macOS Keychain, never committed)

### 1. Install Python dependencies (optional Vision OCR extra)
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[ocr-macos]'
```
*(Omit `[ocr-macos]` if you do not want optional on-device macOS `Vision` OCR; `ocr_ground.py` falls back cleanly to a no-op.)*

### 2. Configure optional local shortcuts (recommended: `chmod 600`)
```bash
mkdir -p ~/.config/freefall && chmod 700 ~/.config/freefall
cp examples/shortcuts.example.toml ~/.config/freefall/shortcuts.toml
chmod 600 ~/.config/freefall/shortcuts.toml
```
Edit `~/.config/freefall/shortcuts.toml` locally; never commit personal shortcuts or URLs.

### 3. Run read-only diagnostics & the offline eval corpus
```bash
python -m freefall.diag
PYTHONPATH=src python -m pytest -p no:cacheprovider -o addopts="" -s tests/test_voice_eval_corpus.py
```

### 4. Build the macOS app from source
```bash
FREEFALL_LOCAL_SIGN=1 app/scripts/bundle.sh
```
*(Uses a stable local signing identity so macOS TCC permissions persist across rebuilds, outputting `app/build/Freefall.app`. Omit `FREEFALL_LOCAL_SIGN=1` for an ad-hoc build.)*

### 5. Grant macOS Permissions & Enable Live Voice
Open **System Settings → Privacy & Security** and enable the app under:
1. **Screen & System Audio Recording**
2. **Accessibility** *(required for password-field masking and fast `ax_click`)*
3. **Input Monitoring**
4. **Microphone**
5. **Automation → System Events** *(if using menu-bar or window-snapping commands)*
6. **Files & Folders → Downloads Folder** *(if run from `~/Downloads`)*

Then:
1. Open the menu-bar icon → **Settings → Models → API keys**, select **Gemini**, and paste `GEMINI_API_KEY`.
2. Open **Settings → Voice** and turn **OFF** **`"Voice stays on this Mac"`** so Live voice can connect.
3. Optional full-duplex (`gemini-duplex:gemini-live-duplex-1`):
   ```bash
   defaults write ai.freefall.app liveProvider -string "gemini-duplex:gemini-live-duplex-1"
   ```
4. Switch mode to **Drive** or **Background**, then toggle **Live** **ON** in the popover. Redacted diagnostics flush to `~/Library/Logs/Freefall/brain.log`.

## Safety & Privacy

- **Cloud streaming disclosure:** When **Live mode** is enabled, continuous microphone audio and screen frames (up to 1 fps) stream to Google's Gemini Live API. Turn Live off when viewing sensitive credentials or private financial data.
- **API usage caveat:** Realtime Live API usage (`gemini-live-1` / `gemini-live-duplex-1`) requires API access and may incur per-token or per-minute charges depending on your Google AI Studio plan.
- **Guardrails intact:** Destructive actions (delete, send, pay, close window/tab, credentials) stay gated by `SafetyGate` and confirmation prompts; password fields are masked before frames leave the Mac; typed/dictated text, URLs, and OCR text stay redacted from logs and diagnostics.
- **No secrets in Git:** `.gitignore` excludes `.env`, `memory.json`, `brain.json`, `*.key`, `*.pem`, `*.wav`, `*.bin`, `runs/`, and build outputs. See [SECURITY.md](SECURITY.md) for reporting guidelines and guarantees.

## Demo Screenshots (Capture Pending)

Upstream UI screenshots were intentionally removed during rebranding. Capture and add real screenshots from your running build to `assets/`:
1. `assets/demo-popover.png` — Menu-bar popover with **Drive** mode & **Live** active
2. `assets/demo-ax-click.gif` — Short GIF showing fast whole-Mac app switching, dictation, and `ax_click`
3. `assets/demo-settings-voice.png` — Voice & Live configuration pane (redact any personal info)

## Roadmap

- [x] Jitter-buffered `AVAudioSourceNode` Live playback (`PCMJitterRingBuffer` + AEC)
- [x] Stable local signing rebuild support (`FREEFALL_LOCAL_SIGN=1` / `make app-stable`)
- [x] 4-Tier Hybrid Resolver (`app_index.py`, fuzzy/synonym AX, optional `Vision` OCR, `turn_trace`, eval corpus)
- [ ] Confirm live-microphone `turn_trace` and `live_tx_in` logs in `brain.log` (`"Open anti-gravity"` + `"Open the anti-gravity student plan chat"`)
- [ ] Optional Drive-mode visual pulse/label when launching apps directly via `open` (`NSWorkspace` launches without pointer coordinates)
- [ ] Capture and embed real CrewDive screenshots and demo GIF
- [ ] Optional internal rename (`ai.freefall.app` → `com.crewdive.app`, `~/.freefall`, `src/freefall/`) once ready for a clean TCC reset

## Credits & License

CrewDive is a standalone release built on top of the open-source MIT-licensed project **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** (`v0.3.0`, commit `67d3757`). The upstream core macOS client, Live voice engine, protocol specification, and safety architecture were authored by Freefall contributors; CrewDive adds branding, documentation, the 4-tier hybrid voice resolver, canonical app indexing, optional Vision OCR grounding, local alias learning, jitter-buffered Live audio, and the CPU-only eval corpus.

Released under the **MIT License** — see [LICENSE](LICENSE) for full upstream and CrewDive copyright notices.
