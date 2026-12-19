<p align="center">
  <img src="assets/crewdive-hero.svg" alt="CrewDive — Open-source voice and screen agent for macOS" width="100%">
</p>

<p align="center">
  <strong>Open-source voice and screen agent for macOS — alternative to OpenAI Skydive with fast browser &amp; app control.</strong>
</p>

<p align="center">
  Built for Intel (<code>x86_64</code>) and Apple Silicon Macs · Powered by Gemini Live &amp; deterministic compound routing · MIT Licensed
</p>

---

## Why CrewDive?

General-purpose desktop agents often stall on everyday requests because they run a screenshot → vision-LLM → click loop even for simple navigation like *"in Chrome open YouTube"* or *"open ChatGPT and ask best mobiles under 15k."*

CrewDive combines a **fast deterministic compound router** with **Gemini Live full-duplex voice** and a **safety-gated macOS execution engine**:

- **Sub-second browser & app workflows:** Common single and compound commands execute deterministically in one step with `urllib.parse.quote_plus` URL construction — no shell string interpolation.
- **Full-duplex & Live voice ready:** Uses `gemini-live:gemini-live-1` by default, with opt-in `gemini-duplex:gemini-live-duplex-1` (barge-in, continuous listening, tool calling).
- **Anti-truncation delegation:** Live prompts explicitly forward complete multi-step instructions verbatim and prefer `open` over slow Dock/Spotlight clicking.
- **Safety first:** Keeps `SafetyGate`, confirmation prompts for destructive/sensitive actions, password-field masking, and `Dry-run` / `Background` / `Drive` modes intact.
- **Intel Mac (`x86_64`) source build:** Verified on a 2019 MacBook Pro (`i7-9750H`, 16 GB RAM, macOS 26.6.2).

## Architecture

<p align="center">
  <img src="assets/crewdive-architecture.svg" alt="CrewDive architecture diagram" width="100%">
</p>

## Measured Latency (2019 Intel MacBook Pro, `i7-9750H`)

Measured live against `gemini:gemini-3.1-flash-lite` + deterministic routing (`route=instant` vs `route=planner`, `brain.log` timings):

| Spoken / Typed Command | Route | Brain Time | End-to-End Time |
|---|---|---:|---:|
| `open Chrome` | `instant` | `115 ms` | `209 ms` |
| `in Chrome open YouTube` *(cold Chrome + tab)* | `instant` | `3,104 ms` | `3,272 ms` |
| `open YouTube and search best music` | `instant` | `41 ms` | `208 ms` |
| `open ChatGPT and ask best mobiles under 15k` | `instant` | `935 ms` | `1,019 ms` |

Open-ended visual instructions (e.g., `"click the second video"`, `"what's on my screen?"`, `"delete this email"`) bypass the regex router and go straight to the Gemini Live / cloud planner loop.

## Supported Fast-Path Commands

- **Apps & aliases:** `open Chrome`, `chrome open chey`, `open Calculator`, `open VS Code`, etc.
- **Browser + site:** `in Chrome open YouTube`, `open YouTube in Chrome`, `open Chrome and go to YouTube`, `open Chrome and search YouTube and open it`, `open Gmail`, `open Google`, `open ChatGPT`, `open ChatGPT in Chrome`
- **Search & prompts:** `in Chrome open YouTube and search <query>`, `open YouTube and search <query>`, `search <query> on YouTube`, `play <query> on YouTube`, `open ChatGPT and ask <query>`
- **Controls:** `new tab`, `next tab`, `previous tab`, `go back`, `go forward`, `reload`, `scroll down/up`, `zoom in/out`, `click`, `type <text>`

All generated URLs are strictly encoded with `urllib.parse.quote_plus`; shell metacharacters and screen-dependent instructions are rejected by the fast path and handled safely by the planner or refused by `SafetyGate`.

## Quick Start (macOS)

