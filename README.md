<p align="center">
  <img src="assets/crewdive-hero.svg" alt="CrewDive — Whole-Mac Voice & Screen Control" width="100%">
</p>

<p align="center">
  <strong>Open-source whole-Mac voice &amp; screen-control agent — a safety-gated alternative to OpenAI Skydive.</strong>
</p>

<p align="center">
  Intel (<code>x86_64</code>) &amp; Apple Silicon macOS · Accessibility + Cloud Vision · MIT Licensed
</p>

---

## Why CrewDive?

Most desktop agents stall on everyday actions because they run a slow screenshot → vision-LLM → click loop for everything — launching apps, clicking labeled buttons, dictating text, or changing volume.

CrewDive pairs a **general-purpose hybrid Mac router** with **Gemini Live voice** and a **safety-gated execution layer**, so fast deterministic actions take milliseconds while open-ended visual tasks fall back cleanly to cloud vision:

- **Any installed macOS app:** Dynamically discovers `.app` bundles across `/Applications`, `/System/Applications`, `/System/Applications/Utilities`, and `~/Applications` (cached with TTL + mtime checks) to launch or switch apps safely via argv arrays — never `shell=True`.
- **Dictation, typing & shortcuts anywhere:** Verbatim dictation (`dictate` / `enter text`) and safe `type` preserve exact casing, punctuation, and wording; typed payloads are redacted from logs (`chars=<n>` only). Includes standard editing, window, tab, and navigation shortcuts.
- **Fast Accessibility clicking (`ax_click`):** Resolves unique, high-confidence, non-sensitive UI labels via macOS Accessibility (`ax.query`) before falling back to multi-turn vision — cutting typical button/input clicks from **~12 s** to **<200 ms**.
- **System, media & browser control:** Allowlisted volume/media controls (strict `0..100` bounds), browser-targeted HTTPS navigation (`WireSink` keeps links in the browser you opened rather than hijacking Safari), and compound web-search routing.
- **Cloud vision fallback & anti-truncation delegation:** Ambiguous or multi-step visual workflows delegate verbatim to `gemini:gemini-3.1-flash-lite` / `gemini-live:gemini-live-1` (opt-in `gemini-duplex:gemini-live-duplex-1`).
- **SafetyGate, password masking & voice confirmations:** Keeps `Dry-run`, `Background`, `Drive`, and `Guide` modes, password-field frame masking, destructive-action confirmations, and hands-free voice `"yes"` / `"no"` resolution for active prompts.
- **Intel Mac (`x86_64`) source build:** Verified on a 2019 MacBook Pro (`i7-9750H`, 16 GB RAM, `macOS 26.6.2`, Build `25G83`).

## Architecture

<p align="center">
  <img src="assets/crewdive-architecture.svg" alt="CrewDive architecture diagram" width="100%">
</p>

## Execution Modes

| Mode | Focus Behavior | Input Execution | Use Case |
| --- | --- | --- | --- |
| **Dry-run** | No focus change | Simulated only | Safe testing & scripted demos |
| **Background** | Keeps your active window focused | Non-activating actions | Quiet multitasking |
| **Drive** | Activates target apps visibly | Full mouse/keyboard + `SafetyGate` | Hands-free whole-Mac control (`Esc` twice stops immediately) |
| **Guide** | Overlay annotations only | Zero input actions | Visual walkthroughs & explanations |

## Verified Performance (2019 Intel MacBook Pro, `i7-9750H`, `macOS 26.6.2`)

Measured against `gemini:gemini-3.1-flash-lite` + hybrid routing in **`Drive` mode** (`confirmRisky = 1`). All rows below are **control-socket verified**; real microphone `live_tx_in` capture logs are tracked separately and marked honestly until confirmed in `brain.log`.

| Command | Route | End-to-End | Brain Time | Verification Source |
| --- | --- | ---: | ---: | --- |
| `Open Notes` *(dynamic app lookup)* | `instant` | `175 ms` | `98 ms` | Control socket (verified) |
| `Click the Ask anything input box` | `ax_click` | `194 ms` | `80 ms` | Control socket (verified) — vs `12,061 ms` vision loop (**~150× faster** Brain time) |
| `clear that` (`cmd+a`, `backspace`) | `instant` (`macro`) | `160 ms` | `37 ms` | Control socket (verified) |
| `volume up` / `set volume to 39` | `system` | `482 ms` / `480 ms` | `450 ms` / `382 ms` | Control socket (verified) |
| `Scroll down` | `instant` | `1,083 ms` | `1,005 ms` | Control socket (verified) |
| Compound browser + search URL *(warm Chrome)* | `instant` | `314 ms` | `173 ms` | Control socket (verified, Safari untouched) |
| `dictate CrewDive test` *(unknown focus)* | `instant` (`type`) | `3,155 ms` | `3,018 ms` | Control socket — **blocked by `SafetyGate`** (confirmation required; text redacted in log) |
| Visual click *(multi-turn vision fallback)* | `planner` | `12,061 ms` | `11,923 ms` | Control socket (verified, cloud Gemini) |
| Live mic `transcript_in` → action → speech | `live_tx_in` | *Pending* | *Pending* | **Unit-tested offline** (`test_whole_mac_voice.py`, `test_instant.py`); awaiting live mic log confirmation |

## Supported Capabilities

