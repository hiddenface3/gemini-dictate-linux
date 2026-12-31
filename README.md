# Gemini Dictate

Lightweight push-to-talk live dictation for **Linux (X11)** — built and tested
on Linux Mint Cinnamon, compatible with Ubuntu (Xorg), Debian, XFCE, MATE,
Fedora (X11), and Arch (X11).

Hold your push-to-talk key (default **Right Ctrl**; **Scroll Lock**, **Pause**,
or **F1–F12** work best for live typing as you speak), talk, and release. Words
appear live in the app window **and are typed straight into the text field you
are dictating into**, revised as the transcript improves and merged cleanly
when you let go. Nothing is copied to the clipboard and no `Ctrl+V` is ever
simulated.

Transcription runs on Google's dedicated streaming speech-to-text model
**`gemini-transcribe-live-1`** through the Gemini Live API WebSocket. It only
needs a free Google AI Studio API key — no billing account, no service account.
No API key is stored in this repository; each user enters their own key on
first launch (saved locally to `~/.config/gemini-dictate/config.toml` with
`chmod 600`).

![Gemini Dictate — Linux push-to-talk live dictation](assets/screenshot.png)

---

## How it works

1. **Global push-to-talk listener (`XRecord`)** — runs quietly in the system
   tray and listens for your chosen hold key (`Right Ctrl`, `Scroll Lock`,
   `Pause`, or `F1–F12`) across all X11 apps without interfering with normal
   typing.
2. **Instant audio capture + WebSocket handshake** — the moment you press the
   key, `parec` starts buffering 16 kHz mono PCM microphone audio locally while
   a single temporary WebSocket opens to Google's **`gemini-transcribe-live-1`**
   Live API (`BidiGenerateContent`).
3. **300 ms tap guard** — if you release before 300 ms, the session aborts
   silently with **zero** audio sent. Once held past 300 ms, `activityStart` is
   sent and buffered + live 100 ms audio chunks stream to Google.
4. **Live streaming transcript & direct typing (`XTest`)** — as Google returns
   live `interimInputTranscription` updates, words appear in the Gemini Dictate
   window and (with `Scroll Lock` / `Pause` / `F1–F12`) are typed directly into
   your focused app at a human-like pace — **no clipboard copy, no `Ctrl+V`**.
   Modifier keys (`Right Ctrl` / `Right Alt` / `Right Super`) preview in the
   window while held and type the final text on release so held modifiers never
   trigger app shortcuts.
5. **Clean finish & zero-wipe merge** — releasing the key flushes remaining
   audio, sends `activityEnd`, merges any final word corrections smoothly
   (skipping cosmetic punctuation rewrites and anchoring on matching tail words
   so your paragraph is never erased and retyped), logs usage/history locally,
   and closes the WebSocket cleanly (`code 1000`). Nothing streams while idle.

---

## Quick start

```bash
git clone https://github.com/hiddenface3/gemini-dictate-linux.git
cd gemini-dictate-linux
bash install.sh
```

`install.sh` installs any missing Linux dependencies (`apt`, `dnf`, or `pacman`),
runs the offline self-tests, and adds Gemini Dictate to your application menu
and login autostart. (Pass `--no-menu` to skip the menu/autostart entry.)

Then start the app:

```bash
python3 dictate.py
```

1. On first launch the **Settings** tab opens. Paste your free API key from
   <https://aistudio.google.com/apikey> and click **Test connection**.
2. Click **Save settings**.
3. Click a text field in any app, hold your push-to-talk key, and speak.
   Release to finish — the final text is typed directly into that field.

Optional CLI commands:

```bash
python3 dictate.py --no-window   # start hidden in the system tray
python3 dictate.py --install     # install app-menu entry + login autostart
python3 dictate.py --uninstall   # remove app-menu entry + login autostart
```