### Prerequisites
- macOS 14+ (verified on Intel `x86_64`)
- Swift Command Line Tools (`swift --version` — full Xcode not required)
- Python 3.12 (`venv`)
- A **Gemini API key** for Live voice & cloud planning (stored in macOS Keychain, never committed to files)

### 1. Build the macOS app from source
```bash
app/scripts/bundle.sh
```
*(Ad-hoc signed by default into `app/build/Freefall.app`; see Optional Phase 2 Internal Rename Checklist below.)*

### 2. Grant macOS Permissions (one-time per ad-hoc CDHash)
Open **System Settings → Privacy & Security** and enable the app under:
1. **Screen & System Audio Recording**
2. **Accessibility** *(required before frames are sent so password fields can be masked)*
3. **Input Monitoring**
4. **Microphone**
5. **Files & Folders → Downloads Folder** *(if run from `~/Downloads`)*

### 3. Configure Live Voice
1. Open the menu-bar icon → **Settings → Models → API keys**, pick **Gemini**, and paste `GEMINI_API_KEY`.
2. Open **Settings → Voice** and turn **OFF** **`"Voice stays on this Mac"`** so Live voice can connect.
3. Optional full-duplex (`gemini-duplex:gemini-live-duplex-1`):
   ```bash
   defaults write ai.freefall.app liveProvider -string "gemini-duplex:gemini-live-duplex-1"
   ```
4. Switch mode to **Drive** (visible app activation) or **Background**, then turn **Live** **ON** in the popover.

## Safety & Privacy

- **Cloud streaming disclosure:** When **Live mode** is enabled, continuous microphone audio and screen frames (up to 1 fps) are streamed to Google's Gemini Live API. Do not enable Live mode while viewing sensitive credentials or private financial data.
- **Free Tier & billing caveat:** Realtime Live API usage (`gemini-live-1` / `gemini-live-duplex-1`) requires API access and may incur per-token or per-minute charges depending on your Google AI Studio plan.
- **Built-in guardrails:** Destructive actions (delete, send, pay, credentials) remain gated by `SafetyGate` and confirmation prompts; password fields are masked before frames leave the device.
- **No secrets in Git:** `.gitignore` excludes `.env`, `memory.json`, `brain.json`, `*.key`, `*.pem`, `*.wav`, `*.bin`, `runs/`, and build outputs.

## Demo Screenshots (Capture Pending)

Upstream UI screenshots were intentionally removed during rebranding. Capture and add these real screenshots from your running CrewDive build to `assets/`:
1. `assets/demo-popover.png` — CrewDive menu-bar popover with **Drive** mode & **Live** active
2. `assets/demo-compound-youtube.gif` — Short GIF showing `"in Chrome open YouTube and search best music"` executing in ~200 ms–3 s
3. `assets/demo-settings-voice.png` — Voice & Live configuration pane (blur/redact any personal info)

## Roadmap

- [ ] Capture and embed real CrewDive screenshots and demo GIF
- [ ] Optional jitter pre-buffer in `VoicePlayer` (`LiveSupport.swift`) for smoother Live TTS playback over variable Wi-Fi
- [ ] **Optional Phase 2 Internal Rename Checklist** *(kept stable today to avoid breaking builds, tests, or macOS TCC permissions)*:
  - Swift bundle identifier (`ai.freefall.app` → `com.crewdive.app`)
  - Keychain service name (`ai.freefall.app`)
  - Local config/state directory (`~/.freefall`)
  - Python package & CLI module names (`src/freefall/`, `freefall.cli`)
  - App icon (`app/Resources/AppIcon.icns`) and app bundle display name (`Freefall.app` → `CrewDive.app`)

## Credits & License

CrewDive is a standalone release built on top of the open-source MIT-licensed project **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** (`v0.3.0`, commit `67d3757`). The upstream core macOS client, Live voice engine, protocol specification, and safety architecture were authored by Freefall contributors; CrewDive adds branding, documentation, and deterministic compound browser/app routing extensions.

Released under the **MIT License** — see [LICENSE](LICENSE) for full upstream and CrewDive copyright notices.