- **Apps & windows:** `open <App>`, `launch <App>`, `switch to <App>`, `focus <App>`, `bring up <App>`, `new window`, `close window` *(gated)*, `hide app`, `switch app`, `minimize`, `spotlight`
- **Dictation & editing:** `dictate <text>` *(verbatim)*, `enter text <text>` *(verbatim)*, `type <text>`, `write <text>`, `select all`, `copy`, `paste`, `cut`, `undo`, `redo`, `save`, `clear that`, `press <key/chord>`
- **Accessibility clicking:** `click <label>`, `tap <label>`, `focus <label>` *(unique, non-sensitive AX hits click directly; ambiguous or sensitive labels fall through to planner / `SafetyGate`)*
- **Browser & web navigation:** `new tab`, `close tab` *(gated)*, `next tab`, `previous tab`, `address bar`, `find on page <text>`, `go back`, `go forward`, `reload`, `go to <domain.tld>`, and compound browser-targeted searches
- **System & media:** `volume up`, `volume down`, `set volume to <0-100>`, `mute`, `unmute`, `play` / `pause`, `next track`, `previous track` *(allowlisted, `shell=False`)*
- **Voice confirmations:** While a `confirm.request` prompt is waiting, saying `"yes"` / `"allow"` / `"go ahead"` / `"confirm"` approves it, and `"no"` / `"cancel"` / `"stop"` denies it *(never auto-approves when no prompt is active)*.

Non-matching, ambiguous, or screen-dependent instructions (e.g., `"click the second video"`, `"delete this email"`, `"what is on my screen?"`) bypass the fast path and run through the cloud planner and `SafetyGate`.

## Quick Start (macOS)

### Prerequisites
- macOS 14+ (verified on Intel `x86_64`, `macOS 26.6.2`)
- Swift Command Line Tools (`swift --version` — full Xcode not required)
- Python 3.12 (`venv`)
- A **Gemini API key** for Live voice & cloud planning (stored in macOS Keychain, never committed)

### 1. Build the macOS app from source
```bash
app/scripts/bundle.sh
```
*(Ad-hoc signed by default into `app/build/Freefall.app`. For a stable local signing identity that preserves macOS TCC permissions across rebuilds, use `FREEFALL_LOCAL_SIGN=1 app/scripts/bundle.sh` or `make app-stable`.)*

### 2. Grant macOS Permissions
Open **System Settings → Privacy & Security** and enable the app under:
1. **Screen & System Audio Recording**
2. **Accessibility** *(required for password-field masking and fast `ax_click`)*
3. **Input Monitoring**
4. **Microphone**
5. **Files & Folders → Downloads Folder** *(if run from `~/Downloads`)*

### 3. Configure Live Voice
1. Open the menu-bar icon → **Settings → Models → API keys**, select **Gemini**, and paste `GEMINI_API_KEY`.
2. Open **Settings → Voice** and turn **OFF** **`"Voice stays on this Mac"`** so Live voice can connect.
3. Optional full-duplex (`gemini-duplex:gemini-live-duplex-1`):
   ```bash
   defaults write ai.freefall.app liveProvider -string "gemini-duplex:gemini-live-duplex-1"
   ```
4. Switch mode to **Drive** or **Background**, then toggle **Live** **ON** in the popover. Diagnostics flush immediately to `~/Library/Logs/Freefall/brain.log` (`live_state`, `live_tx_in`, `route=`).

## Safety & Privacy

- **Cloud streaming disclosure:** When **Live mode** is enabled, continuous microphone audio and screen frames (up to 1 fps) stream to Google's Gemini Live API. Turn Live off when viewing sensitive credentials or private financial data.
- **API usage caveat:** Realtime Live API usage (`gemini-live-1` / `gemini-live-duplex-1`) requires API access and may incur per-token or per-minute charges depending on your Google AI Studio plan.
- **Guardrails intact:** Destructive actions (delete, send, pay, close window/tab, credentials) stay gated by `SafetyGate` and confirmation prompts; password fields are masked before frames leave the Mac; typed/dictated text is redacted from `brain.log`.
- **No secrets in Git:** `.gitignore` excludes `.env`, `memory.json`, `brain.json`, `*.key`, `*.pem`, `*.wav`, `*.bin`, `runs/`, and build outputs.

## Demo Screenshots (Capture Pending)

Upstream UI screenshots were intentionally removed during rebranding. Capture and add real screenshots from your running build to `assets/`:
1. `assets/demo-popover.png` — Menu-bar popover with **Drive** mode & **Live** active
2. `assets/demo-ax-click.gif` — Short GIF showing fast whole-Mac app switching, dictation, and `ax_click`
3. `assets/demo-settings-voice.png` — Voice & Live configuration pane (redact any personal info)

## Roadmap

- [ ] Confirm end-to-end real-microphone `live_tx_in` logs in `brain.log`
- [ ] Optional `VoicePlayer` jitter pre-buffer (`~80–120 ms`) in `LiveSupport.swift` for smoother Live TTS playback
- [ ] Optional Drive-mode visual pulse/label when launching apps directly via `open` (`NSWorkspace` launches without pointer coordinates)
- [ ] Optional stable local signing rebuild (`make app-stable`) so macOS TCC permissions persist across future updates
- [ ] Capture and embed real CrewDive screenshots and demo GIF
- [ ] Optional internal rename (`ai.freefall.app` → `com.crewdive.app`, `~/.freefall`, `src/freefall/`) once ready for a clean TCC reset

## Credits & License

CrewDive is a standalone release built on top of the open-source MIT-licensed project **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** (`v0.3.0`, commit `67d3757`). The upstream core macOS client, Live voice engine, protocol specification, and safety architecture were authored by Freefall contributors; CrewDive adds branding, documentation, dynamic whole-Mac voice routing, fast AX clicking, allowlisted system/media controls, browser-targeted URL routing, voice confirmations, and unbuffered redacted diagnostics.

Released under the **MIT License** — see [LICENSE](LICENSE) for full upstream and CrewDive copyright notices.
