"""GUI orchestrator for CopyThat Engine.

Entry point for tray-icon mode. Wires the engine, system tray, overlay,
settings dialog, onboarding wizard, and transcription history together.

Usage:
    python app.py [--device NPU|GPU|CPU] [--model base|small|medium|turbo|parakeet]
"""

import sys
import argparse
import queue
import threading
import time
from datetime import date
import customtkinter as ctk

from pathlib import Path

from dictation_engine import (
    AppState, CLEANUP_REGISTRY, DEFAULT_CONFIG, DictationApp, MODEL_REGISTRY, MODEL_DIR,
    load_config, save_config, validate_config, validate_settings, log, create_model,
    is_cleanup_downloaded, is_model_downloaded, launch_device,
)
from model_store import Downloads, installed, remove
from version import label as version_label
from ui.tray import TrayManager
from ui.overlay import OverlayWindow
from ui.settings import SettingsWindow


def interrupted_notice(count):
    """The launch notification for meetings a quit or crash left unfinished."""
    if count == 1:
        return "A meeting didn't finish processing. Open it in Meetings and click Re-transcribe."
    return f"{count} meetings didn't finish processing. Open them in Meetings and click Re-transcribe."


def _log_callback_error(kind, error, trace):
    """An error in a Tk click, key or timer handler, written to the log."""
    import traceback
    log("UI error: " + "".join(traceback.format_exception(kind, error, trace)).rstrip())