> **X11 note:** Global push-to-talk listening uses the X11 `XRecord` extension
> and direct typing uses `XTest`. On Wayland sessions, native Wayland apps
> block global key listening and injection — switch to an X11/Xorg session for
> full system-wide dictation.

---

## Using the app

* **Tray icon** — grey = idle, red = recording, amber = connecting/finalizing.
  The tray menu has Open, the current status, Settings… and Quit. Closing or
  minimizing the window keeps the app running in the tray (if your desktop has
  no AppIndicator tray, closing quits cleanly instead of hiding the window).
* **Dictate tab** — live status banner, detected language pill, live transcript
  (muted italic = provisional, dark text = finalized), daily usage meter, Copy
  transcript, Clear.
* **History tab** — last 200 dictations; click one to copy it. Clear history
  deletes the stored file.
* **Direct typing** — with a non-modifier shortcut (`Scroll Lock`, `Pause`,
  `F1–F12`) words are typed **straight into the app you are dictating into**
  while you speak, revised live as the transcript improves, and merged on
  release. Speculative interim corrections wait briefly to settle before any
  text is deleted, so live text does not flicker backwards. When the final
  transcript arrives, cosmetic punctuation/capitalization changes stay only in
  Gemini Dictate's transcript instead of deleting and retyping the whole
  paragraph; only the tail from the first differing word is updated (trailing
  words are appended). With a modifier shortcut (`Right Ctrl` / `Right Alt` /
  `Right Super`), the live preview stays in Gemini Dictate while you hold the
  key, and the final text is typed into the target window after you let go
  (holding Ctrl/Alt/Super while typing would trigger app shortcuts). Every key
  is sent at a human-like pace so IBus, browsers, and Electron apps keep text
  in order. **No clipboard copy and no simulated `Ctrl+V`/`Ctrl+C` happen at
  any point.** Can be turned off under **Settings → Direct typing**.
* **Settings tab**
  * **API key** — stored locally in `~/.config/gemini-dictate/config.toml`
    (`chmod 600`). `GEMINI_API_KEY` / `GOOGLE_API_KEY` environment variables
    are used as a fallback when no key is saved. The key is never logged.
  * **Push-to-talk shortcut** — Right Ctrl, Right Alt, Right Super, Pause,
    Scroll Lock, F1–F12. Left-side modifiers and typing keys are rejected so
    normal typing never triggers recording.
  * **Language** — Auto-detect or any supported BCP-47 code (e.g. `en-US`,
    `hi-IN`, `ar-EG`).
  * **Transcript mode** — **VERBATIM** (default: exact words as spoken) or
    **SMART** (removes filler words, fixes punctuation, understands spoken
    edits such as “scratch that”).
  * **Custom vocabulary** — up to 1,000 names/brands/jargon terms, comma separated.
  * **Direct typing**, **Daily budget**, **Max hold**, and **Startup** toggle.
* **Short taps** (< 300 ms) are ignored without contacting Google. If the
  shortcut is held longer than **Max hold** seconds it stops automatically and
  transcribes what it captured.

---

## How quota is protected

The app is built to avoid accidental spend:

| Guard | Behaviour |
|---|---|
| One WebSocket per key hold | Opened on press (audio buffered locally while connecting), closed with code 1000 on release. Never a background or idle socket. |
| Manual voice activity | `automaticActivityDetection` is disabled; `activityStart` is sent only after the 300 ms tap guard, `activityEnd` on release. A tap sends **zero** audio. |
| No silence streaming | Nothing is ever sent while idle (no keep-alive pings, no pre-warmed sockets). |
| Single session | Only one recording can exist at a time; 500 ms cooldown between holds. |
| Max hold | Default 120 s per hold (adjustable 5–540 s). |
| Daily budget | Default 20 minutes of audio per day, counted from bytes actually sent and stored in `~/.local/share/gemini-dictate/usage.json` (resets each local day). Recording is refused once the budget is used. |
| 429 / errors | Friendly notification, status line message, no automatic retry loops. |

