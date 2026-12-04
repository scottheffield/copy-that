# CopyThat on macOS

**Status: early port, dictation only, not released.** Built on Windows and Linux and checked in CI on Apple Silicon (`macos-latest`). It has not been tried by hand on a Mac yet. If you have one, this page is for you.

## What works so far

| Feature | macOS | How |
| --- | --- | --- |
| Hold-to-talk dictation | Port done, needs hands-on testing | Quartz event tap (`mac_hotkeys.py`) feeding the same `hotkeys.Gesture` as Windows |
| Paste into the app you were in | Port done, needs testing | Clipboard + posted Cmd+V (`mac_io.py`); your clipboard is put back afterward |
| Speech recognition and Polish | CPU only | OpenVINO has no Apple GPU or Neural Engine support |
| Tray icon, main window, Settings, History | Should work | Same customtkinter UI; pystray runs detached on the main thread |
| Start at login | Port done, needs testing | LaunchAgent in `~/Library/LaunchAgents` (`mac_startup.py`) |
| Pause media while dictating | Not yet | Logs and skips |
| Caret position, field check, screen context for Polish | Not yet | `mac_focus.py` reports "unknown", so the bubble sits by the pointer |
| Meetings | Not yet | Shows "isn't available on macOS yet" |
| Import a recording | Not yet | Uses Windows' decoders |
| Installer | Not yet | Run from source |

## Shortcuts

| Windows | macOS |
| --- | --- |
| Hold Ctrl+Win | Hold Ctrl+Cmd |
| Space while holding | Space while holding |
| Escape | Escape |
| Shift+Alt+Z | Shift+Option+Z |

While Ctrl+Cmd is held, CopyThat swallows other keys, the same as on Windows. That blocks macOS shortcuts built on Ctrl+Cmd (Lock Screen Ctrl+Cmd+Q, emoji Ctrl+Cmd+Space, full screen Ctrl+Cmd+F). Choosing a different chord, or Fn, is an open question.

## Run from source

Needs Python 3.10 from python.org (it includes Tk).

```bash
git clone https://github.com/scottheffield/copy-that && cd copy-that
python3.10 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock.txt
python app.py
```

On first launch macOS asks for **Accessibility** and **Input Monitoring** in System Settings > Privacy & Security, and for the **Microphone** on the first take. Allow your terminal app (or Python). The hotkey starts by itself once both are allowed; no restart needed. Then download the models from the welcome window and hold Ctrl+Cmd in any text field.

Logs, config and models live in `~/.copythat` when run from source, or `~/Library/Application Support/CopyThat` in a packaged build.

### Intel Macs

OpenVINO stopped publishing Intel Mac wheels after 2025.4.1, and onnxruntime after 1.19.2 for macOS 12. The lock file pins those older versions on Intel Macs. **Untested:** the pinned models were exported for OpenVINO 2026.4 and may not load on 2025.4. Expect it to be slow even if it loads. Apple Silicon is the real target.

## What to check by hand

1. Permissions prompt appears; after allowing, the log says "Hotkey: permission granted; listening".
2. Hold Ctrl+Cmd in TextEdit, Notes, Safari, Chrome, VS Code and Slack. Speak, release. The text pastes, and your clipboard holds what it held before.
3. Space while holding locks; Ctrl+Cmd again stops; Escape cancels.
4. Shift+Option+Z pastes the last result.
5. Holding Ctrl+Cmd never leaves Ctrl or Cmd behaving as stuck afterward.
6. Menu-bar icon: menu opens, Quit works, left-click opens the panel.
7. Settings > General: Start CopyThat when macOS starts (packaged build only).

## Next steps for a Mac contributor

In rough order of value:

1. **Speed on Apple Silicon.** OpenVINO runs CPU-only here. Compare Parakeet and Qwen3 on CPU against MLX or Core ML backends behind the same model interface (`dictation_engine.py`, `cleanup.py`).
2. **Caret and field probe** in `mac_focus.py` with the Accessibility API (focused element, selected-text range, bounds for range). The docstring there lists the attributes.
3. **Media pause** through the MediaRemote framework or per-app AppleScript, in `media_pause.py`.
4. **Meetings.** Record what the Mac plays with ScreenCaptureKit (macOS 13+) in place of WASAPI loopback (`meetings.OutputCapture`, `audio_endpoints.py`). Decode imports with AVFoundation or `afconvert` in `meeting_import.py`.
5. **Packaging.** A PyInstaller `.app`, a DMG, then signing and notarization. Unsigned apps also lose their Accessibility permission on every rebuild.
6. **Window polish.** The Windows-only touches in `ui/` (glass title bars, no-activate overlay, rounded flyouts) silently do nothing on macOS. The overlay may steal focus; `NSWindow` level and `canBecomeKeyWindow` are the fix.

## How the code is split

`desktop.py` is the only place that chooses a platform. Windows code is in `windows_io.py`, `hotkeys.py`, `focus_probe.py` and `startup.py`. The macOS equivalents are `mac_io.py`, `mac_hotkeys.py`, `mac_focus.py` and `mac_startup.py`, with the same functions. Keep new OS-specific code behind `desktop.py`, so Windows stays untouched.

CI runs the full suite on macOS as information only; Windows-specific tests fail there. The port's own tests must pass.