class GUIApp:
    """Main GUI application wiring all components."""

    _meeting = None  # The current or last MeetingSession
    _retranscribing = frozenset()  # Replaced by a set in __init__; folders being re-transcribed
    _full_speed = False            # Opted out of Windows power throttling right now (#14)
    _panel = None                  # The tray panel (#90), made on the first left-click
    _folder_renames = frozenset()  # Replaced by a set in __init__; folders to retitle once idle (#57)
    _speaker_jobs, _speaker_folder = (), None  # Replaced in __init__; speaker labeling queue
    _speaker_lock = threading.Lock()
    _compressing = None  # (folder, fraction) while a meeting's audio is being compressed (#61)
    _moving_meetings = False  # True while meetings move to a newly chosen folder
    _recovery_started = False
    _meeting_model_failed = False  # Whisper Turbo's download failed; Settings offers Retry

    def __init__(self, config: dict):
        self._config = config
        self._events = queue.SimpleQueue()
        self._closing = False
        self._quit_prompt = None  # The open "Stop the meeting and quit?" dialog
        self._engine_started = False
        self._downloads = Downloads(on_done=lambda key, error: self._events.put(
            ("action", lambda: self._download_finished(key, error))))
        self._welcome = None
        self._first_run = False
        self._offer_delete = []  # Models switched away from; offered for deletion once the new one loads

        # Hidden root drives the customtkinter mainloop
        ctk.set_appearance_mode(config.get("theme", "system"))
        from ui import theme
        theme.set_highlight(config.get("highlight", "blue"))  # Before any window reads the colors
        self._root = ctk.CTk()
        self._root.withdraw()  # No visible root window
        self._root.protocol("WM_DELETE_WINDOW", self._quit)
        # The installed app has no console: an error in a click or timer went nowhere,
        # and a window that wouldn't close left no trace in the log.
        self._root.report_callback_exception = _log_callback_error

        # Set app icon on root — inherited by all toplevel windows
        from ui.icons import render_app_icon
        from PIL import ImageTk
        self._icon_photo = ImageTk.PhotoImage(render_app_icon(32))
        self._root.iconphoto(True, self._icon_photo)

        # Usage stats for Home: numbers only, counted on the take worker after the paste (#20)
        from dictation_engine import CONFIG_DIR
        from usage_stats import UsageStats
        self._stats = UsageStats(CONFIG_DIR / "stats.json")

        # Engine
        self._engine = DictationApp(config)
        self._engine.add_callback(self._on_state_change)

        # Overlay
        self._overlay = OverlayWindow(self._root, on_toggle=lambda: self._engine.toggle_recording(),
                                      on_close=lambda: self._engine.close_take())
        self._overlay.set_show_balloon(config.get("show_balloon", True))
        self._overlay.set_balloon_font_size(config.get("balloon_font_size", 16))
        self._overlay.set_bubble_position(config.get("bubble_position", "cursor"))

        # Meeting chip: its own window, so the pill stays free for dictation mid-meeting.
        from ui.meeting_chip import MeetingChip
        position = config.get("meeting_chip_position")
        self._chip = MeetingChip(
            self._root, on_stop=self._toggle_meeting, on_open=self._open_last_transcript,
            on_consent_seen=self._consent_seen, on_moved=self._chip_moved,
            position=tuple(position) if position else None, on_mute=self._set_meeting_muted)
        self._chip_poll_id = None

        # Tray
        self._tray = TrayManager(
            on_toggle=lambda: self._events.put(("action", self._engine.toggle_recording)),
            on_quit=lambda: self._events.put(("action", self._ask_to_quit)),
            on_settings=lambda: self._events.put(("action", self._show_settings)),
            on_history=lambda: self._events.put(("action", self._show_history)),
            on_open=lambda: self._events.put(("action", self._show_main)),
            on_meeting=lambda: self._events.put(("action", self._toggle_meeting)),
            meeting_recording=self._meeting_recording,
            on_meetings_folder=lambda: self._events.put(("action", self._open_meetings_folder)),
            on_meeting_mute=lambda: self._events.put(("action", lambda: self._set_meeting_muted(None))),
            meeting_muted=lambda: bool(self._meeting_recording() and self._meeting.muted),
            on_panel=lambda: self._events.put(("action", self._toggle_panel)),
            meeting_line=self._meeting_line,
        )

        # Lazy-created windows
        self._settings_win: SettingsWindow | None = None
        self._retranscribing = set()
        self._folder_renames = set()
        self._speaker_jobs = []          # Meeting folders waiting for speaker labels, oldest first
        self._speaker_folder = None      # The folder being labeled now
        self._speaker_lock = threading.Lock()
        self._audio_poll_id = None
        from ui.theme import ThemeController
        self._theme_controller = ThemeController(self._root, config.get("theme", "system"), self._refresh_theme)
        self._root.after(30, self._drain_events)

    def _apply_highlight(self):
        """Switch the highlight color in every open window, without reopening any of them."""
        from ui import theme
        theme.recolor(self._root, theme.set_highlight(self._config.get("highlight", "blue")))
        self._refresh_theme(ctk.get_appearance_mode().lower())
        if self._settings_win:
            self._settings_win.refresh_highlight()

    def _refresh_theme(self, mode):
        self._overlay.set_theme(mode)
        self._chip.set_theme(mode)
        for window in (self._settings_win, self._welcome, self._panel):
            if window:
                window.refresh_theme()

    def run(self):
        """Start the application."""
        # Runtime loads local files only. Downloads start from a click, except Whisper Turbo,
        # which meetings always use and so is fetched whenever it's missing.
        if is_model_downloaded(self._config["model_size"]):
            self._start_engine()
        else:
            self._tray.update_state("loading", "Download a speech model to start")
            self._show_welcome()

        # Start tray
        self._tray.start()

        # A headset connected from now on shows up without a restart
        from audio_devices import devices
        devices.watch(lambda: self._events.put(("action", self._mics_changed)))

        # Run mainloop on main thread
        self._root.mainloop()

    def _start_engine(self):
        """Start the engine in non-blocking mode."""
        self._engine.start_background()
        self._engine_started = True
        self._root.after(10_000, self._fetch_meeting_model)

    def _restart_engine(self):
        self._engine.stop()
        self._settings_status("Loading model...", "#FF9F0A")
        self._settings_set_apply(False)
        self._engine = DictationApp(self._config)
        self._engine.add_callback(self._on_state_change)
        self._engine.meeting_active = self._meeting_recording()
        self._start_engine()

    # -- Models ------------------------------------------------------------

    @staticmethod
    def _model_info(kind, key):
        return (MODEL_REGISTRY if kind == "speech" else CLEANUP_REGISTRY)[key]

    def _display_name(self, kind, key):
        info = self._model_info(kind, key)
        return info["name"] if kind == "speech" else f"{info['name']} polish ({info['model']})"

    def _model_dir(self, kind, key):
        return MODEL_DIR / self._model_info(kind, key)["local_dir"]

    def _cleanup_key(self, config):
        """The catalog cleanup model a config uses, or None for rules only or a custom folder."""
        if not config.get("cleanup_enabled"):
            return None
        path = Path(config.get("cleanup_model_path", "")).resolve()
        return next((key for key in CLEANUP_REGISTRY if self._model_dir("cleanup", key).resolve() == path), None)

    def _in_use(self, kind, key):
        if kind == "speech":
            from meeting_whisper import MODEL_KEY
            return key in (self._config["model_size"], MODEL_KEY)  # Meetings always use Whisper Turbo
        return key == self._cleanup_key(self._config)

    def model_state(self, kind, key):
        """(state, fraction) for a model card: downloading, queued, available, installed or
        removable. Whisper Turbo is queued, not available, until its automatic download fails."""
        from meeting_whisper import MODEL_KEY
        fraction = self._downloads.fraction(f"{kind}:{key}")
        if fraction is not None:
            return "downloading", fraction
        if not installed(self._model_dir(kind, key)):
            if (kind, key) == ("speech", MODEL_KEY) and not self._meeting_model_failed:
                return "queued", 0.0
            return "available", 0.0
        return ("installed" if self._in_use(kind, key) else "removable"), 1.0

    def download_model(self, kind, key):
        info = self._model_info(kind, key)
        repo = info["ov_repo"] if kind == "speech" else info["repo"]
        sources = {name: info[name] for name in ("files", "extra") if name in info}
        self._downloads.start(f"{kind}:{key}", repo, info["revision"], self._model_dir(kind, key), **sources)

    def cancel_download(self, kind, key):
        self._downloads.cancel(f"{kind}:{key}")

    def remove_model(self, kind, key):
        info = self._model_info(kind, key)
        from ui.dialogs import confirm
        from ui.model_cards import size_text
        confirm(self._root, f"Remove {self._display_name(kind, key)}?",
                f"This frees {size_text(info['size_gb'])}. You can download it again from Settings.",
                "Remove", "Keep", lambda: self._delete_models([(kind, key)]))

    def _delete_models(self, models):
        for kind, key in models:
            if self._in_use(kind, key) or self._downloads.fraction(f"{kind}:{key}") is not None:
                continue
            try:
                remove(self._model_dir(kind, key))
                log(f"Removed {kind} model {key}")
            except OSError as error:
                log(f"Could not remove {key}: {error}")
                self._settings_status("Couldn't delete the model; it may still be in use. Try again later.", "#FF453A")

    def _offer_deletes(self):
        models = [(kind, key) for kind, key in self._offer_delete
                  if not self._in_use(kind, key) and installed(self._model_dir(kind, key))]
        self._offer_delete = []
        if not models:
            return
        from ui.dialogs import confirm
        from ui.model_cards import size_text
        infos = [self._model_info(kind, key) for kind, key in models]
        names = " and ".join(self._display_name(kind, key) for kind, key in models)
        size = size_text(sum(info["size_gb"] for info in infos))
        confirm(self._root, "Delete unused models?",
                f"You're no longer using {names}. Deleting frees {size}. "
                f"You can download {'it' if len(models) == 1 else 'them'} again from Settings.",
                "Delete", "Keep", lambda: self._delete_models(models))

    def _meeting_whisper(self):
        """Whisper for a meeting's final transcript, loaded for that meeting only; None
        until its model is downloaded, and then meetings use the speech model."""
        from meeting_whisper import load_installed
        return load_installed(self._config.get("language", "en"), log)

    def _fetch_meeting_model(self):
        """Meetings always write their transcript with Whisper Turbo, so download it whenever
        it's missing, as a new install does: after the dictation model has loaded and never
        during a take. A failed download tries again at the next start, or from Retry."""
        from meeting_whisper import MODEL_KEY
        # During first run, the welcome chain fetches it after Polish.
        if (self._closing or self._first_run or is_model_downloaded(MODEL_KEY)
                or self._downloads.fraction(f"speech:{MODEL_KEY}") is not None):
            return
        if self._engine.active or self._engine.state == AppState.LOADING:
            self._root.after(5000, self._fetch_meeting_model)
            return
        log(f"Downloading {MODEL_KEY} for meeting transcripts")
        self._meeting_model_failed = False
        self.download_model("speech", MODEL_KEY)

    def _show_welcome(self):
        from ui.onboarding import WelcomeWindow
        if not (self._welcome and self._welcome.is_open):
            self._welcome = WelcomeWindow(self._root, self, self._start_first_run)
        self._root.after(0, self._welcome.show)

    def _start_first_run(self):
        """Parakeet first so dictation starts sooner, then Qwen3 4B for cleanup, then
        Whisper Turbo for meeting transcripts."""
        self._first_run = True
        if is_model_downloaded("parakeet"):
            self._download_finished("speech:parakeet", None)
        else:
            self.download_model("speech", "parakeet")

    def _download_finished(self, key, error):
        if error == "cancelled":
            self._first_run = False
            return
        if error:
            log(f"Download failed for {key}: {error}")
            from meeting_whisper import MODEL_KEY
            if key == f"speech:{MODEL_KEY}":
                self._meeting_model_failed = True
            message = "Download failed. Check your internet connection and try again."
            self._settings_status(message, "#FF453A")
            if self._welcome:
                self._welcome.set_error(message)
            self._first_run = False
            return
        log(f"Downloaded {key}")
        if not self._first_run:
            return
        if key == "speech:parakeet":
            self._config.update(model_size="parakeet", device=launch_device({**self._config, "model_size": "parakeet"}))
            save_config(self._config)
            self._restart_engine()
            if is_cleanup_downloaded("4b"):
                self._download_finished("cleanup:4b", None)
            else:
                self.download_model("cleanup", "4b")
        elif key == "cleanup:4b":
            self._enable_first_run_cleanup()
            if is_model_downloaded("turbo"):
                self._download_finished("speech:turbo", None)
            else:
                self.download_model("speech", "turbo")
        elif key == "speech:turbo":
            self._first_run = False

    def _enable_first_run_cleanup(self):
        if self._closing:
            return
        if self._engine.active or self._engine.state == AppState.LOADING:
            self._root.after(1000, self._enable_first_run_cleanup)  # Never interrupt a take
            return
        self._on_settings_apply({**self._config, "cleanup_enabled": True,
                                 "cleanup_model_path": str(self._model_dir("cleanup", "4b"))})

    # -- State callback (fires from bg threads) ----------------------------

    def _on_state_change(self, state: AppState, data: dict):
        """Engine state changed — schedule UI update on main thread."""
        if data.get("text") and "seconds" in data and self._config.get("usage_stats", True):
            try:
                self._stats.record(data["text"], data["seconds"])
            except OSError as error:
                log(f"Couldn't save usage stats ({type(error).__name__})")
            self._events.put(("action", self._refresh_home))
        self._events.put(("state", (state, data)))

    def _refresh_home(self):
        if self._settings_win:
            self._settings_win.refresh_home()
        if self._panel:
            self._panel.refresh()

    def reset_stats(self):
        """Settings' Reset stats: forget every count."""
        self._stats.reset()
        log("Usage stats reset")
        self._refresh_home()

    def _drain_events(self):
        if self._closing:
            return
        for _ in range(100):
            if self._events.empty():
                break
            kind, value = self._events.get()
            if kind == "state":
                self._update_ui(*value)
            else:
                value()
        self._update_speed()
        if not self._closing:
            self._root.after(30, self._drain_events)

    def _busy_for_speed(self):
        """True while a dictation take or meeting transcription is running."""
        current = self._meeting
        return bool(getattr(self._engine, "active", False) or self._retranscribing
                    or (current and not current.finished.is_set()))

    def _update_speed(self):
        """Run at full speed while there is work, even with CopyThat's window behind others:
        Windows power throttling (EcoQoS) slowed a meeting's transcription about 4x when it
        wasn't in front. Idle, Windows decides again, which saves battery (#14)."""
        busy = self._busy_for_speed()
        if busy == self._full_speed:
            return
        self._full_speed = busy
        try:
            from windows_io import keep_full_speed
            if not keep_full_speed(busy):
                log("Power throttling: Windows refused the change")
        except Exception as error:
            log(f"Power throttling: could not change it ({type(error).__name__})")

    def _update_ui(self, state: AppState, data: dict):
        """Update tray icon and overlay from the main thread."""
        state_name = state.value
        if "live_text" in data:
            self._overlay.set_live_text(data["live_text"])
            return
        if "pasting" in data:
            self._overlay.clear_balloon()
            return
        if "mic_waking" in data:
            self._overlay.set_mic_waking(data["mic_waking"])
            return
        if "mic_silent" in data:
            self._overlay.set_mic_silent(data["mic_silent"])
            return
        if "field" in data:
            field = data["field"]
            self._overlay.set_field(field.editable, field.caret)
            return
        message = data.get("message", "")
        if message:
            self._settings_status(message, "#FF9F0A")
        if data.get("loading"):
            self._overlay.note_waiting(True)
            self._overlay.show_notice(message, "Loading")
            return

        if state == AppState.LOADING:
            self._tray.update_state(state_name, "Loading model…")
            self._overlay.show_loading()
            self._settings_status("Loading model...", "#FF9F0A")

        elif state == AppState.READY:
            self._stop_audio_polling()
            text = data.get("text")
            self._tray.update_state(state_name, "Ready")
            if text:
                # Pasted text is visible where it landed; only unpasted text needs the balloon.
                self._overlay.show_result(text, linger=not data.get("pasted"))
            elif self._overlay.waiting:
                # Someone tried during loading; tell them once it's ready, then stay quiet.
                self._overlay.note_waiting(False)
                self._overlay.show_notice("Hold Ctrl+Win to dictate", "Ready", seconds=2.0)
            else:
                self._overlay.show_ready()
            self._settings_status("Model ready.", "#30D158")
            self._settings_set_apply(True)
            if self._offer_delete:
                self._offer_deletes()
            if not self._recovery_started:
                self._recovery_started = True
                self._note_interrupted_meetings()

        elif state == AppState.RECORDING:
            self._tray.update_state(state_name, "Recording…")
            if self._overlay._state != "recording":
                self._overlay.show_recording()
                self._start_audio_polling()
            if data.get("mode"):
                self._overlay.set_recording_mode(data["mode"])

        elif state == AppState.PROCESSING:
            self._stop_audio_polling()
            self._tray.update_state(state_name, "Transcribing…")
            self._overlay.show_processing()

        elif state == AppState.ERROR:
            self._stop_audio_polling()
            error_msg = data.get("error", "Unknown error")
            self._tray.update_state(state_name, f"Error: {error_msg[:60]}")
            self._overlay.show_error()
            self._settings_status(f"Error: {error_msg[:40]}", "#FF453A")
            self._settings_set_apply(True)

            # Auto-fallback on DEVICE_LOST
            if data.get("device_lost") and self._config["device"] == "NPU":
                log("DEVICE_LOST detected — auto-falling back to GPU")
                self._config["device"] = "GPU"
                self._engine.fallback_device("GPU")

    # -- Audio level polling -----------------------------------------------

    def _start_audio_polling(self):
        """Start polling audio levels for waveform display."""
        self._poll_audio()

    def _poll_audio(self):
        if self._engine.is_recording:
            level = self._engine.recorder.audio_level
            self._overlay.update_audio_level(level)
            self._audio_poll_id = self._root.after(50, self._poll_audio)

    def _stop_audio_polling(self):
        if self._audio_poll_id:
            self._root.after_cancel(self._audio_poll_id)
            self._audio_poll_id = None

    # -- Main window (Dictation, Meetings and Settings) ----------------------

    def _show_main(self, page=None):
        """Open the main window at page, or at the last page used."""
        if self._settings_win and self._settings_win.is_open:
            self._settings_win.show(page)
            return
        devices = DictationApp.list_input_devices()
        self._settings_win = SettingsWindow(
            self._root, self._config, devices, on_apply=self._on_settings_apply, models=self,
            history=lambda: self._engine.history, on_page_change=self._on_page_change, meetings=self,
            stats=self._stats, startup=self._startup_provider(), on_close=self._main_closed,
            on_quit=self._ask_to_quit,
        )
        self._root.after(0, lambda: self._settings_win.show(page))

    TRAY_NOTE_DAYS = 3  # One short note is easy to miss

    def _main_closed(self):
        """Say, on the first few days it happens, that closing the window doesn't quit CopyThat."""
        today, days = date.today().isoformat(), self._config.get("tray_note_days", [])
        new_day = today not in days
        if ((new_day and len(days) >= self.TRAY_NOTE_DAYS) or self._closing or self._engine.active
                or self._engine.state == AppState.LOADING):
            return  # While the pill is busy, the next close says it instead.
        self._overlay.show_notice("CopyThat is still on. Hold Ctrl+Win to dictate. To quit, right-click "
                                  "its icon by the clock.", "Still on", seconds=7.0, by_tray=True)
        if new_day:
            self._config["tray_note_days"] = [*days, today]
            self._save_quietly()

    @staticmethod
    def _startup_provider():
        """Start with Windows for Settings: (is on, turn on/off), or no setter outside the
        installed app, where there is no executable for Windows to start."""
        import startup
        return startup.enabled, startup.set_enabled if getattr(sys, "frozen", False) else None

    def _mics_changed(self):
        """A mic was connected or disconnected: an open Settings page shows it."""
        if self._settings_win:
            self._settings_win.set_input_devices(DictationApp.list_input_devices())

    def _show_settings(self):
        self._show_main("Settings")  # The last settings tab used

    def _show_history(self):
        self._show_main("Dictation")

    def _on_page_change(self, page):
        if self._config.get("main_window_page") == page:
            return
        self._config["main_window_page"] = page
        try:
            save_config(self._config)
        except Exception as error:
            log(f"Couldn't save the last page: {error}")

    def _on_settings_apply(self, new_config: dict):
        """Save the settings; False when they were refused, with the reason in the window."""
        try:
            validate_settings(new_config)
        except ValueError as error:
            self._settings_status(str(error), "#FF453A")
            return False
        if self._engine.active or self._engine.state == AppState.LOADING:
            self._settings_status("Finish pending takes before saving settings.", "#FF9F0A")
            return False
        meeting = getattr(self, "_meeting", None)
        if meeting and not meeting.finished.is_set():
            self._settings_status("Stop the meeting recording and let its transcript finish first.", "#FF9F0A")
            return False
        model_changed = new_config["model_size"] != self._config["model_size"]
        if model_changed and not is_model_downloaded(new_config["model_size"]):
            self._settings_status("Download this speech model first.", "#FF9F0A")
            return False
        if new_config.get("cleanup_enabled"):
            from pathlib import Path
            if not (Path(new_config["cleanup_model_path"]) / "model-manifest.json").is_file():
                self._settings_status("The polish model isn't downloaded. Download it or choose Off.", "#FF9F0A")
                return False
        device_changed = new_config["device"] != self._config["device"]
        hotkey_changed = new_config["hotkey"] != self._config["hotkey"]
        runtime_changed = any(new_config.get(key) != self._config.get(key) for key in (
            "input_device", "input_device_key", "cleanup_enabled", "cleanup_model_path"))
        if model_changed:
            self._offer_delete.append(("speech", self._config["model_size"]))
        old_cleanup = self._cleanup_key(self._config)
        if old_cleanup and old_cleanup != self._cleanup_key(new_config):
            self._offer_delete.append(("cleanup", old_cleanup))

        highlight_changed = new_config.get("highlight") != self._config.get("highlight")
        self._config.update(new_config)
        save_config(self._config)
        if self._settings_win:
            self._settings_win._config = dict(self._config)
        self._theme_controller.set_mode(self._config.get("theme", "system"))
        if highlight_changed:
            self._apply_highlight()

        # Update balloon settings immediately (no engine restart needed)
        self._overlay.set_show_balloon(self._config.get("show_balloon", True))
        self._overlay.set_balloon_font_size(self._config.get("balloon_font_size", 16))
        self._overlay.set_bubble_position(self._config.get("bubble_position", "cursor"))

        if model_changed or device_changed or hotkey_changed or runtime_changed or not self._engine_started:
            log("Settings changed — reloading engine...")
            self._restart_engine()
        else:
            self._settings_status("Settings saved.", "#30D158")

    def _settings_status(self, text: str, color: str = "gray60"):
        """Push a status message to the settings window if it's open."""
        if self._settings_win and self._settings_win.is_open:
            self._settings_win.update_status(text, color)

    def _settings_set_apply(self, enabled: bool):
        """Enable/disable the Save button in settings window."""
        if self._settings_win and self._settings_win.is_open:
            self._settings_win.set_apply_enabled(enabled)

    # -- Meetings ----------------------------------------------------------

    def _meeting_recording(self):
        return bool(self._meeting and self._meeting.meta["status"] == "recording")

    def _meeting_notice(self, text):
        # The pill belongs to dictation while a take is in progress.
        if not self._engine.active:
            self._overlay.show_notice(text, "Meeting", seconds=3.0)

    def _meeting_mic(self):
        """The microphone dictation uses, so both record the same device. Asked when the
        recording opens it: device numbers change when one is connected."""
        key = self._config.get("input_device_key")
        if not key:
            return None
        from dictation_runtime import find_input_device
        device = find_input_device(DictationApp.list_input_devices(), key)
        return device["index"] if device else None

    def _toggle_meeting(self):
        if self._meeting_recording():
            self._stop_meeting()
            return
        if self._meeting and not self._meeting.finished.is_set():
            self._meeting_notice("Still finishing the last meeting")
            return
        from meetings import MeetingSession, same_folder, write_meta
        if self._moving_meetings:
            self._meeting_notice("Still moving meetings to the new folder")
            return

        def create(root):
            return MeetingSession(
                root, lambda: self._engine.speech_model, lambda: self._engine.active,
                mic_device=self._meeting_mic, language=self._config.get("language", "en"), log=log,
                on_done=lambda folder, ok: self._events.put(("action", lambda: self._meeting_done(folder, ok))),
                dictating=self._dictation_left_out, final_model=self._meeting_whisper)

        root, fallback = self._config["meetings_dir"], DEFAULT_CONFIG["meetings_dir"]
        try:
            session = create(root)
        except OSError as error:
            log(f"Meeting: could not create the meeting folder ({type(error).__name__})")
            session = None
            if not same_folder(root, fallback):
                try:
                    session = create(fallback)  # E.g. an unplugged drive; keep the setting for when it returns
                    log("Meeting: saving to the default meetings folder instead")
                    self._meeting_notice("Meetings folder unavailable. Saving to CopyThat Meetings")
                except OSError:
                    session = None
            if session is None:
                self._meeting_notice("Couldn't create the meetings folder")
                return
        try:
            session.start()
        except Exception as error:
            log(f"Meeting: could not start recording ({type(error).__name__}: {error})")
            session.meta["status"] = "failed"
            session._close_tracks()
            write_meta(session.folder, session.meta)
            self._meeting_notice("Couldn't start the meeting recording")
            return
        self._meeting = session
        self._engine.meeting_active = True
        log(f"Meeting: recording started in {session.folder.name}")
        if self._config.get("beep_on_start", True):
            from dictation_engine import chime_start
            chime_start()
        self._chip.show_recording(consent=not self._config.get("meeting_consent_seen", False))
        self._poll_chip()
        self._tray.update_state(self._tray._state)  # Menu text: Stop meeting recording
        self._refresh_meetings()

    def _poll_chip(self):
        session = self._meeting
        if not self._meeting_recording():
            self._chip_poll_id = None
            return
        self._chip.update(session.elapsed, *session.levels(), problem=session.problem,
                          devices=session.devices(), muted=session.muted)
        self._chip_poll_id = self._root.after(150, self._poll_chip)

    def _dictation_left_out(self):
        """Called from the mic's audio thread: true while a dictation take records and
        the setting keeps dictation out of meeting transcripts."""
        return self._engine.is_recording and self._config.get("meeting_skip_dictation", True)

    def _set_meeting_muted(self, on):
        """Mute or unmute the meeting's mic; on=None toggles (the tray item)."""
        if not self._meeting_recording():
            return
        session = self._meeting
        session.set_muted(not session.muted if on is None else on)
        self._chip.muted = session.muted
        self._tray.update_state(self._tray._state)

    def _stop_meeting(self):
        session = self._meeting
        session.stop()
        self._engine.meeting_active = False
        log(f"Meeting: stopped after {session.meta['duration_seconds']:.0f}s; finishing the transcript")
        if self._config.get("beep_on_start", True):
            from dictation_engine import chime_stop
            chime_stop()
        self._chip.show_finishing(session.meta["duration_seconds"])
        self._poll_finishing()
        self._tray.update_state(self._tray._state)
        self._refresh_meetings()

    def _poll_finishing(self):
        """The chip's Finishing shows how much of the transcript is done."""
        from meetings import transcribe_progress
        session = self._meeting
        if not session or self._chip.state != "finishing":
            return
        self._chip.set_progress(transcribe_progress(session.folder))
        self._root.after(500, self._poll_finishing)

    def _meeting_done(self, folder, ok):
        log(f"Meeting: transcript {'saved' if ok else 'not finished'} in {folder.name}")
        if self._retranscribing:
            self._retranscribing.discard(Path(folder))
        if ok:
            my_name = self._config.get("meeting_my_name", "")
            if my_name:
                from meetings import set_my_name
                try:
                    set_my_name(folder, my_name)
                except (OSError, ValueError, KeyError) as error:
                    log(f"Meeting: could not put your name on the transcript ({type(error).__name__})")
            self._find_speakers_later(folder)
        self._refresh_meetings()
        if self._meeting and self._meeting.folder == folder:
            self._tray.update_state(self._tray._state)  # Tooltip: the meeting's line goes
        if self._meeting and self._meeting.folder == folder and self._chip.state == "finishing":
            self._chip.show_ready() if ok else self._chip.show_failed()

    # -- Tray panel (#90) ----------------------------------------------------------

    def _toggle_panel(self):
        if self._panel is None:
            from ui.tray_panel import TrayPanel
            self._panel = TrayPanel(self._root, self, self._stats, lambda: self._config,
                                    lambda: self._config["meetings_dir"])
        self._panel.toggle()

    def _meeting_line(self):
        """The tray tooltip's meeting line: "Meeting: recording since 9:02 AM", or None."""
        state, _elapsed = self.meeting_status()
        if state == "finishing":
            return "Meeting: finishing the transcript"
        if state != "recording":
            return None
        try:
            from datetime import datetime
            started = datetime.fromisoformat(self._meeting.meta["started"])
            since = f" since {started:%I:%M %p}".replace(" 0", " ")
        except (KeyError, TypeError, ValueError):
            since = ""
        return f"Meeting: recording{since}" + (", mic muted" if self._meeting.muted else "")

    def meeting_muted(self):
        return bool(self._meeting_recording() and self._meeting.muted)

    def toggle_meeting_mute(self):
        self._set_meeting_muted(None)

    def dictation_status(self):
        return self._tray.status

    def rename_meeting(self, folder, title):
        """A title edited in the tray panel. The folder follows, now or once the meeting is idle."""
        from meetings import rename_meeting
        try:
            rename_meeting(folder, title)
        except (OSError, ValueError) as error:
            log(f"Meeting: could not rename it ({type(error).__name__})")
            self._notify("Couldn't rename the meeting.")
            return
        self.rename_meeting_folder(folder)
        self._refresh_meetings()

    def open_meeting(self, folder):
        """A meeting in the main window."""
        if not (self._settings_win and self._settings_win.is_open):
            self._show_main("Meetings")
        self._root.after(50, lambda: self._settings_win and self._settings_win.show_meeting(folder))

    def open_folder(self, folder=None):
        """A meeting's folder in Explorer, or the meetings folder with None."""
        if folder is None:
            self._open_meetings_folder()
            return
        import os
        try:
            os.startfile(folder)
        except OSError as error:
            log(f"Meeting: could not open its folder ({type(error).__name__})")

    def open_main(self):
        self._show_main()

    def _open_last_transcript(self):
        """The chip's Open: the meeting's page in the main window."""
        if not self._meeting:
            return
        folder = self._meeting.folder
        if not (self._settings_win and self._settings_win.is_open):
            self._show_main("Meetings")
        self._root.after(50, lambda: self._settings_win and self._settings_win.show_meeting(folder))

    def _consent_seen(self):
        self._config["meeting_consent_seen"] = True
        self._save_quietly()

    def _chip_moved(self, position):
        self._config["meeting_chip_position"] = list(position)
        self._save_quietly()

    def _save_quietly(self):
        try:
            save_config(self._config)
        except (OSError, ValueError) as error:
            log(f"Could not save settings ({type(error).__name__})")

    def _refresh_meetings(self):
        self._rename_waiting_folders()
        if self._settings_win:
            self._settings_win.refresh_meetings()
            self._settings_win.refresh_home()
        if self._panel:
            self._panel.refresh()

    # -- Folder names follow titles (#57) ---------------------------------------

    def rename_meeting_folder(self, folder):
        """Give a meeting's folder its title: now, or once the meeting is idle (Windows can't
        rename a folder while its files are open). Returns the folder's path now."""
        folder = Path(folder)
        if self._meeting_files_open(folder):
            self._folder_renames.add(folder)
            return folder
        return self._rename_folder_now(folder)

    def _rename_folder_now(self, folder):
        from meetings import retitle_folder
        try:
            new = retitle_folder(folder)
        except (OSError, ValueError) as error:
            log(f"Meeting: could not rename the folder {folder.name} ({type(error).__name__})")
            self._settings_status("The meeting was renamed, but not its folder. A file in it may be open.",
                                  "#FF9F0A")
            return folder
        if new != folder:
            log(f"Meeting: folder renamed to {new.name}")
            current = self._meeting
            if current and current.folder == folder:
                current.folder = new  # The chip's Open goes to the right place
            if self._settings_win:
                self._settings_win.meeting_moved(folder, new)
        return new

    def _rename_waiting_folders(self):
        for folder in list(self._folder_renames):
            if not self._meeting_files_open(folder):
                self._folder_renames.discard(folder)
                if folder.exists():
                    self._rename_folder_now(folder)

    def set_meeting_my_name(self, name):
        """Remember the name given to Me, for the meetings that follow (#44)."""
        name = " ".join(str(name).split())[:60]
        if name == "Me":
            name = ""
        if self._config.get("meeting_my_name", "") == name:
            return
        self._config["meeting_my_name"] = name
        if self._settings_win:  # It keeps its own copy; Save would otherwise put the old one back
            self._settings_win.config_changed("meeting_my_name", name)
        self._save_quietly()

    def meeting_in_use(self, folder):
        """True while a meeting is being recorded or transcribed into folder."""
        folder = Path(folder)
        current = self._meeting
        if current and current.folder == folder and not current.finished.is_set():
            return True
        return folder in self._retranscribing or self.finding_speakers(folder) or self._compressing_now(folder)

    def _meeting_files_open(self, folder):
        """meeting_in_use, or its audio is open for playback or an export (#63)."""
        from playback import holding
        return self.meeting_in_use(folder) or holding(folder)

    def playback_released(self):
        """The Meetings page closed a meeting's audio: a rename that waited for it can go."""
        self._rename_waiting_folders()

    def dictating(self):
        """True while a take is being recorded or transcribed; playback pauses for it."""
        return bool(self._engine.active)

    def meeting_progress(self, folder):
        """(stage, fraction) while an imported file is read, a meeting's transcript is being
        finished, its speakers found, or its audio compressed: ("reading", 0.3),
        ("transcribing", 0.4), ("transcribing", None) after Re-transcribe is clicked
        and before a fraction exists, ("speakers", 0.6),
        ("speakers starting", seconds so far) before separation reports a fraction,
        ("speakers waiting", None) in the queue, ("compressing", 0.5); else None."""
        from meetings import transcribe_progress
        from speakers import elapsed, progress
        from meeting_import import reading_progress
        folder = Path(folder)
        fraction = reading_progress(folder)
        if fraction is not None:
            return "reading", fraction
        fraction = transcribe_progress(folder)
        if fraction is not None:
            return "transcribing", fraction
        if folder in self._retranscribing:
            # The page draws in the click, before finish() has a fraction to report.
            return "transcribing", None
        compressing = self._compressing
        if compressing and compressing[0] == folder:
            return "compressing", compressing[1]
        if self.finding_speakers(folder):
            fraction = progress(folder)
            if fraction is not None:
                return "speakers", fraction
            seconds = elapsed(folder)
            return ("speakers starting", seconds) if seconds is not None else ("speakers waiting", None)
        return None

    def finding_speakers(self, folder):
        """True while speakers are being labeled in folder, or it is waiting its turn."""
        folder = Path(folder)
        with self._speaker_lock:
            return folder == self._speaker_folder or folder in self._speaker_jobs

    def _find_speakers_later(self, folder):
        """Queue speaker labeling; one meeting at a time, in the background."""
        folder = Path(folder)
        with self._speaker_lock:
            if folder == self._speaker_folder or folder in self._speaker_jobs:
                return
            self._speaker_jobs.append(folder)
            if self._speaker_folder is not None:
                return  # The worker picks it up next
            self._speaker_folder = self._speaker_jobs.pop(0)
        threading.Thread(target=self._speaker_worker, name="meeting-speakers", daemon=True).start()

    def _speaker_worker(self):
        from meetings import read_meta, write_meta
        from speakers import find_speakers
        while True:
            with self._speaker_lock:
                folder = self._speaker_folder
            try:
                if not self._config.get("meeting_speakers", True):
                    meta = read_meta(folder)
                    meta["speakers"] = {"status": "skipped", "reason": "off"}
                    write_meta(folder, meta)
                else:
                    while self._engine.active and not self._closing:
                        time.sleep(0.5)  # Dictation first; the take gets the CPU
                    if not self._closing:
                        self._events.put(("action", self._refresh_meetings))
                        find_speakers(folder, log, lambda: self._closing)
            except Exception as error:
                log(f"Meeting: finding speakers failed ({type(error).__name__})")
            with self._speaker_lock:
                self._speaker_folder = self._speaker_jobs.pop(0) if self._speaker_jobs and not self._closing else None
                done = self._speaker_folder is None
            self._events.put(("action", self._refresh_meetings))
            if done:
                self._compress_finished()
                return

    def _compressing_now(self, folder):
        compressing = self._compressing
        return bool(compressing) and compressing[0] == Path(folder)

    def _compress_finished(self):
        """Compress the audio of every finished meeting that still has WAV tracks (#61).
        Runs on the speaker worker once its queue is empty, so the newest meeting's
        speakers are done first, and catches up on any meeting a quit left behind."""
        from meetings import compress_folder, compressible
        if not self._config.get("meeting_compress_audio", True):
            return  # The user keeps the original WAV files
        try:
            folders = compressible(self._config["meetings_dir"], skip=self._meeting_files_open)
        except OSError:
            return
        for folder in folders:
            while self._engine.active and not self._closing:
                time.sleep(0.5)  # Dictation first
            if self._closing:
                return
            from playback import holding
            if holding(folder):
                continue  # Playing now; the next pass compresses it
            self._compressing = (folder, 0.0)
            self._events.put(("action", self._refresh_meetings))
            try:
                saved = compress_folder(folder, log,
                                        report=lambda fraction, f=folder: setattr(self, "_compressing", (f, fraction)),
                                        stopped=lambda: self._closing)
                if saved:
                    log(f"Meeting: compressed the audio in {folder.name}, {saved / 1e6:.0f} MB saved")
            except Exception as error:
                log(f"Meeting: compressing the audio failed ({type(error).__name__})")
            finally:
                self._compressing = None
            self._events.put(("action", self._refresh_meetings))

    def meeting_status(self):
        """(state, elapsed seconds) for the Meetings page's Record button:
        recording, finishing (the last transcript is still being written), or idle."""
        if self._meeting_recording():
            return "recording", self._meeting.elapsed
        if self._meeting and not self._meeting.finished.is_set():
            return "finishing", 0
        return "idle", 0

    def toggle_meeting(self):
        """Start or stop a meeting from the main window, like the tray item."""
        self._toggle_meeting()

    def meetings_busy(self):
        """True while any meeting is recording, transcribing, or moving, so the folder can't change."""
        current = self._meeting
        return bool((current and not current.finished.is_set()) or self._retranscribing or self._moving_meetings)

    def set_meetings_dir(self, folder, move, on_done):
        """Save folder as the meetings folder. With move, existing meetings follow it in the
        background; on_done(moved, failed) then runs on the UI thread."""
        import threading
        from meetings import move_meetings
        old = self._config["meetings_dir"]
        self._config["meetings_dir"] = str(Path(folder))
        if self._settings_win:  # It keeps its own copy; Save would otherwise put the old folder back
            self._settings_win.config_changed("meetings_dir", self._config["meetings_dir"])
        self._save_quietly()
        log("Meeting: meetings folder changed" + (", moving meetings" if move else ""))
        if not move:
            self._events.put(("action", lambda: on_done(0, 0)))
            return
        self._moving_meetings = True

        def run():
            try:
                moved, failed = move_meetings(old, folder, skip=self._meeting_files_open)
            except OSError as error:
                log(f"Meeting: could not move meetings ({type(error).__name__})")
                moved, failed = 0, -1
            log(f"Meeting: moved {moved} meeting(s), {max(failed, 0)} left behind")

            def finish():
                self._moving_meetings = False
                on_done(moved, failed)
            self._events.put(("action", finish))

        threading.Thread(target=run, name="meeting-move", daemon=True).start()

    def retranscribe_meeting(self, folder):
        """Transcribe a meeting again from its WAV files, giving way to dictation as usual."""
        import threading
        from meetings import read_meta, transcribe_folder, write_meta
        folder = Path(folder)
        if self.meeting_in_use(folder):
            return
        try:
            meta = read_meta(folder)
            meta["status"] = "transcribing"
            write_meta(folder, meta)
        except (OSError, ValueError) as error:
            log(f"Meeting: could not re-transcribe {folder.name} ({type(error).__name__})")
            self._settings_status("Couldn't re-transcribe this meeting.", "#FF453A")
            return
        self._retranscribing.add(folder)
        log(f"Meeting: re-transcribing {folder.name}")

        def run():
            ok = transcribe_folder(folder, lambda: self._engine.speech_model, lambda: self._engine.active,
                                   self._config.get("language", "en"), log, lambda: self._closing,
                                   final_model=self._meeting_whisper)
            self._events.put(("action", lambda: self._meeting_done(folder, ok)))

        threading.Thread(target=run, name="meeting-retranscribe", daemon=True).start()

    def import_folder(self):
        """Where Import recording's file picker opens: the last folder picked from."""
        return self._config.get("meeting_import_dir") or None

    def import_recording(self, source, title, started, duration=None):
        """Import an audio file as a new meeting (#45): read it, then transcribe and find
        speakers as Re-transcribe does. Returns the new folder, or None if none was made.
        A file that can't be read leaves no folder behind and gets a plain message."""
        import threading
        from meeting_import import ImportFailed, create, read_audio
        from meetings import transcribe_folder
        source = Path(source)
        self._config["meeting_import_dir"] = str(source.parent)
        self._save_quietly()
        try:
            folder = create(self._config["meetings_dir"], source, title, started, duration)
        except (OSError, ValueError) as error:
            log(f"Meeting: could not start an import ({type(error).__name__})")
            self._import_failed(None, "Couldn't create a folder for the meeting.")
            return None
        self._retranscribing.add(folder)
        log(f"Meeting: importing a {source.suffix} recording into {folder.name}")

        def run():
            try:
                read_audio(folder, log)
            except ImportFailed as error:
                message = str(error)
                self._events.put(("action", lambda: self._import_failed(folder, message)))
                return
            ok = transcribe_folder(folder, lambda: self._engine.speech_model, lambda: self._engine.active,
                                   self._config.get("language", "en"), log, lambda: self._closing,
                                   final_model=self._meeting_whisper)
            self._events.put(("action", lambda: self._meeting_done(folder, ok)))

        threading.Thread(target=run, name="meeting-import", daemon=True).start()
        self._refresh_meetings()
        return folder

    def _import_failed(self, folder, message):
        """An import that couldn't read its file: the half-made meeting goes, and the user hears why."""
        import shutil
        if folder is not None:
            self._retranscribing.discard(folder)
            shutil.rmtree(folder, ignore_errors=True)
        self._refresh_meetings()
        if self._settings_win and self._settings_win.is_open:
            from ui.dialogs import notice
            notice(self._root, "Import recording", message)

    def _open_meetings_folder(self):
        import os
        folder = Path(self._config["meetings_dir"])
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError as error:
            log(f"Meeting: could not open the meetings folder ({type(error).__name__})")

    def _note_interrupted_meetings(self):
        """Mark meetings a quit or crash left unfinished, and say so once (#66). Also give
        every folder its meeting's title again: one titled before folders followed titles,
        one Windows wouldn't rename before a quit, or one renamed by hand.

        Nothing is restarted: work that starts by itself at launch, with no word
        of why the PC is busy, is a mystery. The meeting says it didn't finish,
        and Re-transcribe finishes it."""
        import threading
        from meetings import misnamed_folders, speakers_unfinished, stop_speakers, unfinished

        def run():
            try:
                folders = unfinished(self._config["meetings_dir"],
                                     skip=self._meeting.folder if self._meeting else None)
                for folder in speakers_unfinished(self._config["meetings_dir"]):
                    stop_speakers(folder)
                    folders.append(folder)
            except OSError:
                folders = []
            try:
                stale = misnamed_folders(self._config["meetings_dir"])
            except OSError:
                stale = []
            if stale:  # The title is the meeting's name: its folder follows it, quietly (#57)
                self._events.put(("action", lambda: (self._folder_renames.update(stale),
                                                     self._refresh_meetings())))
            if not folders:
                return
            for folder in folders:
                log(f"Meeting: {folder.name} didn't finish; Re-transcribe finishes it")
            message = interrupted_notice(len(folders))
            self._events.put(("action", lambda: self._notify(message)))
            self._events.put(("action", self._refresh_meetings))

        threading.Thread(target=run, name="meeting-recovery", daemon=True).start()

    def _notify(self, message):
        try:
            self._tray._icon.notify(message, "CopyThat")
        except Exception as error:
            log(f"Could not show a notification ({type(error).__name__})")

    # -- Quit --------------------------------------------------------------

    def quit_app(self):
        """The tray panel's Quit CopyThat."""
        self._ask_to_quit()

    def _ask_to_quit(self):
        """Quit, after asking about unsaved settings and a meeting that is still recording."""
        if self._settings_win and self._settings_win.unsaved:
            self._settings_win.show()
            self._settings_win.ask_to_save(then=self._quit_unless_recording)
            return
        self._quit_unless_recording()

    def _quit_unless_recording(self):
        if not self._meeting_recording():
            self._quit()
            return
        if self._quit_prompt is not None and self._quit_prompt.winfo_exists():
            self._quit_prompt.lift()
            self._quit_prompt.focus_force()
            return
        from ui.dialogs import confirm
        self._quit_prompt = confirm(
            self._root, "Stop the meeting and quit?",
            "A meeting is still recording. The audio so far is kept; to get its transcript, open it "
            "in Meetings later and click Re-transcribe.",
            "Stop and quit", "Keep recording", self._quit)

    def _quit(self):
        self._closing = True
        if self._meeting:
            self._meeting.abandon()  # Audio is kept; the next launch writes the transcript.
        self._theme_controller.close()
        self._engine.stop()
        from audio_devices import devices
        devices.stop()
        self._tray.stop()
        self._root.after(0, self._root.destroy)