### Free tier notes

* `gemini-transcribe-live-1` is free of charge in the free tier with a limit of
  50,000 audio tokens per minute (about 33 minutes of speech per minute). The
  local daily budget protects you if Google tightens limits.
* With billing linked, pricing is about **$0.0064 per minute** (~$0.38/hour).
  Keep billing unlinked to stay on the free tier.
* Free-tier content may be used by Google to improve its products — don't
  dictate passwords, secrets, or confidential data.
* Restrict your key to the **Generative Language API** in Google AI Studio.

---

## Configuration files

| Path | Purpose |
|---|---|
| `~/.config/gemini-dictate/config.toml` | Settings and API key (`chmod 600`, directory `700`) |
| `~/.local/share/gemini-dictate/usage.json` | Daily audio seconds used |
| `~/.local/share/gemini-dictate/history.jsonl` | Dictation history (`chmod 600`) |
| `~/.config/autostart/gemini-dictate.desktop` | Login autostart when enabled |
| `~/.local/share/applications/gemini-dictate.desktop` | App-menu entry when `--install` is used |

Defaults: Right Ctrl hotkey, VERBATIM mode, auto language, direct typing on,
daily budget 20 min, max hold 120 s, tap guard 300 ms, cooldown 500 ms.

For isolated testing without touching real settings, override the folders with
`GDICTATE_CONFIG_DIR` and `GDICTATE_DATA_DIR`, and point the app at a mock
server with `GDICTATE_WS_URL=ws://127.0.0.1:PORT/ws`.

---

## Requirements

Installed automatically by `bash install.sh`:

* Python 3.11+ (tested on 3.12), GTK 3 + PyGObject (`python3-gi`, `gir1.2-gtk-3.0`)
* `AyatanaAppIndicator3` or `AppIndicator3` (optional — enables system tray icon)
* `websockets` (>= 10.4), `python-xlib` (>= 0.33)
* `parec` (`pulseaudio-utils` or `pipewire-pulse`), `notify-send` (`libnotify-bin`)
* Linux **X11** display session (`XRecord` + `XTest`)

---

## Troubleshooting

* **“API key rejected (HTTP 403)”** — copy the key again from
  <https://aistudio.google.com/apikey>; make sure the Generative Language API
  is enabled for the key's project. Use **Test connection** in Settings.
* **“Rate limit or quota exceeded (HTTP 429)”** — wait a minute; check limits
  in AI Studio.
* **Text stayed in Gemini Dictate instead of the other app** — the target
  window may have closed, lost focus, or the text was dictated while Gemini
  Dictate's own window was focused. Use **Copy transcript** to copy manually.
* **No microphone / `parec` errors** — check your input device in system Sound
  settings and verify `parec` works.
* **Hotkey does nothing** — check `echo $XDG_SESSION_TYPE` prints `x11`. On
  Wayland, switch to an X11/Xorg login session.

---

## Project layout

```
dictate.py            entry point (CLI flags: --no-window, --install, --uninstall)
install.sh            one-command Linux installer (apt/dnf/pacman + self-tests + launcher)
requirements.txt      pure-Python dependencies
gdictate/
  app.py              GTK3 light-theme UI, tray app, settings, hotkey state machine
  live.py             LiveSession (WebSocket + parec capture) and test_connection
  hotkey.py           XRecord global push-to-talk listener with release debounce
  desktop.py          X11 window tracking/activation, paced XTest typer & LiveTyper worker
  config.py           TOML config load/save, autostart, menu entry
  usage.py            daily budget store and transcript history
assets/               generated PNG icons
tools/make_icons.py   regenerates assets/ (requires Pillow)
tests/test_live.py    offline tests against a local mock Live API server
tests/test_units.py   offline tests for config, usage, text merging, errors
```

Run the offline tests (no network, no API key needed):

```bash
python3 tests/test_units.py
python3 tests/test_live.py
```