def main():
    # The Parakeet decoder makes ~175 short native calls per window, each
    # reacquiring the GIL. At the default 5ms switch interval, UI threads made
    # a 0.11s decode take 2.3s; at 0.2ms it took 0.14s.
    sys.setswitchinterval(0.0002)
    parser = argparse.ArgumentParser(description="CopyThat Engine (GUI)")
    parser.add_argument("--device", choices=["NPU", "GPU", "CPU"], help="Override device")
    parser.add_argument("--model", choices=list(MODEL_REGISTRY.keys()), help="Model size")
    parser.add_argument("--language", type=str, help="Language code")
    parser.add_argument("--auto-enter", action="store_true", help="Press Enter after typing")
    parser.add_argument("--hotkey", type=str, help="Global hotkey")
    parser.add_argument("--import-models", type=str, help="Explicitly install an adjacent offline model pack")
    parser.add_argument("--self-test", type=str, help="Write a packaged-runtime verification report and exit")
    parser.add_argument("--test-audio", type=str, help="Synthetic 16kHz mono WAV for --self-test")
    parser.add_argument("--test-paste", action="store_true", help="Use disposable text fields during --self-test")
    args = parser.parse_args()

    if args.import_models:
        from installed_setup import import_models
        import_models(args.import_models)
        return
    if args.self_test:
        from installed_setup import self_test
        from windows_io import single_instance
        with single_instance() as acquired:
            if not acquired:
                raise RuntimeError("Quit the tray app before running verification")
            self_test(args.self_test, args.test_audio, args.test_paste)
        return

    config = load_config()

    if args.device:
        config["device"] = args.device
    if args.model:
        config["model_size"] = args.model
    if args.language:
        config["language"] = args.language
    if args.auto_enter:
        config["auto_enter"] = True
    if args.hotkey:
        config["hotkey"] = args.hotkey

    # Auto-select device if not explicitly overridden
    if not args.device:
        preferred = launch_device(config)
        if config["device"] != preferred:
            log(f"Auto-selecting {preferred} for {config['model_size']}")
            config["device"] = preferred

    validate_config(config)
    log(f"CopyThat {version_label()}")  # Which build wrote the lines that follow

    from windows_io import single_instance
    with single_instance() as acquired:
        if not acquired:
            log("CopyThat is already running in the system tray")
            return
        app = GUIApp(config)
        app.run()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()  # The packaged app also runs speaker separation (speakers.py)
    main()
